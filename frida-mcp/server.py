#!/usr/bin/env python3
"""Frida MCP server.

Exposes Frida's dynamic-instrumentation capabilities as Model Context Protocol
tools so that AI agents (Claude Code, Claude Desktop, or any MCP client) can
enumerate devices/processes, attach to or spawn targets, inject JavaScript, and
collect the messages those scripts emit.

Two usage styles are provided:

  * One-shot: ``run_script`` attaches (or spawns), loads a script, collects
    everything it sends for a few seconds, then tears everything down. Ideal for
    quick recon where the agent just wants an answer.

  * Stateful: ``attach``/``spawn`` return a session id; ``create_script`` returns
    a script id whose messages accumulate in a buffer that ``read_messages``
    drains on demand. This supports long-lived hooks that the agent polls over
    several tool calls.

Transport is stdio, the default for local MCP servers.
"""

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Optional

import frida
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("frida")

# ---------------------------------------------------------------------------
# Flight recorder + hook templates live in _core.py so the offline validator
# can import them without pulling in the MCP runtime.
# ---------------------------------------------------------------------------
from _core import AgentRunner, FlightRecorder, include_sources, normalize_focus, \
    trace_lessons as _read_lessons, write_lessons  # noqa: E402

# ---------------------------------------------------------------------------
# Registries for the stateful API. Frida delivers script messages on its own
# reactor thread, so every shared structure is guarded by a lock and messages
# are handed off through a thread-safe queue.
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}
_scripts: dict[str, dict[str, Any]] = {}
_counter = 0


def _next_id(prefix: str) -> str:
    global _counter
    with _lock:
        _counter += 1
        return f"{prefix}-{_counter}"


def resolve_device(spec: Optional[str]) -> frida.core.Device:
    """Turn a device spec into a Frida device.

    Accepts ``local`` (default), ``usb``, ``remote``, or an explicit device id
    such as ``192.168.1.90:5555`` from ``list_devices``.
    """
    if spec in (None, "", "local"):
        return frida.get_local_device()
    if spec == "usb":
        return frida.get_usb_device(timeout=5)
    if spec == "remote":
        return frida.get_remote_device()
    return frida.get_device(spec, timeout=5)


def _coerce_target(target: str) -> Any:
    """A numeric target is a PID; anything else is a process name."""
    return int(target) if target.isdigit() else target


def _serialize_message(message: dict, data: Optional[bytes]) -> dict:
    out = dict(message)
    if data is not None:
        out["data_base64"] = base64.b64encode(data).decode("ascii")
    return out


def _parse_threshold(threshold: Any) -> Optional[int]:
    """Threshold as an int, or -1 meaning "the first invocation of each site"."""
    if threshold is None:
        return None
    if isinstance(threshold, str):
        threshold = threshold.strip()
        if threshold == "-1":
            return -1
    return int(threshold)


def _error_summary(message: dict) -> Optional[str]:
    """Reduce a Frida ``error`` message to one line (description + location)."""
    if message.get("type") != "error":
        return None
    desc = (message.get("description") or "").splitlines()
    head = desc[0] if desc else "error"
    loc = message.get("fileName")
    if loc:
        head += f" at {loc}:{message.get('lineNumber')}"
    return head


def _resolve_device(spec: Optional[str], device_id: Optional[str]) -> frida.core.Device:
    if device_id:
        return frida.get_device(device_id, timeout=5)
    return resolve_device(spec)


def _exec_frida_compile(builder: dict, source: str) -> dict:
    """Bundle ``source`` with ES imports via frida-compile (needs Node)."""
    npx = shutil.which("npx")
    if npx is None:
        raise RuntimeError("frida-compile needs Node.js/npx on the host (not found)")
    with tempfile.TemporaryDirectory(prefix="fk-compile-") as tmp:
        path = os.path.join(tmp, "entry.js")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(source)
        cmd = [npx, "--yes", "frida-compile@19", path, "-o", os.path.join(tmp, "out.js")]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=tmp)
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout).strip()[:4000])
        return {"source": open(os.path.join(tmp, "out.js"), encoding="utf-8").read(),
                "builder": builder}


