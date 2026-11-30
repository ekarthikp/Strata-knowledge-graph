# Strata

A knowledge graph engine for coding agents. It turns code, documentation, data and git history into **one typed graph** with confidence on every edge, and gives agents multi-hop tools over it through MCP, a CLI and a Python API.

```
strata index . https://github.com/org/other-repo.git s3://lake/warehouse postgresql://ro@db/app
strata serve          # MCP server: any agent can now query the graph
```

## What makes it different

Most code-graph tools parse syntax trees and match references by name. Strata does three things on top of that.

**1. It resolves, it does not guess.** Python references are bound through scopes, import tables, re-export chains, the class hierarchy, attribute types and return annotations. `self.db.execute()` lands on `Database.execute` because `self.db = db or connect()` and `connect() -> Database`. Other languages are bound through their import tables, enclosing types, field types and package directories. A reference that cannot be bound on evidence is left unbound rather than attached to a look-alike.

**2. Every edge says how much to trust it.**

| confidence | meaning |
|---|---|
| 1.0 | stated in the source, or resolved through imports and scopes |
| 0.7 – 0.95 | resolved through inferred types, enclosing class, package, or an explicit doc role |
| 0.4 – 0.6 | unique-name or naming-convention match |
| 0.2 – 0.4 | ambiguous between two candidates |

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
| Python | `ast` + scope / type analysis | modules, classes, functions, methods, fields, constants; calls, inheritance, overrides, reads / writes, decorators, raises, type uses |
| 39 other languages | tree-sitter tags (JS, TS, Java, Go, Rust, C, C++, C#, Ruby, PHP, Kotlin, Swift, Scala, …) | definitions, containment, calls, inheritance, imports with bindings |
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
| `kg_neighbors` | callers, callees, subclasses, readers of a table |
| `kg_traverse` | multi-hop closure; each result carries the path that reached it |
| `kg_paths` | k shortest paths between two things, across domains |
| `kg_impact` | dependents with the dependency chain, tests to run, docs to review, co-changing files |
| `kg_context` | relevance-ranked source packed into a token budget |
| `kg_query` | Cypher subset for anything else |
| `kg_schema`, `kg_refresh` | query vocabulary; incremental re-index after edits |

`kg_impact` follows dynamic dispatch. Changing `SecureCookieSessionInterface.get_signing_serializer` in Flask reports `Flask.process_response` as affected, because it calls `SessionInterface.save_session`, which the changed class overrides.

## CLI and Python

```bash
strata search "where are sessions signed"
strata show Flask.wsgi_app
strata traverse flask.app.Flask.wsgi_app -t CALLS --depth 3
strata impact flask.config.Config --depth 2
strata path docs/runbook.pdf sql/schema.sql::orders.amount
strata context "fix the daily revenue rebuild" --budget 4000
strata query 'MATCH (c:class)-[:INHERITS*1..6]->(b {name:"Field"}) RETURN count(DISTINCT c)'
strata export --format neo4j-csv -o out/          # also jsonl, graphml
```

```python
from strata.api import Strata
kg = Strata(".strata/graph.db")
kg.index(".", "s3://lake/warehouse")
kg.impact("shop.db.Database.execute", depth=4)["tests_to_run"]
```

## Query language

A read-only Cypher subset: labels (kinds, and groups such as `:symbol`, `:callable`, `:doc`, `:data`, `:test`), property maps, typed / directed / undirected relationships, variable-length paths `*m..n`, path variables, `WHERE` with `AND / OR / NOT`, comparisons, `=~`, `IN`, `STARTS WITH`, `ENDS WITH`, `CONTAINS`, `IS NULL`, and `RETURN` with `DISTINCT`, `count / collect / min / max / sum / avg`, `ORDER BY`, `SKIP`, `LIMIT`.

Two deliberate differences from Neo4j: a variable-length relationship without a path variable returns each reachable endpoint once instead of every path, and every query runs under a step budget and timeout and reports `truncated` rather than running away.

## Measured

On a 2-core container, Python 3.13.

| Repository | Files | Index time | Graph |
|---|---|---|---|
| Flask (+2,000 commits) | 218 | 3.0 s | 6.6k nodes, 16k edges |
| Django (+300 commits) | 4,292 | 26 s | 90k nodes, 334k edges |
| gin (Go) / gson (Java) / ripgrep (Rust) / got (TS) | 124 – 310 | 1.3 – 2.9 s | 3.5k – 7k nodes |

Django after indexing: no-change re-index 0.2 s; one changed file 6.6 s; graph load 0.5 s; search 14 ms; 4-hop caller closure 1.3 ms; impact of `Model.save` (3,900 dependents, 8,500 tests) 150 ms; 4,000-token context 80 ms; peak memory 450 MB; database 273 MB.

Resolution on Python: Flask 92% of references bound, Django 79%. The rest are dynamic (untyped receivers, metaclass-generated attributes) and are left unbound.

Precision on other languages: I drew 64 random `CALLS` edges with confidence ≥ 0.7 across the Go, Java, Rust and TypeScript repositories and checked each against its source line; 61 were correct, and the three misses traced to two heuristics that are now fixed. That is a small sample, not a benchmark.

## Limits you should know about

- **Non-Python resolution is heuristic.** It binds a third to a half of call sites inside a repository; most of the rest are standard-library or third-party calls, and calls on untyped local variables are skipped on purpose. For compiler-grade edges in those languages the right next step is importing SCIP indexes, which is not built yet.
- **Global passes re-run on every change.** Parsing is incremental, but symbol resolution and linking are recomputed over all references (4 – 6 s on Django). Fine per commit, slow per keystroke.
- **The default embedder is lexical, not semantic.** It is a feature-hashing embedder that needs no model. Plug in a real one with `--embedder st:<model>` or `--embedder module:function`; I could not download a model in my test environment, so that path is unexercised.
- **Single-node storage.** One SQLite file with an in-memory CSR snapshot for traversal. It was exercised to 90k nodes / 334k edges; it is not a clustered database and makes no attempt to be one. `strata export` moves the graph into Neo4j or anything else.
- **Object stores and non-SQLite databases** go through fsspec and SQLAlchemy and were tested against fsspec's in-memory filesystem and SQLite URLs only. I had no S3 bucket or Postgres to point at.
- **Not everything wired is exercised.** Tests and real-repo runs cover Python, TypeScript, JavaScript, Go, Java and Rust; the other languages use the same code path but I did not run them. Hudi, ORC, Feather and gzipped CSV are implemented and untested.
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
  link.py         cross-domain linking (docs, SQL, data, tests)
  graph.py        CSR snapshot: BFS, k-shortest paths, personalised PageRank
  search.py       hybrid retrieval          embed.py   vector layer
  query/cypher.py query parser and executor
  api.py          overview, node, traverse, paths, impact, context
  mcp_server.py   MCP stdio server          cli.py     command line
tests/            44 end-to-end tests over a workspace spanning every format
skill/            agent skill (SKILL.md) that teaches the workflow
docs/ARCHITECTURE.md
```

MIT licensed.
