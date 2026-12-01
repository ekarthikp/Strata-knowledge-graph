"""File- and function-level localisation on SWE-bench Lite, with no LLM in the loop.

For each task the repository is checked out at the task's base commit, indexed
incrementally, and ``Strata.locate`` / ``locate_symbols`` are asked to rank
files and functions for the raw issue text. Gold locations come from the
task's reference patch: the files it touches, and the functions whose lines
it changes (mapped through the graph at the base commit).

    python benchmarks/swebench_lite_localization.py run  --data lite.json --repos repos/ --out strata.jsonl
    python benchmarks/swebench_lite_localization.py score --pred strata.jsonl [--locagent loc_outputs.jsonl]

``lite.json`` is a list of SWE-bench Lite instances with ``instance_id``,
``repo``, ``base_commit``, ``problem_statement`` and ``golden_patch`` (the
``patch`` field of the official dataset). ``repos/`` holds one clone per
repository named ``owner__name``. Metric: Acc@k as defined by LocAgent - a
task counts only if *every* gold location is inside the top k.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time

TEST_GLOBS = ["tests/*", "*/tests/*", "test/*", "*/test/*", "test_*.py", "*/test_*.py", "*_test.py", "*/conftest.py",
              "conftest.py"]  # fmt: skip
# the 26 tasks LocAgent drops because the reference patch edits no existing function
LOCAGENT_FILTERED = set("""pytest-dev__pytest-5227 sympy__sympy-15345 sympy__sympy-21614 scikit-learn__scikit-learn-13439
sympy__sympy-11400 sympy__sympy-19487 sympy__sympy-15308 django__django-12915 sympy__sympy-20590 sympy__sympy-17022
django__django-11099 django__django-13220 django__django-11964 matplotlib__matplotlib-25332 django__django-10914
django__django-14915 django__django-11049 django__django-11564 sympy__sympy-17655 sympy__sympy-16106 sympy__sympy-12171
django__django-15400 django__django-14411 sympy__sympy-21055 django__django-15213 django__django-15902""".split())


def patch_locations(patch: str) -> dict[str, list[int]]:
    """file -> old-side line numbers the patch changes."""
    out: dict[str, list[int]] = {}
    cur, old = None, 0
    for line in patch.split("\n"):
        m = re.match(r"^diff --git a/(.+?) b/", line)
        if m:
            cur = m.group(1)
            out.setdefault(cur, [])
            continue
        m = re.match(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@", line)
        if m:
            old = int(m.group(1))
            continue
        if cur is None or line.startswith(("---", "+++")):
            continue
        if line.startswith("-"):
            out[cur].append(old)
            old += 1
        elif line.startswith("+"):
            out[cur].append(max(old - 1, 1))  # an insertion belongs to the line it follows
        elif line.startswith(" ") or line == "":
            old += 1
    return out


def gold_functions(kg, locs: dict[str, list[int]]) -> list[str]:
    gold: dict[str, None] = {}
    for path, lines in locs.items():
        for ln in sorted(set(lines)):
            r = kg.store.db.execute(
                "SELECT uid FROM nodes WHERE path=? AND kind IN ('function','method') AND start_line<=? AND end_line>=? "
                "ORDER BY (end_line-start_line) LIMIT 1", (path, ln, ln)).fetchone()  # fmt: skip
            if r:
                gold.setdefault(f"{path}:{re.sub(r'#\\d+$', '', r[0].split('::', 1)[1])}")
    return list(gold)


def run(args) -> None:
    from strata.api import Strata
    from strata.pipeline import Indexer

    data = json.load(open(args.data))
    done = set()
    if os.path.exists(args.out):
        done = {json.loads(l)["instance_id"] for l in open(args.out) if l.strip()}
    only = set(args.repo or [])
    data = [d for d in data if d["instance_id"] not in done and (not only or d["repo"] in only)]
    data.sort(key=lambda d: (d["repo"], int(d["instance_id"].rsplit("-", 1)[-1])))
    if args.limit:
        data = data[: args.limit]
    cur_repo, kg = None, None
    params = json.loads(args.params) if args.params else None
    for n, d in enumerate(data, 1):
        slug = d["repo"].replace("/", "__")
        root = os.path.join(args.repos, slug)
        if d["repo"] != cur_repo:
            if kg is not None:
                kg.close()
            kg = Strata(os.path.join(args.work, f"{slug}.db"))
            cur_repo = d["repo"]
        t0 = time.time()
        subprocess.run(["git", "-C", root, "checkout", "-q", "-f", d["base_commit"]], check=True, capture_output=True)
        t1 = time.time()
        ix = Indexer(kg.store, options={"no_vectors": True})
        ix.index(root, name=slug, history=False, include=["*.py"], exclude=TEST_GLOBS)
        t2 = time.time()
        locs = patch_locations(d.get("golden_patch") or d.get("patch") or "")
        text = d["problem_statement"]
        rec = {
            "instance_id": d["instance_id"], "repo": d["repo"],
            "gold_files": list(locs), "gold_functions": gold_functions(kg, locs),
        }
        for mode in args.modes.split(","):
            files = [r["path"] for r in kg.locate(text, limit=10, mode=mode, use_history=False, _params=params)]
            syms = kg.locate_symbols(text, limit=15, mode=mode, use_history=False, _params=params)
            rec[f"{mode}_files"] = files
            rec[f"{mode}_functions"] = [f"{s['loc'].split(':')[0]}:{re.sub(r'#\\d+$', '', s['uid'].split('::', 1)[1])}" for s in syms]
        rec["seconds"] = {"checkout": round(t1 - t0, 2), "index": round(t2 - t1, 2), "query": round(time.time() - t2, 2)}
        with open(args.out, "a") as f:
            f.write(json.dumps(rec) + "\n")
        hit = "hit" if set(rec["gold_files"]) <= set(rec[f"{args.modes.split(',')[-1]}_files"][:5]) else "miss"
        print(f"[{n}/{len(data)}] {d['instance_id']:<34} {hit}  {rec['seconds']}", flush=True)


def acc_at_k(rows: list[tuple[list[str], list[str]]], k: int) -> float:
    rows = [(g, p) for g, p in rows if g]
    return sum(set(g) <= set(p[:k]) for g, p in rows) / max(len(rows), 1)


def score(args) -> None:
    preds = [json.loads(l) for l in open(args.pred) if l.strip()]
    if not args.all_instances:
        preds = [p for p in preds if p["instance_id"] not in LOCAGENT_FILTERED]
    gold = {p["instance_id"]: p for p in preds}
    modes = sorted({k[:-6] for p in preds for k in p if k.endswith("_files") and k != "gold_files"})
    table: dict[str, dict[str, float]] = {}
    for mode in modes:
        f = [(p["gold_files"], p[f"{mode}_files"]) for p in preds]
        fn = [(p["gold_functions"], p[f"{mode}_functions"]) for p in preds]
        table[f"strata/{mode}"] = {"file@1": acc_at_k(f, 1), "file@3": acc_at_k(f, 3), "file@5": acc_at_k(f, 5),
                                   "file@10": acc_at_k(f, 10), "func@5": acc_at_k(fn, 5), "func@10": acc_at_k(fn, 10),
                                   "func@15": acc_at_k(fn, 15)}  # fmt: skip
    if args.locagent:
        theirs = {}
        for line in open(args.locagent):
            if line.strip():
                r = json.loads(line)
                theirs[r["instance_id"]] = r
        common = [i for i in gold if i in theirs]

        def as_list(v):
            return ast.literal_eval(v) if isinstance(v, str) else list(v)

        f = [(gold[i]["gold_files"], as_list(theirs[i]["found_files"])) for i in common]
        fn = [(gold[i]["gold_functions"], as_list(theirs[i]["found_entities"])) for i in common]
        table[f"locagent output (n={len(common)})"] = {
            "file@1": acc_at_k(f, 1), "file@3": acc_at_k(f, 3), "file@5": acc_at_k(f, 5), "file@10": acc_at_k(f, 10),
            "func@5": acc_at_k(fn, 5), "func@10": acc_at_k(fn, 10), "func@15": acc_at_k(fn, 15)}  # fmt: skip
    n_fn = sum(1 for p in preds if p["gold_functions"])
    print(f"instances: {len(preds)}   with a gold function: {n_fn}")
    cols = ["file@1", "file@3", "file@5", "file@10", "func@5", "func@10", "func@15"]
    print(f"{'system':<34}" + "".join(f"{c:>9}" for c in cols))
    for name, row in table.items():
        print(f"{name:<34}" + "".join(f"{100 * row[c]:>9.1f}" for c in cols))
    if args.by_repo:
        mode = modes[-1]
        for repo in sorted({p["repo"] for p in preds}):
            sub = [p for p in preds if p["repo"] == repo]
            f = [(p["gold_files"], p[f"{mode}_files"]) for p in sub]
            print(f"  {repo:<28} n={len(sub):<4} file@1 {100 * acc_at_k(f, 1):5.1f}  file@5 {100 * acc_at_k(f, 5):5.1f}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--data", required=True)
    r.add_argument("--repos", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--work", default="/tmp/swe/work")
    r.add_argument("--modes", default="bm25,graph")
    r.add_argument("--repo", action="append")
    r.add_argument("--limit", type=int)
    r.add_argument("--params", help="JSON overrides for the locate parameters")
    s = sub.add_parser("score")
    s.add_argument("--pred", required=True)
    s.add_argument("--locagent")
    s.add_argument("--all-instances", action="store_true", help="do not apply LocAgent's 26-task filter")
    s.add_argument("--by-repo", action="store_true")
    a = ap.parse_args()
    if a.cmd == "run":
        os.makedirs(a.work, exist_ok=True)
        run(a)
    else:
        score(a)
