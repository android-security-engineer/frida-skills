#!/usr/bin/env python3
"""Offline validation for the Frida MCP server.

Runs without an MCP client and without touching a target device beyond the
templates that need one. Checks:

1. every hook template renders with defaults and has no leftover placeholders;
2. every asset/agent snippet is syntactically valid (node --check when Node is
   present, a bracket-balance fallback otherwise);
3. the source analyzer maps ``Java.perform`` callbacks back to their lines and
   the rewritten source keeps the user's line count;
4. the flight recorder folds errors and console lines correctly;
5. the lesson store round-trips;
6. the MCP tool surface has the expected names.

Usage:
    python3 scripts/validate_frida_mcp.py [--scripts] [--node-path PATH]

``--scripts`` additionally loads each rendered template in ``run_script``
against an explicitly given target (``--target``), which is slower and hits a
live process.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

FAILURES: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print("  ok    " + label)
    else:
        FAILURES.append(label + (": " + detail if detail else ""))
        print("  FAIL  " + label + (" -- " + detail if detail else ""))


def js_syntax(source: str, node: str | None, label: str) -> None:
    if node is None:
        check(label + " (bracket balance)", _balanced(source))
        return
    fd, path = tempfile.mkstemp(suffix=".js")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(source)
    try:
        out = subprocess.run([node, "--check", path], capture_output=True,
                             text=True, timeout=30)
        check(label, out.returncode == 0, out.stderr.strip()[:200])
    finally:
        os.unlink(path)


def _balanced(source: str) -> bool:
    depth = 0
    quote = None
    escaped = False
    for ch in source:
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch in "'\"`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and quote is None


def validate_templates(node: str | None) -> None:
    print("hook templates")
    import hook_templates as ht

    check("registry is non-empty", bool(ht.TEMPLATES))
    bad = ht.missing_render_check()
    check("every template renders with defaults", not bad, "; ".join(bad))
    for name in ht.TEMPLATES:
        js_syntax(ht.render(name), node, "template " + name)


def validate_agents(node: str | None) -> None:
    print("agent assets")
    import recon

    js_syntax(recon.java_locate_agent("Foo", 3, 4), node, "java-locate.js")
    js_syntax(recon.native_locate_agent("SSL_*", None), node, "native-locate.js")
    js_syntax(recon.native_locate_agent("open", "libc.so.6"), node, "native-locate.js (module)")


def validate_analyzer() -> None:
    print("source analyzer")
    from _core import InstrumentationExecutor, JsSourceAnalyzer

    source = "Java.perform(() => {\n  send('in');\n});\n"
    an = JsSourceAnalyzer(source)
    regions = an.perform_regions()
    check("detects one perform region", len(regions) == 1, str(regions))
    if regions:
        line = source.count("\n", 0, regions[0]["call_start"]) + 1
        check("perform is on line 1", line == 1, str(line))
    ex = InstrumentationExecutor()
    rewritten = ex.instrument(source, ["*"], "auto", -1)
    preamble = rewritten[:rewritten.find("Java.perform")]
    user_part = rewritten[rewritten.find("Java.perform"):]
    check("rewrite keeps user line offsets inside the script",
          user_part.count("\n") >= source.count("\n")
          and user_part.count("\n") - source.count("\n") <= 1,
          "user part lines: %d" % user_part.count("\n"))
    check("guard preamble precedes user source",
          preamble.strip().startswith("function __fk_guard"), preamble[:40])
    check("rewrite adds the guard", "__fk_guard" in rewritten)
    check("report has the original line", ex.rewrites and ex.rewrites[0]["definition_line"] == 1,
          json.dumps(ex.rewrites))
    from _core import contains_bridge_api
    check("bridge API detection",
          contains_bridge_api("Java.perform(...)") and not contains_bridge_api("1+1"))


def validate_flight() -> None:
    print("flight recorder")
    from _core import FlightRecorder

    rec = FlightRecorder()
    rec.add_or_send({"type": "send", "payload": {"kind": "hook",
                                                "site": "libc!open",
                                                "args": ["/etc/passwd"],
                                                "return": "3", "count": 1}}, None)
    rec.add_or_send({"type": "send", "payload": {"plain": True}}, None)
    rec.add_or_send({"type": "error", "description": "Error: boom\nmore",
                     "fileName": "/script1.js", "lineNumber": 7}, None)
    rec.add_log("info", "hello")
    flight = rec.as_dict()
    check("console captured", flight["console"] == ["hello"], str(flight["console"]))
    check("error summarised once", len(flight["errors"]) == 1, str(flight["errors"]))
    check("error carries location", flight["errors"][0]["location"]["line"] == 7,
          str(flight["errors"][0]))


def validate_lessons() -> None:
    print("lesson store")
    from _core import trace_lessons, write_lessons

    site = "__fk_selftest__"
    write_lessons([{"site": site, "calls": 1, "args": ["a"], "return": "b"}])
    rows = trace_lessons(limit=100, site=site)
    check("lesson round-trips", rows and rows[-1]["args"] == ["a"], str(rows))
    write_lessons([{"site": site, "calls": 2, "args": ["c"], "return": "d"}])
    rows = trace_lessons(limit=100, site=site)
    check("same site overwrites", len(rows) == 1 and rows[0]["calls"] == 2, str(rows))


def validate_tool_surface() -> None:
    print("tool surface")
    import server

    async def names() -> set[str]:
        return {t.name for t in await server.mcp.list_tools()}

    got = asyncio.run(names())
    expected = {
        "get_frida_version", "list_devices", "list_processes", "list_applications",
        "run_script", "hook_template", "find_hook_point", "quick_capture",
        "check_module", "trace_lessons", "diff_script", "attach", "spawn", "resume",
        "create_script", "read_messages", "call_rpc_export", "list_sessions",
        "unload_script", "detach",
    }
    missing = expected - got
    check("all expected tools registered", not missing, ", ".join(sorted(missing)))


def validate_scripts(target: str, device: str = "usb", spawn: bool = True) -> None:
    """Run every template against a live target on the given device."""
    print("script runs against %s (%s)" % (target, device))
    import server
    from hook_templates import TEMPLATES, render

    for name, entry in TEMPLATES.items():
        include = ["java"] if entry["requires"] == "java" else (
            ["objc"] if entry["requires"] == "objc" else None
        )
        target_device = device
        if device == "usb" and entry["requires"] == "objc":
            continue                     # this run's device is Android (no ObjC)
        if device == "local" and entry["requires"] in ("java", "objc"):
            continue                     # local sanity runs have no VM/ObjC
        try:
            out = server.run_script(target=target, source=render(name),
                                    include=include, spawn=spawn,
                                    device=target_device, runtime_seconds=2.5)
            errors = (out.get("flight") or {}).get("errors") or []
            # an absent platform/module is a trace-error, not a failed load
            real_errors = [e for e in errors
                           if "module not found" not in e["text"]
                           and "export not found" not in e["text"]]
            check("template %s runs clean" % name, not real_errors,
                  str(real_errors[:1])[:200])
        except Exception as exc:  # noqa: BLE001
            check("template %s runs clean" % name, False, str(exc)[:200])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scripts", action="store_true")
    parser.add_argument("--target", default=None)
    parser.add_argument("--device", default="usb")
    parser.add_argument("--no-spawn", dest="spawn", action="store_false",
                        help="attach to a PID instead of spawning (Linux/macOS)")
    parser.add_argument("--node-path", default=None)
    args = parser.parse_args()

    node = args.node_path or shutil.which("node")

    validate_templates(node)
    validate_agents(node)
    validate_analyzer()
    validate_flight()
    validate_lessons()
    validate_tool_surface()
    if args.scripts:
        if not args.target:
            parser.error("--scripts needs --target=<pid or app id>")
        validate_scripts(args.target, args.device, args.spawn)

    print()
    if FAILURES:
        print("FAILED (%d):" % len(FAILURES))
        for failure in FAILURES:
            print("  - " + failure)
        return 1
    print("all offline checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