_RESOLVE_EXPORTS_AGENT = """rpc.exports = {
  exports: function () {
    var out = {};
    Process.enumerateModules().forEach(function (m) { out[m.name] = m.enumerateExports().map(function (e) { return e.name; }); });
    return out;
  }
};
"""


def _resolve_focus_module(dev: Any, target: str, spawn: bool, wanted: str) -> Optional[dict]:
    """Look up a focus module's export names in the live target (short attach).

    Only exports are used: ``enumerateSymbols`` needs debug info and would turn
    every module into hundreds of hooks.
    """
    session = None
    script = None
    try:
        pid = dev.spawn(target) if spawn else _coerce_target(target)
        session = dev.attach(pid)
        script = session.create_script(_RESOLVE_EXPORTS_AGENT)
        script.load()
        table = script.exports_sync.exports()
    except Exception:  # noqa: BLE001 - a missing module must not fail the run
        return None
    finally:
        _teardown(session, script)
    for name in table:
        if name == wanted or name.startswith(wanted) or wanted in name:
            return {"module": name, "exports": table[name], "wildcard": False}
    return None


def _fold_lessons(messages: list[dict]) -> list[dict]:
    """Turn traced hook messages into durable per-site lesson rows."""
    sites: dict[str, dict] = {}
    for message in messages:
        payload = message.get("payload")
        if not isinstance(payload, dict) or payload.get("kind") != "hook":
            continue
        site = str(payload.get("site", "?"))
        row = sites.setdefault(site, {
            "site": site, "calls": 0, "args": None, "return": None,
            "backtrace": None,
        })
        row["calls"] = payload.get("count") or (row["calls"] + 1)
        if payload.get("args") is not None and row["args"] is None:
            row["args"] = payload["args"]
        if payload.get("return") is not None and row["return"] is None:
            row["return"] = payload["return"]
        if payload.get("backtrace") and row["backtrace"] is None:
            row["backtrace"] = payload["backtrace"]
    return list(sites.values())


def build_source(
    source: Optional[str],
    include: Optional[list[str]] = None,
    bundle: bool = False,
    builder: Optional[dict] = None,
) -> dict:
    """Turn tool input into runnable agent JS.

    ``include`` injects modules in order; ``bundle=True`` means ES imports are
    declared in the source and frida-compile should resolve them.
    """
    if source and not (include or bundle):
        return {"source": source, "builder": {"kind": "direct"}}

    parts: list[str] = []
    for name in include or []:
        parts.append(include_sources()["variables"][name])
    if source is not None:
        parts.append(source)

    kind = "include" if include else "compile"
    if bundle:
        payload = "".join(parts)
        result = _exec_frida_compile({"kind": kind, "include": include or []}, payload)
        result["warnings"] = [
            "agent loaded bundler output: source line numbers refer to the bundle"
        ]
        return result
    return {"source": "\n".join(parts), "builder": {"kind": kind, "include": include or []}}


@mcp.tool(structured_output=False)
def get_frida_version() -> str:
    """Return the version of the Frida bindings backing this server."""
    return frida.__version__


@mcp.tool(structured_output=False)
def list_devices() -> list[dict]:
    """List all Frida devices (local, USB, remote/network, etc.)."""
    devices = []
    for d in frida.enumerate_devices():
        devices.append({"id": d.id, "name": d.name, "type": d.type})
    return devices


@mcp.tool(structured_output=False)
def list_processes(device: str = "local") -> list[dict]:
    """List running processes on a device.

    Args:
        device: Device spec — ``local`` (default), ``usb``, ``remote``, or an id.
    """
    dev = resolve_device(device)
    return [{"pid": p.pid, "name": p.name} for p in dev.enumerate_processes()]


