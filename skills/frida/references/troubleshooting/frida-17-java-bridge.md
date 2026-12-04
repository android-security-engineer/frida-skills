---
name: frida-17-java-bridge
description: Fix "ReferenceError: Java is not defined" on Frida 17 — frida-server no longer bundles the Java/ObjC bridge, so agents must import frida-java-bridge or use the MCP include= option.
---

# Frida 17: Java/ObjC bridge is not built in

## Symptom

A script that worked on Frida 16 now fails at load time with:

```
ReferenceError: 'Java' is not defined
```

or, from `frida-compile`, a bundler error that cannot resolve `Java`. The same
happens to `ObjC` on iOS/macOS. Attaching otherwise succeeds — the failure is
purely the missing bridge.

## Cause

Frida 17 moved the Java and Objective-C bridges **out of the runtime**. The
`frida-server` binary no longer ships them; the host-side tooling that
traditionally injected them (`frida-trace`, `frida` CLI) bundles its own copy, so
CLI runs often still work while a raw `session.create_script("Java.perform(...)")`
from Python/Node does not.

Check it directly — this is expected to throw on a device with 17.x server:

```js
console.log(typeof Java);   // undefined -> bridge not loaded
```

## Fix

### From the CLI

The CLI tools bundle bridges, so nothing changes for interactive use:

```sh
frida -U -f com.example.app -l agent.js
```

### Compile the bridge into your agent (recommended)

Install the bridge packages and bundle the agent once:

```sh
npm install frida-java-bridge frida-objc-bridge
```

```js
// entry.js
import Java from 'frida-java-bridge';
import ObjC from 'frida-objc-bridge';
globalThis.Java = Java;
globalThis.ObjC = ObjC;

Java.perform(function () {
  // ...your hooks, unchanged
});
```

```sh
npx frida-compile entry.js -o agent.js
frida -U -f com.example.app -l agent.js
```

Note: `frida-compile` versions that need the native `frida` binding must have it
installed; if bundling fails with "Could not locate the bindings file", use
`esbuild` instead:

```sh
npx esbuild entry.js --bundle --platform=browser --format=iife \
  --target=es2020 --outfile=agent.js
```

### From Python / Node host code

Either load a prebuilt bundle (as above), or prepend a bundled bridge:

```python
import frida
script = session.create_script(open("agent.js").read())   # agent.js already bundles the bridge
```

A shortcut exists in this repo's MCP server: `run_script(source=...)` with
`include=["java"]` (or `["objc"]` / `["metro"]`) prepends a prebuilt bridge, and
`bundle=True` resolves ES imports through `frida-compile`.

## Pitfalls

- **Bundle size.** The Java bridge bundle is ~240 KB minified; that is normal and
  has no startup cost beyond the first `Java.perform`.
- **Two copies.** If the host tooling already injected a bridge, prepending a
  second one is harmless (`globalThis.Java` is reassigned) but avoid mixing
  versions — a bridge built against a different Frida major is a common source
  of confusing JNI errors.
- **`Java.perform` runs on the VM thread later.** The callback body is queued
  until the app's loader is ready; code placed *after* `Java.perform(...)` runs
  before the callback (see [../android/spawn-gating.md](../android/spawn-gating.md)).
- **Check the server version.** `frida-ps -U` version vs host `frida` version
  mismatch is the deeper cause of many "Java missing" reports on 16↔17 mixes;
  see [version-skew.md](version-skew.md).
