"""Hook template registry.

Every template in ``TEMPLATES`` is a snippet lifted from the verified knowledge
base under ``skills/frida/references`` (the source doc is named in ``doc``), with
the parameters that vary per engagement turned into ``{{name}}`` placeholders.
Templates are plain JS so they can also be handed to ``run_script(source=...)``
unchanged once rendered.

Usage (via the MCP tool)::

    hook_template("ssl-pinning-okhttp")              # render with defaults
    hook_template("ssl-pinning-okhttp", {"include_bridge": True})

Validation contract (see ``scripts/validate_hook_templates.py``):

* placeholders only in the ``{{name}}`` form;
* every template declares ``requires`` (``java``/``objc``/``none``) so the
  caller knows to pass ``include=["java"]``;
* rendering with defaults must leave no ``{{`` behind.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

_PLACEHOLDER = re.compile(r"\{\{([a-z][a-z0-9_]*)\}\}")


def render(name: str, params: Optional[dict[str, Any]] = None) -> str:
    """Render a template by name, replacing ``{{param}}`` placeholders."""
    entry = TEMPLATES.get(name)
    if entry is None:
        raise KeyError(f"unknown template {name!r}; known: {', '.join(sorted(TEMPLATES))}")
    values = dict(entry["defaults"])
    values.update(params or {})
    missing = sorted(p for p in entry["params"] if p not in values)
    if missing:
        raise ValueError(f"template {name!r} needs parameters: {', '.join(missing)}")

    def substitute(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            raise ValueError(f"template {name!r} has no placeholder {key!r}")
        return str(values[key])

    return _PLACEHOLDER.sub(substitute, entry["source"])


def catalog() -> list[dict]:
    """Describe every template: purpose, platform, params and source doc."""
    return [
        {
            "name": name,
            "summary": entry["summary"],
            "api": entry["requires"],
            "params": entry["params"],
            "defaults": entry["defaults"],
            "doc": entry["doc"],
        }
        for name, entry in TEMPLATES.items()
    ]


def missing_render_check() -> list[str]:
    """Return templates whose default render still contains placeholders."""
    bad = []
    for name in TEMPLATES:
        try:
            rendered = render(name)
        except Exception as exc:  # noqa: BLE001 - surfaced by the validator
            bad.append(f"{name}: {exc}")
            continue
        if _PLACEHOLDER.search(rendered):
            bad.append(f"{name}: unresolved placeholders")
    return bad


# ---------------------------------------------------------------------------
# Template bodies. Keep them Frida 16/17-accurate: module-instance export
# lookups (never the removed static Module.getExportByName), pointer-based
# memory reads, Java/ObjC guarded by availability checks.
# ---------------------------------------------------------------------------

_JAVA_HOOK_HEADER = """// require include=["java"] on Frida 17 (frida-server bundles no Java bridge)
Java.perform(function () {
"""

TEMPLATES: dict[str, dict] = {
    "ssl-pinning-okhttp": {
        "summary": "Neuter OkHttp CertificatePinner.check (all overloads + legacy package).",
        "requires": "java",
        "doc": "android/ssl-pinning-okhttp",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "okhttp"},
        "source": _JAVA_HOOK_HEADER
        + """  try {
    var CP = Java.use('okhttp3.CertificatePinner');
    CP.check.overloads.forEach(function (ov) {
      ov.implementation = function () {
        var host = arguments.length ? arguments[0] : '(unknown)';
        console.log('[{{log_prefix}}] pinning bypassed for', host);
        return;                       // void method: early return = accept
      };
    });
  } catch (e) {
    console.log('[{{log_prefix}}] okhttp3.CertificatePinner not loaded:', e.message);
  }
  try {                               // very old OkHttp package name
    var CP2 = Java.use('com.squareup.okhttp.CertificatePinner');
    CP2.check.overloads.forEach(function (ov) {
      ov.implementation = function () { return; };
    });
  } catch (e) { /* not present */ }
});""",
    },
    "ssl-pinning-trustmanager": {
        "summary": "Install a trust-all X509TrustManager through SSLContext.init.",
        "requires": "java",
        "doc": "android/ssl-pinning-trustmanager",
        "params": ["log_prefix", "trust_manager_class"],
        "defaults": {"log_prefix": "tls", "trust_manager_class": "com.fk.TrustAll"},
        "source": _JAVA_HOOK_HEADER
        + """  var X509TrustManager = Java.use('javax.net.ssl.X509TrustManager');
  var SSLContext = Java.use('javax.net.ssl.SSLContext');

  var TrustManager = Java.registerClass({
    name: '{{trust_manager_class}}',
    implements: [X509TrustManager],
    methods: {
      checkClientTrusted: function (chain, authType) {},
      checkServerTrusted: function (chain, authType) {},
      getAcceptedIssuers: function () { return []; }
    }
  });
  var trustAll = [TrustManager.$new()];

  var init = SSLContext.init.overload(
    '[Ljavax.net.ssl.KeyManager;',
    '[Ljavax.net.ssl.TrustManager;',
    'java.security.SecureRandom');
  init.implementation = function (km, tm, sr) {
    console.log('[{{log_prefix}}] SSLContext.init -> trust-all');
    return init.call(this, km, trustAll, sr);
  };

  var HostnameVerifier = Java.use('javax.net.ssl.HostnameVerifier');
  var HV = Java.registerClass({
    name: '{{trust_manager_class}}$Hostname',
    implements: [HostnameVerifier],
    methods: { verify: function (hostname, session) { return true; } }
  });
  var HttpsURLConnection = Java.use('javax.net.ssl.HttpsURLConnection');
  HttpsURLConnection.setDefaultHostnameVerifier(HV.$new());
});""",
    },
    "ssl-pinning-ios": {
        "summary": "Force NSURLSession challenges + SecTrustEvaluateWithError to accept.",
        "requires": "objc",
        "doc": "ios/ssl-pinning-ios",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "tls"},
        "source": """// require include=["objc"] on Frida 17
