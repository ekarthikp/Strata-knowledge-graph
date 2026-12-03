"""Model Context Protocol server (stdio transport).

Any MCP-capable agent (Claude Code, Claude Desktop, Cursor, Codex CLI, Gemini
CLI, VS Code agents ...) can mount the graph with one config entry::

    {"mcpServers": {"strata": {"command": "strata", "args": ["serve", "--db", "/abs/path/.strata/graph.db"]}}}

The protocol layer is implemented directly (JSON-RPC 2.0, newline-delimited)
so the server has no dependencies beyond Strata itself. Tool results are
compact JSON (or Markdown for ``kg_context``) and are size-capped, because the
reader is a model with a context window.
"""
from __future__ import annotations

import json
import sys
import traceback
from typing import Any, Callable

from . import __version__, structure
from .api import NotFound, Strata
from .query.cypher import CypherError

PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]
MAX_RESULT_CHARS = 60_000

INSTRUCTIONS = """Strata is a knowledge graph of this project's code, documentation, data and git history.
Use it instead of grepping and opening files one by one.

Structure questions have one-call answers, one short line per result. Each ends with a text check: the grep for
that name has already been run over the indexed files and every matching line is accounted for in the answer
(calls, imports, uses as a value, look-alikes), so a second grep can only return the same lines:
  who calls X / callers of callers  -> kg_callers        where is name N used, and inside which function -> kg_refs
  what does X call                   -> kg_callees
  which function is at file:line    -> kg_where          which functions touch table T                  -> kg_table_users
  how is file A connected to others, or to file B (calls, includes, declarations, tables, ports) -> kg_connections
  AUTOSAR: one element with every property -> kg_node with its path; every value of a parameter -> kg_values

Typical flow otherwise: kg_overview (and kg_architecture) once to orient -> kg_locate for an issue or kg_search for a
name -> kg_context for a task-sized bundle of the relevant source -> kg_traverse / kg_paths / kg_impact for structure ->
kg_query (Cypher subset; see kg_schema) for anything else.

Nodes are referenced by uid, qualified name (pkg.mod.Class.method), dotted suffix (Class.method), bare name,
file path, or path/file.py:name. Every node has path:line so you can open the exact span. Edges that come from analysis carry a
confidence in [0,1]: 1.0 = stated in the source or resolved through imports and scopes; 0.7-0.95 = resolved
through inferred types or naming conventions; below 0.6 = name-only or heuristic link. Pass min_conf to
restrict to solid edges. Call kg_refresh after editing files."""


def _s(desc: str, **kw: Any) -> dict:
    return {"type": "string", "description": desc, **kw}


def _i(desc: str, default: int) -> dict:
    return {"type": "integer", "description": f"{desc} (default {default})"}


def _n(desc: str, default: float) -> dict:
    return {"type": "number", "description": f"{desc} (default {default})"}


def _arr(desc: str) -> dict:
    return {"type": "array", "items": {"type": "string"}, "description": desc}


_KINDS = "Node kinds or groups to keep, e.g. function, method, class, table, chunk, symbol, callable, doc, data, test"
_TYPES = "Edge types to follow, e.g. CALLS, INHERITS, READS, WRITES, DERIVES_FROM, MENTIONS. Default: all semantic edges"
_DIR = {"type": "string", "enum": ["out", "in", "both"]}