@mcp.tool(structured_output=False)
def list_applications(device: str = "usb") -> list[dict]:
    """List installed applications on a device (mobile devices).

    Args:
        device: Device spec — defaults to ``usb`` since this is a mobile concept.
    """
    dev = resolve_device(device)
    apps = []
    for a in dev.enumerate_applications():
        apps.append(
            {
                "identifier": a.identifier,
                "name": a.name,
                "pid": a.pid,  # 0 when not running
            }
        )
    return apps


# ---------------------------------------------------------------------------
# One-shot execution
# ---------------------------------------------------------------------------


@mcp.tool(structured_output=False)
def run_script(
    target: str,
    source: Optional[str] = None,
    device: str = "local",
    spawn: bool = False,
    runtime_seconds: float = 2.0,
    include: Optional[list[str]] = None,
    bundle: bool = False,
    focus_modules: Optional[list[str]] = None,
    hook_api: str = "auto",
    trace_hooks: bool = False,
    threshold: Any = 1,
    auto_resume: bool = True,
    record: bool = False,
    max_hooks: int = 120,
) -> dict:
    """Attach or spawn, load an agent, run it, collect messages, tear down.

    The fast path for one-off instrumentation. What this adds over a plain run:

    * ``include`` prepends a bundled bridge so modern agents stop dying with
      ``ReferenceError: Java is not defined`` — Frida 17's frida-server ships no
      Java/ObjC bridges. Available: ``java``, ``objc``, ``metro``.
    * ``bundle=True`` resolves ES ``import``/``require`` via frida-compile.
    * ``trace_hooks`` rewrites ``Java.perform(cb)`` / ``ObjC.perform(cb)`` and
      ``Java.available`` sites so a hung callback reports its source line
      instead of a silent gap; those report entries come back under
      ``flight.rewrites``.
    * Messages always include ``flight``: console lines, errors, crashes and
      process stdio from a re-run (Frida delivers ``console.log`` over a log
      handler, not ``script.on("message")``).

    Args:
        target: PID or process name; with ``spawn``, a program/application id.
        source: The agent JS. With ``include``/``bundle`` it may use bridges.
        device: Device spec (``local`` by default) or a known device id.
        spawn: Launch ``target`` suspended, load the agent, then resume it.
        runtime_seconds: Collection budget (``0`` returns immediately).
        include: Modules to prepend: ``java``, ``objc``, ``metro``.
        bundle: Bundle ES imports; implies ``trace_hooks`` when tracing.
        focus_modules: ``trace_hooks`` coverage — module names, or ``"*"``.
        hook_api: ``auto|java|objc|swift|module``; directs the guard rewrite.
        trace_hooks: Wrap every bridge entry point to report failures by line.
        threshold: Capture only the first N calls per site (``-1`` = first).
        auto_resume: Resume a spawned process after loading (Frida ≥16.2).
        record: Persist this run's per-site facts as a lesson (read them later
            with ``trace_lessons``); same sites are overwritten, not duplicated.
        max_hooks: Cap on installed hooks per module (default 120; every export
            of libc is thousands of attachments and would kill the process).

    Returns:
        ``{"pid", "messages", "flight"}``; each ``send`` keeps its payload so
        tracing output is unchanged, plus the new ``flight`` evidence.
    """
    parsed_threshold = _parse_threshold(threshold)
    dev = _resolve_device(device, None)
    recorder = FlightRecorder.load_from_disk().attach(dev)
    runner = AgentRunner()

    built = build_source(source, include, bundle)
    src = built["source"]
    report: list[dict] = []
    hook_js = ""
    if trace_hooks or focus_modules:
        from _core import InstrumentationExecutor, arg_kinds_for, hook_source, select_sites
        executor = InstrumentationExecutor()
        focus = normalize_focus(focus_modules)
        targets: list[dict] = []
        for module_name in focus:
            if module_name == "*":
                continue
            module = _resolve_focus_module(dev, target, spawn, module_name)
            if not module:
                continue
            points = select_sites(module.get("exports", []), max_hooks)
            if "getpid" in (module.get("exports") or []) and "getpid" not in points:
                points.append("getpid")
            for point in points:
                targets.append({
                    "module": module["module"],
                    "export": point,
                    "kinds": arg_kinds_for(point),
                })
            if not module.get("exports") and module.get("wildcard"):
                targets.append({"module": module["module"], "export": "*",
                                "kinds": ["pointer"]})
        hook_js = hook_source(targets, parsed_threshold) if targets else ""
        report = report
        src = executor.instrument(src, focus, hook_api, parsed_threshold,
                                  builder=built.get("builder"), hook_js=hook_js)
        report = executor.rewrites

    try:
        _, _, pid = runner.run(dev, target, spawn, src, recorder,
                               runtime_seconds, auto_resume)
    except Exception:
        raise

    messages = runner.drain()
    from _core import collect_sites
    sites = collect_sites(messages, parsed_threshold)
    flight = recorder.as_dict()
    flight["sites"] = sites["sites"]
    flight["first_hit"] = sites["first_hit"]
    flight["rewrites"] = report
    if record:
        lessons = _fold_lessons(messages)
        if lessons:
            write_lessons(lessons)
            flight["lessons_written"] = len(lessons)
    return {"pid": pid, "messages": messages, "flight": flight}


