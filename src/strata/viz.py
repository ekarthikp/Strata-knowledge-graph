"""``strata map``: one self-contained HTML page that answers, for someone new to a code base,
"where do I start?" and "what should I do first?".

Three parts, all computed from the graph:

* a reading order - the documents, entry points, core symbols, data and one request traced end to end;
* a map of the areas (directories) laid out by dependency, entry code at the top, foundations at the bottom;
* findings worth acting on - heavily used code no test reaches, large central functions, areas that
  depend on each other both ways, definitions nothing else mentions, tables written from many places.

Everything is a heuristic over static analysis and is labelled as such on the page.
"""
from __future__ import annotations

import datetime as _dt
import json
import posixpath
import re
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

from .model import E, K
from .structure import is_test, qual

if TYPE_CHECKING:
    from .api import Strata

_DEP = (E.CALLS, E.IMPORTS, E.INHERITS, E.INSTANTIATES, E.USES_TYPE, E.IMPLEMENTS)
_ENTRY_NAMES = {"main", "__main__", "app", "cli", "manage", "wsgi", "asgi", "server", "index", "run", "start"}
_HANDLER_DIRS = {"routers", "routes", "views", "controllers", "handlers", "endpoints", "api", "resources", "pages", "commands"}
_TOOLING = re.compile(r"(^|/)(\.[^/]+|node_modules|vendor|third_party|dist|build|migrations)(/|$)")


def _area_of(path: str, split: set[str]) -> str:
    parts = path.split("/")
    if len(parts) == 1:
        return "(top level)"
    for depth in (3, 2):
        if len(parts) > depth and "/".join(parts[:depth]) in split:
            return "/".join(parts[:depth])
    return parts[0] if parts[0] not in split or len(parts) == 2 else "/".join(parts[:2])