TOOLS: list[dict[str, Any]] = [
    {"name": "kg_overview",
     "description": "Orient yourself: sources, size, languages, main areas, most central symbols, entry points, "
                    "tables and documents. Call once at the start of a session.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "kg_schema",
     "description": "Node kinds, edge types and their direction, queryable properties and example kg_query patterns.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "kg_search",
     "description": "Find nodes by exact name, identifier or natural-language description (hybrid: symbol lookup + "
                    "BM25 + vectors, ranked with graph importance). Returns uid, kind, location and a snippet.",
     "inputSchema": {"type": "object", "required": ["query"], "properties": {
         "query": _s("Identifier (url_for, Flask.run), path, or free text ('where are sessions signed')"),
         "kinds": _arr(_KINDS), "limit": _i("Max results", 10),
         "path_prefix": _s("Only nodes under this path"), "source": _s("Only this source / repo name")}}},
    {"name": "kg_node",
     "description": "Everything about one node: location, signature, docstring, source code (or text / schema), "
                    "containers and its relationships grouped by type. For an AUTOSAR element (ref = its path, e.g. "
                    "/Com/Com/ComConfig_0/SIGNAL_A, or file.arxml:/path) a text view of every property and parameter "
                    "value, what refers to it, what it contains and the C code it is linked to.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("uid, qualified name, Class.method, bare name or file path"),
         "code": {"type": "boolean", "description": "Include source / text body (default true)"},
         "relations": _i("Relations listed per group; 0 to omit", 8),
         "json": {"type": "boolean", "description": "The JSON record even for an AUTOSAR element"}}}},
    {"name": "kg_tests",
     "description": "The test files to run after changing one or more functions, classes or files, nearest first, "
                    "including tests that reach the code through helpers, fixtures and test base classes.",
     "inputSchema": {"type": "object", "properties": {
         "ref": _s("One symbol or file"), "refs": {"type": "array", "items": {"type": "string"},
                                                    "description": "Several symbols or files"},
         "min_conf": _n("Minimum edge confidence", 0.5)}}},
    {"name": "kg_values",
     "description": "AUTOSAR: every value a configuration parameter or element property takes across all indexed "
                    "ARXML, grouped by value, each with the element that has it (path) and file:line. Examples: "
                    "ComBitSize, ComTransferProperty, CanIfTxPduCanId, PERIOD, CATEGORY. Filter with value and under.",
     "inputSchema": {"type": "object", "required": ["name"], "properties": {
         "name": _s("Parameter or property name"), "value": _s("Only elements where it has this value"),
         "under": _s("Only under an AUTOSAR path (/Com/Com/ComConfig_0), a file or folder of the repository, or file.arxml:/path"), "limit": _i("Max rows", 400)}}},
    {"name": "kg_callees",
     "description": "What a function or method calls (or constructs): one line per callee as `path:line  Class.function` "
                    "with the lines it is called from, then the calls into outside code (stdlib, packages) by name. "
                    "depth=2 adds what those call. Calls on values whose type is unknown are not linked.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("Function name, Class.method, dotted name (pkg.mod.func) or path/file.py:func"),
         "depth": _i("1 = direct callees, 2 = and what they call", 1),
         "include_tests": {"type": "boolean", "description": "Include callees in test files (default true)"},
         "min_conf": _n("Minimum edge confidence", 0.0)}}},
    {"name": "kg_callers",
     "description": "Who calls a function or method (or constructs a class): one line per caller as "
                    "`path:lines  Enclosing.function`, with every line it calls from. depth=2 adds the callers of those "
                    "callers. The result ends with a text check that is the grep for that name, already run and sorted: "
                    "every line containing the word is accounted for as a call inside a listed caller, a call the "
                    "graph did not link (listed), an import, a use as a value (listed - where an indirect call would "
                    "start) or a look-alike (keyword, attribute, string, comment). Grepping the name afterwards "
                    "returns those same lines, so read the check instead.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("Function name, Class.method, dotted name (pkg.mod.func) or path/file.py:func"),
         "depth": _i("1 = direct callers, 2 = and their callers", 1),
         "include_tests": {"type": "boolean", "description": "Count callers in test files (default true)"},
         "min_conf": _n("Minimum edge confidence", 0.0)}}},
    {"name": "kg_refs",
     "description": "Every textual occurrence of an identifier (like grep -w), each already attributed: "
                    "`path:line  Enclosing.function  [call -> target | import | definition | mention]  | source line`. "
                    "Use instead of grep followed by reading files to find which function each hit is in.",
     "inputSchema": {"type": "object", "required": ["name"], "properties": {
         "name": _s("Identifier, exactly as written in the code"), "limit": _i("Max occurrences", 300)}}},
    {"name": "kg_where",
     "description": "Which function / method / class is at a path:line. Give several locations at once.",
     "inputSchema": {"type": "object", "required": ["locations"], "properties": {
         "locations": {"type": "array", "items": {"type": "string"}, "description": "e.g. ['src/a.py:120', 'tests/test_a.py:44']"}}}},
    {"name": "kg_table_users",
     "description": "Functions whose SQL reads or writes a database table: `path:line  Function  [read|write]`, followed "
                    "by a text check listing any other place that mentions the table (SQL built at run time, migrations).",
     "inputSchema": {"type": "object", "required": ["table"], "properties": {
         "table": _s("Table name"),
         "include_tests": {"type": "boolean", "description": "Include test files (default true)"}}}},
    {"name": "kg_connections",
     "description": "How files are connected. One file: the files it uses and the files that use it, each with the "
                    "evidence (`path:line  f calls g`, includes, declarations, shared tables, AUTOSAR ports). Two "
                    "files: the links in both directions, or - when there is none - the shortest chain of files "
                    "that joins them, and what both depend on.",
     "inputSchema": {"type": "object", "required": ["file"], "properties": {
         "file": _s("File path (or a symbol: its file is used)"),
         "other": _s("Optional second file"),
         "limit": _i("Evidence lines per connected file", 12)}}},
    {"name": "kg_neighbors",
     "description": "Direct relationships of a node, grouped as '<TYPE> out' / '<TYPE> in' with totals. "
                    "Use for callers ('CALLS in'), callees ('CALLS out'), subclasses ('INHERITS in'), readers of a table.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("Node reference"), "types": _arr(_TYPES), "direction": _DIR,
         "limit": _i("Max per group", 25), "min_conf": _n("Minimum edge confidence", 0.0)}}},
    {"name": "kg_traverse",
     "description": "Multi-hop closure from a node (BFS up to `depth`). Each result includes the path that reached "
                    "it. direction=out follows edges forward (what does X depend on / call transitively); "
                    "direction=in follows them backward (what leads to X).",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("Start node"), "types": _arr(_TYPES), "direction": _DIR, "depth": _i("Max hops, 1-12", 3),
         "kinds": _arr(_KINDS), "min_conf": _n("Minimum edge confidence", 0.0), "limit": _i("Max results", 60)}}},
    {"name": "kg_paths",
     "description": "How are two things connected? By default the k shortest call chains from one function to "
                    "another (calls, plus dispatch from a base method to the method that overrides it), trying the "
                    "reverse order when there is none. Pass types, or all_edges=true, to search other relationships "
                    "(imports, containment, docs, data, tests) instead.",
     "inputSchema": {"type": "object", "required": ["from", "to"], "properties": {
         "from": _s("Start node reference"), "to": _s("End node reference"), "types": _arr(_TYPES),
         "all_edges": {"type": "boolean", "description": "Search every relationship, not only calls"},
         "max_depth": _i("Max hops", 6), "k": _i("Number of paths", 3), "direction": _DIR}}},
    {"name": "kg_impact",
     "description": "Blast radius of changing a node: direct and transitive dependents with the dependency chain, "
                    "tests to run, docs that mention it, affected files, downstream tables, and files that "
                    "historically change together with it. Returns a short summary (counts, nearest items per "
                    "section); pass full=true for every item. Use before editing or refactoring.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {
         "ref": _s("Symbol, file, table or column"), "depth": _i("Max dependency hops", 3),
         "min_conf": _n("Minimum path confidence", 0.5), "top": _i("Items per section in the summary", 10),
         "full": {"type": "boolean", "description": "Every item of every section as JSON instead of the summary"},
         "limit": _i("Max items per section with full=true", 40)}}},
    {"name": "kg_context",
     "description": "Best single call for 'I need to work on X': returns relevance-ranked source code, signatures, "
                    "doc passages and the edges between them, packed into a token budget (Markdown).",
     "inputSchema": {"type": "object", "required": ["task"], "properties": {
         "task": _s("What you are trying to do or understand"),
         "budget_tokens": _i("Approximate token budget", 6000),
         "seeds": _arr("Node references that must anchor the context"), "kinds": _arr(_KINDS),
         "include_tests": {"type": "boolean", "description": "Include test code (default false)"}}}},
    {"name": "kg_locate",
     "description": "Given an issue, bug report or task description, rank the files most likely to need attention, "
                    "with the symbols inside each. Search hits seed a personalised PageRank over the typed graph, "
                    "so files that are structurally tied to the matches are found even when they share no words "
                    "with the description.",
     "inputSchema": {"type": "object", "required": ["query"], "properties": {
         "query": _s("Issue text or task description"), "limit": _i("Max files", 10),
         "include_tests": {"type": "boolean", "description": "Rank test files too (default false)"}}}},
    {"name": "kg_architecture",
     "description": "The code base as components: files grouped by how they actually depend on each other, each "
                    "with its directory, distinctive vocabulary, key symbols, main files, and which components it "
                    "depends on / is used by. Use for 'how is this system organised' questions.",
     "inputSchema": {"type": "object", "properties": {"top": _i("Max components", 20)}}},
    {"name": "kg_query",
     "description": "Run a read-only Cypher-subset query for anything the other tools do not cover. Supports "
                    "MATCH with labels, property maps, typed/directed/variable-length relationships (*1..5), path "
                    "variables, WHERE (AND/OR/NOT, =, <>, <, >, =~, IN, STARTS WITH, ENDS WITH, CONTAINS, IS NULL), "
                    "RETURN with DISTINCT, count/collect/min/max/sum/avg, ORDER BY, SKIP, LIMIT. See kg_schema.",
     "inputSchema": {"type": "object", "required": ["cypher"], "properties": {
         "cypher": _s('e.g. MATCH (t:test)-[:TESTS]->(f {name:"parse"}) RETURN t.qname, t.path LIMIT 20'),
         "limit": _i("Default row limit when the query has no LIMIT", 50),
         "min_conf": _n("Ignore edges below this confidence", 0.0)}}},
    {"name": "kg_refresh",
     "description": "Incrementally re-index the local sources (only changed files are re-parsed). Call after edits.",
     "inputSchema": {"type": "object", "properties": {}}},
]  # fmt: skip
for _t in TOOLS:
    _t["annotations"] = {"readOnlyHint": _t["name"] != "kg_refresh", "openWorldHint": False}


