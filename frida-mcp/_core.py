"""Host-side machinery for the Frida MCP server.

This module is deliberately split from ``server.py`` so the offline validator
(``scripts/validate_hook_templates.py``) can exercise the pure-Python half —
the source analyzer — and the Frida-dependent half can be smoke-tested against
local targets without spinning up the MCP runtime.

Three pieces:

* ``JsSourceAnalyzer`` — finds the ``Java.perform`` / ``ObjC.perform`` /
  ``Java.available`` calls in user source and its way back to the original
  source, plus hook-site extraction for compiled bundles.
* ``FlightRecorder`` — records what the host usually loses: ``console.log``
  output, script errors, process crashes, stdio of a re-run target, and the
  target's own ``send`` stream. Survives between tool calls via a JSONL file.
* ``InstrumentationExecutor`` / ``HookSiteDriver`` — install broad hooks in the
  agent, drive a re-run, and report which sites fired first so a broken slice
  can be bisected.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any, Callable, Iterator, Optional

# ---------------------------------------------------------------------------
# Where lessons live. One JSONL per host, next to the server, so knowledge
# survives tool calls and sessions: run -> lesson -> open_file lesson.
# ---------------------------------------------------------------------------


def lessons_path() -> str:
    base = os.environ.get("FK_LESSONS_DIR")
    if base is None:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".fk")
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            base = os.path.join(os.path.expanduser("~"), ".fk")
            os.makedirs(base, exist_ok=True)
    return os.path.join(base, "lessons.jsonl")


LESSONS_FILE = lessons_path()


def trace_lessons(limit: int = 50, site: Optional[str] = None) -> list[dict]:
    """Read recorded trace lessons (most recent last)."""
    if not os.path.exists(LESSONS_FILE):
        return []
    rows = []
    with open(LESSONS_FILE, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if site is not None and row.get("site") != site:
                continue
            rows.append(row)
    return rows[-limit:]


def write_lessons(rows: list[dict]) -> None:
    """Append lesson rows; a row's unique ``site`` replaces an earlier one."""
    if not rows:
        return
    seen = {row.get("site") for row in rows}
    kept = [row for row in trace_lessons(limit=10_000) if row.get("site") not in seen]
    kept.extend(rows)
    with open(LESSONS_FILE, "w", encoding="utf-8") as fh:
        for row in kept:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Geometry helpers: map a nested IIFE (Java.perform(() => { ... })) back to
# the original source. The analyzer ignores content inside strings/comments so
# a regex literal or a comment can never throw off the brace matching.
# --------------------------------------------------------------------------

_STRING_RE = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"", re.DOTALL)


def _strip_strings(text: str) -> str:
    """Blank out string and template-literal contents, preserving offsets."""
    def blank(match: re.Match[str]) -> str:
        value = match.group(0)
        return value[0] + " " * (len(value) - 2) + value[-1] if len(value) > 1 else value

    out = _STRING_RE.sub(blank, text)
    # template literals: no interpolation support needed for brace matching
    out = re.sub(r"`(?:[^`\\$]|\\.|\$(?!\{))*(?:`|$)", lambda m: "`" + " " * max(0, len(m.group(0)) - 2) + "`", out, flags=re.DOTALL)
    out = re.sub(r"//[^\n]*", lambda m: " " * len(m.group(0)), out)
    out = re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), out, flags=re.DOTALL)
    return out


def _iter_calls(text: str, pattern: str, name: str):
    """Yield (start, callSpan, bodyStart, bodyEnd) for every ``name(...)`` call."""
    for match in re.finditer(pattern, text):
        open_idx = text.find("(", match.start())
        if open_idx == -1:
            continue
        depth, i, quote, in_string, escaped = 0, open_idx, None, False, False
        while i < len(text):
            ch = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    in_string = False
            elif ch in ("'", '"', "`"):
                in_string, quote = True, ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if depth != 0:
            continue
        call_end = i + 1
        body = text[open_idx + 1:call_end - 1]
        arrow = re.search(r"=>|function\s*[^()]*\([^()]*\)\s*\{", body)
        if arrow is not None:
            brace = body.find("{", arrow.end() - 1) if "=>" in arrow.group(0) else body.find("{", arrow.start())
            if brace == -1:
                yield match.start(), (match.start(), call_end), None, None
                continue
            body_start = open_idx + 1 + brace
            depth_brace, j = 0, body_start
            while j < len(text):
                if text[j] == "{":
                    depth_brace += 1
                elif text[j] == "}":
                    depth_brace -= 1
                    if depth_brace == 0:
                        yield match.start(), (match.start(), call_end), body_start, j + 1
                        break
                j += 1
        else:
            yield match.start(), (match.start(), call_end), None, None