def _teardown(session: Optional[frida.core.Session], script: Optional[frida.core.Script]) -> None:
    try:
        if script is not None:
            script.unload()
    except frida.InvalidOperationError:
        pass
    try:
        if session is not None:
            session.detach()
    except frida.InvalidOperationError:
        pass

# ---------------------------------------------------------------------------
# Knowledge leverage: hook templates, hook-point recon, capture
# ---------------------------------------------------------------------------


@mcp.tool(structured_output=False)
def hook_template(name: Optional[str] = None, params: Optional[dict] = None,
                  target: Optional[str] = None, device: str = "local",
                  spawn: bool = False, runtime_seconds: float = 3.0) -> dict:
    """Render a verified hook template, optionally running it immediately.

    Templates come from the repo's knowledge base (``skills/frida``) with the
    values that vary per engagement as placeholders. Tasks such as "bypass
    OkHttp pinning", "dump crypto keys" or "trace one native export" become
    one call instead of a hand-written agent.

    Args:
        name: Template name; omit to list everything available.
        params: Placeholder values (defaults are in the catalog).
        target: Optional target to run against right away.
        device: Device spec (``local`` by default).
        spawn: Spawn the target before loading the template.
        runtime_seconds: Collection budget when ``target`` is given.
    """
    from hook_templates import TEMPLATES, catalog, render

    if name is None:
        return {"templates": catalog()}
    if name not in TEMPLATES:
        raise ValueError(
            "unknown template %r; known: %s" % (name, ", ".join(sorted(TEMPLATES)))
        )
    entry = TEMPLATES[name]
    script = render(name, params)
    from _core import include_names_for
    params_os = (_resolve_device(device, None).query_system_parameters() or {}).get("os") or {}
    include = include_names_for(params_os.get("id"), entry["requires"]) or None
    out = {"name": name, "source": script, "include": include, "doc": entry["doc"]}
    if target is not None:
        out["run"] = run_script(
            target=target, source=script, device=device, spawn=spawn,
            runtime_seconds=runtime_seconds, include=include,
        )
    return out


