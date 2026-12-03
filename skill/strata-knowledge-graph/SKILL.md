---
name: "strata-knowledge-graph"
description: "Build and query a Strata knowledge graph of a codebase, its docs, data and git history. Use when exploring unfamiliar code, tracing callers or dependencies, checking the impact of a change, or linking code to tables and docs."
---

# Strata knowledge graph

Strata indexes code, documentation, data files and git history into one typed graph and answers multi-hop questions over it. Query the graph instead of grepping and opening files one by one: it is faster, costs fewer tokens, and sees relationships that text search cannot (inherited methods, dynamic dispatch, SQL inside strings, doc mentions, lineage).

Use it when the task involves any of these:

- understanding how an unfamiliar codebase is organised
- finding where something is defined, called, tested or documented
- tracing a call chain or a dependency across files or repositories
- judging what a change will break before making it
- connecting code to the tables, columns or files it reads and writes
- gathering the right source for a task under a token budget

Skip it for a single known file, or a repository of a handful of files.

## 1. Make sure Strata is available

Run `strata --version`.

If the command is missing, install it from GitHub (Strata is not on PyPI):

```bash
pip install "strata-kg[all] @ git+https://github.com/ekarthikp/Strata-knowledge-graph.git"
```

Add `--break-system-packages` only if pip demands it. If the install fails (no network access to GitHub, or the repository is private and git has no credentials), look for a local `strata/` checkout or `strata.zip` and install that with `pip install "<path>[all]"`; if there is none, tell the user what failed and ask how they want to proceed. Do not substitute another tool silently.

`[all]` pulls in the parsers for other languages, PDF, Word, Excel, Parquet, SQL, object stores and databases. A core-only install still works; each skipped file reports which package it needed.

## 2. Build or refresh the graph

The graph lives in one file, by default `.strata/graph.db` in the current directory. Pass `--db <file>` before the subcommand to use another, or set `STRATA_DB`.

```bash
strata index .                                  # the project you are in
strata index . https://github.com/org/lib.git   # several sources share one graph
strata index s3://bucket/warehouse              # lake tables: Delta, Iceberg, partitioned Parquet
strata index postgresql://ro_user@host/db       # schema, foreign keys, view lineage
strata refresh                                  # incremental; run after editing files
```

Rules:

- If `.strata/graph.db` already exists, run `strata refresh` rather than indexing from scratch. Unchanged files are skipped.
- **Run `strata refresh` after you edit files** and before you rely on the graph again. A stale graph gives confident wrong answers.
- Indexing a dependency alongside the project turns calls into that library from external references into real edges. Offer this when the question crosses a library boundary.
- **Exact edges:** if the repository has a SCIP index (`index.scip` at its root, or pass `--scip <file>`), Strata uses the compiler's resolution for every reference. Offer to generate one when precision matters, for example `npx @sourcegraph/scip-typescript index` or `npx @sourcegraph/scip-python index . --project-name <name>`.
- Useful flags: `--max-degraded 0.05` (exit 3 when more files than that fell back to a weaker parser; the count is in `strata status`), `--no-history` (skip git mining), `--exclude 'vendor/*'`, `--no-gitignore` (include files git ignores, such as local data), `--no-samples` (store no example values from data files; use it when data may be sensitive), `--sql-dialect postgres`.
- Database URLs may contain a password. Never echo one back to the user; Strata masks it in the graph.
- Report indexing errors to the user briefly. One file failing does not stop the run.

## 3. Work through the graph

Follow this order. Stop as soon as you have what the task needs.

