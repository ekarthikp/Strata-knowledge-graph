"""Check Strata's Rust call edges against what rustc itself resolved.

No language server is needed: the compiler that builds the project can dump its
mid-level IR, in which every call is already bound to one definition and
carries the source span it came from.

    python benchmarks/rust_compiler_oracle.py build  /path/to/workspace --out mir/
    python benchmarks/rust_compiler_oracle.py score  /path/to/workspace --mir mir/ [--db graph.db]

``build`` runs ``cargo rustc --profile test -- --emit=mir -Zmir-include-spans=yes``
for every workspace package (``RUSTC_BOOTSTRAP=1`` unlocks the flag on a stable
toolchain) and copies the ``.mir`` files to ``--out``.

``score`` indexes the workspace with Strata and compares, per calling function:

* precision - of Strata's CALLS edges to in-repo functions and methods, how many
  the compiler also has (same callee name, owner type or trait agreeing);
* recall    - of the compiler's calls to in-repo functions and methods, how many
  Strata has.

Pairs are (innermost enclosing function, callee). Code the compiler did not
build (other ``cfg`` branches, integration tests) is left out of both numbers.
Owners are compared by type / trait name, so two same-named types in different
crates are told apart only when the compiler prints a qualified path.
"""
from __future__ import annotations

import argparse
import bisect
import glob
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict

CALL = re.compile(r"^\s+(?:\S+ = )?(.+) -> (?:\[return|bb\d|unwind).*?// scope \d+ at (\S+?):(\d+):\d+: (\d+):\d+\s*$")
SPAN = re.compile(r"// (?:in )?scope \d+ at (\S+?):(\d+):\d+: (\d+):\d+")


def split_callee(expr: str) -> list[str] | None:
    """``<A as B>::f::<T>(args)`` -> path segments, or None for calls through a value."""
    depth = 0
    i = 0
    segs: list[str] = []
    cur = []
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "-" and expr[i : i + 2] == "->":
            cur.append("->")
            i += 2
            continue
        if ch in "<[{":
            depth += 1
        elif ch in ">]}":
            depth -= 1
        elif ch == "(":
            if depth == 0:
                break
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == ":" and depth == 0 and expr[i : i + 2] == "::":
            segs.append("".join(cur))
            cur = []
            i += 2
            continue
        cur.append(ch)
        i += 1
    else:
        return None
    segs.append("".join(cur))
    segs = [s.strip() for s in segs]
    if not segs or any(s.startswith(("move ", "copy ", "_")) and re.match(r"(?:move |copy )?_\d+$", s) for s in segs[:1]):
        return None
    return segs


def simple(t: str) -> str:
    t = re.sub(r"^(?:&(?:'\w+ )?(?:mut )?|dyn |\*(?:const|mut) )+", "", t.strip())
    t = re.split(r"[<\[( ]", t, maxsplit=1)[0]
    return t.rsplit("::", 1)[-1]


def head(t: str) -> str:
    """First path segment of a type (``grep_matcher::Match<'_>`` -> ``grep_matcher``), "" if unqualified."""
    t = re.sub(r"^(?:&(?:'\w+ )?(?:mut )?|dyn |\*(?:const|mut) )+", "", t.strip())
    t = re.split(r"[<\[( ]", t, maxsplit=1)[0]
    return t.split("::", 1)[0] if "::" in t else ""


def parse_callee(expr: str):
    """-> (name, owners, qualifier segments) or None. ``owners`` are acceptable owner type names."""
    segs = split_callee(expr)
    if not segs:
        return None
    segs = [s for s in segs if not (s.startswith("<") and " as " not in s and not s.startswith("<impl"))]  # turbofish
    if not segs:
        return None
    name = segs[-1]
    if not re.fullmatch(r"[A-Za-z_]\w*", name):
        return None
    if len(segs) == 1:
        return name, (), ()
    own = segs[-2]
    if own.startswith("<impl"):
        return name, (("<prim>", ""),), ()
    if own.startswith("<") and " as " in own:
        a, b = own[1:-1].split(" as ", 1)
        return name, ((simple(a), head(a)), (simple(b), head(b))), ()
    if own[:1].isupper():
        return name, ((simple(own), segs[0] if len(segs) > 2 else ""),), ()
    return name, (), tuple(segs[:-1])  # module-qualified free function


def read_mir(mir_dir: str, root: str):
    calls: dict[str, list[tuple]] = defaultdict(list)
    covered: dict[str, set[int]] = defaultdict(set)
    for path in glob.glob(os.path.join(mir_dir, "*.mir")):
        unit = os.path.basename(path)
        with open(path, errors="replace") as f:
            for line in f:
                if "// " not in line:
                    continue
                m = SPAN.search(line)
                if not m or m.group(1).startswith("/"):
                    continue
                file = m.group(1)
                if not os.path.exists(os.path.join(root, file)):
                    continue
                covered[file].update(range(int(m.group(2)), int(m.group(3)) + 1))
                c = CALL.match(line)
                if c:
                    p = parse_callee(c.group(1))
                    if p:
                        calls[file].append((int(c.group(3)), int(c.group(4)), *p, unit))
    return calls, covered