@mcp.tool(structured_output=False)
def find_hook_point(query: str, device: str = "local", kind: str = "auto",
                    module: Optional[str] = None, max_classes: int = 10,
                    max_methods: int = 40, target: Optional[str] = None) -> dict:
    """Find hookable symbols by name or pattern — recon before hooking.

    ``kind=native`` scans module exports for a glob/substring and returns
    ``{module, name, address}`` entries ready to feed a hook. ``kind=java``
    needs a running mobile app: it enumerates loaded classes and their
    declared methods, filtered by ``query`` (pairs with ``Java.use`` hooks).

    Args:
        query: Glob (``SSL_*``, ``*pin*``) or substring (``CertificatePinner``).
        device: Device spec (``local`` by default) or a remote id.
        kind: ``auto``, ``native`` or ``java``.
        module: Restrict the native scan to one module name.
        target: Process to scan; defaults to the frontmost app for Java.
        max_classes: Cap on Java classes returned.
        max_methods: Cap on methods per Java class.
    """
    import recon

    dev = _resolve_device(device, None)
    params = dev.query_system_parameters() or {}
    os_id = (params.get("os") or {}).get("id")
    if kind == "auto":
        kind = "java" if os_id in ("android", "ios") else "native"

    if kind == "java":
        target = target or recon.frontmost(dev)
        launched = False
        if target not in _names(dev) and not (target.isdigit() and int(target) in _pids(dev)):
            # start it (Android: application id) so classes are actually loaded
            target = dev.spawn(target)
            dev.resume(target)
            launched = True
            time.sleep(1.5)
        agent = recon.java_locate_agent(query, max_classes, max_methods)
        run = run_script(target=target, source=agent, device=device,
                         include=["java"], runtime_seconds=0.5)
        return {"kind": "java", "target": target, "launched": launched,
                "result": recon.extract_kind(run.get("messages", []), "java-locate", "result"),
                "flight": run.get("flight", {})}

    if target is None:
        raise ValueError("native scan needs target=<pid or process name>")
    agent = recon.native_locate_agent(query, module)
    run = run_script(target=target, source=agent, device=device,
                     runtime_seconds=0.4)
    points = recon.extract_kind(run.get("messages", []), "hook-points") or {}
    return {"kind": "native", "target": target, "total": points.get("total"),
            "points": points.get("points", []), "flight": run.get("flight", {})}


@mcp.tool(structured_output=False)
def quick_capture(target: str, what: str = "auto", device: str = "usb",
                  spawn: bool = True, runtime_seconds: float = 6.0) -> dict:
    """Capture decrypted traffic or crypto material with the right template.

    ``what`` chooses the template: ``ssl`` (TLS plaintext via SSL_read/SSL_write
    hooks), ``crypto`` (Cipher/Mac key material on Android), ``pinning``
    (bypass OkHttp pinning), or ``auto`` (picks from the device OS). Returns
    the rendered script plus the run's messages.

    Args:
        target: App identifier or process name.
        what: ``auto|ssl|crypto|pinning``.
        device: Device spec; defaults to ``usb`` (capture is mobile work).
        spawn: Spawn first — pinning and TLS setup happen at startup.
        runtime_seconds: Collection budget.
    """
    from hook_templates import render

    dev = _resolve_device(device, None)
    params = dev.query_system_parameters() or {}
    is_mobile = (params.get("os") or {}).get("id") in ("android", "ios")
    choice = "ssl" if what == "auto" and is_mobile else (
        "crypto" if what == "auto" else what
    )
    templates = {
        "ssl": ("dump-buffer-ssl", {}),
        "crypto": ("dump-crypto-android", {}),
        "pinning": ("ssl-pinning-okhttp", {}),
    }
    if choice not in templates:
        raise ValueError("what must be auto|ssl|crypto|pinning")
    name, overrides = templates[choice]
    script = render(name, overrides)
    requires = "java" if name in ("dump-crypto-android", "ssl-pinning-okhttp") else "none"
    from _core import include_names_for
    include = include_names_for((params.get("os") or {}).get("id"), requires) or None
    run = run_script(target=target, source=script, device=device, spawn=spawn,
                     runtime_seconds=runtime_seconds, include=include)
    return {"template": name, "messages": run.get("messages", []),
            "flight": run.get("flight", {})}



