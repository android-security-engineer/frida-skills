// Runs after include=["java"]: enumerate loaded classes + declared methods.
// QUERY is injected by the host before load (see recon.java_locate_agent).
rpc.exports = {};
Java.perform(function () {
  try {
    var classes = Java.enumerateLoadedClassesSync();
    var hits = classes.filter(function (n) {
      return n.toLowerCase().indexOf(__QUERY_JSON__.toLowerCase()) !== -1;
    });
    var out = [];
    for (var i = 0; i < hits.length && out.length < __MAX_CLASSES__; i++) {
      var entry = { name: hits[i], methods: [] };
      try {
        var C = Java.use(hits[i]);
        var methods = C.class.getDeclaredMethods();
        for (var j = 0; j < methods.length && j < __MAX_METHODS__; j++) {
          entry.methods.push(String(methods[j]).replace(/\s+/g, ' '));
        }
        entry.method_count = methods.length;
      } catch (e) {
        entry.error = String(e);
      }
      out.push(entry);
    }
    send({ kind: 'java-locate', result: {
      loaded: classes.length, matched: hits.length, classes: out } });
  } catch (e) {
    send({ kind: 'java-locate', result: { error: String(e) } });
  }
});
