"""Score Strata's and Graphify's call edges against one compiler call list, with the same rules.

    compare_calls.py CALLS.json STRATA.db graphify-out/graph.json LANGS

Both tools record, for each call edge, the line of the call and the callee's file, line and name, so
both are mapped onto the compiler's functions the same way: the caller is the last compiled function
starting at or before the call line; the callee is the compiler's definition of that name in that file
nearest to the tool's line (within 40 lines). CALLS.json comes from clang_oracle.py or JavacCalls.java.

precision: tool edges from a compiled function, to a function, where the compiler resolved a call of
           that name in that caller (otherwise there is nothing to compare with); correct if the
           compiler has the same caller -> callee.
recall:    compiler caller -> in-repo callee pairs the tool has.
Calls to constructors and to classes are left out on both sides.
"""
import bisect
import json
import sqlite3
import sys
from collections import defaultdict


def base(label: str) -> str:
    s = label.strip()
    if s.endswith("()"):
        s = s[:-2]
    for sep in ("::", "."):
        s = s.rsplit(sep, 1)[-1]
    return s


def load(calls_path, prefix=""):
    c = json.load(open(calls_path))
    fstarts = defaultdict(list)
    for f, l in c["functions"]:
        fstarts[f].append(l)
    for v in fstarts.values():
        v.sort()
    want = defaultdict(set)      # caller key -> callee keys
    names = defaultdict(set)     # caller key -> names resolved in it
    for f, line, name, targets in c["calls"]:
        v = fstarts.get(f)
        if not v:
            continue
        i = bisect.bisect_right(v, line) - 1
        if i < 0:
            continue
        caller = (f, v[i])
        names[caller].add(name)
        for tf, tl in targets:
            if (tf, tl) != caller:
                want[caller].add((tf, tl, name))
    return fstarts, want, names


def callee_index(want):
    idx = defaultdict(list)   # (file, name) -> compiler definition lines
    for cs in want.values():
        for tf, tl, name in cs:
            idx[(tf, name)].append(tl)
    return {k: sorted(set(v)) for k, v in idx.items()}


def caller_of(fstarts, f, line):
    v = fstarts.get(f)
    if not v or line is None:
        return None
    i = bisect.bisect_right(v, line) - 1
    return (f, v[i]) if i >= 0 else None


def callee_of(idx, f, line, name):
    v = idx.get((f, name))
    if not v or line is None:
        return None
    best = min(v, key=lambda x: (abs(x - line), x < line))
    return (f, best, name) if abs(best - line) <= 40 else None


def score(tool_edges, fstarts, want, names, label):
    """tool_edges: set of (call file, call line, callee file, callee line, callee name)."""
    idx = callee_index(want)
    ok = n = 0
    have = defaultdict(set)
    for cf, cl, df, dl, cname in tool_edges:
        caller = caller_of(fstarts, cf, cl)
        if caller is None:
            continue
        callee = callee_of(idx, df, dl, cname)
        if callee is not None:
            have[caller].add(callee)
        if cname not in names.get(caller, ()):
            continue
        n += 1
        ok += callee is not None and callee in want.get(caller, ())
    tp = fn = 0
    for caller, cs in want.items():
        for k in cs:
            if k in have.get(caller, ()):
                tp += 1
            else:
                fn += 1
    print(f"  {label:9s} precision {ok}/{n} = {ok / max(n, 1):.3f}   recall {tp}/{tp + fn} = {tp / max(tp + fn, 1):.3f}")
    return ok, n, tp, tp + fn


def strata_edges(db, fstarts, langs):
    con = sqlite3.connect(db)
    marks = ",".join("?" * len(langs))
    nodes = {r[0]: r[1:] for r in con.execute(
        f"SELECT id, name, path, start_line, props FROM nodes WHERE kind IN ('function','method') AND lang IN ({marks})", langs)}
    out = set()
    for s, d, line in con.execute("SELECT src, dst, line FROM edges WHERE type='CALLS' AND origin='resolved'"):
        if s in nodes and d in nodes and s != d:
            props = nodes[d][3] or ""
            if '"macro"' in props or '"constructor"' in props:
                continue
            out.add((nodes[s][1], line, nodes[d][1], nodes[d][2], nodes[d][0]))
    return out


def graphify_edges(path, fstarts, prefix=""):
    g = json.load(open(path))
    nodes = {n["id"]: n for n in g["nodes"]}

    def L(x):
        return int(x[1:].split("-")[0]) if x and x.startswith("L") else None

    out = set()
    for l in g["links"]:
        if l.get("relation") != "calls":
            continue
        s, t = nodes.get(l["source"]), nodes.get(l["target"])
        if not s or not t or not t.get("_callable") or t.get("_callable_class") or s is t:
            continue
        out.add((l.get("source_file") or s.get("source_file"), L(l.get("source_location")),
                 t.get("source_file"), L(t.get("source_location")), base(t["label"])))
    return out


if __name__ == "__main__":
    calls, sdb, gjson, langs = sys.argv[1], sys.argv[2], sys.argv[3], tuple(sys.argv[4].split(","))
    prefix = sys.argv[5] if len(sys.argv) > 5 else ""
    fs, want, names = load(calls)
    score(strata_edges(sdb, fs, langs), fs, want, names, "Strata")
    score(graphify_edges(gjson, fs, prefix), fs, want, names, "Graphify")