def build_map(kg: "Strata", source: str | None = None) -> dict[str, Any]:
    db = kg.store.db
    srcs = kg.store.sources()
    src = next((s for s in srcs if s["name"] == source), srcs[0] if srcs else None)
    sid = src["id"] if src else None
    name = src["name"] if src else "project"

    # ---- files and symbols
    files: dict[int, dict] = {}
    for nid, path, lang, props, el in db.execute(
            "SELECT id, path, lang, props, end_line FROM nodes WHERE kind='module' AND path IS NOT NULL AND source_id IS ?", (sid,)):
        p = json.loads(props) if props else {}
        files[nid] = {"id": nid, "path": path, "lang": lang, "lines": el or p.get("loc") or 0,
                      "test": bool(p.get("is_test")) or bool(re.search(r"(^|/)(tests?|spec|__tests__)/|(^|/)(test_[^/]+|[^/]+_test)\.\w+$", path)),
                      "tooling": bool(_TOOLING.search(path))}  # fmt: skip
    by_path = {f["path"]: f for f in files.values()}
    syms: dict[int, dict] = {}
    for nid, kind, nm, qname, path, sl, el, props, uid in db.execute(
            "SELECT id, kind, name, qname, path, start_line, end_line, props, uid FROM nodes WHERE kind IN ('function','method','class','interface','enum') "
            "AND path IS NOT NULL AND source_id IS ?", (sid,)):  # fmt: skip
        f = by_path.get(path)
        if f is None:
            continue
        p = json.loads(props) if props else {}
        syms[nid] = {"id": nid, "kind": kind, "name": nm, "qname": qname or nm, "path": path, "line": sl or 1,
                     "span": (el - sl + 1) if sl and el else 0, "complexity": p.get("complexity", 0),
                     "test": f["test"] or bool(p.get("is_test") or p.get("in_test_file")), "file": f["id"],
                     "sym": re.sub(r"#\d+$", "", uid.split("::", 1)[1]) if "::" in uid else nm}  # fmt: skip
    node_file = {nid: s["file"] for nid, s in syms.items()}
    node_file.update({fid: fid for fid in files})

    # ---- edges
    callers: dict[int, set[int]] = defaultdict(set)   # symbol -> calling symbols (production code)
    test_callers: dict[int, set[int]] = defaultdict(set)
    callees: dict[int, set[int]] = defaultdict(set)
    inbound: Counter = Counter()
    file_dep: Counter = Counter()
    decorated: set[int] = set()
    marks = ",".join("?" * len(_DEP))
    for s, d, t, conf in db.execute(
            f"SELECT src, dst, type, confidence FROM edges WHERE type IN ({marks},'TESTS','REFERENCES','OVERRIDES','DECORATED_BY','READS')",
            _DEP):  # fmt: skip
        if t == "DECORATED_BY":
            decorated.add(s)
            inbound[d] += 1
            continue
        if d in syms:
            inbound[d] += 1
        if conf < 0.5:
            continue
        ssym, dsym = syms.get(s), syms.get(d)
        if t in (E.CALLS, E.INSTANTIATES, "TESTS") and dsym is not None:
            from_test = (ssym["test"] if ssym else files.get(s, {}).get("test", False)) or t == "TESTS"
            (test_callers if from_test else callers)[d].add(s)
            if ssym is not None and not from_test and t != "TESTS":
                callees[s].add(d)
        if t in _DEP:
            a, b = node_file.get(s), node_file.get(d)
            if a is not None and b is not None and a != b and not files[a]["test"] and not files[b]["test"]:
                file_dep[(a, b)] += 1

    # ---- areas: directories, split where a directory holds several sizeable sub-directories
    code = [f for f in files.values() if not f["test"]]
    sub: Counter = Counter()
    for f in code:
        parts = f["path"].split("/")
        for depth in (2, 3):
            if len(parts) > depth:
                sub["/".join(parts[:depth])] += 1
    split = {d for d, n in sub.items() if n >= 3}
    area_files: dict[str, list[dict]] = defaultdict(list)
    for f in code:
        f["area"] = _area_of(f["path"], split)
        area_files[f["area"]].append(f)
    for f in files.values():
        f.setdefault("area", None)
    area_dep: Counter = Counter()
    for (a, b), n in file_dep.items():
        A, B = files[a]["area"], files[b]["area"]
        if A and B and A != B:
            area_dep[(A, B)] += n
    # layers: the stronger direction of a mutual dependency decides which side is "above"
    fwd = {(a, b): n for (a, b), n in area_dep.items() if n >= area_dep.get((b, a), 0) and not (n == area_dep.get((b, a), 0) and a > b)}
    names = sorted(area_files, key=lambda a: -len(area_files[a]))
    depth: dict[str, int] = {}

    def below(a: str, stack: tuple = ()) -> int:
        if a in depth:
            return depth[a]
        if a in stack:
            return 0
        d = max((1 + below(b, stack + (a,)) for (x, b) in fwd if x == a), default=0)
        depth[a] = d
        return d

    for a in names:
        below(a)
    top = max(depth.values(), default=0)
    sym_by_file: dict[int, list[dict]] = defaultdict(list)
    for s in syms.values():
        sym_by_file[s["file"]].append(s)
    table_touch: dict[str, Counter] = defaultdict(Counter)   # table -> area -> n
    table_fn: dict[str, set[tuple]] = defaultdict(set)
    table_writers: dict[str, set[str]] = defaultdict(set)
    for s, tname, t in db.execute("SELECT e.src, n.name, e.type FROM edges e JOIN nodes n ON n.id=e.dst WHERE n.kind='table' AND e.type IN ('READS','WRITES')"):
        f = files.get(node_file.get(s, -1))
        if f is None or f["test"]:
            continue
        table_fn[tname].add(s)
        if f["area"]:
            table_touch[tname][f["area"]] += 1
        if t == "WRITES":
            table_writers[tname].add(f["path"])

    def brief(s: dict) -> dict:
        return {"name": s["sym"], "path": s["path"], "line": s["line"], "callers": len(callers[s["id"]]),
                "tests": len(test_callers[s["id"]]), "kind": s["kind"]}  # fmt: skip

    areas = []
    for a in names:
        fs = area_files[a]
        ss = [s for f in fs for s in sym_by_file[f["id"]]]
        key = sorted((s for s in ss if s["kind"] != "method" or not s["name"].startswith("_")),
                     key=lambda s: -len({node_file.get(c) for c in callers[s["id"]]}))[:5]  # fmt: skip
        fn = [s for s in ss if s["kind"] in ("function", "method")]
        tested = sum(1 for s in fn if test_callers[s["id"]])
        tooling = sum(1 for f in fs if f["tooling"]) > len(fs) / 2
        areas.append({
            "id": a, "files": len(fs), "lines": sum(f["lines"] for f in fs), "functions": len(fn),
            "tested": round(100 * tested / len(fn)) if fn else None, "tooling": tooling,
            "layer": -1 if not any(a in k for k in area_dep) else top - depth.get(a, 0),
            "langs": [k for k, _ in Counter(f["lang"] for f in fs if f["lang"]).most_common(2)],
            "main_files": [f["path"] for f in sorted(fs, key=lambda f: -sum(n for (x, y), n in file_dep.items() if y == f["id"]))[:4]],
            "key": [brief(s) for s in key if callers[s["id"]]],
            "uses": sorted(((b, n) for (x, b), n in area_dep.items() if x == a), key=lambda t: -t[1])[:8],
            "used_by": sorted(((x, n) for (x, b), n in area_dep.items() if b == a), key=lambda t: -t[1])[:8],
            "tables": [t for t, c in sorted(table_touch.items(), key=lambda kv: -kv[1].get(a, 0)) if c.get(a)][:6],
        })
    links = [{"from": a, "to": b, "n": n, "back": (a, b) not in fwd} for (a, b), n in sorted(area_dep.items(), key=lambda kv: -kv[1])]

    # ---- reading order
    steps: list[dict] = []
    docs = db.execute("SELECT name, path FROM nodes WHERE kind='document' AND path IS NOT NULL AND source_id IS ? ORDER BY length(path)", (sid,)).fetchall()
    readme = next((d for d in docs if re.match(r"(?i)readme(\.\w+)?$", d[1])), None)
    if readme:
        others = [d[1] for d in docs if re.match(r"(?i)(docs?/[^/]+|contributing|architecture|how_to_run)[^/]*$", d[1]) and d != readme][:3]
        steps.append({"title": "Read what the project says about itself", "what": readme[1],
                      "why": "The stated purpose and how to run it" + (f"; then {', '.join(others)}" if others else "") + ".",
                      "cmd": f"strata show {readme[1]}"})  # fmt: skip
    out_deg = Counter()
    for (a, b), n in file_dep.items():
        out_deg[a] += 1
    by_lang: Counter = Counter()
    for f in code:
        if f["lang"] and not f["tooling"]:
            by_lang[f["lang"]] += f["lines"]
    main_lang = by_lang.most_common(1)[0][0] if by_lang else None  # in a mixed repository, start with the bulk of it
    entries = sorted((f for f in code if not f["tooling"] and posixpath.basename(f["path"]).rsplit(".", 1)[0].lower() in _ENTRY_NAMES and out_deg[f["id"]]),
                     key=lambda f: (f["lang"] != main_lang, -out_deg[f["id"]], len(f["path"])))[:3]  # fmt: skip
    if entries:
        e0 = entries[0]
        steps.append({"title": "Open the place the program starts", "what": e0["path"],
                      "why": f"It pulls in {out_deg[e0['id']]} other files; what it imports is the shape of the system."
                             + (f" Also: {', '.join(f['path'] for f in entries[1:])}." if len(entries) > 1 else ""),
                      "cmd": f"strata neighbors {e0['path']} -t IMPORTS --dir out"})  # fmt: skip
    handler_areas = [a for a in areas if a["id"].split("/")[-1].lower() in _HANDLER_DIRS and not a["tooling"] and a["files"] >= 2]
    if handler_areas:
        h = max(handler_areas, key=lambda a: (main_lang in a["langs"][:1], a["files"]))
        steps.append({"title": "See what the outside world can ask for", "what": h["id"] + "/",
                      "why": f"{h['files']} files of request handlers or commands: each one is a feature you can follow inward.",
                      "cmd": f"strata search \"{h['id'].split('/')[-1]}\" -n 15"})  # fmt: skip
    # a class is leaned on through its methods: count the files that call any of them
    owner: dict[int, int] = {}
    for a, b in db.execute("SELECT src, dst FROM edges WHERE type='CONTAINS'"):
        if a in syms and b in syms and syms[a]["kind"] in ("class", "interface") and syms[b]["kind"] == "method":
            owner[b] = a
    lean: dict[int, set[int]] = defaultdict(set)
    for sid_, cs in callers.items():
        tgt = owner.get(sid_, sid_)
        if syms[tgt]["kind"] == "method":
            continue
        lean[tgt] |= {node_file.get(c) for c in cs} - {syms[tgt]["file"]}
    pool = [syms[i] for i in lean if not syms[i]["test"] and not files[syms[i]["file"]]["tooling"] and len(lean[i]) >= 2]
    core = sorted(pool, key=lambda s: (files[s["file"]]["lang"] != main_lang, -len(lean[s["id"]])))[:3]
    if core:
        c0 = core[0]
        what = "class" if c0["kind"] in ("class", "interface") else "function"
        steps.append({"title": "Learn the piece everything leans on", "what": f"{c0['sym']}  ({c0['path']}:{c0['line']})",
                      "why": f"{len(lean[c0['id']])} other files call this {what}"
                             + (" or its methods" if what == "class" else "") + ". Understand it and most of the rest gets easier."
                             + (f" Next: {', '.join(s['sym'] for s in core[1:])}." if len(core) > 1 else ""),
                      "cmd": f"strata show {c0['path']}:{c0['sym']} --no-code"})  # fmt: skip
    if table_fn:
        tb = sorted(table_fn, key=lambda t: -len(table_fn[t]))[:3]
        steps.append({"title": "Look at the data it keeps", "what": ", ".join(tb),
                      "why": f"The busiest tables: `{tb[0]}` is read or written by {len(table_fn[tb[0]])} functions.",
                      "cmd": f"strata users {tb[0]}"})  # fmt: skip
    # one request, traced: from a handler / entry function, follow the most-used callee at each hop
    starts = [s for s in syms.values() if not s["test"] and s["kind"] in ("function", "method") and callees[s["id"]]
              and (files[s["file"]]["area"] in {a["id"] for a in handler_areas} or files[s["file"]] in entries)]  # fmt: skip
    reach_cache: dict[int, int] = {}

    def reach(n: int) -> int:
        if n not in reach_cache:
            seen, frontier = {n}, [n]
            for _ in range(4):
                frontier = [c for x in frontier for c in callees.get(x, ()) if c not in seen and not seen.add(c)]
            reach_cache[n] = len(seen) - 1
        return reach_cache[n]

    if starts:
        s0 = max(starts, key=lambda s: reach(s["id"]))
        chain, cur, seen = [s0], s0, {s0["id"]}
        for _ in range(5):
            nxt = [syms[c] for c in callees.get(cur["id"], ()) if c in syms and c not in seen and syms[c]["kind"] in ("function", "method")]
            if not nxt:
                break
            cur = max(nxt, key=lambda s: (reach(s["id"]), len(callers[s["id"]])))
            chain.append(cur)
            seen.add(cur["id"])
        if len(chain) >= 3:
            steps.append({"title": "Follow one request from the door to the data", "what": "  ->  ".join(s["name"] for s in chain),
                          "why": f"`{s0['sym']}` reaches {reach(s0['id'])} functions within four calls: the widest path through the code. "
                                 f"Starts at {s0['path']}:{s0['line']}.",
                          "cmd": f"strata traverse {s0['path']}:{s0['sym']} -t CALLS --dir out --depth 3"})  # fmt: skip
    tests = [f for f in files.values() if f["test"]]
    if tests:
        tdir = Counter(posixpath.dirname(f["path"]) for f in tests).most_common(1)[0][0]
        prod_fn = [s for s in syms.values() if not s["test"] and s["kind"] in ("function", "method") and not files[s["file"]]["tooling"]]
        covered = sum(1 for s in prod_fn if test_callers[s["id"]])
        allfn = len(prod_fn)
        steps.append({"title": "Run the tests before you change anything", "what": f"{tdir}/  ({len(tests)} test files)",
                      "why": f"Tests call {covered} of {allfn} functions directly ({round(100 * covered / max(allfn, 1))}%). "
                             "A passing run is your baseline.",
                      "cmd": f"strata callers <function you are about to change>"})  # fmt: skip

    # ---- findings
    findings: list[dict] = []
    prod = [s for s in syms.values() if not s["test"] and not files[s["file"]]["tooling"] and s["kind"] in ("function", "method")]
    def spread_out(items: list[dict], per_file: int, n: int) -> list[dict]:
        seen: Counter = Counter()
        out = []
        for s in items:
            if seen[s["path"]] < per_file:
                seen[s["path"]] += 1
                out.append(s)
            if len(out) >= n:
                break
        return out

    risky = spread_out(sorted((s for s in prod if len(callers[s["id"]]) >= 4 and not test_callers[s["id"]]),
                              key=lambda s: (files[s["file"]]["lang"] != main_lang, -len(callers[s["id"]]))), 2, 7)  # fmt: skip
    if risky:
        findings.append({"level": "risk", "title": "Heavily used, and no test calls it",
                         "why": "A change here spreads to every caller, and nothing will tell you if you broke one.",
                         "do": "Write one test that pins the current behaviour before you edit.",
                         "items": [{"label": s["sym"], "path": s["path"], "line": s["line"], "note": f"{len(callers[s['id']])} callers, 0 tests",
                                    "cmd": f"strata callers {s['path']}:{s['sym']}"} for s in risky]})  # fmt: skip
    big = sorted((s for s in prod if (s["complexity"] >= 15 or s["span"] >= 120) and len(callers[s["id"]]) >= 2),
                 key=lambda s: -(s["complexity"] * 4 + s["span"]))[:6]  # fmt: skip
    if big:
        findings.append({"level": "warn", "title": "Large functions that other code depends on",
                         "why": "Long, branching functions are where bugs hide and where reviews go wrong.",
                         "do": "Read these slowly; if you must change one, extract the part you touch first.",
                         "items": [{"label": s["sym"], "path": s["path"], "line": s["line"],
                                    "note": f"{s['span']} lines" + (f", {s['complexity']} branches" if s["complexity"] else "") + f", {len(callers[s['id']])} callers",
                                    "cmd": f"strata impact {s['path']}:{s['sym']}"} for s in big]})  # fmt: skip
    tangles = sorted(((a, b, n, area_dep[(b, a)]) for (a, b), n in area_dep.items() if a < b and area_dep.get((b, a))), key=lambda t: -min(t[2], t[3]))[:5]
    if tangles:
        findings.append({"level": "warn", "title": "Areas that depend on each other both ways",
                         "why": "Neither side can be understood, tested or moved without the other.",
                         "do": "When you add code, follow the stronger direction; do not add to the weaker one.",
                         "items": [{"label": f"{a}  <->  {b}", "path": None, "line": None, "note": f"{n} references one way, {m} the other", "cmd": None}
                                   for a, b, n, m in tangles]})  # fmt: skip
    cand = [s for s in prod if not inbound[s["id"]] and s["id"] not in decorated and not s["name"].startswith("__")
            and s["name"] not in ("main", "setup", "teardown") and files[s["file"]] not in entries
            and files[s["file"]]["area"] not in {a["id"] for a in handler_areas} and len(s["name"]) >= 5][:600]  # fmt: skip
    if cand:
        hits, complete = kg.structure.mentions_many({s["name"] for s in cand})
        lonely = [s for s in cand if sum(1 for h in hits[s["name"]] if h[4] == "code") <= 1]
        lonely = spread_out(sorted(lonely, key=lambda s: -s["span"]), 3, 8)
        if lonely and complete:
            findings.append({"level": "note", "title": "Defined, and the name appears nowhere else",
                             "why": "No call, import or mention anywhere in the indexed code. Either dead, or reached by a name built at run time.",
                             "do": "Check with whoever knows the history, then delete: less code to learn.",
                             "items": [{"label": s["sym"], "path": s["path"], "line": s["line"], "note": f"{s['span']} lines",
                                        "cmd": f"strata refs {s['name']}"} for s in lonely]})  # fmt: skip
    spread = sorted(((t, sorted(w)) for t, w in table_writers.items() if len(w) >= 3), key=lambda kv: -len(kv[1]))[:5]
    if spread:
        findings.append({"level": "note", "title": "Tables written from several files",
                         "why": "With no single owner, a rule about the data has to be repeated in each place that writes it.",
                         "do": "Before adding a writer, see whether one of these already does what you need.",
                         "items": [{"label": t, "path": None, "line": None, "note": f"written from {len(w)} files: {', '.join(w[:3])}" + (" ..." if len(w) > 3 else ""),
                                    "cmd": f"strata users {t}"} for t, w in spread]})  # fmt: skip

    langs = Counter(f["lang"] for f in code if f["lang"])
    return {
        "name": name, "generated": _dt.date.today().isoformat(),
        "stats": {"files": len(code), "tests": len(tests), "lines": sum(f["lines"] for f in code),
                  "functions": len(prod), "tables": len(table_fn), "langs": [k for k, _ in langs.most_common(3)]},
        "steps": steps, "areas": areas, "links": links, "findings": findings,
    }