if (typeof ObjC !== 'undefined' && ObjC.available) {
  var sel = '- URLSession:didReceiveChallenge:completionHandler:';
  var count = 0;
  for (var name in ObjC.classes) {
    var cls = ObjC.classes[name];
    if (cls.$ownMethods && cls.$ownMethods.indexOf(sel) !== -1) {
      Interceptor.attach(cls[sel].implementation, {
        onEnter: function (args) {
          var challenge = new ObjC.Object(args[3]);
          var completion = new ObjC.Block(args[4]);
          var trust = challenge.protectionSpace().serverTrust();
          var cred = ObjC.classes.NSURLCredential.credentialForTrust_(trust);
          completion.implementation(0, cred);   // UseCredential
          count += 1;
        }
      });
    }
  }
  console.log('[{{log_prefix}}] hooked NSURLSession challenge handlers:', count);

  var sec = Process.getModuleByName('Security');
  var fn = sec.findExportByName('SecTrustEvaluateWithError');
  if (fn !== null) {
    Interceptor.attach(fn, {
      onLeave: function (retval) { retval.replace(ptr(1)); }
    });
    console.log('[{{log_prefix}}] SecTrustEvaluateWithError -> true');
  }
} else {
  console.log('[{{log_prefix}}] ObjC runtime not available (iOS/macOS only)');
}""",
    },
    "dump-crypto-android": {
        "summary": "Dump Cipher/Mac/SecretKeySpec/IvParameterSpec material as hex.",
        "requires": "java",
        "doc": "android/crypto-capture",
        "params": ["log_prefix", "hook_mac"],
        "defaults": {"log_prefix": "crypto", "hook_mac": "1"},
        "source": _JAVA_HOOK_HEADER
        + """  function hex(b) {
    var arr = Java.array('byte', b), s = '';
    for (var i = 0; i < arr.length; i++) s += ('0' + (arr[i] & 0xff).toString(16)).slice(-2);
    return s;
  }
  var KeySpec = Java.use('javax.crypto.spec.SecretKeySpec');
  KeySpec.$init.overload('[B', 'java.lang.String').implementation = function (keyBytes, algo) {
    console.log('[{{log_prefix}}] key', algo, hex(keyBytes));
    return this.$init(keyBytes, algo);
  };
  var Iv = Java.use('javax.crypto.spec.IvParameterSpec');
  Iv.$init.overload('[B').implementation = function (iv) {
    console.log('[{{log_prefix}}] iv', hex(iv));
    return this.$init(iv);
  };
  var Cipher = Java.use('javax.crypto.Cipher');
  Cipher.doFinal.overload('[B').implementation = function (input) {
    var out = this.doFinal(input);
    console.log('[{{log_prefix}}]', this.getAlgorithm(), 'mode=' + this.opmode.value,
      '\\n  in :', hex(input), '\\n  out:', hex(out));
    return out;
  };
  if ('{{hook_mac}}' === '1') {
    var Mac = Java.use('javax.crypto.Mac');
    Mac.doFinal.overload('[B').implementation = function (data) {
      var tag = this.doFinal(data);
      console.log('[{{log_prefix}}] mac', this.getAlgorithm(), 'data=' + hex(data), 'tag=' + hex(tag));
      return tag;
    };
  }
});""",
    },
    "root-detection-android": {
        "summary": "Hide su binaries/packages, Runtime.exec('su'), Build.TAGS and native access().",
        "requires": "java",
        "doc": "android/root-detection",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "root"},
        "source": _JAVA_HOOK_HEADER
        + """  var bad = ['su', 'magisk', 'supersu', 'busybox'];
  var File = Java.use('java.io.File');
  File.exists.implementation = function () {
    var path = this.getAbsolutePath();
    var hit = false;
    for (var i = 0; i < bad.length; i++) {
      if (path.toLowerCase().indexOf(bad[i]) !== -1) { hit = true; break; }
    }
    if (hit) { console.log('[{{log_prefix}}] hide', path); return false; }
    return this.exists();
  };
  var Runtime = Java.use('java.lang.Runtime');
  Runtime.exec.overload('java.lang.String').implementation = function (cmd) {
    if (cmd.indexOf('su') !== -1 || cmd.indexOf('which') !== -1) {
      throw Java.use('java.io.IOException').$new('nope');
    }
    return this.exec(cmd);
  };
  try { var Build = Java.use('android.os.Build'); Build.TAGS.value = 'release-keys'; } catch (e) {}
});""",
    },
    "debugger-detection-android": {
        "summary": "Lie to Debug.isDebuggerConnected/waitingForDebugger and scrubs TracerPid reads.",
        "requires": "java",
        "doc": "android/debugger-detection",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "dbg"},
        "source": _JAVA_HOOK_HEADER
        + """  var Debug = Java.use('android.os.Debug');
  Debug.isDebuggerConnected.implementation = function () {
    console.log('[{{log_prefix}}] isDebuggerConnected -> false');
    return false;
  };
  Debug.waitingForDebugger.implementation = function () { return false; };
});
// Scrub TracerPid / Frida strings as /proc files are read (native side).
var libc = Process.getModuleByName('libc.so');
Interceptor.attach(libc.getExportByName('read'), {
  onEnter: function (args) { this.buf = args[1]; },
  onLeave: function (retval) {
    var n = retval.toInt32();
    if (n <= 0) return;
    var s;
    try { s = this.buf.readUtf8String(n); } catch (e) { return; }
    if (s.indexOf('TracerPid:') === -1 && !/frida|gum-js|gmain/i.test(s)) return;
    var fixed = s
      .replace(/TracerPid:\\t\\d+/, 'TracerPid:\\t0')
      .replace(/frida|gum-js-loop|gmain|linjector/gi, 'systemxx');
    this.buf.writeUtf8String(fixed);
  }
});""",
    },
    "ios-anti-debug": {
        "summary": "Neutralize ptrace(PT_DENY_ATTACH), sysctl P_TRACED and getppid.",
        "requires": "objc",
        "doc": "ios/ios-debugger-detection",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "anti-dbg"},
        "source": """// require include=["objc"] on Frida 17 (uses Module.getGlobalExportByName)