@mcp.tool(structured_output=False)
def check_module(target: str, c_source: str, symbol: str, device: str = "local") -> dict:
    """Compile a CModule in a live process and report compiler errors now.

    CModule hands the C source to TinyCC lazily; Newer Frida defers the actual
    compile until the module is used, so a typo in the C only blows up inside a
    hot hook. This forces compilation up front and returns the real compiler
    message, then calls the symbol once to prove it is callable.

    Args:
        target: Process that hosts the compile (any live pid works).
        c_source: C code; ``extern`` anything you resolve from JS.
        symbol: Top-level C function to look up as a NativeFunction.
        device: Device spec.
    """
    agent = (
        "try {\n"
        "  var cm = new CModule(" + json.dumps(c_source) + ");\n"
        "  var fn = new NativeFunction(cm[" + json.dumps(symbol) + "], 'int', []);\n"
        "  send({ kind: 'cmodule', result: { ok: true, value: fn() } });\n"
        "} catch (e) {\n"
        "  send({ kind: 'cmodule', result: { ok: false, error: String(e) } });\n"
        "}\n"
    )
    out = run_script(target=target, source=agent, device=device, runtime_seconds=0.5)
    result = None
    for message in out.get("messages", []):
        payload = message.get("payload") or {}
        if payload.get("kind") == "cmodule":
            result = payload.get("result")
    return {"result": result, "flight": out.get("flight", {})}


@mcp.tool(structured_output=False)
def trace_lessons(limit: int = 50, site: Optional[str] = None) -> dict:
    """Read accumulated trace lessons (what fired, sample args and returns).

    Lessons are written after a run when ``run_script(record=True)``; they
    survive sessions, so "what did constructors see last time?" answers without
    re-running the app.

    Args:
        limit: Most recent rows to return.
        site: Filter to one site (``module!name``).
    """
    from _core import LESSONS_FILE
    return {"file": LESSONS_FILE, "rows": _read_lessons(limit=limit, site=site)}


# ---------------------------------------------------------------------------
# Stateful session/script API
# ---------------------------------------------------------------------------


def _run_baseline(target: str, device: str, spawn: bool, seconds: float,
                  attach_only: bool) -> dict:
    """Uninstrumented observation run: spawn+attach (or attach) and listen."""
    dev = _resolve_device(device, None)
    recorder = FlightRecorder.load_from_disk().attach(dev)
    try:
        pid = dev.spawn(target) if spawn else _coerce_target(target)
        session = dev.attach(pid)
        script = session.create_script("")
        recorder.attach_script(script)
        script.load()
        if spawn:
            dev.resume(pid)
        time.sleep(max(0.0, seconds))
        script.unload()
        session.detach()
        flight = recorder.as_dict()
        return {"ok": True, "console": flight.get("console", []),
                "crash": flight.get("crash")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                "console": recorder.as_dict().get("console", []), "crash": None}