def build(args) -> None:
    env = dict(os.environ, RUSTC_BOOTSTRAP="1", CARGO_TARGET_DIR=args.target)
    meta = json.loads(subprocess.run(["cargo", "metadata", "--no-deps", "--format-version", "1"], cwd=args.root,
                                     capture_output=True, text=True, check=True, env=env).stdout)  # fmt: skip
    os.makedirs(args.out, exist_ok=True)
    for f in glob.glob(os.path.join(args.target, "**", "deps", "*.mir"), recursive=True):
        os.remove(f)
    for pkg in meta["packages"]:
        for tgt in pkg["targets"]:
            kinds = set(tgt["kind"])
            if not kinds & {"lib", "bin", "rlib", "proc-macro"}:
                continue
            sel = ["--lib"] if kinds & {"lib", "rlib", "proc-macro"} else ["--bin", tgt["name"]]
            cmd = ["cargo", "rustc", "-p", pkg["name"], *sel, "--profile", "test", "--", "--emit=mir",
                   "-Zmir-include-spans=yes", "-Ztrim-diagnostic-paths=no"]  # fmt: skip
            r = subprocess.run(cmd, cwd=args.root, env=env, capture_output=True, text=True)
            print(("ok   " if r.returncode == 0 else "FAIL ") + " ".join(cmd[2:6]), flush=True)
            if r.returncode:
                print(r.stderr[-600:])
    n = 0
    for f in glob.glob(os.path.join(args.out, "*.mir")):
        os.remove(f)
    for f in glob.glob(os.path.join(args.target, "**", "deps", "*.mir"), recursive=True):
        shutil.copy(f, args.out)
        n += 1
    print(f"{n} MIR files in {args.out}")