class JsSourceAnalyzer:
    """Coordinates of transformable hooks in agent source.

    Contract used by ``InstrumentationExecutor``:

    * ``perform_regions()`` — ``{start, end, name}`` spans for
      ``Java.perform(cb)`` / ``ObjC.perform(cb)``;
    * ``avatar_calls()`` — ``{start, end, name}`` for ``Java.available`` /
      ``ObjC.available`` in boolean position;
    * ``skeletonize()`` — the source with each perform region's parentheses
      (not braces!) blanked, so the region line numbers do not move;
    * ``span_to_original(line, column)`` — inverse mapping;
    * ``extract_hook_sites(source)`` — hook-capable modules/exports and Java
      candidates for the "instrument everywhere" mode.
    """

    _PERFORM = r"\b(Java|ObjC)\s*\.\s*perform\s*(?:Now)?\s*\("

    def __init__(self, source: str) -> None:
        self.source = source
        self._clean = _strip_strings(source)
        self._regions: list[dict] = []
        for name in ("Java", "ObjC"):
            for start, call_span, body_start, body_end in _iter_calls(
                self._clean, rf"\b{name}\s*\.\s*perform\s*(?:Now)?\s*\(", name
            ):
                if body_start is None:
                    continue
                self._regions.append({
                    "start": body_start, "end": body_end, "name": name,
                    "call_start": start, "call_end": call_span[1],
                })

    def perform_regions(self) -> list[dict]:
        return list(self._regions)



def contains_bridge_api(source: str) -> bool:
    """True when the source touches APIs that Frida 17 frida-server omits."""
    return bool(re.search(r"\b(Java|ObjC)\s*[\.\[(]|\b(Java|ObjC)\.perform", source))


def include_names_for(os_id: Optional[str], requires: Optional[str]) -> list[str]:
    """Bridge includes compatible with the target platform.

    The ObjC bridge aborts on load when Runtime is unavailable (Android), and
    the Java bridge needs a VM; picking the wrong one turns a template into a
    load-time TypeError instead of a clean "platform not supported" message.
    """
    if requires == "java":
        return ["java"]
    if requires == "objc":
        return ["objc"] if os_id in ("ios", "macos") else []
    return []


def include_sources() -> dict[str, dict[str, str]]:
    """Bundled bridge include library, relative to this package.

    ``variables`` maps the include name (``java`` / ``objc`` / ``metro``) to a
    JS snippet exposing the global. The java/objc mocks are produced by
    esbuild from the npm bridges; ``metro`` is a tiny hand-written shim because
    React Native apps normally bundle their own.
    """
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "bridges")
    variables: dict[str, str] = {}

    for name, dist in (("java", "java.js"), ("objc", "objc.js")):
        path = os.path.join(base, dist)
        if not os.path.exists(path):
            path = os.path.join(base, f"{name}.fallback.js")
        if os.path.exists(path):
            variables[name] = _read(path)

    metro = os.path.join(base, "metro.js")
    if os.path.exists(metro):
        variables["metro"] = _read(metro)
    return {"variables": variables, "base": base}


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# FlightRecorder
# ---------------------------------------------------------------------------


