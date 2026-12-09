"""Command line interface. ``strata --help`` lists everything."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

from . import __version__, structure
from .api import DEFAULT_DB, NotFound, Strata
from .query.cypher import CypherError


def _print(obj: Any) -> None:
    if isinstance(obj, str):
        print(obj)
    else:
        print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _plain(d: dict) -> dict:
    """Replace Node objects by their brief form so a result can be printed as JSON."""
    return {k: (v.brief() if hasattr(v, "brief") else v) for k, v in d.items()}


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="strata", description="Knowledge graph for code, docs and data - built for agents.")
    p.add_argument("--version", action="version", version=f"strata {__version__}")
    p.add_argument("--db", default=None, help=f"graph database file (default: $STRATA_DB or {DEFAULT_DB})")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("index", help="index sources: directories, files, git URLs, s3://..., postgresql://...")
    a.add_argument("uris", nargs="+")
    a.add_argument("--name", help="source name (single URI only)")
    a.add_argument("--no-history", action="store_true", help="skip git history mining")
    a.add_argument("--max-commits", type=int, default=2000)
    a.add_argument("--ref", help="git branch / tag to check out (remote URLs)")
    a.add_argument("--depth", type=int, help="shallow clone depth (remote URLs)")
    a.add_argument("--workers", type=int, help="parser processes (default: CPU count, max 8)")
    a.add_argument("--shard", choices=("auto", "on", "off"), default="auto",
                   help="parse and write runs of folders in parallel, one staging database each, then merge them "
                        "(auto: when at least 200 files need parsing; the graph is the same either way)")
    a.add_argument("--shard-files", type=int, metavar="N", help="most files in one shard (default: the files split about two shards per worker, at most 2000)")
    a.add_argument("--include", action="append", help="glob of paths to include (repeatable)")
    a.add_argument("--exclude", action="append", help="glob of paths to exclude (repeatable)")
    a.add_argument("--no-gitignore", action="store_true", help="index files even if git ignores them")
    a.add_argument("--no-samples", action="store_true", help="never store example values from data files")
    a.add_argument("--no-vectors", action="store_true", help="skip the embedding pass")
    a.add_argument("--embedder", help="vectors for semantic search: st:<sentence-transformers model>, module:function, or hash "
                                         "(lexical; none by default, as BM25 does as well)")
    a.add_argument("--sql-dialect", help="sqlglot dialect for .sql files (postgres, bigquery, snowflake, ...)")
    a.add_argument("--scip", help="SCIP index for this source: compiler-grade resolution (index.scip in the "
                                  "source root is detected automatically)")
    a.add_argument("-q", "--quiet", action="store_true")
    a.add_argument("--max-degraded", type=float, default=0.05, metavar="FRACTION",
                   help="exit with status 3 when more than this share of parsed files was indexed with a weaker "
                        "fallback grammar (default 0.05)")

    sub.add_parser("refresh", help="incrementally re-index all local sources")
    sub.add_parser("status", help="node / edge counts")
    sub.add_parser("overview", help="orientation summary of the graph")
    sub.add_parser("schema", help="node kinds, edge types, example queries")

    a = sub.add_parser("search", help="hybrid search")
    a.add_argument("query")
    a.add_argument("-k", "--kind", action="append")
    a.add_argument("-n", "--limit", type=int, default=10)
    a.add_argument("--path-prefix")

    a = sub.add_parser("show", help="details and source of one node (an AUTOSAR element: every property, in full)")
    a.add_argument("ref")
    a.add_argument("--no-code", action="store_true")
    a.add_argument("--json", action="store_true", help="the JSON record, also for AUTOSAR elements")

    for name, hlp in (("neighbors", "direct relationships of a node"), ("traverse", "multi-hop closure from a node")):
        a = sub.add_parser(name, help=hlp)
        a.add_argument("ref")
        a.add_argument("-t", "--type", action="append", help="edge type (repeatable)")
        a.add_argument("--dir", choices=["out", "in", "both"], default="both" if name == "neighbors" else "out")
        a.add_argument("--min-conf", type=float, default=0.0)
        a.add_argument("-n", "--limit", type=int, default=25 if name == "neighbors" else 60)
        a.add_argument("--json", action="store_true", help="full JSON instead of one line per result")
        if name == "traverse":
            a.add_argument("--depth", type=int, default=3)
            a.add_argument("-k", "--kind", action="append")

    a = sub.add_parser("callers", help="who calls a function / constructs a class, checked against the source text")
    a.add_argument("ref", help="name, Class.method, dotted name, or path/file.py:name")
    a.add_argument("--depth", type=int, default=1, help="2 = also the callers of the callers")
    a.add_argument("--no-tests", action="store_true")
    a.add_argument("--min-conf", type=float, default=0.0)
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("callees", help="what a function calls or constructs (callers in the other direction)")
    a.add_argument("ref", help="name, Class.method, dotted name, or path/file.py:name")
    a.add_argument("--depth", type=int, default=1, help="2 = also what those call")
    a.add_argument("--no-tests", action="store_true")
    a.add_argument("--min-conf", type=float, default=0.0)
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("refs", help="every occurrence of a name, each with the function it is inside (grep, attributed)")
    a.add_argument("name")
    a.add_argument("-n", "--limit", type=int, default=300)
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("where", help="which function / class a path:line is inside")
    a.add_argument("locations", nargs="+", metavar="path:line")
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("map", help="write an HTML page: where to start reading, how the parts fit, what to do first")
    a.add_argument("-o", "--out", default="strata-map.html")
    a.add_argument("--source", help="which indexed source (default: the first)")
    a.add_argument("--json", action="store_true", help="print the data instead of writing the page")

    a = sub.add_parser("users", help="functions whose SQL reads or writes a table, checked against the source text")
    a.add_argument("table")
    a.add_argument("--no-tests", action="store_true")
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("values", help="every value an AUTOSAR parameter or property takes across the ARXML model")
    a.add_argument("name", help="parameter or property name, e.g. ComBitSize, ComTransferProperty, PERIOD")
    a.add_argument("--value", help="only elements where it has this value")
    a.add_argument("--under", help="only under an AUTOSAR path (/Com/Com/ComConfig_0), a file or folder (com/performance/com.arxml), or both (file.arxml:/Com/Com)")
    a.add_argument("--limit", type=int, default=400)
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("connections", help="how a file is connected to other files - or how two files are connected")
    a.add_argument("file")
    a.add_argument("other", nargs="?", help="a second file: show the links between the two, or the chain that joins them")
    a.add_argument("--limit", type=int, default=12, help="evidence lines per connected file")
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("path", help="the call chain from one function to another (or any connection, with --all-edges)")
    a.add_argument("a")
    a.add_argument("b")
    a.add_argument("--depth", type=int, default=6)
    a.add_argument("-k", type=int, default=3)
    a.add_argument("-t", "--type", action="append", help="search these edge types instead of calls")
    a.add_argument("--all-edges", action="store_true", help="any relationship: imports, containment, docs, data")

    a = sub.add_parser("impact", help="blast radius of changing a node (a short summary; --full for every item)")
    a.add_argument("ref")
    a.add_argument("--depth", type=int, default=3)
    a.add_argument("--min-conf", type=float, default=0.5)
    a.add_argument("--top", type=int, default=10, help="items shown per section in the summary")
    a.add_argument("--full", action="store_true", help="every item of every section, as JSON (the long form)")
    a.add_argument("--json", action="store_true", help="same as --full")

    a = sub.add_parser("tests", help="the test files to run after changing something, nearest first (one per line)")
    a.add_argument("ref", nargs="+", help="one or more functions, classes or files")
    a.add_argument("--min-conf", type=float, default=0.5)
    a.add_argument("--json", action="store_true")

    a = sub.add_parser("context", help="token-budgeted context for a task")
    a.add_argument("task")
    a.add_argument("--budget", type=int, default=6000)
    a.add_argument("--seed", action="append")
    a.add_argument("--tests", action="store_true")

    a = sub.add_parser("locate", help="rank the files most relevant to an issue or task description")
    a.add_argument("query")
    a.add_argument("-n", "--limit", type=int, default=10)
    a.add_argument("--mode", choices=["bm25", "hybrid", "graph"], default="graph")
    a.add_argument("--tests", action="store_true")

    a = sub.add_parser("architecture", help="components of the code base and their dependencies")
    a.add_argument("-n", "--top", type=int, default=12)
    a.add_argument("--json", action="store_true", help="the full record instead of the text map")

    a = sub.add_parser("eval", help="commit-replay localisation benchmark over the indexed git history")
    a.add_argument("--source")
    a.add_argument("--limit", type=int, default=400)

    a = sub.add_parser("query", help="run a Cypher-subset query")
    a.add_argument("cypher")
    a.add_argument("--min-conf", type=float, default=0.0)
    a.add_argument("-n", "--limit", type=int, default=50)

    a = sub.add_parser("serve", help="run the MCP server on stdio")
    a.add_argument("--read-only", action="store_true")

    a = sub.add_parser("mcp-config", help="print the MCP config entry for your agent")

    a = sub.add_parser("export", help="export the graph")
    a.add_argument("--format", choices=["jsonl", "neo4j-csv", "graphml"], default="jsonl")
    a.add_argument("-o", "--out", required=True)

    a = sub.add_parser("remove", help="remove a source from the graph")
    a.add_argument("source")

    # `--db` is also accepted after the command (`strata serve --db PATH`), the form that
    # `mcp-config` prints. SUPPRESS keeps a value that was given before the command.
    for sp in sub.choices.values():
        sp.add_argument("--db", default=argparse.SUPPRESS, help="graph database file (same as --db before the command)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    db = args.db or DEFAULT_DB
    if args.cmd == "serve":
        from .mcp_server import main as serve

        serve(db, args.read_only)
        return 0
    if args.cmd == "mcp-config":
        _print({"mcpServers": {"strata": {"command": "strata", "args": ["serve", "--db", os.path.abspath(db)]}}})
        print("\n# Claude Code:  claude mcp add strata -- strata serve --db " + os.path.abspath(db), file=sys.stderr)
        return 0
    if args.cmd != "index" and not os.path.exists(db):
        print(f"no graph at {db}. Run: strata index <path-or-url>", file=sys.stderr)
        return 2
    kg = Strata(db)
    try:
        if args.cmd == "index":
            log = (lambda m: None) if args.quiet else (lambda m: print(m, file=sys.stderr))
            options = {k: v for k, v in (("no_samples", args.no_samples), ("no_vectors", args.no_vectors),
                                         ("embedder", args.embedder), ("sql_dialect", args.sql_dialect),
                                         ("shard", args.shard), ("shard_files", args.shard_files)) if v}  # fmt: skip
            t0 = time.time()
            reps = kg.index(*args.uris, log=log, workers=args.workers, options=options,
                            name=args.name if len(args.uris) == 1 else None, history=not args.no_history,
                            max_commits=args.max_commits, ref=args.ref, depth=args.depth, include=args.include,
                            exclude=args.exclude, gitignore=not args.no_gitignore,
                            **({"scip": args.scip} if args.scip else {}))  # fmt: skip
            _ = kg.graph  # build and save the graph snapshot now, so the first query does not pay for it
            st = kg.stats()
            worst = 0.0
            for r in reps:
                deg = r.get("degraded", 0)
                print(f"{r['source']}: {r['indexed']} indexed, {r['unchanged']} unchanged, {r['removed']} removed, "
                      f"{r['errors']} with errors, {deg} on a fallback grammar"
                      + (f", {r['history']} commits" if r.get("history") else ""))  # fmt: skip
                if deg:
                    by = ", ".join(f"{n} {lang}" for lang, n in sorted(r.get("degraded_by", {}).items()))
                    print(f"WARNING: {deg} files ({by}) were indexed with a weaker fallback because the installed "
                          f"grammar pack is too old for Strata's queries; their edges are incomplete. "
                          f"Upgrade: pip install -U 'tree-sitter-language-pack>=1.23.1'", file=sys.stderr)
                    worst = max(worst, deg / max(r["indexed"], 1))
            print(f"graph: {st['nodes']:,} nodes, {st['edges']:,} edges  ({time.time() - t0:.1f}s)  -> {db}")
            if worst > args.max_degraded:
                print(f"error: {worst:.0%} of the files parsed in this run used a fallback grammar "
                      f"(limit {args.max_degraded:.0%}, set with --max-degraded)", file=sys.stderr)
                return 3
        elif args.cmd == "refresh":
            _print([{k: v for k, v in r.items() if k != "finalize"} for r in kg.refresh()])
        elif args.cmd == "status":
            _print(kg.stats())
        elif args.cmd == "overview":
            _print(kg.overview())
        elif args.cmd == "schema":
            _print(kg.schema())
        elif args.cmd == "search":
            for h in kg.search(args.query, args.kind, args.limit, path_prefix=args.path_prefix):
                print(f"{h['score']:.3f}  {h['kind']:<9} {h.get('qname') or h['name']}  [{h.get('loc', '')}]")
                if h.get("snippet"):
                    print(f"         {h['snippet'][:150]}")
        elif args.cmd == "show":
            n = kg.resolve(args.ref)
            if n.lang == "arxml" and not getattr(args, "json", False):
                print(structure.render_ar(kg, n))
            else:
                _print(kg.node(args.ref, code=not args.no_code))
        elif args.cmd == "neighbors":
            res = kg.neighbors(args.ref, args.type, args.dir, args.limit, args.min_conf)
            _print(res) if args.json else print(structure.render_neighbors(res, kg))
        elif args.cmd == "traverse":
            res = kg.traverse(args.ref, args.type, args.dir, args.depth, args.min_conf, args.kind, args.limit)
            _print(res) if args.json else print(structure.render_traverse(res))
        elif args.cmd == "callers":
            res = kg.callers(args.ref, args.depth, args.min_conf, tests=not args.no_tests)
            _print(_plain(res)) if args.json else print(structure.render_callers(res))
        elif args.cmd == "callees":
            res = kg.callees(args.ref, args.depth, args.min_conf, tests=not args.no_tests)
            _print(_plain(res)) if args.json else print(structure.render_callees(res))
        elif args.cmd == "refs":
            res = kg.refs(args.name, args.limit)
            _print(res) if args.json else print(structure.render_refs(res))
        elif args.cmd == "where":
            res = kg.where(*args.locations)
            _print(res) if args.json else print(structure.render_where(res))
        elif args.cmd == "map":
            from .viz import render_map

            data = kg.code_map(args.source)
            if args.json:
                _print(data)
            else:
                with open(args.out, "w", encoding="utf-8") as f:
                    f.write(render_map(data))
                print(f"{args.out}: {len(data['steps'])} steps to start with, {len(data['areas'])} areas, "
                      f"{len(data['findings'])} findings. Open it in a browser.")
        elif args.cmd == "values":
            res = structure.ar_values(kg, args.name, args.value, args.under, args.limit)
            _print(res) if args.json else print(structure.render_ar_values(res))
        elif args.cmd == "connections":
            res = kg.connections(args.file, args.other, limit=args.limit)
            _print(_plain(res)) if args.json else print(structure.render_connections(res))
        elif args.cmd == "users":
            res = kg.table_users(args.table, tests=not args.no_tests)
            _print(_plain(res)) if args.json else print(structure.render_table_users(res))
        elif args.cmd == "path":
            _print(kg.paths(args.a, args.b, args.type, args.depth, args.k, all_edges=args.all_edges))
        elif args.cmd == "impact":
            if args.full or args.json:
                _print(kg.impact(args.ref, args.depth, args.min_conf))
            else:
                print(structure.render_impact(kg.impact(args.ref, args.depth, args.min_conf, limit=100_000), top=args.top))
        elif args.cmd == "tests":
            d = structure.tests_for(kg, args.ref, args.min_conf)
            if args.json:
                _print(d)
            else:
                print(structure.render_tests(d))
        elif args.cmd == "context":
            print(kg.context(args.task, args.budget, args.seed, include_tests=args.tests)["text"])
        elif args.cmd == "locate":
            for r in kg.locate(args.query, args.limit, mode=args.mode, include_tests=args.tests):
                syms = ", ".join(x["name"] for x in r["symbols"][:3])
                print(f"{r['score']:.3f}  {r['path']}" + (f"   ({syms})" if syms else ""))
        elif args.cmd == "architecture":
            res = kg.architecture(args.top)
            _print(res) if args.json else print(structure.render_architecture(res))
        elif args.cmd == "eval":
            from .evals import localization_eval

            _print(localization_eval(kg, args.source, limit=args.limit))
        elif args.cmd == "query":
            res = kg.query(args.cypher, args.limit, args.min_conf)
            print("\t".join(res["columns"]))
            for row in res["rows"]:
                print("\t".join(json.dumps(v, ensure_ascii=False, default=str) if not isinstance(v, str) else v for v in row))
            print(f"-- {res['row_count']} rows, {res['stats']['ms']} ms" + (", truncated" if res["truncated"] else ""),
                  file=sys.stderr)  # fmt: skip
        elif args.cmd == "export":
            from . import export

            fn = {"jsonl": export.export_jsonl, "neo4j-csv": export.export_neo4j_csv, "graphml": export.export_graphml}
            _print(fn[args.format](kg.store, args.out))
        elif args.cmd == "remove":
            ok = kg.store.remove_source(args.source)
            if ok:
                from .pipeline import Indexer

                Indexer(kg.store).finalize(force=True)
            print("removed" if ok else f"no source named {args.source!r}")
    except NotFound as exc:
        print(f"not found: {exc}")  # on stdout: for the caller this is the answer, and it names what to try next
        return 1
    except (CypherError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        kg.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