def score(args) -> None:
    from strata.api import Strata

    calls, covered = read_mir(args.mir, args.root)
    db = args.db or os.path.join(args.mir, "strata.db")
    if not args.db:
        for f in (db, db + "-wal", db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
    kg = Strata(db)
    if not args.db:
        kg.index(args.root, name="ws", history=False)
    c = kg.store.db
    nodes = {r[0]: (r[1], r[2].removeprefix("r#"), *r[3:]) for r in c.execute(
        "SELECT id, kind, name, path, start_line, end_line FROM nodes WHERE lang='rust'")}  # fmt: skip
    inline_mods = {r[0] for r in c.execute("SELECT id FROM nodes WHERE lang='rust' AND props LIKE '%\"namespace\"%'")}
    parent = {d: s for s, d in c.execute("SELECT src, dst FROM edges WHERE type='CONTAINS'") if d in nodes and s in nodes}
    typelike = {"class", "interface", "enum", "type"}

    def owner(nid: int) -> str | None:
        p = parent.get(nid)
        return nodes[p][1] if p is not None and nodes[p][0] in typelike and p not in inline_mods else None

    by_sig: dict[tuple, list[int]] = defaultdict(list)
    fns: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for nid, (kind, name, path, sl, el) in nodes.items():
        if kind in ("function", "method"):
            # (a method whose type could not be placed matches nothing; one that merely sits in `mod x { }` is a function)
            if kind == "function" or owner(nid) is not None or parent.get(nid) in inline_mods:
                by_sig[(owner(nid), name)].append(nid)
            if path and sl:
                fns[path].append((sl, el or sl, nid))
    for v in fns.values():
        v.sort()
    starts = {p: [x[0] for x in v] for p, v in fns.items()}

    def enclosing(path: str, line: int) -> int | None:
        v = fns.get(path)
        if not v:
            return None
        i = bisect.bisect_right(starts[path], line) - 1
        best = None
        while i >= 0 and i > bisect.bisect_right(starts[path], line) - 60:
            sl, el, nid = v[i]
            if sl <= line <= el and (best is None or sl >= best[0]):
                best = (sl, nid) if best is None or sl > best[0] else best
                break
            i -= 1
        return best[1] if best else None

    crates = {}
    mc = Strata(args.crates_db).store.db if args.crates_db else c  # (an older graph may not record crate names)
    for sid, path, props in mc.execute("SELECT source_id, path, props FROM nodes WHERE name='Cargo.toml' AND props LIKE '%\"crate\"%'"):
        crates[json.loads(props)["crate"]] = os.path.dirname(path)
    cdirs = sorted(set(crates.values()), key=len, reverse=True)
    external = {r[0].replace("-", "_") for r in mc.execute(
        "SELECT n.name FROM nodes n JOIN edges e ON e.dst=n.id AND e.type='DEPENDS_ON' WHERE n.kind='package'")} - set(crates)  # fmt: skip
    unit_dir: dict[str, str] = {}  # compilation unit -> directory of the crate it built
    for file, lst in calls.items():
        d = next((x for x in cdirs if x == "" or file.startswith(x + "/")), "")
        for row in lst:
            unit_dir.setdefault(row[-1], d)

    def in_dir(n: int, d: str) -> bool:
        return d == "" or (nodes[n][2] or "").startswith(d + "/")

    def expected(name: str, owners: tuple, quals: tuple, unit: str) -> list[int]:
        """In-repo definitions the compiler's callee could be; empty = not ours. A path that
        starts with a workspace crate is looked up there, anything else in the crate being built."""
        here = unit_dir.get(unit, "")
        if owners:
            return [n for o, q in owners for n in by_sig.get((o, name), ()) if in_dir(n, crates.get(q, here))]
        if quals and quals[0] not in crates and (quals[0] in ("std", "core", "alloc") or quals[0] in external):
            return []
        d = crates.get(quals[0], here) if quals else here
        return [n for n in by_sig.get((None, name), ()) if in_dir(n, d)]

    oracle: dict[int, list[tuple]] = defaultdict(list)  # caller -> callees
    for file, lst in calls.items():
        for sl, el, name, owners, quals, unit in lst:
            src = enclosing(file, sl) or enclosing(file, el)
            if src is not None:
                oracle[src].append((name, owners, quals, unit))
    names_at: dict[int, set[str]] = {k: {x[0] for x in v} for k, v in oracle.items()}
    macros = {r[0] for r in c.execute("SELECT id FROM nodes WHERE lang='rust' AND props LIKE '%\"macro\"%'")}

    def is_covered(nid: int) -> bool:
        _k, _n, path, sl, el = nodes[nid]
        cov = covered.get(path or "", ())
        return any(l in cov for l in range((sl or 0) + 1, (el or sl or 0) + 1))

    edges = [(s, d, conf) for s, d, conf in c.execute(
        "SELECT src, dst, confidence FROM edges WHERE type='CALLS' AND origin='resolved'")
        if s in nodes and d in nodes and nodes[d][0] in ("function", "method") and nodes[s][0] in ("function", "method")
        and d not in macros]  # fmt: skip  (macros are expanded before the compiler sees a call)
    buckets: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    wrong = []
    have: dict[int, set[int]] = defaultdict(set)
    for s, d, conf in edges:
        have[s].add(d)
        if not is_covered(s) or s == d:  # (the test harness calls every #[test] fn from its own span)
            continue
        dname, down = nodes[d][1], owner(d)
        ok = False
        for name, owners, quals, unit in oracle.get(s, ()):
            if name == dname and d in expected(name, owners, quals, unit):
                ok = True
                break
        b = "all"
        buckets[b][0] += ok
        buckets[b][1] += 1
        cb = f"conf {conf:.2f}"
        buckets[cb][0] += ok
        buckets[cb][1] += 1
        if not ok and len(wrong) < args.show:
            wrong.append((nodes[s][2], nodes[s][3], nodes[s][1], f"{down}::{dname}" if down else dname, conf,
                          dname in names_at.get(s, ())))  # fmt: skip
    tp = fn = 0
    missed = []
    seen = set()
    for s, lst in oracle.items():
        for name, owners, quals, unit in lst:
            exp = [x for x in expected(name, owners, quals, unit) if x != s]
            if not exp:
                continue
            key = (s, name, owners)
            if key in seen:
                continue
            seen.add(key)
            if have[s] & set(exp):
                tp += 1
            else:
                fn += 1
                if len(missed) < args.show:
                    missed.append((nodes[s][2], nodes[s][3], nodes[s][1], "/".join(o for o, _q in owners) + "::" + name))
    p_ok, p_all = buckets.pop("all", [0, 0])
    print(f"functions the compiler built: {sum(1 for n in nodes if nodes[n][0] in ('function', 'method') and is_covered(n))}")
    print(f"CALLS precision: {p_ok}/{p_all} = {p_ok / max(p_all, 1):.3f}")
    print(f"CALLS recall:    {tp}/{tp + fn} = {tp / max(tp + fn, 1):.3f}")
    for b in sorted(buckets, reverse=True):
        ok, n = buckets[b]
        print(f"  {b}: {ok}/{n} = {ok / max(n, 1):.3f}")
    if args.show:
        print("\nedges the compiler does not have (path, line, caller, callee, conf, name-called-at-all):")
        for w in wrong:
            print("  ", w)
        print("\ncompiler calls Strata lacks:")
        for m in missed:
            print("  ", m)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("root")
    b.add_argument("--out", required=True)
    b.add_argument("--target", default="/tmp/strata-mir-target")
    s = sub.add_parser("score")
    s.add_argument("root")
    s.add_argument("--mir", required=True)
    s.add_argument("--db", help="score an existing graph instead of indexing afresh")
    s.add_argument("--crates-db", help="read crate names / directories from this graph instead")
    s.add_argument("--show", type=int, default=0, help="print this many disagreements of each kind")
    a = ap.parse_args()
    (build if a.cmd == "build" else score)(a)


if __name__ == "__main__":
    main()
