# Frida MCP Server

Expose Frida's dynamic-instrumentation capabilities to AI agents over the
[Model Context Protocol](https://modelcontextprotocol.io). Any MCP client —
Claude Code, Claude Desktop, Cursor, or your own agent — can enumerate devices
and processes, attach to or spawn a target, inject JavaScript, and read back
whatever those scripts emit.

This is a self-contained layer on top of the `frida` Python bindings, so it
works against every target Frida supports: local Linux/macOS/Windows processes,
USB-attached Android/iOS devices, and remote `frida-server` instances.

## Why MCP, and why this server

MCP is the standard way to connect agents to external tooling. Wrapping Frida
as an MCP server lets an agent drive a full reverse-engineering / mobile security
loop in natural language — *"list the apps on the USB device, bypass the
banking app's pinning, and show me what it fetches"* — with no bespoke
integration.

The plain binding only moves strings across a socket. This server adds the five
things that actually cost an agent time (and that the
[`skills/frida`](../skills/frida) knowledge base documents):

1. **Bridges are optional.** Frida 17's `frida-server` bundles no Java/ObjC
   bridge, so a hand-written `Java.perform` dies with `ReferenceError: Java is
   not defined`. `include=["java"]` (or `["objc"]`, `["metro"]`) prepends a
   prebuilt bridge; `bundle=True` resolves ES imports via `frida-compile`.
2. **Hook templates.** The repo's verified hooks (SSL pinning, crypto capture,
   root/anti-debug, URL logging, …) are shipped as parameterized templates, so a
   common task is one call, not a hand-written agent.
3. **Trace with user line numbers.** `trace_hooks=True` rewrites
   `Java.perform(cb)` / `ObjC.perform(cb)` so a hung callback reports its source
   line; stubs keep line numbers, so runtime errors still point at your code.
4. **The flight recorder.** `console.log`, script errors, target stdout/stderr
   and crashes are captured host-side (Frida does **not** deliver `console.log`
   through `script.on("message")`), and the last events survive the session.
5. **Lessons.** A run with `record=True` persists what each hook site saw
   (args, return, backtrace); `trace_lessons` reads them back next session.

## Install

```sh
pip install -r requirements.txt   # frida + mcp
```

