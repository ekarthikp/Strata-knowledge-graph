#!/usr/bin/env python3
"""Measure Strata's C and C++ call edges against clang.

    clang_oracle.py build --root DIR --out calls.json [--lang c|c++] [-I DIR ...] [-D X ...] [--std c++17]
    clang_oracle.py score --root DIR --calls calls.json [--show 20]

`build` runs `clang -fsyntax-only -Xclang -ast-dump=json` on every source file under DIR (nothing
is linked or executed) and keeps, for each call the compiler resolved, where the call is and where
the called function is defined. Calls through function pointers have no static target and are not
in the list; neither are overloaded operators and constructors, which Strata does not record as
calls. `score` indexes DIR with Strata and compares.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

C_EXT = (".c",)
CPP_EXT = (".cc", ".cpp", ".cxx")
FN = {"FunctionDecl", "CXXMethodDecl", "CXXConstructorDecl", "CXXDestructorDecl", "CXXConversionDecl"}
CALL = {"CallExpr", "CXXMemberCallExpr"}
KEEP = ("id", "kind", "name", "mangledName", "loc", "range", "inner", "referencedDecl", "referencedMemberDecl",
        "storageClass", "isImplicit", "previousDecl")  # fmt: skip


def load_ast(path: str):
    """Parse a clang JSON dump, resolving its delta-encoded locations to (file, line) on the way."""
    state = [None, None]

    def hook(pairs):
        d = dict(pairs)
        if "offset" in d:  # a bare location: `file` and `line` are printed only when they change
            if "file" in d:
                state[0] = d["file"]
            if "line" in d:
                state[1] = d["line"]
            return (state[0], state[1])
        if "expansionLoc" in d or "spellingLoc" in d:
            return d.get("expansionLoc") or d.get("spellingLoc")
        if "begin" in d and "end" in d and "kind" not in d:
            return d["begin"]
        if "kind" in d:
            return {k: d[k] for k in KEEP if k in d}
        return d

    with open(path) as fh:
        return json.load(fh, object_pairs_hook=hook)


def unit(ast, root: str):
    """(defs, decls, calls) of one translation unit. defs: mangled -> (file, line, static);
    calls: (file, line, name, decl id)."""
    decls: dict[str, tuple] = {}
    later: dict[str, str] = {}
    calls: list[tuple] = []
    stack = [ast]
    while stack:
        n = stack.pop()
        kind = n.get("kind")
        inner = n.get("inner") or ()
        if kind in FN:
            loc = n.get("loc")
            has_body = any(isinstance(c, dict) and c.get("kind") in ("CompoundStmt", "CXXTryStmt") for c in inner)
            if isinstance(loc, tuple) and loc[0]:
                decls[n["id"]] = (n.get("name"), n.get("mangledName"), loc[0], loc[1], has_body,
                                  n.get("storageClass") == "static")
                if has_body and n.get("previousDecl"):
                    later[n["previousDecl"]] = n["id"]  # declared in the class, defined further down
        elif kind in CALL and inner:
            cal = inner[0]
            while isinstance(cal, dict) and cal.get("kind") in ("ImplicitCastExpr", "ParenExpr") and cal.get("inner"):
                cal = cal["inner"][0]
            ref = None
            if isinstance(cal, dict):
                if cal.get("kind") == "DeclRefExpr":
                    r = cal.get("referencedDecl") or {}
                    if r.get("kind") in FN:
                        ref = (r.get("id"), r.get("name"))
                elif cal.get("kind") == "MemberExpr" and cal.get("referencedMemberDecl"):
                    ref = (cal["referencedMemberDecl"], (cal.get("name") or "").lstrip("->."))
            rng = n.get("range")
            if ref and ref[1] and not ref[1].startswith(("operator", "~")) and isinstance(rng, tuple) and rng[0]:
                calls.append((rng[0], rng[1], ref[1], ref[0]))
        for c in inner:
            if isinstance(c, dict):
                stack.append(c)
    for did, defid in later.items():
        hops = 0
        while defid in later and hops < 8:
            defid, hops = later[defid], hops + 1
        later[did] = defid
    return decls, calls, later


def build(args) -> None:
    root = os.path.realpath(args.root)
    exts = CPP_EXT if args.lang == "c++" else C_EXT
    files = sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn if f.endswith(exts))
    files = [f for f in files if not any(x in f for x in args.skip)]
    headers = sorted(os.path.join(dp, f) for dp, _dn, fn in os.walk(root) for f in fn
                     if f.endswith((".h", ".hpp", ".hh", ".hxx"))) if args.headers else []
    headers = [f for f in headers if not any(x in f for x in args.skip)]
    seen_files: set[str] = set()
    cc = ["clang++" if args.lang == "c++" else "clang", "-fsyntax-only", "-w", "-Xclang", "-ast-dump=json"]
    if args.std:
        cc.append(f"-std={args.std}")
    cc += [f"-I{os.path.join(root, i)}" for i in args.I] + [f"-D{d}" for d in args.D]
    gdefs: dict[str, set] = defaultdict(set)   # mangled name -> definitions with external linkage
    functions: set[tuple] = set()
    pending: list[tuple] = []                   # (file, line, name, local targets, mangled)
    failed = 0

    def rel(p: str) -> str | None:
        p = os.path.realpath(p if os.path.isabs(p) else os.path.join(root, p))
        return os.path.relpath(p, root) if p.startswith(root + os.sep) else None

    queue = [(f, False) for f in files] + [(h, True) for h in headers]
    for i, (f, is_header) in enumerate(queue):
        if is_header and os.path.relpath(f, root) in seen_files:
            continue  # already part of a unit that was compiled
        with tempfile.NamedTemporaryFile(suffix=".json") as tmp:
            lang_flag = ["-x", "c++" if args.lang == "c++" else "c"] if is_header else []
            r = subprocess.run(cc + [f"-I{os.path.dirname(f)}"] + lang_flag + [f], stdout=tmp, stderr=subprocess.PIPE, cwd=root)
            tmp.flush()
            if os.path.getsize(tmp.name) == 0:
                failed += 1
                print("  no output:", os.path.relpath(f, root), r.stderr.decode()[:200].replace("\n", " "), file=sys.stderr)
                continue
            if r.returncode:
                failed += 1
            decls, calls, later = unit(load_ast(tmp.name), root)
        local: dict[str, list] = defaultdict(list)  # mangled -> definitions in this unit
        for _id, (name, mangled, df, dl, body, static) in decls.items():
            p = rel(df)
            if p:
                seen_files.add(p)
            if body and p:
                functions.add((p, dl))
                # (a member of a template that was never instantiated has no linker name: it is itself)
                local[mangled or f"#{_id}"].append((p, dl))
                if not static and mangled:
                    gdefs[mangled].add((p, dl))
        for cf, cl, name, did in calls:
            p = rel(cf)
            did = later.get(did, did) if later.get(did, did) in decls else did
            d = decls.get(did)
            if p is None or d is None:
                continue
            dname, mangled, df, dl, body, _static = d
            key = mangled or f"#{did}"
            targets = list(local.get(key, ()))
            dp = rel(df)
            if body and dp and (dp, dl) not in targets:
                targets.append((dp, dl))
            pending.append((p, cl, dname or name, targets, key, (dp, dl) if dp else None))
        print(f"  [{i + 1}/{len(queue)}] {os.path.relpath(f, root)}: {len(calls)} calls", file=sys.stderr)
    out = []
    seen = set()
    for p, cl, name, targets, key, declared in pending:
        t = list(targets) or sorted(gdefs.get(key, ()))
        if not t and declared:
            t = [declared]  # declared in these sources: an inline body the dump did not expand, or no definition
        k = (p, cl, name, tuple(map(tuple, t)))
        if k not in seen:
            seen.add(k)
            out.append([p, cl, name, [list(x) for x in t]])
    with open(args.out, "w") as fh:
        json.dump({"functions": sorted(functions), "calls": out}, fh)
    print(f"{len(files)} files ({failed} with compile errors), {len(functions)} function bodies, {len(out)} calls -> {args.out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--root", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--lang", choices=("c", "c++"), default="c")
    b.add_argument("--std")
    b.add_argument("-I", action="append", default=[], help="include directory, relative to --root")
    b.add_argument("-D", action="append", default=[])
    b.add_argument("--headers", action="store_true",
                   help="also compile, on its own, every header no source file included")
    b.add_argument("--skip", action="append", default=[], help="skip files whose path contains this")
    s = sub.add_parser("score")
    s.add_argument("--root", required=True)
    s.add_argument("--calls", required=True)
    s.add_argument("--db")
    s.add_argument("--show", type=int, default=0)
    args = ap.parse_args()
    if args.cmd == "build":
        build(args)
    else:
        from callscore import score

        score(args.calls, args.root, ("c", "cpp"), db=args.db, show=args.show)


if __name__ == "__main__":
    main()
