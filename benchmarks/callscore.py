"""Score Strata's CALLS edges against a compiler's own call list.

Shared by the clang (C, C++) and javac (Java) benchmarks. The compiler side is a JSON file:

    {"functions": [[file, line], ...],            every function body the compiler saw
     "calls": [[file, line, name, [[tfile, tline], ...]], ...]}
                                                  a call at file:line to `name`, defined at one of
                                                  the listed places (empty = not in these sources)

A call is matched to Strata by position: the caller is the innermost function whose lines contain
the call, the callee is the function of that name whose lines contain the definition.
"""
from __future__ import annotations

import bisect
import json
import os
from collections import defaultdict


def score(calls_file: str, root: str, langs: tuple[str, ...], db: str | None = None, show: int = 0,
          name: str = "ws", only: tuple[str, ...] = ()) -> dict:
    from strata.api import Strata

    with open(calls_file) as fh:
        data = json.load(fh)
    fresh = db is None
    db = db or calls_file + ".strata.db"
    if fresh:
        for f in (db, db + "-wal", db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
    kg = Strata(db)
    if fresh:
        kg.index(root, name=name, history=False)
    c = kg.store.db
    marks = ",".join("?" * len(langs))
    nodes = {r[0]: r[1:] for r in c.execute(
        f"SELECT id, kind, name, path, start_line, end_line, props FROM nodes WHERE lang IN ({marks})", langs)}
    fns: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    macros = set()
    ctors = set()
    for nid, (kind, _name, path, sl, el, props) in nodes.items():
        if kind in ("function", "method") and path and sl:
            if props and '"macro"' in props:
                macros.add(nid)
                continue
            if props and '"constructor"' in props:
                ctors.add(nid)  # the compiler lists leave constructor calls out: so does the comparison
            fns[path].append((sl, el or sl, nid))
    for v in fns.values():
        v.sort()
    starts = {p: [x[0] for x in v] for p, v in fns.items()}

    def at(path: str, line: int, name: str | None = None) -> int | None:
        """Innermost function at path:line (named `name`, when given)."""
        v = fns.get(path)
        if not v:
            return None
        i = bisect.bisect_right(starts[path], line) - 1
        lo = max(-1, i - 400)
        while i > lo:
            sl, el, nid = v[i]
            if sl <= line <= el and (name is None or nodes[nid][1] == name):
                return nid
            i -= 1
        return None

    if only:  # score callers under these path prefixes only (the rest is there to be called)
        data["functions"] = [x for x in data["functions"] if x[0].startswith(only)]
        data["calls"] = [x for x in data["calls"] if x[0].startswith(only)]
    # A function written several times under #if / #else is one function: whichever copy the compiler
    # built in its configuration stands for all of them.
    parent = {d: s for s, d in c.execute("SELECT src, dst FROM edges WHERE type='CONTAINS'")}
    groups: dict[tuple, int] = {}
    canon: dict[int, int] = {}
    for nid in sorted(n for v in fns.values() for _a, _b, n in v):
        kind, nm, path, _sl, _el, props = nodes[nid]
        p = json.loads(props) if props else {}
        key = (path, parent.get(nid), nm, json.dumps(p.get("np")), json.dumps(p.get("pt")))
        canon[nid] = groups.setdefault(key, nid)
    covered = {n for f, l in data["functions"] if (n := at(f, l)) is not None}
    want: dict[int, set[int]] = defaultdict(set)   # caller -> callees the compiler has, in these sources
    ext: dict[int, set[str]] = defaultdict(set)    # caller -> names it calls outside these sources
    seen_names: dict[int, set[str]] = defaultdict(set)  # caller -> every name the compiler resolved in it
    unplaced = 0
    for f, line, cname, targets in data["calls"]:
        src = at(f, line)
        if src is None:
            continue
        seen_names[src].add(cname)
        if not targets:
            ext[src].add(cname)
            continue
        hit = next((d for tf, tl in targets if (d := at(tf, tl, cname)) is not None), None)
        if hit is None:
            unplaced += 1  # defined in these sources, but Strata has no function node there
            want[src].add(-1 - unplaced)
        elif hit != src:
            want[src].add(canon.get(hit, hit))
    have: dict[int, dict[int, float]] = defaultdict(dict)
    for s, d, conf in c.execute("SELECT src, dst, confidence FROM edges WHERE type='CALLS' AND origin='resolved'"):
        if s in nodes and d in nodes and nodes[s][0] in ("function", "method") \
                and nodes[d][0] in ("function", "method") and d not in macros and s not in macros and d not in ctors and s != d:
            d = canon.get(d, d)
            have[s][d] = max(conf, have[s].get(d, 0.0))
    ok = n = 0
    by_conf: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    wrong, missed = [], []
    unchecked = 0
    for s, ds in have.items():
        if s not in covered:
            continue
        for d, conf in ds.items():
            if nodes[d][1] not in seen_names.get(s, ()):
                # the compiler resolved no call of this name here: code under an #if it did not take,
                # or a call in a template it never instantiated. Nothing to check the edge against.
                unchecked += 1
                continue
            good = d in want.get(s, ())
            ok += good
            n += 1
            b = by_conf[f"conf {conf:.2f}"]
            b[0] += good
            b[1] += 1
            if not good and len(wrong) < show:
                wrong.append((nodes[s][2], nodes[s][3], nodes[s][1], "->", nodes[d][2], nodes[d][3], nodes[d][1], conf,
                              "ext" if nodes[d][1] in ext.get(s, ()) else ""))
    tp = fn = 0
    for s, ds in want.items():
        for d in ds:
            if d in have.get(s, ()):
                tp += 1
            else:
                fn += 1
                if len(missed) < show:
                    missed.append((nodes[s][2], nodes[s][3], nodes[s][1], "->",
                                   (nodes[d][2], nodes[d][3], nodes[d][1]) if d >= 0 else "no node"))
    out = {"functions": len(covered), "precision": [ok, n], "recall": [tp, tp + fn], "unplaced": unplaced, "unchecked": unchecked,
           "by_conf": {k: v for k, v in sorted(by_conf.items(), reverse=True)}}
    print(f"functions the compiler built that Strata has: {len(covered)}")
    print(f"CALLS precision: {ok}/{n} = {ok / max(n, 1):.3f}   (edges the compiler has no call to compare with: {unchecked})")
    print(f"CALLS recall:    {tp}/{tp + fn} = {tp / max(tp + fn, 1):.3f}   (callee has no Strata node: {unplaced})")
    for k, (a, b) in out["by_conf"].items():
        print(f"  {k}: {a}/{b} = {a / max(b, 1):.3f}")
    if show:
        print("\nedges the compiler does not have:")
        for w in wrong:
            print("  ", *w)
        print("\ncompiler calls Strata lacks:")
        for m in missed:
            print("  ", *m)
    return out


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--calls", required=True, help="call list written by clang_oracle.py or JavacCalls.java")
    ap.add_argument("--root", required=True)
    ap.add_argument("--langs", default="java", help="comma-separated Strata language names")
    ap.add_argument("--db", help="score an existing graph instead of indexing --root")
    ap.add_argument("--show", type=int, default=0)
    ap.add_argument("--only", action="append", default=[], help="score only callers under this path prefix")
    a = ap.parse_args()
    score(a.calls, a.root, tuple(a.langs.split(",")), db=a.db, show=a.show, only=tuple(a.only))


if __name__ == "__main__":
    main()