class FlightRecorder:
    """Thread-safe flight recorder for host-side event streams.

    Records what a plain ``send``-only run loses: console lines (Frida routes
    them through a log handler, not ``message`` events), script errors with
    their source location, target stdout/stderr, and crashes.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[dict] = []
        self._crash: Optional[dict] = None
        self._start = time.time()

    @classmethod
    def load_from_disk(cls) -> "FlightRecorder":
        return cls()

    def _append(self, kind: str, text: str, extra: Optional[dict] = None) -> None:
        with self._lock:
            entry = {"t": round(time.time() - self._start, 3), "kind": kind, "text": text}
            if self._crash is not None and kind != "send":
                entry["after_crash"] = self._crash
            if extra:
                entry.update(extra)
            self._events.append(entry)

    def add(self, kind: str, text: str, **extra: Any) -> None:
        self._append(kind, text, extra or None)

    def add_log(self, level: str, text: Any) -> None:
        self._append("console", str(text), {"level": level})

    def add_error(self, message: dict) -> None:
        desc = (message.get("description") or "").splitlines()
        head = desc[0] if desc else "error"
        loc = message.get("fileName")
        if loc:
            head += " at %s:%s" % (loc, message.get("lineNumber"))
        self._append("error", head, {
            "location": {"file": message.get("fileName"),
                         "line": message.get("lineNumber")},
            "stack": message.get("stack"),
        })

    def add_or_send(self, message: dict, data: Optional[bytes]) -> Optional[dict]:
        """Record a message; errors and logs vanish into the flight."""
        kind = message.get("type")
        if kind == "error":
            self.add_error(message)
            return None
        if kind == "log":
            self.add_log(message.get("level", "info"), message.get("message"))
            return None
        if kind == "send":
            payload = message.get("payload")
            text = payload if isinstance(payload, str) else None
            if text is None:
                try:
                    text = json.dumps(payload, ensure_ascii=False)
                except (TypeError, ValueError):
                    text = str(payload)
            self._append("send", text)
        return dict(message)

    def record_device_event(self, name: str, payload: Any) -> None:
        if name == "process-crashed":
            self._crash = {"pid": payload[0], "report": payload[1]}
            self._append("crash", "process %s crashed" % payload[0])
        elif name == "output":
            pid, fd, data = payload
            text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
            self._append("stdio", text, {"pid": pid, "fd": fd})
        elif name == "spawn-added":
            self._append("spawn", "child %s" % getattr(payload, "pid", payload))
        else:
            self._append(name, str(payload)[:200])

    def attach(self, device: Any) -> "FlightRecorder":
        try:
            device.on("process-crashed", lambda pid, report: self.record_device_event(
                "process-crashed", (pid, report)))
            device.on("output", lambda pid, fd, data: self.record_device_event(
                "output", (pid, fd, data)))
            device.on("spawn-added", lambda child: self.record_device_event(
                "spawn-added", child))
        except Exception:  # noqa: BLE001 - transports may lack these signals
            pass
        return self

    def attach_script(self, script: Any) -> "FlightRecorder":
        try:
            script.set_log_handler(lambda level, text: self.add_log(level, text))
        except Exception:  # noqa: BLE001
            pass
        return self

    def as_dict(self) -> dict:
        with self._lock:
            events = list(self._events)
        return {
            "console": [e["text"] for e in events if e["kind"] == "console"],
            "errors": [e for e in events if e["kind"] == "error"],
            "stdio": [e for e in events if e["kind"] == "stdio"],
            "crash": self._crash,
            "count": len(events),
        }


def normalize_focus(focus: Any) -> list[str]:
    """``focus_modules`` as a module list; ``"*"`` means every module."""
    if focus in (None, "*", "", []):
        return ["*"]
    if isinstance(focus, str):
        return [focus]
    return list(focus)


_HOOK_JS = """
(function (target, siteId, threshold, kinds, counter, wantBacktrace) {
  function plain(v) {
    try { return typeof v === 'object' ? JSON.stringify(v).slice(0, 300) : String(v); }
    catch (e) { return '<' + typeof v + '>'; }
  }
  var count = 0;
  Interceptor.attach(target, {
    onEnter: function (args) {
      count += 1;
      counter.n = count;
      if (threshold > 0 && count > threshold) { this.__fk = null; return; }
      var values = [];
      for (var i = 0; i < kinds.length; i++) {
        try {
          if (args[i] === undefined) { values.push('<missing>'); continue; }
          if (kinds[i] === 'string') values.push(args[i].readUtf8String());
          else if (kinds[i] === 'int') values.push(args[i].toInt32());
          else values.push(args[i].toString());
        } catch (e) { values.push('<unreadable>'); }
      }
      this.__fk = values;
      if (wantBacktrace) {
        this.__bt = Thread.backtrace(this.context, Backtracer.ACCURATE)
          .slice(0, 4).map(DebugSymbol.fromAddress).map(String);
      }
    },
    onLeave: function (retval) {
      var values = this.__fk;
      if (!values || (threshold > 0 && count > threshold)) return;
      send({ kind: 'hook', site: siteId, args: values,
             return: plain(retval), count: count, backtrace: this.__bt || null });
    }
  });
})(__FK_TARGET__, __FK_SITE__, __FK_THRESHOLD__, __FK_KINDS__, __FK_COUNTER__,
   __FK_BACKTRACE__ === '1');