@mcp.tool(structured_output=False)
def diff_script(target: str, source: Optional[str] = None, device: str = "local",
                spawn: bool = False, include: Optional[list[str]] = None,
                bundle: bool = False, runtime_seconds: float = 3.0,
                baseline_seconds: Optional[float] = None) -> dict:
    """Run a hook, then re-run the same target without it — show what changed.

    This answers the "is this really the check?" question with evidence: with
    the script loaded the process does X (console output, ids, crashes); with
    it unloaded the same target did Y. The returned diff lists console lines
    present only in the instrumented run, only in the baseline, and the
    crash/exit story for each. Then ``verify_script`` repeats only the
    instrumented run to confirm the effect is stable.

    Args:
        target: PID/name (attach) or program/app id (with ``spawn``).
        source: The hook to test; or the whole plain script.
        device: Device spec.
        spawn: Spawn each run (recommended whenever startup matters).
        include: Bridges to prepend: ``java``/``objc``/``metro``.
        bundle: Bundle ES imports.
        runtime_seconds: Observation window for the instrumented run.
        baseline_seconds: Window for the uninstrumented run; defaults to the
            same value as ``runtime_seconds``.
    """
    if baseline_seconds is None:
        baseline_seconds = runtime_seconds

    def one_run(with_script: bool) -> dict:
        if not with_script:
            return _run_baseline(target, device, spawn, baseline_seconds, attach_only=not spawn)
        built = build_source(source, include, bundle)
        src = built["source"]
        try:
            flight = (run_script(target=target, source=src, device=device, spawn=spawn,
                                 runtime_seconds=runtime_seconds).get("flight") or {})
            return {"ok": True, "console": flight.get("console", []),
                    "crash": flight.get("crash")}
        except Exception as exc:  # noqa: BLE001 - crashes are the signal
            return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                    "console": [], "crash": None}

    with_run = one_run(True)
    without_run = one_run(False)

    a = set(with_run.get("console", []))
    b = set(without_run.get("console", []))
    return {
        "with_script": with_run,
        "without_script": without_run,
        "console_only_with": sorted(a - b)[:50],
        "console_only_without": sorted(b - a)[:50],
        "verdict": "hook changed behaviour"
        if (a - b) or (b - a) or with_run.get("ok") != without_run.get("ok")
        else "no observable difference",
    }


@mcp.tool(structured_output=False)
def attach(target: str, device: str = "local") -> dict:
    """Attach to a process and keep the session open.

    Args:
        target: PID or process name.
        device: Device spec (``local`` by default).

    Returns:
        ``{"session_id", "pid"}``. Use the session id with ``create_script`` etc.
    """
    dev = resolve_device(device)
    session = dev.attach(_coerce_target(target))
    sid = _next_id("session")
    with _lock:
        _sessions[sid] = {"session": session, "device": dev, "pid": None}
    return {"session_id": sid}


@mcp.tool(structured_output=False)
def spawn(program: str, device: str = "local", resume: bool = False) -> dict:
    """Spawn a program suspended and attach to it.

    Args:
        program: Program path or application identifier to launch.
        device: Device spec.
        resume: Resume immediately after attaching (skip suspended state).

    Returns:
        ``{"session_id", "pid"}``. The process stays suspended unless ``resume``
        is set or you later call ``resume``; load scripts first to catch startup.
    """
    dev = resolve_device(device)
    pid = dev.spawn(program)
    session = dev.attach(pid)
    sid = _next_id("session")
    with _lock:
        _sessions[sid] = {"session": session, "device": dev, "pid": pid}
    if resume:
        dev.resume(pid)
    return {"session_id": sid, "pid": pid}


@mcp.tool(structured_output=False)
def resume(session_id: str) -> str:
    """Resume the spawned process associated with a session."""
    with _lock:
        entry = _sessions.get(session_id)
    if entry is None:
        raise ValueError(f"unknown session_id: {session_id}")
    if entry["pid"] is None:
        raise ValueError("session was not created via spawn; nothing to resume")
    entry["device"].resume(entry["pid"])
    return "resumed"


@mcp.tool(structured_output=False)
def create_script(session_id: str, source: str) -> dict:
    """Load a JavaScript agent into a session and start buffering its messages.

    Args:
        session_id: Id returned by ``attach`` or ``spawn``.
        source: The Frida JavaScript agent source.

    Returns:
        ``{"script_id"}``. Poll it with ``read_messages``; drop it with
        ``unload_script``.
    """
    with _lock:
        entry = _sessions.get(session_id)
    if entry is None:
        raise ValueError(f"unknown session_id: {session_id}")

    q: "queue.Queue[tuple[dict, Optional[bytes]]]" = queue.Queue()
    recorder = FlightRecorder.load_from_disk()
    script = entry["session"].create_script(source)
    recorder.attach_script(script)

    def on_message(message, data):
        kept = recorder.add_or_send(message, data)
        if kept is not None:
            q.put((kept, data))

    script.on("message", on_message)
    script.load()

    scrid = _next_id("script")
    with _lock:
        _scripts[scrid] = {"script": script, "queue": q, "session_id": session_id,
                           "recorder": recorder}
    return {"script_id": scrid}