function findExport(name) {
  try { return Module.getGlobalExportByName(name); } catch (e) { return null; }
}
var ptrace = findExport('ptrace');
if (ptrace !== null) {
  Interceptor.replace(ptrace, new NativeCallback(function (request) {
    if (request === 31) console.log('[{{log_prefix}}] swallowed PT_DENY_ATTACH');
    return 0;
  }, 'int', ['int', 'int', 'pointer', 'pointer']));
}
var sysctl = findExport('sysctl');
if (sysctl !== null) {
  Interceptor.attach(sysctl, {
    onEnter: function (args) { this.oldp = args[2]; },
    onLeave: function (retval) {
      if (!this.oldp || this.oldp.isNull()) return;
      var pFlag = this.oldp.add(32);            // kinfo_proc.kp_proc.p_flag
      var v = pFlag.readU32();
      if (v & 0x800) pFlag.writeU32(v & ~0x800); // clear P_TRACED
    }
  });
}
var getppid = findExport('getppid');
if (getppid !== null) {
  Interceptor.replace(getppid, new NativeCallback(function () { return 1; }, 'int', []));
}
console.log('[{{log_prefix}}] anti-debug: ptrace=' + (ptrace !== null) +
  ' sysctl=' + (sysctl !== null) + ' getppid=' + (getppid !== null));""",
    },
    "trace-all-exports": {
        "summary": "Trace every export of one module (module-focus debugging).",
        "requires": "none",
        "doc": "recipes/enumerate-modules-exports",
        "params": ["module", "include_symbols", "threshold"],
        "defaults": {"module": "*", "include_symbols": "0", "threshold": "1"},
        "source": """var FOCUS = '{{module}}';