class Server:
    def __init__(self, db: str | None = None, read_only: bool = False):
        self.kg = Strata(db, read_only=read_only)
        self.read_only = read_only
        a = self.kg
        self.handlers: dict[str, Callable[[dict], Any]] = {
            "kg_overview": lambda p: a.overview(),
            "kg_schema": lambda p: a.schema(),
            "kg_search": lambda p: a.search(p["query"], p.get("kinds"), int(p.get("limit", 10)), p.get("source"),
                                            p.get("path_prefix")),
            "kg_node": lambda p: (structure.render_ar(a, a.resolve(p["ref"]))
                                  if a.resolve(p["ref"]).lang == "arxml" and not p.get("json") else
                                  a.node(p["ref"], code=p.get("code", True), relations=int(p.get("relations", 8)))),
            "kg_values": lambda p: structure.render_ar_values(structure.ar_values(
                a, p["name"], p.get("value"), p.get("under"), int(p.get("limit", 400)))),
            "kg_callers": lambda p: structure.render_callers(a.callers(
                p["ref"], int(p.get("depth", 1)), float(p.get("min_conf", 0.0)), tests=bool(p.get("include_tests", True)))),
            "kg_callees": lambda p: structure.render_callees(a.callees(
                p["ref"], int(p.get("depth", 1)), float(p.get("min_conf", 0.0)), tests=bool(p.get("include_tests", True)))),
            "kg_refs": lambda p: structure.render_refs(a.refs(p["name"], int(p.get("limit", 300)))),
            "kg_where": lambda p: structure.render_where(a.where(*p["locations"])),
            "kg_table_users": lambda p: structure.render_table_users(
                a.table_users(p["table"], tests=bool(p.get("include_tests", True)))),
            "kg_connections": lambda p: structure.render_connections(
                a.connections(p["file"], p.get("other"), int(p.get("limit", 12)))),
            "kg_neighbors": lambda p: a.neighbors(p["ref"], p.get("types"), p.get("direction", "both"),
                                                  int(p.get("limit", 25)), float(p.get("min_conf", 0.0))),
            "kg_traverse": lambda p: a.traverse(p["ref"], p.get("types"), p.get("direction", "out"),
                                                int(p.get("depth", 3)), float(p.get("min_conf", 0.0)), p.get("kinds"),
                                                int(p.get("limit", 60))),
            "kg_paths": lambda p: a.paths(p["from"], p["to"], p.get("types"), int(p.get("max_depth", 6)),
                                          int(p.get("k", 3)), p.get("direction", "both"),
                                          all_edges=bool(p.get("all_edges"))),
            "kg_impact": lambda p: (a.impact(p["ref"], int(p.get("depth", 3)), float(p.get("min_conf", 0.5)),
                                             int(p.get("limit", 40))) if p.get("full") else
                                    structure.render_impact(a.impact(p["ref"], int(p.get("depth", 3)),
                                                                     float(p.get("min_conf", 0.5)), 100_000),
                                                            top=int(p.get("top", 10)))),
            "kg_tests": lambda p: structure.render_tests(structure.tests_for(a, p["refs"] if isinstance(p.get("refs"), list)
                                                                             else [p["ref"]], float(p.get("min_conf", 0.5)))),
            "kg_context": lambda p: a.context(p["task"], int(p.get("budget_tokens", 6000)), p.get("seeds"),
                                              p.get("kinds"), bool(p.get("include_tests", False)))["text"],
            "kg_query": lambda p: a.query(p["cypher"], int(p.get("limit", 50)), float(p.get("min_conf", 0.0))),
            "kg_locate": lambda p: a.locate(p["query"], int(p.get("limit", 10)), include_tests=bool(p.get("include_tests", False))),
            "kg_architecture": lambda p: structure.render_architecture(a.architecture(int(p.get("top", 20)))),
            "kg_refresh": lambda p: self._refresh(),
        }  # fmt: skip

    def _refresh(self) -> Any:
        if self.read_only:
            return {"error": "server was started with --read-only"}
        reps = self.kg.refresh()
        return [{k: v for k, v in r.items() if k != "finalize"} for r in reps]

    def tools(self) -> list[dict]:
        return [t for t in TOOLS if not (self.read_only and t["name"] == "kg_refresh")]

    def call(self, name: str, args: dict) -> tuple[str, bool]:
        h = self.handlers.get(name)
        if h is None:
            return f"unknown tool {name!r}", True
        try:
            res = h(args or {})
        except (NotFound, CypherError, KeyError, ValueError) as exc:
            msg = f"missing argument {exc}" if isinstance(exc, KeyError) else str(exc)
            return f"{type(exc).__name__}: {msg}", True
        except Exception as exc:  # never take the server down
            print(traceback.format_exc(), file=sys.stderr)
            return f"internal error: {type(exc).__name__}: {exc}", True
        text = res if isinstance(res, str) else json.dumps(res, separators=(",", ":"), ensure_ascii=False, default=str)
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + f"\n... [truncated {len(text) - MAX_RESULT_CHARS} chars; narrow the request]"
        return text, False

    def handle(self, msg: dict) -> dict | None:
        mid = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        if method is None:
            return None  # a response to something we never asked
        if method == "initialize":
            want = params.get("protocolVersion")
            ver = want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            result: Any = {"protocolVersion": ver, "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": {"name": "strata", "version": __version__}, "instructions": INSTRUCTIONS}  # fmt: skip
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            text, is_err = self.call(params.get("name", ""), params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": is_err}
        elif method in ("resources/list", "resources/templates/list", "prompts/list"):
            key = {"resources/list": "resources", "resources/templates/list": "resourceTemplates", "prompts/list": "prompts"}[method]
            result = {key: []}
        elif mid is None:
            return None  # notification
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        if mid is None:
            return None
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve(self, stdin=None, stdout=None) -> None:
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                resp: Any = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            else:
                if isinstance(msg, list):
                    resp = [r for r in (self.handle(m) for m in msg) if r is not None] or None
                else:
                    resp = self.handle(msg)
            if resp is not None:
                stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
                stdout.flush()


def main(db: str | None = None, read_only: bool = False) -> None:
    Server(db, read_only).serve()