@mcp.tool(structured_output=False)
def read_messages(script_id: str, max_messages: int = 100,
                  timeout_seconds: float = 1.0) -> dict:
    """Drain buffered messages and host-side flight data since the last read.

    Console lines, errors and crashes are recorded by the server (Frida routes
    ``console.log`` through a log handler, not ``script.on("message")``), so a
    long-lived hook stays debuggable without re-running.

    Args:
        script_id: Id returned by ``create_script``.
        max_messages: Cap on how many messages to return this call.
        timeout_seconds: How long to wait for the first message if the buffer is
            currently empty (subsequent messages are drained without waiting).

    Returns:
        ``{"messages": [...], "flight": {"console", "errors", "stdio", "crash"}}``.
    """
    with _lock:
        entry = _scripts.get(script_id)
    if entry is None:
        raise ValueError(f"unknown script_id: {script_id}")
    q: "queue.Queue[tuple[dict, Optional[bytes]]]" = entry["queue"]

    messages: list[dict] = []
    try:
        message, data = q.get(timeout=max(0.0, timeout_seconds))
        messages.append(_serialize_message(message, data))
    except queue.Empty:
        return {"messages": [], "flight": entry["recorder"].as_dict()}

    while len(messages) < max_messages:
        try:
            message, data = q.get_nowait()
            messages.append(_serialize_message(message, data))
        except queue.Empty:
            break
    return {"messages": messages, "flight": entry["recorder"].as_dict()}


@mcp.tool(structured_output=False)
def call_rpc_export(script_id: str, name: str, args: Optional[list] = None) -> Any:
    """Call an ``rpc.exports`` function defined by a loaded script.

    Args:
        script_id: Id returned by ``create_script``.
        name: The export name (as declared in ``rpc.exports = { ... }``).
        args: Positional arguments to pass.
    """
    with _lock:
        entry = _scripts.get(script_id)
    if entry is None:
        raise ValueError(f"unknown script_id: {script_id}")
    exports = entry["script"].exports_sync
    fn = getattr(exports, name, None)
    if fn is None:
        raise ValueError(f"script has no rpc export named {name!r}")
    return fn(*(args or []))


@mcp.tool(structured_output=False)
def list_sessions() -> dict:
    """List currently open sessions and scripts held by this server."""
    with _lock:
        sessions = [
            {"session_id": sid, "pid": e["pid"]} for sid, e in _sessions.items()
        ]
        scripts = [
            {"script_id": scrid, "session_id": e["session_id"]}
            for scrid, e in _scripts.items()
        ]
    return {"sessions": sessions, "scripts": scripts}


@mcp.tool(structured_output=False)
def unload_script(script_id: str) -> str:
    """Unload a script and forget its buffer."""
    with _lock:
        entry = _scripts.pop(script_id, None)
    if entry is None:
        raise ValueError(f"unknown script_id: {script_id}")
    try:
        entry["script"].unload()
    except frida.InvalidOperationError:
        pass
    return "unloaded"


@mcp.tool(structured_output=False)
def detach(session_id: str) -> str:
    """Detach a session and drop any scripts still attached to it."""
    with _lock:
        entry = _sessions.pop(session_id, None)
        orphaned = [sid for sid, e in _scripts.items() if e["session_id"] == session_id]
        for sid in orphaned:
            _scripts.pop(sid, None)
    if entry is None:
        raise ValueError(f"unknown session_id: {session_id}")
    try:
        entry["session"].detach()
    except frida.InvalidOperationError:
        pass
    return "detached"


if __name__ == "__main__":
    mcp.run()
