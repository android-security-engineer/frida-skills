// Metro/React Native bridge shim: available only where the app ships Metro.
// Mirrors the house-documented surface (require of a RN module from the host).
(function () {
  if (typeof globalThis.Metro !== 'undefined') return;
  var metroRequire = typeof globalThis.__r === 'function' ? globalThis.__r
    : (typeof globalThis.require !== 'function' || !globalThis.__d ? null : globalThis.require);
  if (metroRequire === null) {
    send({ kind: 'bridge', bridge: 'metro', available: false,
           reason: 'Metro runtime globals (__r/__d) not present; pass metro_require_id=<moduleId> or use include=["metro-require"]' });
    return;
  }
  globalThis.Metro = { require: function (id) { return metroRequire(id); },
                       available: true };
  send({ kind: 'bridge', bridge: 'metro', available: true });
})();