| Step | Command | Purpose |
|---|---|---|
| Show a person | `strata map -o map.html` | one HTML page: where to start reading, how the directories depend on each other, what to do first. Offer it when the user is new to the code base or asks where to begin. |
| Orient | `strata overview` | sources, languages, main areas, most central symbols, entry points, tables, documents. Once per session. |
| Find | `strata search "<name or description>"` | exact identifiers and natural-language descriptions both work |
| Locate | `strata locate "<issue or task text>"` | rank the files and symbols most likely to need attention |
| Map | `strata architecture` | components recovered from real dependencies, as a short text map: main files, key symbols, what each uses (`--json` for every number) |
| Gather | `strata context "<task>" --budget 4000` | ranked source code, signatures and doc passages for a task, with the edges between them |
| Inspect | `strata show <ref>` | location, signature, docstring, source, relations |
| Who calls it | `strata callers <ref>` (`--depth 2` for callers of callers) | one line per caller, `path:lines  Enclosing.function`, then a text check: the grep for that name, already run, with every matching line accounted for (calls inside the listed callers, calls the graph did not link, imports, uses as a value, look-alikes). Read the check instead of grepping the name again: a grep returns exactly those lines. Only the lines it lists under "NOT linked" or "uses as a value" can hold something the caller list does not. |
| What it calls | `strata callees <ref>` (`--depth 2` for what those call) | one line per function it calls in the code base, `path:line  Class.function` with the line of the call, then the calls into outside code by name |
| Where is a name used | `strata refs <name>` (also `Class.ATTR`) | every occurrence, already attributed to its function and labelled call / import / definition / mention. Use it instead of grep plus reading files to see what each hit is inside. |
| What is at a line | `strata where path/file.py:120 other.py:44` | the function or class each location is inside |
| Who touches a table | `strata users <table>` | functions whose SQL reads or writes it, then any other code that mentions it |
| How files are connected | `strata connections <file>` / `strata connections <file> <other>` | one file: the files it uses and the files that use it, with the line behind each link (calls, includes, a header declaring a function, shared tables, AUTOSAR ports). Two files: the links in both directions, or the shortest chain of files that joins them, and what both depend on |
| Other relations | `strata neighbors <ref> -t INHERITS --dir in` | any edge type, one line per neighbour; `--json` for the full records |
| Multi-hop | `strata traverse <ref> -t CALLS --depth 4 --dir out` | closure by depth |
| Connect | `strata path <a> <b>` | between two functions: the call chains, each hop a call in the source, through overrides in both directions (`--all-edges` for any edge). Otherwise how two things relate, across code, docs and data |
| Which tests to run | `strata tests <ref> [<ref> ...]` | every test file that reaches the code, nearest first, including through test helpers, fixtures and base classes. Use it instead of guessing from file names |
| Before editing | `strata impact <ref> --depth 3` | a summary: counts, the nearest dependents with their chain, tests to run, docs to review, files that change together. `--full` lists everything, `--json` gives the records |
| Anything else | `strata query '<cypher>'` | pattern queries, see below |

A `<ref>` can be a uid (`shop:src/shop/api.py::OrderService.handle`), a qualified name (`shop.api.OrderService.handle`), a dotted suffix (`OrderService.handle`), a bare name, a file path, or `src/shop/api.py:OrderService.handle`. A miss answers with "did you mean" candidates. If a bare name is ambiguous, the result lists `other_matches`; pick the right one and use its uid.

Filters: `-k function -k class` restricts kinds on `search` and `traverse`; `-t` restricts edge types; `-n` caps results. On `path`, `-k` is the number of paths.

Always run `strata impact` before refactoring or changing a signature, and run the tests it lists under `tests_to_run`.

## 4. Read confidence correctly

Every edge carries a confidence and an origin. Treat them as evidence, not decoration.

| Confidence | Meaning | How to use it |
|---|---|---|
| 1.0 | stated in the source, resolved through imports and scopes, or from a compiler (SCIP) index | rely on it |
| 0.7 – 0.95 | import binding, same file, own class, inferred receiver type | rely on it; measured 0.92 – 1.00 precise against compiler output |
| 0.45 – 0.5 | unique-name match | a lead (about half are right); open the source to confirm |

- Add `--min-conf 0.7` when the answer must be dependable (impact analysis, refactors). `impact` defaults to 0.5.
- Python edges are resolved semantically (0.97 precision and recall for calls against a compiler index on Flask). Other languages are resolved through imports, declared types and naming (calls: 0.91 precision / 0.85 recall on a TypeScript repository, 0.99 / 0.83 on a Rust workspace against rustc, 0.98 - 1.00 precision with 0.81 - 0.99 recall on C, C++ and Java samples against clang and javac); calls on untyped receivers are left out on purpose. With a SCIP index all of them are exact.
- **Missing edges are not proof of absence.** Dynamic code (metaclasses, reflection, untyped receivers, framework magic) leaves references unbound. If the graph shows no callers for something that looks used, confirm with a text search before telling the user it is dead code.
- When you state a fact that rests on an edge below 0.7, say so.

