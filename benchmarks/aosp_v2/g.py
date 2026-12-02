"""Load the javac reference graph (JavacGraph.java output) restricted to the benchmark snapshot."""
import os, collections
SNAP = "/tmp/aosp/snap"
_snap = {}
def in_snap(f):
    if f not in _snap: _snap[f] = os.path.exists(os.path.join(SNAP, f))
    return _snap[f]
class G:
    def __init__(self, path="/tmp/aosp/oracle/graph.tsv"):
        self.M, self.calls, self.T, self.O, self.U = {}, [], [], [], []
        for line in open(path, encoding="utf-8", errors="replace"):
            r = line.rstrip("\n").split("\t")
            k = r[0]
            if k == "M": self.M[r[1]] = dict(key=r[1], file=r[2], line=int(r[3]), end=int(r[4]), cls=r[5], name=r[6], named=r[7] or r[1])
            elif k == "C": self.calls.append(dict(caller=r[1], file=r[2], line=int(r[3]), callee=r[4], kind=r[5], named=r[6] if len(r) > 6 else ""))
            elif k == "T": self.T.append(dict(file=r[1], line=int(r[2]), kind=r[3], name=r[4], supers=[s for s in r[5].split(",") if s], named=r[6] if len(r) > 6 else ""))
            elif k == "O": self.O.append((r[1], r[2]))
            elif k == "U": self.U.append(dict(caller=r[1], file=r[2], line=int(r[3]), name=r[4], kind=r[5], named=r[6] if len(r) > 6 else ""))
        self.callers = collections.defaultdict(set)   # callee key -> caller keys (named enclosing method)
        self.sites = collections.defaultdict(list)
        for c in self.calls:
            if c["kind"] == "new" or not in_snap(c["file"]): continue
            who = self.named_of(c["caller"], c.get("named"))
            self.callers[c["callee"]].add(who)
            self.sites[c["callee"]].append(c)
        self.overridden_by = collections.defaultdict(set)
        self.overrides = collections.defaultdict(set)
        for a, b in self.O:
            self.overridden_by[b].add(a); self.overrides[a].add(b)
    def named_of(self, key, named=""):
        m = self.M.get(key)
        if m: return m["named"] or key
        return named or key
    def sym(self, key):
        """Class.method with the innermost named class, e.g. ActivityRecord.getTask."""
        m = self.M.get(key)
        if not m: return key
        cls = m["cls"].rsplit(".", 1)[-1]
        parts = [p for p in cls.split("$") if p and not p[0].isdigit()]
        return f"{parts[-1] if parts else cls}.{m['name']}"
    def find(self, cls_suffix, name):
        return [k for k, m in self.M.items() if m["name"] == name and (m["cls"] == cls_suffix or m["cls"].endswith("." + cls_suffix) or m["cls"].endswith("$" + cls_suffix))]