var INCLUDE_SYMBOLS = '{{include_symbols}}' === '1';   // needs DebugSymbol.load()
var THRESHOLD = parseInt('{{threshold}}', 10);
var hoisted = 0;

if (FOCUS !== '*') {
  var m = Process.findModuleByName(FOCUS);
  if (m === null) {
    console.log('[trace] module not loaded: ' + FOCUS);
  } else if (INCLUDE_SYMBOLS) {
    DebugSymbol.load(FOCUS);
    console.log('[trace] symbols for ' + FOCUS + ': ' + m.enumerateSymbols().length);
  }
}
console.log('[trace] focus=' + FOCUS + ' -- use run_script(trace_hooks=true,' +
  ' focus_modules=[...]) for the host-side hook installer.');
hoisted = 1;
send({ kind: 'trace-hint', modules: Process.enumerateModules().length, hoisted: hoisted });""",
    },
    "trace-native-export": {
        "summary": "Log args, return and (optionally) backtrace of one native export.",
        "requires": "none",
        "doc": "recipes/trace-native-call",
        "params": ["module", "export", "arg_reads", "backtrace_on"],
        "defaults": {
            "module": "libc",
            "export": "open",
            "arg_reads": "0:string,1:int",
            "backtrace_on": "error",
        },
        "source": """var MATCH = '{{module}}';
var mod = null;
Process.enumerateModules().forEach(function (m) {
  if (mod !== null) return;
  if (m.name === MATCH || m.path.indexOf(MATCH) !== -1) mod = m;
});
if (mod === null) {
  send({ kind: 'trace-error', error: 'module not found: ' + MATCH,
         modules: Process.enumerateModules().map(function (m) { return m.name; }) });
} else {
var target = mod.findExportByName('{{export}}');
if (target === null) {
  send({ kind: 'trace-error', error: 'export not found: ' + MATCH + '!{{export}}' });
} else {
var READS = '{{arg_reads}}';
var BACKTRACE_ON = '{{backtrace_on}}';

function readArg(desc, args) {
  var parts = desc.split(':');
  var value;
  if (parts[1] === 'string') value = args[parts[0]].readUtf8String();
  else if (parts[1] === 'int') value = args[parts[0]].toInt32();
  else if (parts[0] === 'retval') value = 'retval不作为入参';
  else value = args[parts[0]].toString();
  return parts[0] + '=' + value;
}

Interceptor.attach(target, {
  onEnter: function (args) {
    var fields = READS.split(','), out = [];
    for (var i = 0; i < fields.length; i++) {
      var f = fields[i];
      if (f.indexOf('retval:') === 0) continue;
      try { out.push(readArg(f, args)); } catch (e) { out.push(f + '=<unreadable>'); }
    }
    this.out = out;
  },
  onLeave: function (retval) {
    var line = '{{export}}(' + this.out.join(', ') + ') = ' + retval;
    console.log(line);
    var bt = BACKTRACE_ON === 'always' || (BACKTRACE_ON === 'error' && retval.toInt32() < 0);
    if (bt) {
      console.log('  backtrace:\\n  ' + Thread.backtrace(this.context, Backtracer.ACCURATE)
        .map(DebugSymbol.fromAddress).join('\\n  '));
    }
  }
});
console.log('[+] hooked ' + mod.name + '!{{export}}');\n}\n}""",
    },
    "dump-buffer-ssl": {
        "summary": "Hexdump SSL_read/SSL_write plaintext as it flows (size capped).",
        "requires": "none",
        "doc": "recipes/dump-buffer",
        "params": ["ssl_module", "read_export", "write_export", "max_bytes"],
        "defaults": {
            "ssl_module": "libssl",
            "read_export": "SSL_read",
            "write_export": "SSL_write",
            "max_bytes": "4096",
        },
        "source": """var MATCH = '{{ssl_module}}';