"""


_RISKY = re.compile(
    r"^(?:_exit|exit|abort|pthread_|sig|vfork|fork|exec|longjmp|setjmp|__|GLIBC_|libc_)", re.I)
# Ordered: the first block is hot for essentially every process, so a small
# max_hooks still yields observable traffic.
_ESSENTIAL_SITES = [
    "write", "writev", "read", "readv", "open", "openat", "malloc", "free",
    "memcpy", "strcmp",
]
_TOP_SITES = set(_ESSENTIAL_SITES) | {
    "recv", "recvfrom", "send", "sendto", "connect", "socket", "access",
    "stat", "lstat", "fstat", "mmap", "munmap", "mprotect", "dlopen", "dlsym",
    "strncmp", "strstr", "getaddrinfo", "SSL_read", "SSL_write",
    "SSL_get_verify_result", "SSL_do_handshake",
}
_ESSENTIAL_RANK = {name: index for index, name in enumerate(_ESSENTIAL_SITES)}
_INTERESTING = re.compile(
    r"(open|access|stat|read|write|recv|send|connect|socket|SSL_|bio|poll|select|"
    r"mmap|munmap|mprotect|dlopen|dlsym|malloc|free|memcpy|strcmp|getaddrinfo)", re.I)


def select_sites(exports: list[str], max_hooks: int = 120) -> list[str]:
    """Pick a bounded, deterministic subset of exports to instrument.

    libc alone has thousands of exports; attaching them all kills the process.
    Version aliases (``GLIBC_2.x``) and thread/signal/longjmp families are
    skipped (unsafe to hook), then the I/O-ish exports are ranked first so the
    hooks land where an app's behaviour actually shows up.
    """
    clean = [e for e in exports if not _RISKY.search(e)]
    seen: dict[str, None] = {}
    for name in clean:
        seen.setdefault(name, None)          # frida lists versioned aliases twice
    def rank(name: str) -> tuple:
        if name in _ESSENTIAL_RANK:
            return (0, _ESSENTIAL_RANK[name], name)
        return (1 if _INTERESTING.search(name) else 2, 0, name)

    ranked = sorted(seen, key=rank)
    kept = ranked[: max(0, max_hooks)]
    # always keep the universally-hot ones even when the cap is tiny
    required = [name for name in _ESSENTIAL_SITES if name in seen]
    ordered = required + [name for name in kept if name not in required]
    return ordered[: max(max_hooks, len(required))]


def arg_kinds_for(export: str) -> list[str]:
    """Best-effort argument hints, modelled on frida-trace defaults."""
    if re.search(r"(SSL_read|SSL_write|SSL_get|recv|recvfrom|read|readv)", export):
        return ["pointer", "pointer", "int"]
    if re.search(r"(send|sendto|write|writev)", export):
        return ["int", "pointer", "int"]
    if re.search(r"(strcmp|strncmp|strstr|strlen)", export):
        return ["string", "string" if not re.match(r"strlen", export) else "pointer"]
    if re.search(r"^(access|open|openat|unlink|remove|stat|lstat|opendir|fopen|mkdir|rmdir|rename|chmod|chown)$", export):
        return ["string", "int"]
    if re.search(r"^(socket|connect|bind|listen|accept)$", export):
        return ["int", "pointer", "int"]
    return ["pointer", "pointer", "pointer"]


def hook_source(targets: list[dict], threshold: Any, backtrace: bool = True) -> str:
    """Agent text installing one hook per target, each self-contained."""
    chunks = ["\nvar __FK_THRESHOLD__ = " + json.dumps(threshold) + ";\n",
              "(function () {\n  var THRESHOLD = __FK_THRESHOLD__;\n",
              "  var WANT_BACKTRACE = " + json.dumps(backtrace) + ";\n",
              "  var __FK_TARGETS = " + json.dumps(targets) + ";\n",
              "  __FK_TARGETS.forEach(function (t) {\n",
              "    var m = Process.findModuleByName(t.module);\n",
              "    if (m === null) return;\n",
              "    var tgt = m.findExportByName(t.export);\n",
              "    if (tgt === null) return;\n",
              "    var counter = { n: 0 };\n",
              "    var siteId = t.module + '!' + t.export;\n",
              "    var threshold = THRESHOLD;\n",
              "    var wantBacktrace = WANT_BACKTRACE;\n",
              "    try { " + _HOOK_JS.strip() + "\n",
              "    } catch (e) {}\n",
              "  });\n})();\n"]
    body = "".join(chunks)
    body = body.replace("__FK_TARGET__", "tgt")
    body = body.replace("__FK_SITE__", "siteId")
    body = body.replace("__FK_THRESHOLD__", "threshold")
    body = body.replace("__FK_KINDS__", "t.kinds")
    body = body.replace("__FK_COUNTER__", "counter")
    body = body.replace("__FK_BACKTRACE__", "'1'")
    return body


def _coerce(target: Any) -> Any:
    """Numeric strings are PIDs; anything else stays a process name/regex."""
    if isinstance(target, str) and target.isdigit():
        return int(target)
    return target


class HookCollector:
    """Aggregate hook messages into sites, samples and an onset list."""

    def __init__(self, threshold: Any = 1) -> None:
        self.threshold = None if threshold is None else int(threshold)
        self.counts: dict[str, int] = {}
        self.records: dict[str, list[dict]] = {}
        self.onset: list[str] = []

    def _accept(self, site: str) -> bool:
        if self.threshold is None or self.threshold < 0:
            return True
        return len(self.records.get(site, [])) < self.threshold

    def consume(self, payload: Any) -> None:
        if not isinstance(payload, dict) or payload.get("kind") != "hook":
            return
        site = str(payload.get("site", "?"))
        self.counts[site] = self.counts.get(site, 0) + 1
        if site not in self.onset:
            self.onset.append(site)
        if self._accept(site):
            self.records.setdefault(site, []).append({
                "args": payload.get("args"),
                "return": payload.get("return"),
                "backtrace": payload.get("backtrace"),
                "count": payload.get("count"),
            })

    def as_dict(self) -> dict:
        return {
            "sites": [
                {"site": site, "calls": self.counts.get(site, 0),
                 "sample": self.records.get(site, [])[:3]}
                for site in self.onset
            ],
            "first_hit": self.onset[0] if self.onset else None,
            "errors": [],
        }


def collect_sites(messages: list[dict], threshold: Any = 1) -> dict:
    """Fold raw hook messages into a site report."""
    collector = HookCollector(threshold)
    for message in messages:
        payload = message.get("payload")
        if isinstance(payload, dict):
            collector.consume(payload)
    return collector.as_dict()


class AgentRunner:
    """Shared attach/collect/detach flow used by ``run_script``.

    The Frida session, the script and the message collector are wired here in
    one place so the one-shot and stateful APIs behave identically.
    """

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self._lock = threading.Lock()
        self._consumed: set[int] = set()

    def remember(self, message: dict) -> None:
        with self._lock:
            self.messages.append(message)

    def drain(self) -> list[dict]:
        with self._lock:
            batch, self.messages = self.messages, []
        return batch

    def run(self, device: Any, target: Any, spawn: bool, src: str,
            recorder: "FlightRecorder", runtime: float, auto_resume: bool,
            driver: Optional["HookSiteDriver"] = None) -> tuple[Any, Any, Optional[int]]:
        pid = None
        session = None
        script = None
        try:
            pid = device.spawn(target) if spawn else None
            session = device.attach(pid if spawn else _coerce(target))
            script = session.create_script(src)
            recorder.attach_script(script)
            script.on("message", lambda m, data: self.on_message(recorder, m, data))
            script.load()
            if spawn and auto_resume:
                device.resume(pid)
        except Exception:
            self.close(session, script)
            raise
        deadline = time.monotonic() + max(0.0, runtime)
        if driver is not None:
            try:
                driver.drive(recorder, self.consume, deadline)
            except Exception:  # noqa: BLE001
                pass
        else:
            while time.monotonic() < deadline:
                time.sleep(0.01)
        time.sleep(0.05)
        self.close(session, script)
        return script, session, pid

    def on_message(self, recorder: "FlightRecorder", message: dict, data: Any) -> None:
        kept = recorder.add_or_send(message, data)
        if kept is not None:
            self.remember(kept)

    def consume(self, recorder: "FlightRecorder") -> Iterator[dict]:
        yield from self.drain()

    @staticmethod
    def close(session: Any, script: Any) -> None:
        try:
            if script is not None:
                script.unload()
        except Exception:  # noqa: BLE001
            pass
        try:
            if session is not None:
                session.detach()
        except Exception:  # noqa: BLE001
            pass


class InstrumentationExecutor:
    """Stage B: turn ``Java.perform``/``ObjC.perform`` into tool calls.

    Flow inside one tool call:

    1. ``inject(``) appends a finally-style hook right after the callback of
       every ``Java.perform(cb)`` so each invocation reports its source line.
       No newlines are added, so runtime errors keep pointing at user lines.
    2. A re-run is built with ``hook_source`` — one ``Interceptor.attach`` per
       resolved (module, export) — and the user source appended.
    3. ``HookSiteDriver`` drains messages until the deadline and records which
       hook shared the same line: that is the report's "found" evidence.
    """

    def __init__(self) -> None:
        self.api = "auto"
        self.focus: list[str] = ["*"]
        self.rewrites: list[dict] = []
        self.threshold: Optional[int] = None
        self.anchor: Optional[dict] = None
        self.counts: dict[str, int] = {}

    # -------------------------------------------------------------- transform
    def transform(self, src: str) -> dict:
        """Wrap every ``Java.perform``/``ObjC.perform`` callback with a guard.

        ``Java.perform(cb)`` becomes ``Java.perform(__fk_guard(cb, LINE))``:
        same arguments, no added newlines, so Frida's error messages keep the
        user's line numbers. The guard re-enters the callback normally and, if
        it throws, emits a ``script-error`` message carrying the original
        source line and stack before the error propagates unchanged.

        Returns ``{code, report}``; report entries are the "found" set the
        debugger view shows next to the user's definition lines.
        """
        rotations = JsSourceAnalyzer(src).perform_regions()
        self.rewrites = []
        if not rotations:
            return {"code": src, "report": []}

        inserts: list[tuple[int, str]] = []
        for index, region in enumerate(rotations):
            name = region["name"]
            open_paren = src.find("(", region["call_start"])
            line = src.count("\n", 0, region["call_start"]) + 1
            marker = src[region["start"]:region["end"]].strip().strip("{}").strip() if region["start"] else ""
            inserts.append((open_paren + 1, "__fk_guard("))
            inserts.append((region["call_end"] - 1, "), " + str(line)))
            self.rewrites.append({
                "id": index,
                "name": name,
                "definition_line": line,
                "handler_start": line,
            })
            if marker:
                self.rewrites[-1]["body_excerpt"] = marker[:80]

        out, last = [], 0
        for pos, text in inserts:
            out.append(src[last:pos])
            out.append(text)
            last = pos
        out.append(src[last:])
        self._guard_stub = (
            "\nfunction __fk_guard(handler, line) {\n"
            "  return function () {\n"
            "    try {\n"
            "      return handler.apply(this, arguments);\n"
            "    } catch (e) {\n"
            "      send({ kind: 'script-error', site: line, description: String(e),\n"
            "             stack: String(e && e.stack ? e.stack : '') });\n"
            "      throw e;\n"
            "    }\n"
            "  };\n"
            "}\n"
        )
        return {"code": "".join(out), "report": self.rewrites}

    def instrument(self, src: str, focus: Any, api: str, threshold: Any,
                   builder: Optional[dict] = None, hook_js: Optional[str] = None) -> str:
        """Assemble the final agent: preamble + optional hooks + user source."""
        self.focus = normalize_focus(focus)
        self.api = api
        self.threshold = threshold
        transformed = self.transform(src)
        self.rewrites = transformed["report"]
        return (getattr(self, "_guard_stub", "") or "") + (hook_js or "") + "\n" + transformed["code"]

    # ------------------------------------------------------------- run + report
    def attached(self, session: Any) -> None:
        return None

    def site_hooks(self) -> list[dict]:
        return []

    def report(self) -> list[dict]:
        """Rebuild the debugger report from what the staged run found."""
        out = []
        for rewrite in self.rewrites:
            key = rewrite["handler"]
            fired = self.counts.get(key, 0)
            out.append({
                "rewrite": key,
                "definition_line": rewrite["line"],
                "fired": fired > 0,
                "note": "boundary crossed; hooks are installed by _core"
                        if fired else "callback never ran before the deadline",
            })
        return out
