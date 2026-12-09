# Strata

[![tests](https://github.com/ekarthikp/Strata-knowledge-graph/actions/workflows/tests.yml/badge.svg)](https://github.com/ekarthikp/Strata-knowledge-graph/actions/workflows/tests.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

<!-- mcp-name: io.github.ekarthikp/strata -->

A knowledge graph engine for coding agents. It turns code, documentation, data and git history into **one typed graph** with confidence on every edge, and gives agents multi-hop tools over it through MCP, a CLI and a Python API.

```
strata index . https://github.com/org/other-repo.git s3://lake/warehouse postgresql://ro@db/app
strata serve          # MCP server: any agent can now query the graph
```

![Strata indexes Flask in about a second, then answers who calls a method, what a change affects and which tests to run](https://raw.githubusercontent.com/ekarthikp/Strata-knowledge-graph/main/docs/demo.gif)

The recording is real output on Flask. [`docs/demo/make_demo.py`](docs/demo/make_demo.py) regenerates it.

## What makes it different

Most code-graph tools parse syntax trees and match references by name. Strata does three things on top of that.

**1. It resolves, it does not guess.** Python references are bound through scopes, import tables, re-export chains, the class hierarchy, attribute types and return annotations. `self.db.execute()` lands on `Database.execute` because `self.db = db or connect()` and `connect() -> Database`. Other languages are bound through their import tables, enclosing types, field types and package directories. A reference that cannot be bound on evidence is left unbound rather than attached to a look-alike. Where a compiler-backed [SCIP](https://github.com/sourcegraph/scip) index exists, Strata uses it as the resolver and every bound edge is the compiler's answer.

**2. Every edge says how much to trust it.**

| confidence | meaning | measured precision¹ |
|---|---|---|
| 1.0 | stated in the source, resolved through imports and scopes, or taken from a compiler (SCIP) index | 0.96 (Python) |
| 0.9 – 0.95 | import binding, same file, own class | 0.92 – 1.00 |
| 0.7 – 0.8 | inferred receiver type, inherited member, imported file | 0.93 – 0.99 |
| 0.45 – 0.5 | unique name within the source or the imports | 0.47 – 0.70 |

¹ Share of `CALLS` edges at that confidence that a compiler-backed SCIP index agrees with (Flask for Python, `got` for TypeScript). See [Measured](#measured).

Each edge also has an `origin`: `extracted`, `resolved`, `inferred` or `history`. Pass `min_conf` to any tool to keep only solid edges.

**3. Code, docs and data are one graph.** A single query can walk from a PDF paragraph to the function it mentions, to the table that function writes, to the upstream table and its foreign key:

```cypher
MATCH (d:chunk)-[:MENTIONS]->(f:function)-[:WRITES]->(t:table)-[:DERIVES_FROM]->(src:table)
      -[:CONTAINS]->(c:column)-[:FOREIGN_KEY]->(pk:column)
WHERE d.path = "docs/runbook.pdf"
RETURN DISTINCT f.name, t.name, src.name, c.name, pk.qname
```

The `WRITES` edge there comes from parsing the SQL inside a Python string literal; the `DERIVES_FROM` edge comes from the `INSERT ... SELECT` in that same string.

## Install

```bash
pip install "strata-kg[all] @ git+https://github.com/ekarthikp/Strata-knowledge-graph.git"

# or from a checkout
pip install -e ".[all]"        # everything
pip install -e .               # core only (numpy); each connector reports what it needs
```

Python 3.10+. Tested on 3.10, 3.11 and 3.13. Extras: `code` (tree-sitter), `docs` (PDF, DOCX), `data` (SQL, Excel, Parquet), `lake` (fsspec), `db` (SQLAlchemy).

## What it ingests

| Source | How | What you get |
|---|---|---|
| Local directory or file | path | everything below |
| Any git remote | `https://…`, `git@…`, `ssh://…` (uses your own `git` and credentials) | plus commits, authors, issue references, co-change coupling |
| Python | `ast` + scope / type analysis | modules, classes, functions, methods, fields, constants; calls, inheritance, overrides, reads / writes, decorators, raises, type uses. Files `ast` cannot parse (Python 2, mixed tabs) are read with tree-sitter instead of being skipped |
| Rust | tree-sitter + a Cargo-aware resolver | definitions, containment, calls, trait implementations, imports; plus crate and module paths, field / local / return types for method calls, calls inside macro arguments |
| C, C++ | tree-sitter + a resolver that knows headers, linkage and macros | functions wherever they are defined (out-of-line `Shape::area`, old-style definitions), headers that declare them (`DECLARES`), `static` and anonymous-namespace visibility, `#define open ffopen` aliases and calls made inside macro bodies, receivers typed through fields, locals, `new` and smart pointers, overloads chosen by argument count and type. A `.h` file is read as C++ when its content is C++. AUTOSAR compiler-abstraction macros (`FUNC(void, SWC_CODE) Run(void)`) are understood |
| Java | tree-sitter + a resolver that knows packages, imports and declared types | calls bound through the declared type of fields, parameters, locals and `var`, through return types (`token.source().close()`), inherited and enclosing-class members, static imports; overloads chosen by argument count and type; a call on a JDK or library type is never bound to an in-repo method of the same name; anonymous classes are nodes named as javac names them (`Outer$1`, `Outer$1$1`), with the interface they implement or the class they extend; lambda parameters typed from the functional interface they are passed or assigned to (`robot.applyOn(a -> a.rotate())`), `Outer.Inner` types kept apart from other classes called `Inner`, calls through Mockito `verify(x)` / `doReturn(..).when(x)` |
| AUTOSAR ARXML | streaming XML reader | software components, ports, interfaces, data elements, operations, runnables, events, compositions, connectors, signals / PDUs / frames, ECU configuration containers with **every parameter value and reference** (each parameter is a node of its own, so `ComBitSize = 16` is searchable and `strata values ComBitSize` lists every value with its owner), configured callback names (`ComNotification`, `OsAlarmCallbackName`) linked to the C function that defines them; ports `PROVIDES` / `REQUIRES` interfaces, connectors wire ports (`CONNECTS`), events trigger runnables, runnables read / write data elements and call operations - **and each runnable is tied to the C function that implements it**, each `Rte_Read_…` / `Rte_Write_…` / `Rte_Call_…` in C to the port and data element it goes through. Elements split over several files, relative references, references written without their leading slash and references to files that are not indexed are handled |
| 35 other languages | tree-sitter tags (JS, TS, Go, C#, Ruby, PHP, Kotlin, Swift, Scala, …) | definitions, containment, calls, inheritance, imports with bindings |
| SCIP index (`index.scip`, `--scip`) | scip-typescript, scip-python, scip-java, rust-analyzer, scip-go, scip-clang … | compiler-grade targets for every reference, external symbols with package and version, `implements` / `overrides` |
| Markdown, reST, HTML, text, PDF, DOCX, notebooks | built-in parsers | section tree, passages, links, mentions of symbols / tables / columns |
| CSV / TSV, Excel, JSON / JSONL, Parquet, ORC, Feather, SQLite | profiling, no data copied | tables, columns, types, null ratio, cardinality, foreign keys, sheet formula lineage |
| `.sql`, dbt models | sqlglot | schemas, foreign keys, table **and column** lineage through CTEs |
| Delta Lake, Iceberg, Hudi, Hive-partitioned Parquet | metadata only (log, `metadata.json`, footers) | one table node per table directory, schema, partitions, row counts |
| Object stores | fsspec: `s3://`, `gs://`, `abfs://`, `hdfs://`, … | same as local |
| Live databases | SQLAlchemy: `postgresql://`, `mysql://`, `snowflake://`, … | catalog reflection, foreign keys, view lineage; credentials are masked |

Several sources share one graph, and references resolve across them. Indexing Flask and `itsdangerous` together turns Flask's call into `URLSafeTimedSerializer` from an external reference into a real edge into the other repository.

## Use it from an agent (MCP)

```bash
strata mcp-config                                  # prints the JSON entry
claude mcp add strata -- strata serve --db /abs/path/.strata/graph.db
```

| Tool | Use |
|---|---|
| `kg_overview` | orient: sources, languages, areas, most central symbols, entry points, tables, docs |
| `kg_search` | exact symbol lookup + BM25 + vectors, ranked with graph importance |
| `kg_node` | location, signature, docstring, source, grouped relations |
| `kg_connections` | how a file is connected to other files (calls, includes, declarations, shared tables, AUTOSAR ports), with the line behind each link; for two files, the links between them or the chain of files that joins them |
| `kg_callees` | what a function calls: one line per callee with the line of the call, then the calls into outside code |
| `kg_neighbors` | callers, callees, subclasses, readers of a table |
| `kg_traverse` | multi-hop closure; each result carries the path that reached it |
| `kg_paths` | between two functions: call chains, through overrides in both directions (`all_edges` for any edge type); otherwise k shortest paths between two things, across domains |
| `kg_impact` | dependents with the dependency chain, tests to run, docs to review, co-changing files; a text summary under 8 KB by default (`full` for everything) |
| `kg_tests` | the test files to run after changing one or more symbols or files, nearest first, including tests that reach the code through helpers, fixtures and test base classes |
| `kg_values` | every value an AUTOSAR parameter or property takes, grouped by value, with owner and file:line; filter by value and by ARXML path, file or folder |
| `kg_context` | relevance-ranked source packed into a token budget |
| `kg_locate` | rank the files and symbols most relevant to an issue or task description |
| `kg_architecture` | components recovered from the dependency graph, with key symbols and inter-component dependencies |
| `kg_query` | Cypher subset for anything else |
| `kg_schema`, `kg_refresh` | query vocabulary; incremental re-index after edits |

`kg_impact` follows dynamic dispatch. Changing `SecureCookieSessionInterface.get_signing_serializer` in Flask reports `Flask.process_response` as affected, because it calls `SessionInterface.save_session`, which the changed class overrides.

## CLI and Python

```bash
strata map -o map.html                             # a page: where to start reading, how the parts fit, what to do first
strata callers src/intake.py:upload_meta --depth 2  # who calls it: one line per caller, then a text check
strata callees src/intake.py:upload_meta            # what it calls, in the code base and outside it
strata refs upload_meta                            # every occurrence, attributed to its function (grep, labelled)
strata where api/jobs.py:263 tests/test_x.py:44    # which function each line is inside
strata users document_jobs                         # functions whose SQL touches a table
strata connections src/SpeedSensor.c               # the files it uses and the files that use it, each with the evidence
strata connections src/Controller.c src/SpeedSensor.c   # how two files are connected: links, or the chain between them
strata show /Components/SpeedSensor/SpeedOut       # AUTOSAR elements are addressed by their path: every value, reference, user
strata show 'cfg/com.arxml:/Com/Com/ComConfig_0/SIGNAL_A'   # the same path in one of several files
strata values ComTransferProperty --value PENDING --under com/performance   # every value of a parameter, grouped
strata search "where are sessions signed"
strata show Flask.wsgi_app
strata traverse flask.app.Flask.wsgi_app -t CALLS --depth 3
strata impact flask.config.Config --depth 2       # a summary; --full for every dependent, --json for the raw form
strata tests src/wm/DisplayRotation.java:DisplayRotation.setRotation   # the test files to run, nearest first, through helpers and fixtures
strata path docs/runbook.pdf sql/schema.sql::orders.amount
strata path requests.api.get requests.adapters.HTTPAdapter.send   # call chains, through overrides; --all-edges for any edge
strata context "fix the daily revenue rebuild" --budget 4000
strata locate "session cookie is not refreshed when permanent"
strata architecture
strata index . --scip index.scip                   # compiler-grade resolution
strata index . --max-degraded 0.05                # exit 3 when more than 5% of files fell back to a weaker parser
strata eval                                       # localisation benchmark over your own git history
strata query 'MATCH (c:class)-[:INHERITS*1..6]->(b {name:"Field"}) RETURN count(DISTINCT c)'
strata export --format neo4j-csv -o out/          # also jsonl, graphml
```

`callers`, `refs`, `where` and `users` exist because of how models were seen to work without them: finding a name is one cheap `rg`, but turning each hit into "which function is this inside" meant dumping every `def` line of every file, and they re-ran grep after asking the graph because nothing said whether its list was complete. These commands answer in one line per result and end with a check of the graph's answer against the source text:

```
7 direct callers of api.jobs.recover_if_abandoned  (function, api/jobs.py:309-388) - 6 in tests
  api/routers/documents.py:587  job_status
  tests/unit/test_document_jobs.py:187  RecoveryTests.recover
  ...
text check: 7 call sites of `recover_if_abandoned(` in the code of the indexed files; none is outside the direct callers above.
other mentions, not calls: 1 mention  (list them: strata refs recover_if_abandoned)
```

Measured with models as the agent, on a 56k-line private Python code base committed after their training cut-offs, twelve fresh structure questions per run (callers, callers of callers, functions that touch a table), reference answers from Python's own parser:

| Agent | fully correct | tool output read per question | commands per question |
|---|---|---|---|
| Sonnet, grep / sed / awk only | 11 / 12 | ~4,200 tokens | 5.1 |
| Sonnet with these commands | 12 / 12 | ~580 tokens | 2.3 |
| Opus, grep only | 12 / 12 | ~3,500 tokens | 5.2 |
| Opus with these commands | 12 / 12 | ~1,000 - 1,200 tokens | 3.5 - 4.5 |
| Fable, grep only | 12 / 12 | ~1,600 tokens | 5.3 |
| Fable with these commands | 12 / 12 | ~1,070 tokens | 4.2 |

| Opus with these commands and the project rule below | 12 / 12 | ~550 tokens | 2.2 |
| Fable with these commands and the project rule below | 12 / 12 | ~610 tokens | 2.6 |

The rule, for your `CLAUDE.md` / `AGENTS.md`. Without it Opus and Fable re-read part of the evidence on most questions; with it they answered 10 and 8 of 12 from one command, with the same accuracy, including the two questions where the graph had missed calls (the check lists those, and the rule sends the agent to exactly those lines):

```
When `strata callers` or `strata users` ends its text check with "nothing is left to look up", its list is the
answer: do not grep or re-read the repository for that question. When the check lists lines under "NOT linked"
or "uses as a value", look at exactly those lines and at nothing else.
```

What this does and does not show. The saving is large for the model that trusts the answer (Sonnet answered 10 of 12 from one command) and smaller for the stronger ones, which still re-read part of the evidence on most questions; showing the whole accounting in the output, rather than a verdict, moved Opus from never answering from the graph alone to doing so on 3 of 12. Accuracy was already at the ceiling without the graph for Opus and Fable. One run per arm, one repository, and only the question shapes these commands were built for: nothing here measures open-ended work such as debugging. Before these commands existed, with JSON-only `neighbors` / `traverse`, the same models used the graph on 1 (Sonnet) and 9 (Opus) of 12 questions and saved nothing. The check also does real work: on two questions the graph had missed calls on receivers built by a helper or by `__new__`; the check listed them as not linked, and the agents read exactly those lines and got the full answer.

### Next to Graphify, on the same questions

[Graphify](https://github.com/Graphify-Labs/graphify) 0.9.124, code-only build (no model), on the same repository and the 36 questions used above. Graph against graph: each tool's own edges, scored with the reference answers; output size is `strata callers` / `strata users` against `graphify explain --all`.

| | Strata | Graphify |
|---|---|---|
| Direct callers (24 questions): fully correct | 23 | 22 |
| Callers of callers (6): fully correct / recall | 5, 0.99 | 3, 0.74 |
| Functions that touch a table (6): fully correct | 6 | 0 - its code-only graph has no table nodes |
| Wrong items in any answer | none | none |
| Output per direct-caller answer | ~1,500 characters, with the text check | ~1,750 characters, callers mixed with everything else the node touches |
| Tells you when its own list is incomplete | yes (both of its misses were flagged) | no |
| Build time for this repository | 5 s | 14 s |

Read it fairly: on plain "who calls this" the two graphs are about equally good here, and neither ever named a wrong caller. Strata's margin is in following calls a second hop, in linking SQL to tables, and in saying when it is unsure. Graphify does things Strata does not: an interactive graph view, a model-written report, images / audio / video, community summaries, integrations for a dozen assistants, and a very large user base. One repository, one language, no agents in this comparison, and Graphify's optional SQL and LLM passes were not enabled.

### Strata, Graphify and code-review-graph, with and without agents

The same private repository, twelve new questions none of the earlier runs used (eight direct-caller, two callers-of-callers, two table questions; three of them about one sub-package), reference answers from Python's parser. Graphify 0.9.124 and [code-review-graph](https://github.com/tirth8205/code-review-graph) 2.4.0, each built with its default command. Every agent arm got the same rules plus that tool's own recommended agent instructions (the section each tool installs into `CLAUDE.md`), and could also use grep.

Without an agent, one query per question:

| | fully correct | callers (8) | callers of callers (2) | tables (2) |
|---|---|---|---|---|
| Strata | 12 / 12 | 8 | 2 | 2 |
| code-review-graph | 10 / 12 | 8 | 2 | 0 - no table nodes |
| Graphify | 8 / 12 | 6 | 2 | 0 - no table nodes |

With agents (fully correct · tool output read per question, in tokens · all tokens the agent used · minutes):

| Agent | no tool | Strata | Graphify | code-review-graph |
|---|---|---|---|---|
| Haiku | 11/12 · 2,970 · 167k · 4.1 | 12/12 · 450 · 85k · 1.8 | 11/12 · 2,380 · 174k · 5.6 | 12/12 · 2,580 · 142k · 3.2 |
| Sonnet | 11/12 · 1,100 · 96k · 3.5 | 12/12 · 510 · 78k · 2.2 | 12/12 · 2,140 · 119k · 3.5 | 12/12 · 2,710 · 102k · 3.5 |
| Opus | 12/12 · 1,970 · 116k · 5.1 | 12/12 · 380 · 77k · 2.8 | 12/12 · 1,730 · 114k · 5.3 | 12/12 · 2,920 · 136k · 5.2 |

With an agent, accuracy is at the ceiling for every tool, so the difference is cost: Strata used the fewest tokens and the least time with every model, and Haiku with Strata matched Opus without it on accuracy, using 85k tokens against 116k and 1.8 minutes against 5.1. The Graphify agents ran Graphify for only 0 - 8% of their commands (they preferred grep), so that column mostly measures grep. code-review-graph's output is JSON, which made its arms read more than the no-tool arms for Sonnet and Opus. Caveats: one run per arm, one Python repository, question shapes Strata was built for, and two questions about tables the other two tools do not model. Five agents broke the one-call-at-a-time rule; that changes nothing that was logged, so their answers were kept. One reference answer was wrong at first (the generator counted `re.match()` as calls to a function named `match`) and was corrected by hand; every arm was scored against the corrected one.

### AUTOSAR configuration questions, grep against Strata

Twelve questions on the ECU configurations and C code of TOPPERS a-comstack and ATK2 (19 ARXML files): parameter values,
filters by value, a signal followed through Com, EcuC, PduR and CanIf, configured callbacks and the C functions behind them,
OS alarms and schedule tables. Reference answers from `xml.etree`; each arm used grep / sed only, or the same plus Strata
(`show`, `values`, `search`, `callers`). One run per arm ([benchmarks/arxml](benchmarks/arxml)).

| Agent | fully correct | tool output read, all 12 | agent tokens | Strata commands used |
|---|---|---|---|---|
| Haiku, grep | 12 / 12 | 124,000 chars | 168k | - |
| Haiku, Strata | 12 / 12 | 66,000 chars | 126k | 13 of 28 |
| Sonnet, grep | 12 / 12 | 63,000 chars | 110k | - |
| Sonnet, Strata | 12 / 12 | 58,000 chars | 104k | 2 of 24 |
| Opus, grep | 12 / 12 | 66,000 chars | 116k | - |
| Opus, Strata | 12 / 12 | 38,000 chars | 91k | 23 of 30 |

Accuracy is at the ceiling for every arm: on files this size grep finds the answer too. Strata halves what the agent
reads when it is used (Haiku, Opus); Sonnet used it twice and saved little. It wins most on filters by value
(`values ComTransferProperty --value PENDING`: 1,500 characters against 7,000 - 27,000) and on reference chains
(`show` lists who refers to an element); it lost on alarm actions and schedule tables, where a broad `search` cost more
than a targeted grep. Before this round, parameter values were clipped and references written without a leading slash
were dropped, which is why grep had been doing better.

### Benchmark v2: AOSP frameworks/base, preregistered, 6 repeats

Ten harder questions (callers 3 hops out, callers through overrides, dead code with look-alike names, which override a
call runs, implementers including lambdas, Java to JNI, change impact with tests, bug localisation from a real fix,
service-registry wiring, a request path with its forks) on 890k lines of AOSP `frameworks/base`. Reference answers from
javac and hand-built tables, committed with the prompts and scorer before any run; Sonnet and Opus, each question with
grep only and with Strata ([benchmarks/aosp_v2](benchmarks/aosp_v2)). Repeats 1-3 ran both arms (120 runs); repeats
4-6 reran the Strata arm on the current version (60 runs), with the grep runs as the control, since they do not depend
on Strata.

| Average per cell (rule-breaking runs left out) | Sonnet, grep | Sonnet, Strata r1-3 | Sonnet, Strata r4-6 | Opus, grep | Opus, Strata r1-3 | Opus, Strata r4-6 |
|---|---|---|---|---|---|---|
| score | 0.92 | 0.93 | 0.93 | 0.93 | 0.93 | **0.97** |
| wall-clock per question | 58 s | 37 s | 38 s | 103 s | 81 s | **60 s** |
| tool output read | 26k chars | 22k chars | 20k chars | 39k chars | 30k chars | **23k chars** |
| commands / files opened | 11.1 / 6.7 | 6.2 / 3.5 | 5.6 / 3.2 | 14.1 / 8.3 | 10.5 / 4.3 | 7.4 / 2.9 |
| agent tokens above a trivial run | 12.0k | 9.6k | 8.1k | 17.6k | 13.1k | 9.4k |

By the rule fixed before the runs (score within 0.03 and time or tokens lower in every repeat) Strata wins for both
models in all six repeats. Tokens are shown above the cost of a near-empty run, because that fixed cost (the agent's
own context, about 54k at first and 69k by repeat 5) moved between sessions and is the same in both arms; in raw totals
the saving is 3 - 6%. Per question, in repeats 1-3 Strata won 12 of 20 model-question cells, tied 6 and lost 2 (bug
localisation and the request path for Opus, which read more with it).

Change impact was the one question every run failed in repeats 1-3 (about 0.6), because the tests that matter reach the
method through a test helper's constructor, four or more calls away. `strata impact` now follows tests past its depth
and `strata tests` lists them: 54 of the 56 test files javac finds, nothing else. With it Opus scored 0.97 in 5 of 6
later runs. Sonnet stayed near 0.6: it answers with `strata callers` and never asks for tests, and one Opus run chose to
keep only tests within 3 calls. Caveats: Claude models only; the javac reference ran without android.jar and resolved
86% of calls, so four answer sets are approximate and four were corrected after the first repeat (logged, both arms
rescored); same-arm runs overlapped in time.

### A map for people

`strata map` writes one self-contained HTML page for someone new to the code: a reading order (the README, the entry point, the request handlers, the class most files lean on, the busiest tables, one request traced from the door to the data, the tests), the directories laid out by dependency with entry code at the top and foundations at the bottom, and a short list of things to do first (heavily used functions no test calls, large functions others depend on, directories that depend on each other both ways, definitions whose name appears nowhere else, tables written from several files). Every item carries the command that shows more. It is static analysis and says so on the page.

```python
from strata.api import Strata
kg = Strata(".strata/graph.db")
kg.index(".", "s3://lake/warehouse")
kg.impact("shop.db.Database.execute", depth=4)["tests_to_run"]
```

### Indexing big trees in shards

When at least 200 files need parsing, `strata index` splits them into shards: runs of neighbouring folders,
about two per worker process and at most 2,000 files each (`--shard-files`). Each shard is parsed and written by its own process into its own
staging database, so packing, compression and tokenising run in parallel instead of in one writer. The main
process copies each one into the graph with a few `INSERT ... SELECT` statements and deletes it. Shards are
copied in listing order, so rows get the ids one writer would have given them, and the graph is the same graph:
on 890k lines of AOSP every node, edge, text, reference and full-text score matched an unsharded build, while
indexing took 30 s instead of 45 s on a 2-core machine. The log splits the time: there, parsing was 40 s of CPU
spread over the shard processes, merging 3.4 s and resolving 7 s. Parsing shrinks with more cores; merging and
resolving do not, so at 8 - 16 cores they become most of the run. `--shard on|off` forces it either way. Edges
between shards are kept as references and bound by the resolver, which still runs over the whole graph.

## Query language

A read-only Cypher subset: labels (kinds, and groups such as `:symbol`, `:callable`, `:doc`, `:data`, `:test`), property maps, typed / directed / undirected relationships, variable-length paths `*m..n`, path variables, `WHERE` with `AND / OR / NOT`, comparisons, `=~`, `IN`, `STARTS WITH`, `ENDS WITH`, `CONTAINS`, `IS NULL`, and `RETURN` with `DISTINCT`, `count / collect / min / max / sum / avg`, `ORDER BY`, `SKIP`, `LIMIT`.

Two deliberate differences from Neo4j: a variable-length relationship without a path variable returns each reachable endpoint once instead of every path, and every query runs under a step budget and timeout and reports `truncated` rather than running away.

## Measured

On a 2-core container, Python 3.13.

| Repository | Files | Index time | Graph |
|---|---|---|---|
| Flask (+2,000 commits) | 218 | 3.0 s | 6.6k nodes, 15k edges |
| Django (+300 commits) | 4,292 | 25 s | 90k nodes, 332k edges |
| gin (Go) / gson (Java) / ripgrep (Rust) / got (TS) | 124 – 310 | 1.3 – 2.9 s | 3.5k – 7k nodes |

Django after indexing: no-change re-index 0.2 s; one changed file 6.6 s; graph load 0.5 s; search 14 ms; 4-hop caller closure 1.3 ms; impact of `Model.save` (3,900 dependents, 8,500 tests) 150 ms; 4,000-token context 80 ms; peak memory 450 MB; database 273 MB.

### Resolution accuracy, against a compiler

I generated SCIP indexes with compiler-backed indexers (scip-python for Flask, scip-typescript for `got`), then compared the edges Strata's own resolver produces with the compiler's. Precision is the share of Strata's edges the compiler agrees with; recall is the share of the compiler's in-repository edges Strata finds.

| | Python (Flask) | TypeScript (`got`), first version | TypeScript (`got`), now |
|---|---|---|---|
| `CALLS` precision / recall | 0.97 / 0.97 | 0.63 / 0.93 | 0.91 / 0.85 |
| `INSTANTIATES` | 0.97 / 1.00 | 0.67 / 1.00 | 0.74 / 0.99 |
| `INHERITS` | 1.00 / 1.00 | 0.79 / 1.00 | 0.79 / 1.00 (14 edges) |
| `USES_TYPE` | – | 0.92 / 1.00 | 0.98 / 0.99 |

The first-version TypeScript column is the code as originally released. An earlier README quoted "61 of 64 sampled edges correct"; the compiler comparison showed that hand sample was too kind. Three name-only rules turned out to be right 7 – 14% of the time and were deleted; names imported from external packages are now never bound to in-repo look-alikes; definitions nested inside functions are no longer visible from other files. Precision is a lower bound: where the compiler has no symbol (dynamic values, `any`), Strata's edge counts as wrong even when it is right.

**Rust is checked against rustc itself.** No language server is involved: the compiler dumps its mid-level IR, where every call is already bound to one definition (`benchmarks/rust_compiler_oracle.py`, works on any Cargo workspace). On ripgrep (10 crates, 2,870 compiled functions):

| Rust `CALLS` (ripgrep) | precision | recall |
|---|---|---|
| generic rules, before | 0.93 (1,816 / 1,950) | 0.31 (1,816 / 5,805) |
| Rust resolver, now | 0.99 (4,473 / 4,508) | 0.83 (4,473 / 5,410) |

What changed: Cargo workspace crates and the `mod` tree are resolved as paths (`crate::`, `super::`, `other_crate::`, `[[bin]] path`, `pub use` facades) instead of file-name suffixes; struct, tuple-struct, parameter and `let` types are read, and return types are followed through chains (`Builder::new().x()?.y()`); calls inside macro arguments (`assert_eq!(f(x), ..)`) are seen; a bare `f()` is never bound to a method; a name with a known external type is never bound to an in-repo look-alike. Caveats: the resolver was developed against this same repository, so these are not held-out numbers; owners are matched by type name; the remaining misses are loop variables, closure parameters, generic parameters and pattern bindings, which need real type inference.

**C, C++ and Java are checked against clang and javac.** `benchmarks/clang_oracle.py` reads clang's syntax tree, where every call is bound to a declaration; `benchmarks/JavacCalls.java` asks javac the same. Nothing is linked or run. Both columns use the same scorer; "before" is the generic rules of the previous release.

| `CALLS` precision / recall | calls | before | now |
|---|---|---|---|
| C: cfitsio + zlib (71 files) - developed against | 4,319 | 1.00 / 0.89 | 1.00 / 0.995 |
| C: expat - looked at during the Graphify comparison (two bugs fixed) | 266 | 1.00 / 0.89 | 1.00 / 0.98 |
| C: pcre2 - not looked at while developing | 173 | 1.00 / 0.39 | 1.00 / 0.40 |
| C++: Anti-Grain Geometry (156 files, template-heavy) - developed against | 1,560 | 0.90 / 0.32 | 0.98 / 0.81 |
| C++: ttconv (3 files) - not looked at while developing | 85 | 1.00 / 0.61 | 1.00 / 0.98 |
| Java: gson, main sources (81 files) - developed against | 1,300 | 0.92 / 0.69 | 0.99 / 0.97 |
| Java: gson, tests and side modules (139 files) - not looked at while developing | 4,631 | 0.79 / 0.32 | 0.98 / 0.97 |

How to read it. Precision counts only edges the compiler can confirm or refute: an edge in code under an `#if` it did not take, or in a template it never instantiated, has nothing to be compared with and is left out (44 edges on cfitsio, 620 on Anti-Grain Geometry, 3 on gson). A function written once per `#if` branch counts as one function, and Strata links a call to every branch. Constructors and overloaded operators are in neither list. The samples are libraries that were already on the test machine, so two of the held-out ones are small. **pcre2 is the honest failure**: it builds its function names by token pasting (`PRIV(valid_utf)(…)`), which only a preprocessor can undo; expect the same from any code base that names functions through macros. C++ recall is bounded by templates: a call on a value whose type is a template parameter has no answer until the template is instantiated.

**Next to Graphify on the same C, C++ and Java code.** Graphify 0.9.124 (`graphify update`, its deterministic code pass) against the same compiler lists, with one scorer for both tools (`benchmarks/compare_calls.py`: the caller is found from the line of the call and the callee by name and nearest definition, which both tools record; the numbers differ a little from the table above, which matches by span):

| `CALLS` precision / recall | Strata | Graphify |
|---|---|---|
| C: cfitsio + zlib | 1.00 / 0.99 | 1.00 / 0.89 |
| C: expat | 1.00 / 0.73 | 1.00 / 0.70 |
| C++: Anti-Grain Geometry | 0.93 / 0.81 | 0.67 / 0.40 |
| C++: ttconv | 1.00 / 0.98 | 0.88 / 0.59 |
| Java: gson main sources | 0.99 / 0.95 | 0.97 / 0.76 |
| Java: whole gson repository | 0.98 / 0.95 | 0.91 / 0.83 |
| AUTOSAR sample (ARXML + C) | model and code linked | `.arxml` not read; `FUNC(void, X) f(void)` parsed as functions named `void()` and `FUNC()` |

On expat both are low because expat defines a family of functions by including one file several times with different name prefixes, which neither tool expands. Graphify was briefly ahead on expat; the difference was two Strata bugs (prototypes written through a function typedef were stored as variables, and `static` functions in an included header were invisible), fixed since, which is why expat is no longer a held-out sample. Graphify's documentation says itself that `.h` files default to one language unless declared in `.graphifyrc`; Strata decides per file from the content.

What changed for these languages: `.h` files that contain C++ are parsed as C++ (before, every header was parsed as C and most classes in header-only code were lost); function definitions are found under any declarator and attached to their class when defined out of line; receivers are typed from declarations; overloads are told apart; a `static` function is invisible from other files; macro aliases and macro bodies are followed; Java no longer binds a bare name by directory or by uniqueness.

References bound without a compiler index: Flask 85%, Django 78% (down from 92% and 79%: the difference is the guesses that were removed). With an index, every reference the compiler resolves is bound, including calls into dependencies: on `got`, 4,546 call edges to external symbols versus 1,321 without.

### File localisation, replayed from git history

Each commit is a query (its subject) with a gold answer (the library files it changed); history-derived signals are switched off so the answer cannot leak. `strata eval` runs this on any indexed repository.

| | cases | BM25 hit@1 / @5 / @10 | Graph hit@1 / @5 / @10 | all gold files in top 10: BM25 → graph |
|---|---|---|---|---|
| Flask | 255 | 0.48 / 0.77 / 0.81 | 0.48 / 0.84 / 0.95 | 0.68 → 0.85 |
| requests | 51 | 0.65 / 0.94 / 0.94 | 0.71 / 0.90 / 1.00 | 0.90 → 0.98 |
| click | 392 | 0.73 / 0.93 / 0.94 | 0.72 / 0.94 / 0.99 | 0.88 → 0.95 |

Spreading relevance over the graph helps most where it should: finding *all* the files a change touches. It does not move the top-1 result. The built-in hashing vectors add nothing measurable over BM25 (the "hybrid" rows of `strata eval`), which is why a real embedding model is the recommended upgrade. Caveats: code is indexed at HEAD, commit subjects are terser than issue reports, and parameters were chosen on Flask.

### A public benchmark: SWE-bench Lite code localisation

The task and metric are LocAgent's ([ACL 2025](https://arxiv.org/abs/2503.09089)): given only the issue text, rank the files and functions the fix touches; a task counts at k only if *every* gold location is in the top k. 274 tasks, 12 repositories, each indexed at the task's base commit. Strata runs with **no language model**: about 2 s to re-index and 0.4 s to answer per task on two cores (`benchmarks/swebench_lite_localization.py`).

| System | model | file Acc@1 | @3 | @5 | function Acc@5 | @10 |
|---|---|---|---|---|---|---|
| BM25 (as reported by LocAgent) | none | 38.7 | | | | |
| Jina-Code-v2 / CodeSage-large-v2 / E5-base-v2 / CodeRankEmbed (reported) | trained embedder | 43.4 / 47.8 / 49.6 / 52.6 | | | | |
| **Strata `locate`, text only** | none | 50.4 | 71.2 | 81.4 | 38.7 | 51.1 |
| **Strata `locate`, graph** | none | 49.3 | 71.5 | 81.0 | 41.2 | 54.4 |
| SWE-agent / OpenHands (reported) | Claude 3.5 | 77.4 / 76.3 | 87.2 / 89.8 | 90.2 / 90.2 | | |
| LocAgent (its released outputs, re-scored here) | Claude 3.5 | 77.7 | 92.0 | 94.2 | 65.7 | 68.2 |

Read it this way. As a retriever Strata is 12 points above the paper's BM25 baseline at top-1 and level with trained code-embedding models, without a model or a GPU. It is 28 points below the agent systems, and that gap is not a graph problem: those systems put a large language model in a loop that reads code, follows edges and reconsiders, and nothing here does that reasoning. Strata is the layer such an agent calls. I did not run an agent over Strata's tools (no model API in my environment), so there is no number for that configuration, and I am not claiming one.

Other honest details: ranking settings were chosen on 62 tasks from 8 repositories; on the 212 tasks from the 4 repositories never looked at (Django, SymPy, Matplotlib, scikit-learn) the graph row is 49.5 / 71.7 / 82.1, so the settings did not overfit. Spreading over the graph does not improve file ranking for issue text (it is one point worse at top-1); it improves function ranking by 2 – 3 points. My re-scoring of LocAgent's outputs reproduces its published file numbers (77.74 / 91.97 / 94.16) to the decimal; function-level gold is derived differently from theirs, so only the file columns are directly comparable with the paper.

## Limits you should know about

- **Without a SCIP index, non-Python resolution is heuristic.** Against a compiler, calls reach 0.91 precision / 0.85 recall on TypeScript, 0.99 / 0.83 on Rust, and 0.98 - 1.00 precision with 0.81 - 0.99 recall on C, C++ and Java (see the table above for which samples were held out; one to three code bases per language). Go uses the generic rules and is unmeasured. Generate a SCIP index (one command for most languages) when the edges have to be exact.
- **C and C++ are read without a preprocessor.** Strata does not know which `#if` branch your build takes, so it links to every variant of a function, and it cannot see through macros that build names (`PREFIX##name`) or that hide a function signature (other than AUTOSAR's `FUNC` / `P2VAR` family, which it knows). Calls through function pointers have no target. Template code is resolved only as far as the written types go.
- **ARXML support was built from the AUTOSAR schema's conventions and tested on small models**: a model written for the tests, the sample files of the open-source `autosarfactory` library (16 files) and the ECU configurations of TOPPERS a-comstack and ATK2 (19 files, up to 8,000 lines, 5,400 parameter values). No production ECU extract was available, so behaviour and speed on files of hundreds of megabytes are untested. Connectors are recorded between the ports of component *types*: two instances of one type share those edges. `Rte_` calls are matched to ports by name, using the component whose runnable symbol is defined in the same C file.
- **No-model localisation tops out near 50% top-1 on SWE-bench Lite.** That is embedding-retriever territory, well short of LLM agents (77%+). Use `locate` to hand an agent its starting points, not as the final answer.
- **SCIP was exercised with scip-typescript and scip-python only.** The reader handles the format generally, but other indexers are untested. A Python index built in an environment where the project is also *installed* reports in-repo symbols as external; Strata maps those back, which worked on Flask and may not on every layout.
- **Global passes re-run on every change.** Parsing is incremental (and sharded on big trees), but symbol resolution and linking are recomputed over all references (4 – 6 s on Django, about 10 s on 890k lines of AOSP). Fine per commit, slow per keystroke. Sharding does not shrink the graph: it is one database to query, the same size as before.
- **No semantic search unless you bring a model.** Search is exact symbol lookup plus BM25. The built-in feature-hashing embedder measurably added nothing over BM25, so its vectors are no longer built (`--embedder hash` still does). Plug in a real model with `--embedder st:<model>` or `--embedder module:function`; I could not download a model in my test environment, so that path is unexercised.
- **Single-node storage.** One SQLite file with an in-memory CSR snapshot for traversal. The snapshot is also saved next to the database (`graph.db.csr`, 12 MB for AOSP) and memory-mapped by the next command, so commands that walk the graph skip rebuilding it from SQLite: seven typical agent commands on AOSP went from 4.7 s to 1.6 s. It is stamped with the graph's version and a token renewed at every change, and anything stale, broken or unwritable means building from SQLite as before (`STRATA_GRAPH_CACHE=0` turns it off). The file is about three times the size of the source it indexes (references packed per file, text stored once and compressed, a full-text index that keeps no copy of the text): 133 MB for 890k lines (45 MB) of AOSP Java and C++, down from 313 MB; 137 MB for Django. A graph built by an earlier version is upgraded in place the first time it is opened for writing (312 MB to 155 MB on AOSP, its vectors kept), and served as it is when opened read-only. It was exercised to 90k nodes / 334k edges; it is not a clustered database and makes no attempt to be one. `strata export` moves the graph into Neo4j or anything else.
- **Object stores and non-SQLite databases** go through fsspec and SQLAlchemy and were tested against fsspec's in-memory filesystem and SQLite URLs only. I had no S3 bucket or Postgres to point at.
- **Not everything wired is exercised.** Tests and real-repo runs cover Python, TypeScript, JavaScript, Go, Java, C, C++ and Rust; the other languages use the same code path but I did not run them. Hudi, ORC, Feather and gzipped CSV are implemented and untested.
- **`kg_architecture` is a map, not a verified decomposition.** The components come from community detection on the dependency graph and were checked by eye on Flask and Django, not against a labelled architecture.
- **Scanned PDFs** are flagged (`no_text_layer`) and not OCR'd. Images, audio and video are not ingested.
- **Example values** from data files are stored in the graph (skipped for columns whose name looks sensitive). Use `--no-samples` to store none.

## Layout

```
src/strata/
  model.py        ontology: node kinds, edge types, record types
  store.py        SQLite store: artifacts, nodes, edges, refs, FTS5, vectors
  pipeline.py     sources, incremental indexing, process pool
  extract/        python_ast, treesitter, docs, data, sql, lake
  gitsrc.py       clone / update, history mining
  resolve.py      global symbol resolution (refs -> edges)
  scip.py         SCIP reader: compiler index as resolution oracle
  components.py   architecture recovery (Louvain communities)
  evals.py        commit-replay localisation benchmark
  link.py         cross-domain linking (docs, SQL, data, tests)
  graph.py        CSR snapshot: BFS, k-shortest paths, personalised PageRank
  search.py       hybrid retrieval          embed.py   vector layer
  query/cypher.py query parser and executor
  api.py          overview, node, traverse, paths, impact, context
  mcp_server.py   MCP stdio server          cli.py     command line
tests/            81 tests, most of them end to end over a workspace spanning every format
skill/            agent skill (SKILL.md) that teaches the workflow
docs/ARCHITECTURE.md, docs/RESEARCH.md
```

MIT licensed.