var MAX = parseInt('{{max_bytes}}', 10);
function dump(tag, buf, n) {
  if (n <= 0) return;
  var capped = Math.min(n, MAX);
  console.log('\\n[' + tag + '] ' + n + ' bytes:' + (n > MAX ? ' (first ' + MAX + ')' : ''));
  console.log(hexdump(buf, { length: capped, ansi: true }));
}
// The TLS module differs by platform: libssl.so.3 on Linux, libssl.so on
// Android/BoringSSL, libssl.dylib or Conscrypt on iOS/macOS.
var ssl = null;
Process.enumerateModules().forEach(function (m) {
  if (ssl !== null) return;
  if (m.name === MATCH || m.name.indexOf(MATCH) === 0 ||
      /^libssl|^conscrypt|boring/i.test(m.name)) ssl = m;
});
if (ssl === null) {
  console.log('[ssl] no TLS module; loaded: ' +
    Process.enumerateModules().map(function (m) { return m.name; }).join(', '));
} else {
  var r = ssl.findExportByName('{{read_export}}');
  if (r !== null) {
    Interceptor.attach(r, {
      onEnter: function (args) { this.buf = args[1]; },
      onLeave: function (retval) { dump('{{read_export}}', this.buf, retval.toInt32()); }
    });
  }
  var w = ssl.findExportByName('{{write_export}}');
  if (w !== null) {
    Interceptor.attach(w, {
      onEnter: function (args) { dump('{{write_export}}', args[1], args[2].toInt32()); }
    });
  }
  console.log('[+] SSL buffer capture on ' + ssl.name +
    ' (read=' + (r !== null) + ' write=' + (w !== null) + ')');
}""",
    },
    "force-return": {
        "summary": "Force one native export's return value to a constant.",
        "requires": "none",
        "doc": "recipes/replace-return-value",
        "params": ["module", "export", "value", "only_when_int"],
        "defaults": {"module": "libapp", "export": "is_licensed", "value": "1", "only_when_int": "unset"},
        "source": """var MATCH = '{{module}}';
var mod = null;
Process.enumerateModules().forEach(function (m) {
  if (mod !== null) return;
  if (m.name === MATCH || m.path.indexOf(MATCH) !== -1) mod = m;
});
if (mod === null) {
  send({ kind: 'trace-error', error: 'module not found: ' + MATCH });
} else {
var target = mod.findExportByName('{{export}}');
if (target === null) {
  send({ kind: 'trace-error', error: 'export not found: ' + MATCH + '!{{export}}' });
} else {
var ONLY = '{{only_when_int}}';
Interceptor.attach(target, {
  onLeave: function (retval) {
    if (ONLY !== 'unset' && retval.toInt32() !== parseInt(ONLY, 10)) return;
    var before = retval.toInt32();
    retval.replace(ptr('{{value}}'));
    console.log('{{export}}() = ' + before + ' -> {{value}}');
  }
});
console.log('[+] patched ' + mod.name + '!{{export}}');\n}\n}""",
    },
    "ios-log-urls": {
        "summary": "Log every NSURLRequest/NSURLSession URL the app issues.",
        "requires": "objc",
        "doc": "ios/ios-log-urls",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "url"},
        "source": """// require include=["objc"] on Frida 17