def render_map(data: dict[str, Any]) -> str:
    title = f"{data['name']} code map"
    return (_PAGE.replace("__TITLE__", title.replace("<", "&lt;"))
            .replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")))


_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&family=IBM+Plex+Sans+Condensed:wght@600&display=swap" rel="stylesheet">
<style>
:root {
  /* layout: one column of three bands - reading order, map (layers top to bottom), findings */
  --paper: #f6f7f5; --panel: #ffffff; --ink: #17212b; --muted: #5b6875; --line: #d5dbd8;
  --accent: #0b6e69; --accent-soft: #dcefec;
  --risk: #b3261e; --risk-soft: #fbe6e3; --warn: #8a5a00; --warn-soft: #fbefd2; --note: #3d5a80; --note-soft: #e3ebf5;
  --display: "IBM Plex Sans Condensed", "Arial Narrow", system-ui, sans-serif;
  --body: "IBM Plex Sans", system-ui, -apple-system, "Segoe UI", sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, "SF Mono", Menlo, Consolas, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --paper: #10171c; --panel: #18222a; --ink: #e6ecea; --muted: #9aa8ae; --line: #2c3a43;
    --accent: #5cc8bf; --accent-soft: #173b39;
    --risk: #ff9a8f; --risk-soft: #46211e; --warn: #f0c060; --warn-soft: #3d3114; --note: #9fc0ea; --note-soft: #1e2f44;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --paper: #10171c; --panel: #18222a; --ink: #e6ecea; --muted: #9aa8ae; --line: #2c3a43;
  --accent: #5cc8bf; --accent-soft: #173b39;
  --risk: #ff9a8f; --risk-soft: #46211e; --warn: #f0c060; --warn-soft: #3d3114; --note: #9fc0ea; --note-soft: #1e2f44;
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; background: var(--paper); color: var(--ink); font: 16px/1.5 var(--body); }
main { max-width: 980px; margin: 0 auto; padding: 28px 16px 56px; display: flex; flex-direction: column; gap: 40px; }
h1, h2, h3 { font-family: var(--display); font-weight: 600; line-height: 1.15; margin: 0; text-wrap: balance; }
h1 { font-size: 2rem; letter-spacing: -0.01em; }
h2 { font-size: 1.45rem; }
h3 { font-size: 1.05rem; font-family: var(--body); }
p { margin: 0; }
code, .mono { font-family: var(--mono); font-size: 0.86em; }
.lede { color: var(--muted); max-width: 62ch; margin-top: 8px; }
.stats { display: flex; flex-wrap: wrap; gap: 6px 18px; margin-top: 14px; color: var(--muted); font-size: 0.92rem; font-variant-numeric: tabular-nums; }
.stats b { color: var(--ink); font-weight: 600; }
section > header { display: flex; flex-direction: column; gap: 4px; margin-bottom: 16px; }
section > header p { color: var(--muted); max-width: 66ch; }

/* reading order */
ol.steps { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; counter-reset: step; }
ol.steps li { counter-increment: step; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px 16px 14px 56px; position: relative; }
ol.steps li::before { content: counter(step); position: absolute; left: 14px; top: 13px; width: 28px; height: 28px; border-radius: 50%;
  background: var(--accent); color: var(--panel); font: 600 0.95rem/28px var(--body); text-align: center; }
.what { font-family: var(--mono); font-size: 0.86rem; color: var(--accent); margin-top: 4px; overflow-wrap: anywhere; }
.why { color: var(--muted); margin-top: 4px; font-size: 0.95rem; }
.cmd { display: flex; align-items: center; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
.cmd code { background: var(--paper); border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; overflow-wrap: anywhere; min-width: 0; }
button.copy { white-space: nowrap; font: 500 0.78rem var(--body); color: var(--accent); background: none; border: 1px solid var(--line); border-radius: 6px; padding: 4px 8px; cursor: pointer; }
button.copy:hover { border-color: var(--accent); }
button:focus-visible, .area:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

/* map */
.mapwrap { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 16px 12px; position: relative; }
.layers { display: flex; flex-direction: column; gap: 34px; position: relative; z-index: 1; }
.layer { display: flex; flex-wrap: wrap; justify-content: center; gap: 12px 14px; }
.side { display: flex; justify-content: space-between; color: var(--muted); font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em; margin: 0 4px 10px; }
.area { font: inherit; text-align: left; color: var(--ink); background: var(--paper); border: 1.5px solid var(--line); border-radius: 8px; padding: 8px 12px;
  cursor: pointer; min-width: 120px; max-width: 100%; }
.area .nm { font-family: var(--mono); font-size: 0.88rem; font-weight: 500; overflow-wrap: anywhere; }
.area .sz { color: var(--muted); font-size: 0.78rem; font-variant-numeric: tabular-nums; }
.area .bar { height: 4px; border-radius: 2px; background: var(--line); margin-top: 6px; overflow: hidden; }
.area .bar i { display: block; height: 100%; background: var(--accent); }
.area[aria-pressed="true"] { border-color: var(--accent); background: var(--accent-soft); }
.area.dim { opacity: 0.45; }
.area.tooling { border-style: dashed; }
svg.wires { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; }
svg.wires path { fill: none; stroke: var(--line); stroke-width: 1.2; }
svg.wires path.on { stroke: var(--accent); stroke-width: 2; }
svg.wires path.back { stroke: var(--risk); stroke-dasharray: 5 4; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 16px; color: var(--muted); font-size: 0.8rem; margin-top: 14px; }
.legend span::before { content: ""; display: inline-block; width: 22px; height: 0; border-top: 2px solid var(--accent); vertical-align: middle; margin-right: 6px; }
.legend span.b::before { border-top: 2px dashed var(--risk); }
.legend span.t::before { border-top: 4px solid var(--accent); width: 14px; border-radius: 2px; }
.detail { margin-top: 14px; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 16px; display: grid; gap: 14px 24px; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); }
.detail h3 { grid-column: 1 / -1; font-family: var(--mono); font-weight: 500; }
.detail h4 { margin: 0 0 6px; font: 600 0.74rem var(--body); text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
.detail ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 4px; font-size: 0.9rem; }
.detail li { overflow-wrap: anywhere; }
.detail .n { color: var(--muted); font-variant-numeric: tabular-nums; }

/* findings */
.findings { display: flex; flex-direction: column; gap: 14px; }
.finding { background: var(--panel); border: 1px solid var(--line); border-left: 5px solid var(--note); border-radius: 8px; padding: 14px 16px; }
.finding.risk { border-left-color: var(--risk); } .finding.warn { border-left-color: var(--warn); }
.chip { display: inline-block; font: 600 0.7rem var(--body); text-transform: uppercase; letter-spacing: 0.06em; padding: 2px 8px; border-radius: 999px; background: var(--note-soft); color: var(--note); margin-bottom: 6px; }
.risk .chip { background: var(--risk-soft); color: var(--risk); } .warn .chip { background: var(--warn-soft); color: var(--warn); }
.finding .do { margin-top: 6px; font-weight: 500; }
.items { overflow-x: auto; margin-top: 10px; }
table { border-collapse: collapse; width: 100%; font-size: 0.9rem; }
td { padding: 6px 10px 6px 0; border-top: 1px solid var(--line); vertical-align: top; }
td.l { font-family: var(--mono); font-size: 0.84rem; overflow-wrap: anywhere; min-width: 150px; }
td.p { color: var(--muted); font-family: var(--mono); font-size: 0.78rem; white-space: nowrap; }
td.n { color: var(--muted); white-space: nowrap; font-variant-numeric: tabular-nums; }
td.c { text-align: right; }
footer { color: var(--muted); font-size: 0.85rem; max-width: 70ch; }
@media (max-width: 520px) { h1 { font-size: 1.6rem; } ol.steps li { padding-left: 50px; } td.p { display: none; } }
@media (prefers-reduced-motion: no-preference) { .area, svg.wires path { transition: opacity .15s, stroke .15s; } }
</style>
</head>
<body>
<main>
  <div>
    <h1 id="title"></h1>
    <p class="lede">Where to start reading, how the parts depend on each other, and what deserves attention first. Built from the code itself by static analysis.</p>
    <div class="stats" id="stats"></div>
  </div>

  <section aria-labelledby="h-start">
    <header><h2 id="h-start">Start here</h2><p>A reading order. Each step names one thing to open and the command that shows what is around it.</p></header>
    <ol class="steps" id="steps"></ol>
  </section>

  <section aria-labelledby="h-map">
    <header><h2 id="h-map">How the parts fit</h2><p>Each box is a directory. Code near the top uses the code below it, so the bottom row is what everything else stands on. Select a box to see what it uses and what uses it.</p></header>
    <div class="mapwrap" id="mapwrap">
      <div class="side"><span>entry points, interfaces</span><span>&darr; depends on</span></div>
      <svg class="wires" id="wires" aria-hidden="true"></svg>
      <div class="layers" id="layers"></div>
      <div class="side" style="margin:10px 4px 0"><span>foundations</span><span></span></div>
      <div id="alone" hidden><div class="side" style="margin:18px 4px 8px"><span>stand-alone: no code in common with the rest</span><span></span></div><div class="layer" id="alonerow"></div></div>
      <div class="legend"><span>uses (selected)</span><span class="b">reference against the flow</span><span class="t">share of functions a test calls</span></div>
    </div>
    <div class="detail" id="detail" aria-live="polite"></div>
  </section>

  <section aria-labelledby="h-do">
    <header><h2 id="h-do">What to do first</h2><p>Places where a newcomer is most likely to break something, or can safely simplify. Highest risk first.</p></header>
    <div class="findings" id="findings"></div>
  </section>

  <footer id="foot"></footer>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
(function () {
  var D = JSON.parse(document.getElementById('data').textContent);
  var $ = function (id) { return document.getElementById(id); };
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function num(n) { return n.toLocaleString('en-US'); }
  function cmdRow(cmd) {
    var row = el('div', 'cmd'); row.appendChild(el('code', null, cmd));
    var b = el('button', 'copy', 'Copy'); b.type = 'button';
    b.addEventListener('click', function () {
      try { navigator.clipboard.writeText(cmd).then(function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy'; }, 1400); }, function () { b.textContent = 'Select the text'; }); }
      catch (e) { b.textContent = 'Select the text'; }
    });
    row.appendChild(b); return row;
  }
  $('title').textContent = D.name + ' code map';
  var s = D.stats, st = $('stats');
  [[num(s.files), 'source files'], [num(s.lines), 'lines'], [num(s.functions), 'functions'], [num(s.tests), 'test files'],
   [num(s.tables), 'database tables'], [s.langs.join(', '), '']].forEach(function (p) {
    if (!p[0] || p[0] === '0') return; var sp = el('span'); sp.appendChild(el('b', null, p[0])); sp.appendChild(document.createTextNode(p[1] ? ' ' + p[1] : '')); st.appendChild(sp);
  });

  D.steps.forEach(function (x) {
    var li = el('li'); li.appendChild(el('h3', null, x.title)); li.appendChild(el('div', 'what', x.what)); li.appendChild(el('p', 'why', x.why));
    if (x.cmd) li.appendChild(cmdRow(x.cmd)); $('steps').appendChild(li);
  });

  // ---- map
  var byId = {}, maxL = 0;
  D.areas.forEach(function (a) { byId[a.id] = a; maxL = Math.max(maxL, a.layer); });
  var layers = $('layers'), btn = {};
  for (var L = -1; L <= maxL; L++) {
    var row = L < 0 ? $('alonerow') : el('div', 'layer');
    D.areas.filter(function (a) { return a.layer === L; }).forEach(function (a) {
      var b = el('button', 'area' + (a.tooling ? ' tooling' : '')); b.type = 'button'; b.setAttribute('aria-pressed', 'false');
      b.appendChild(el('div', 'nm', a.id)); b.appendChild(el('div', 'sz', a.files + (a.files === 1 ? ' file' : ' files') + ' · ' + num(a.lines) + ' lines'));
      if (a.tested != null) { var bar = el('div', 'bar'), i = el('i'); i.style.width = a.tested + '%'; bar.appendChild(i); bar.title = a.tested + '% of functions are called by a test'; b.appendChild(bar); }
      b.addEventListener('click', function () { select(a.id); });
      btn[a.id] = b; row.appendChild(b);
    });
    if (L < 0) { if (row.children.length) $('alone').hidden = false; }
    else if (row.children.length) layers.appendChild(row);
  }
  var NS = 'http://www.w3.org/2000/svg', wires = $('wires'), current = null;
  function draw() {
    while (wires.firstChild) wires.removeChild(wires.firstChild);
    var box = $('mapwrap').getBoundingClientRect();
    D.links.forEach(function (l) {
      var a = btn[l.from], b = btn[l.to]; if (!a || !b) return;
      var on = current && (l.from === current || l.to === current);
      if (current && !on) return;
      if (!current && l.n < 3) return;
      var ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
      var down = rb.top >= ra.top;
      var x1 = ra.left + ra.width / 2 - box.left, y1 = (down ? ra.bottom : ra.top) - box.top;
      var x2 = rb.left + rb.width / 2 - box.left, y2 = (down ? rb.top : rb.bottom) - box.top;
      if (Math.abs(rb.top - ra.top) < 4) { y1 = ra.bottom - box.top; y2 = rb.bottom - box.top; }
      var my = Math.abs(rb.top - ra.top) < 4 ? y1 + 22 : (y1 + y2) / 2;
      var p = document.createElementNS(NS, 'path');
      p.setAttribute('d', 'M' + x1 + ',' + y1 + ' C' + x1 + ',' + my + ' ' + x2 + ',' + my + ' ' + x2 + ',' + y2);
      p.setAttribute('class', (on ? 'on ' : '') + (l.back && on ? 'back' : ''));
      if (on) p.style.strokeWidth = Math.min(1.5 + Math.log(l.n + 1) * 0.6, 5);
      wires.appendChild(p);
    });
  }
  function list(title, rows) {
    var d = el('div'); d.appendChild(el('h4', null, title)); var ul = el('ul');
    if (!rows.length) ul.appendChild(el('li', 'n', 'nothing'));
    rows.forEach(function (r) { var li = el('li'); li.appendChild(el('span', 'mono', r[0])); if (r[1] != null) li.appendChild(el('span', 'n', '  ' + r[1])); ul.appendChild(li); });
    d.appendChild(ul); return d;
  }
  function select(id) {
    current = id; var a = byId[id], near = {}; near[id] = 1;
    a.uses.forEach(function (u) { near[u[0]] = 1; }); a.used_by.forEach(function (u) { near[u[0]] = 1; });
    Object.keys(btn).forEach(function (k) { btn[k].setAttribute('aria-pressed', k === id ? 'true' : 'false'); btn[k].classList.toggle('dim', !near[k]); });
    draw();
    var d = $('detail'); while (d.firstChild) d.removeChild(d.firstChild);
    d.appendChild(el('h3', null, a.id + '/'));
    d.appendChild(list('Open these files first', a.main_files.map(function (f) { return [f, null]; })));
    d.appendChild(list('Most used from elsewhere', a.key.map(function (k) { return [k.name, k.callers + ' callers, ' + k.tests + ' tests']; })));
    d.appendChild(list('It uses', a.uses.map(function (u) { return [u[0], u[1] + ' references']; })));
    d.appendChild(list('Used by', a.used_by.map(function (u) { return [u[0], u[1] + ' references']; })));
    if (a.tables.length) d.appendChild(list('Tables it touches', a.tables.map(function (t) { return [t, null]; })));
    var facts = [[num(a.functions) + ' functions', null]]; if (a.tested != null) facts.push([a.tested + '% called by a test', null]);
    if (a.langs.length) facts.push([a.langs.join(', '), null]); if (a.tooling) facts.push(['tooling, not product code', null]);
    d.appendChild(list('Size', facts));
  }
  var first = D.areas.filter(function (a) { return !a.tooling; }).sort(function (x, y) { return (y.used_by.length + y.uses.length) - (x.used_by.length + x.uses.length); })[0] || D.areas[0];
  if (first) select(first.id);
  window.addEventListener('resize', draw);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(draw);

  // ---- findings
  var names = { risk: 'Risk', warn: 'Care', note: 'Tidy' };
  D.findings.forEach(function (f) {
    var c = el('div', 'finding ' + f.level); c.appendChild(el('span', 'chip', names[f.level] || 'Note'));
    c.appendChild(el('h3', null, f.title)); c.appendChild(el('p', 'why', f.why)); c.appendChild(el('p', 'do', f.do));
    var wrap = el('div', 'items'), t = el('table');
    f.items.forEach(function (it) {
      var tr = el('tr'); tr.appendChild(el('td', 'l', it.label)); tr.appendChild(el('td', 'p', it.path ? it.path + ':' + it.line : ''));
      tr.appendChild(el('td', 'n', it.note)); var td = el('td', 'c');
      if (it.cmd) { var b = el('button', 'copy', 'Copy command'); b.type = 'button'; b.title = it.cmd;
        b.addEventListener('click', function () { try { navigator.clipboard.writeText(it.cmd).then(function () { b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy command'; }, 1400); }, function () { b.textContent = it.cmd; }); } catch (e) { b.textContent = it.cmd; } });
        td.appendChild(b); }
      tr.appendChild(td); t.appendChild(tr);
    });
    wrap.appendChild(t); c.appendChild(wrap); $('findings').appendChild(c);
  });
  if (!D.findings.length) $('findings').appendChild(el('p', 'why', 'Nothing stood out.'));
  $('foot').textContent = 'Generated by strata map on ' + D.generated + '. Everything here is inferred from the source without running it: calls made through names built at run time, ' +
    'framework wiring and generated code are not seen, so treat each finding as a lead to check, not a verdict.';
})();
</script>
</body>
</html>
"""