For a real Android/iOS device you also need `frida-server` running on it (or the
Gadget embedded in the app) — see the [Frida docs](https://frida.re/docs/android/).

`include=["java"]`/`["objc"]` and `bundle=True` need **Node.js** on the host
(the server shells out to `esbuild` at build time and `frida-compile` at run
time). The prebuilt bridges in `assets/bridges/` are committed, so plain
templates work without Node.

## Run

```sh
python3 server.py                 # speaks MCP over stdio
```

You normally don't launch it by hand; the MCP client spawns it. Register it:

### Claude Code

```sh
claude mcp add frida -- python3 /absolute/path/to/frida-mcp/server.py
```

### Claude Desktop / generic MCP client

```json
{
  "mcpServers": {
    "frida": {
      "command": "python3",
      "args": ["/absolute/path/to/frida-mcp/server.py"]
    }
  }
}
```

## Tools

**Discovery**

| Tool | Purpose |
| --- | --- |
| `get_frida_version` | Version of the bundled Frida bindings. |
| `list_devices` | All Frida devices (local, USB, remote, …). |
| `find_hook_point(query, kind, …)` | Scan module exports (native) or loaded classes/methods (Java) for a name or glob. |

**One-shot runs**

| Tool | Purpose |
| --- | --- |
| `run_script(target, source, …)` | Attach/spawn, load an agent, collect messages, tear down. Supports `include`, `bundle`, `trace_hooks`, `focus_modules`, `record`. |
| `hook_template(name, params, target?)` | Render (and optionally run) a verified hook template. |
| `quick_capture(target, what)` | SSL plaintext / crypto keys / pinning bypass in one call. |
| `check_module(target, c_source, symbol)` | Compile a CModule now and return real TinyCC errors. |
| `diff_script(target, source)` | Run with and without the hook; show what changed. |
| `trace_lessons(site?)` | Read persisted per-site facts from earlier runs. |

**Stateful (long-lived hooks the agent polls)**

| Tool | Purpose |
| --- | --- |
| `attach(target)` → `session_id` | Attach and keep the session open. |
| `spawn(program)` → `session_id, pid` | Launch suspended and attach (load scripts before `resume`). |
| `resume(session_id)` | Resume a spawned process. |
| `create_script(session_id, source)` → `script_id` | Load an agent; its messages start buffering. |
| `read_messages(script_id, …)` | Drain buffered messages **and** host-side flight (console/errors/crash). |
| `call_rpc_export(script_id, name, args)` | Invoke an `rpc.exports` function. |
| `list_sessions()` | Sessions and scripts currently held. |
| `unload_script(script_id)` / `detach(session_id)` | Tear down. |

`device` accepts `local` (default), `usb`, `remote`, or an explicit id from
`list_devices` (e.g. `192.168.1.90:5555`). `target` is a PID or process name;
for `spawn` it's a program path or application identifier. Binary payloads sent
with `send(msg, data)` are returned base64-encoded under `data_base64`.

## Example agent flow

```
list_devices()                                     # find the USB Android device
find_hook_point("CertificatePinner", device="usb") # locate the Java class
hook_template("ssl-pinning-okhttp", target="com.example.app",
              spawn=True, runtime_seconds=3)       # bypass pinning, run it
run_script("com.example.app", include=["java"], spawn=True,
           trace_hooks=True, focus_modules=["libssl.so"],   # see TLS calls
           threshold=1)
trace_lessons()                                    # what did those calls see?
diff_script("com.example.app", source=my_hook)     # did the hook change behaviour?
```

## Hook templates

Templates live in `hook_templates.py` and are lifted from
[`skills/frida`](../skills/frida); the catalog names each template's source doc.
`hook_template()` with no name lists them. Highlights:

| Name | What it does |
| --- | --- |
| `ssl-pinning-okhttp` / `ssl-pinning-trustmanager` / `ssl-pinning-ios` | Pin bypass (OkHttp, TrustManager, NSURLSession/SecTrust). |
| `dump-crypto-android` | `Cipher`/`Mac`/`SecretKeySpec` keys and plaintext. |
| `root-detection-android` / `debugger-detection-android` / `ios-anti-debug` | Common protection checks. |
| `trace-native-export` / `trace-all-exports` / `dump-buffer-ssl` | Native call tracing and buffer dumps. |
| `java-url-log` / `ios-log-urls` / `objc-method-trace` / `java-class-trace` | Endpoint / method reconnaissance. |
| `force-return` | Force a native export's return value. |

Templates carry `requires: java|objc|none`, so the server knows to prepend the
right bridge.

## Validation

```sh
python3 scripts/validate_frida_mcp.py                 # offline: templates, JS syntax, analyzer, flight, lessons, tool surface
python3 scripts/validate_frida_mcp.py --scripts --target=<pid or app id>   # also run every template live
```

## What this adds over Frida, and what it deliberately does not

Frida itself is a complete, general toolkit. These layers exist because the
skill docs show the same five costs on every engagement — not because any of
Frida's capabilities are missing.

| Cost in plain binding use | Layer here |
| --- | --- |
| Frida 17 ships no Java/ObjC bridge | `include=["java"\|"objc"\|"metro"]`, `bundle=True` |
| Every task starts from a blank script | 15 parameterized `hook_template`s |
| Hook failures point into the bundle, not the source | line-preserving `__fk_guard` rewriting |
| `console.log` never reaches the host | `FlightRecorder` on the log channel |
| Knowledge dies with the session | `.fk/lessons.jsonl` + `trace_lessons` |

Deliberately **not** wrapped, so keep using them directly:

- **Frida's own wire protocol / transport internals** — diagnostic value, not
  a repeated task; see `skills/frida/references/concepts/transport-internals.md`.
- **Stalker / instruction-level tracing** — very high overhead and target-
  specific config; a template would misrepresent it.
- **frida-server provisioning** — it is an environment operation with device-
  specific paths/policy; the CLI docs already cover it.
- **A GUI** — the output is messages an agent reads; a UI would be decoration.

## Security note

This server grants its client the **full power of Frida**: attaching to and
injecting arbitrary code into any process the host can reach. That is intended —
it is a tool for authorized security testing, reverse engineering, and research —
but it means you should only connect trusted agents, and only run it in an
environment where that level of access is appropriate. There is no sandbox here
beyond the OS permissions of the account running `server.py`.