if (typeof ObjC !== 'undefined' && ObjC.available) {
  var Request = ObjC.classes.NSURLRequest;
  Interceptor.attach(Request['+ requestWithURL:'].implementation, {
    onEnter: function (args) {
      var url = new ObjC.Object(args[2]);
      console.log('[{{log_prefix}}] ' + url.absoluteString().toString());
    }
  });
  Interceptor.attach(ObjC.classes.NSURLSession[
    '- dataTaskWithRequest:completionHandler:'].implementation, {
    onEnter: function (args) {
      var req = new ObjC.Object(args[2]);
      console.log('[' + req.HTTPMethod() + '] ' + req.URL().absoluteString());
    }
  });
  console.log('[{{log_prefix}}] URL hooks installed');
} else {
  console.log('[{{log_prefix}}] ObjC runtime not available (iOS/macOS only)');
}""",
    },
    "objc-method-trace": {
        "summary": "Trace one Objective-C method: arguments in, return in onLeave.",
        "requires": "objc",
        "doc": "ios/objc-method-hook",
        "params": ["class_name", "selector", "log_prefix"],
        "defaults": {"class_name": "NSString", "selector": "- isEqualToString:", "log_prefix": "objc"},
        "source": """// require include=["objc"] on Frida 17
if (typeof ObjC !== 'undefined' && ObjC.available) {
  var method = ObjC.classes['{{class_name}}']['{{selector}}'];
  if (method === undefined) {
    console.log('[{{log_prefix}}] method missing: {{class_name}} {{selector}}');
  } else {
    Interceptor.attach(method.implementation, {
      onEnter: function (args) {
        this.self = new ObjC.Object(args[0]);
        this.arg = new ObjC.Object(args[2]).toString();
      },
      onLeave: function (retval) {
        console.log('[{{log_prefix}}]', this.arg, '=>', retval);
      }
    });
  }
}""",
    },
    "java-url-log": {
        "summary": "Log every URL opened by java.net.URL / OkHttp Request (Android).",
        "requires": "java",
        "doc": "android/ssl-pinning-okhttp",
        "params": ["log_prefix"],
        "defaults": {"log_prefix": "url"},
        "source": _JAVA_HOOK_HEADER
        + """  var URL = Java.use('java.net.URL');
  URL.$init.overload('java.lang.String').implementation = function (spec) {
    console.log('[{{log_prefix}}] java.net.URL', spec);
    return this.$init(spec);
  };
  try {
    var Builder = Java.use('okhttp3.Request$Builder');
    Builder.build.implementation = function () {
      var req = this.build();
      console.log('[{{log_prefix}}] okhttp', req.method() + ' ' + req.url().toString());
      return req;
    };
  } catch (e) { console.log('[{{log_prefix}}] OkHttp not loaded:', e.message); }
});""",
    },
    "java-class-trace": {
        "summary": "Trace chosen overloads of a Java class (args in, return out).",
        "requires": "java",
        "doc": "android/java-use-hook",
        "params": ["class_name", "method", "log_prefix"],
        "defaults": {"class_name": "java.io.File", "method": "exists", "log_prefix": "java"},
        "source": _JAVA_HOOK_HEADER
        + """  var C = Java.use('{{class_name}}');
  C['{{method}}'].overloads.forEach(function (ov) {
    ov.implementation = function () {
      var args = [];
      for (var i = 0; i < arguments.length; i++) args.push(String(arguments[i]));
      console.log('[{{log_prefix}}] {{class_name}}.{{method}}(' + args.join(', ') + ')');
      // bridge 7 has no overload.call(): re-enter via the same dispatch table
      var result = C['{{method}}'].apply(this, arguments);
      console.log('[{{log_prefix}}] -> ' + result);
      return result;
    };
  });
});""",
    },
}


def source_for_offline_check() -> dict[str, str]:
    """Default-rendered template sources, keyed by name."""
    return {name: render(name) for name in TEMPLATES}


if __name__ == "__main__":  # ad-hoc catalog dump
    print(json.dumps(catalog(), ensure_ascii=False, indent=2))
