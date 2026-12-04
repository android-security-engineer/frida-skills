// Scan module exports for names matching QUERY (glob or substring).
(function () {
  var QUERY = __QUERY__, MODULE = __MODULE__;
  var found = [];
  function matches(pattern, name) {
    if (pattern === '*' || pattern === '') return true;
    if (pattern.indexOf('*') === -1) {
      return name.toLowerCase().indexOf(pattern.toLowerCase()) !== -1;
    }
    var parts = pattern.split('*').map(function (s) {
      return s.replace(/[.+?^${}()|[\]\\]/g, '\\$&');
    });
    return new RegExp('^' + parts.join('.+') + '$', 'i').test(name);
  }
  Process.enumerateModules().forEach(function (m) {
    if (MODULE && m.name !== MODULE) return;
    try {
      m.enumerateExports().forEach(function (e) {
        if (matches(QUERY, e.name)) {
          found.push({ module: m.name, name: e.name, address: e.address.toString() });
        }
      });
    } catch (e) {}
  });
  send({ kind: 'hook-points', points: found.slice(0, 500), total: found.length });
})();