Every node has a `path:line` location. Open that exact span when you need to verify.

## 5. Query language

`strata query` takes a read-only Cypher subset. Run `strata schema` for the full vocabulary and more examples.

**Node labels:** `module class interface enum type function method variable constant field` · `document section chunk` · `datasource table column` · `commit author issue` · `dir repo file package external` · AUTOSAR: `component port element` (the exact element type is in the `ar` property, the path in `ar_path`)

**Label groups:** `:symbol` `:callable` `:typelike` `:code` `:doc` `:data` `:history` `:test`

**Edge types and direction:**

- code: `CALLS` `INSTANTIATES` `INHERITS` (class → base) `IMPLEMENTS` `OVERRIDES` (method → base method) `IMPORTS` `USES_TYPE` `DECORATED_BY` `RAISES` `READS` `WRITES` `REFERENCES` `DECLARES` (C / C++ header → function defined elsewhere)
- AUTOSAR: `PROVIDES` `REQUIRES` (port → interface) `CONNECTS` (provider port → requester port)
- tests: `TESTS` (test → code)
- docs: `MENTIONS` `DOCUMENTS` (chunk or section → symbol, table, column) `LINKS_TO`
- data: `FOREIGN_KEY` (column → referenced column) `DERIVES_FROM` (table or column → upstream) `JOINABLE` `SAME_AS` `USES_COLUMN` (code → column)
- history: `AUTHORED` (author → commit) `MODIFIES` (commit → file) `CO_CHANGES` (file ↔ file)
- structure: `CONTAINS` (dir → file → class → method; document → section → chunk; table → column)

**Properties:** `uid kind name qname path start_line end_line lang source signature doc code rank in_degree out_degree`, plus kind-specific ones such as `complexity`, `is_test`, `type`, `rows`, `pk`, `date`. On relationships: `type confidence origin line count`.

**Supported:** several `MATCH` patterns, property maps, typed and directed relationships, variable length `*1..5`, path variables, `WHERE` with `AND OR NOT`, `= <> < > <= >= =~ IN`, `STARTS WITH`, `ENDS WITH`, `CONTAINS`, `IS NULL`; `RETURN` with `DISTINCT`, `count collect min max sum avg`, `ORDER BY`, `SKIP`, `LIMIT`.

**Not supported:** writes, `WITH`, `UNWIND`, `OPTIONAL MATCH`, `UNION`.

Examples:

```cypher
// everything that can reach a function within 4 calls
MATCH (f:callable)-[:CALLS*1..4]->(g {qname:"shop.db.Database.execute"}) RETURN DISTINCT f.qname, f.path

// the actual call chain
MATCH p = (a {name:"handle"})-[:CALLS*1..5]->(b {name:"execute"}) RETURN p, length(p) ORDER BY length(p) LIMIT 3

// which tests cover a function
MATCH (t:test)-[:TESTS]->(f {qname:"shop.etl.build_daily_revenue"}) RETURN t.qname, t.path

// code that touches a table
MATCH (f:callable)-[r:READS|WRITES]->(t:table {name:"orders"}) RETURN f.qname, type(r), r.confidence

// column lineage upstream
MATCH (c:column {qname:"customer_ltv.lifetime_value"})-[:DERIVES_FROM*1..5]->(s:column) RETURN s.qname

// where a symbol is documented
MATCH (d:chunk)-[m:MENTIONS]->(s {name:"OrderService"}) WHERE m.confidence >= 0.7 RETURN d.path, d.start_line

// most-called methods
MATCH (m:method)<-[:CALLS]-(x) RETURN m.qname, count(x) AS callers ORDER BY callers DESC LIMIT 10

// who has changed a file
MATCH (a:author)-[:AUTHORED]->(:commit)-[:MODIFIES]->(f {path:"src/shop/api.py"}) RETURN a.name, count(*) AS n ORDER BY n DESC

// complex code with no tests
MATCH (f:callable) WHERE f.complexity > 15 AND NOT f.path STARTS WITH "tests" RETURN f.qname, f.complexity ORDER BY f.complexity DESC LIMIT 10
```

Notes:

- A variable-length relationship without a path variable returns each reachable endpoint once, not every path. Bind a path (`p = ...`) when you need the route.
- Anchor patterns on something specific (`name`, `qname`, `path`). A pattern with no anchor scans the graph.
- Queries run under a step budget and timeout. If the result says `truncated`, narrow the pattern rather than trusting a partial count.
- A query without `LIMIT` returns the first 50 rows.

## 6. Give an agent standing access (MCP)

When the user wants the graph available to their coding agent rather than a one-off answer:

```bash
strata mcp-config                      # prints the JSON entry with the absolute database path
claude mcp add strata -- strata serve --db /abs/path/.strata/graph.db
```

The server exposes the same operations as tools: `kg_overview`, `kg_architecture`, `kg_schema`, `kg_search`, `kg_locate`, `kg_node`, `kg_callers`, `kg_callees`, `kg_refs`, `kg_where`, `kg_table_users`, `kg_connections`, `kg_neighbors`, `kg_traverse`, `kg_paths`, `kg_impact`, `kg_tests`, `kg_values`, `kg_context`, `kg_query`, `kg_refresh`. Use `strata serve --read-only` to drop `kg_refresh`. If these tools are already present in the session, call them instead of the CLI.

## 7. Other operations

```bash
strata status                                   # node and edge counts by kind and type
strata remove <source-name>                     # drop one source from the graph
strata export --format neo4j-csv -o out/        # also: jsonl, graphml
```

From Python:

```python
from strata.api import Strata
kg = Strata(".strata/graph.db")
kg.index(".")
kg.impact("shop.db.Database.execute", depth=4)["tests_to_run"]
kg.query('MATCH (c:class)-[:INHERITS*1..6]->(b {name:"Field"}) RETURN count(DISTINCT c) AS n')
```

## 8. Reporting back

- Answer the user's question; do not narrate the commands you ran.
- Cite locations as `path:line` so the user can open them.
- For impact and refactor questions, give the counts (direct dependents, transitive, tests, files) and name the few that matter most, then offer the full list.
- State uncertainty plainly when a conclusion rests on low-confidence edges or on the absence of edges.

## C, C++, Java and AUTOSAR projects

- C and C++ are read without a preprocessor: a function defined once per `#if` branch gets an edge to every branch, `#define a b` aliases and calls inside macro bodies are followed, names built by token pasting are not. `DECLARES` links a header to the definitions it declares.
- A `.h` file is treated as C++ when its content is C++.
- AUTOSAR ARXML elements are addressed by path: `strata show /Components/SpeedSensor/SpeedOut`. Useful edges: port `PROVIDES` / `REQUIRES` interface, port `CONNECTS` port, event `CALLS` runnable, runnable `READS` / `WRITES` data element, runnable `CALLS` the C function named by its SYMBOL, C function `READS` / `WRITES` / `CALLS` through `Rte_` APIs. `strata callers <C function>` therefore shows the runnable that triggers it, and `strata traverse <event> --depth 3` walks from a timing event into the C code.
- `strata show <ARXML path>` prints every parameter value and reference of an element, what refers to it, the C code it names, and its sub-containers (with their values when there are few). When the same path is defined in several files it says so; pick one with `strata show 'file.arxml:/path'`.
- `strata values <Param> [--value V] [--under X]` lists every value a parameter or property takes, grouped by value, with the owning container and `file:line`. `X` is an ARXML path, a file or folder, or `file.arxml:/path`. Use it for "which signals have ComBitSize 1" instead of grepping.
- `strata callers <C function>` on a configured callback lists the ARXML parameters that name it (`/Com/.../SIGNAL_D/ComNotification`) and tells prototypes from calls.
- An element split over several ARXML files of one folder is several nodes tied with `SAME_AS`; a reference to a file that is not indexed ends at an external node that keeps the path.

## Known limits

- One changed file triggers a full re-resolution pass: about 5 seconds on a repository the size of Django. Fine per commit, slow per keystroke.
- Search is symbol lookup plus BM25; there are no vectors unless the graph was indexed with `--embedder st:<sentence-transformers model>` (for meaning-based recall).
- Scanned PDFs are flagged `no_text_layer` and not read. Images, audio and video are not ingested.
- Storage is a single SQLite file with an in-memory graph. It has been exercised to roughly 90k nodes and 330k edges.