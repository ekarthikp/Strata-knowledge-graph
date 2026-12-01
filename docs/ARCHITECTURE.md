# Architecture

## Pipeline

```
sources ──► artifacts ──► extractors ──► store ──► resolve ──► link ──► embed ──► snapshot ──► tools
 dir / git     files,       nodes,       SQLite    refs to     docs, SQL,  vectors    CSR in     MCP, CLI,
 fsspec / db   lake tables  edges, refs            edges       data, tests            memory     Python
```

1. **Sources.** A source is a directory, a git remote (cloned into a cache), an fsspec URL or a database URL. Each gets a name that prefixes every node uid.
2. **Artifacts.** The unit of incremental work. Usually one file; a lake table directory or a database catalog is one artifact. An artifact is re-extracted only when its content hash (or, above 64 MB and for remote files, its size and mtime signature) changes. Vanished artifacts are deleted with everything they own.
3. **Extractors** run in a process pool and return plain records: nodes, edges whose endpoints are in the same artifact, and **refs** for everything that points elsewhere.
4. **Store.** One writer, one SQLite file in WAL mode.
5. **Resolve** binds code refs to definitions with whole-graph knowledge.
6. **Link** connects the domains: docs to code and data, code to data, data to data, tests to code.
7. **Embed** fills in vectors for nodes that lack them.
8. **Snapshot.** Queries run on an in-memory CSR copy of the edges, rebuilt when `graph_version` changes.

Steps 5 – 7 are skipped when no artifact changed.

## Data model

Nodes have exactly one kind; edges exactly one type, a confidence and an origin.

```
repo ─CONTAINS─► dir ─► module ─► class ─► method / field        document ─► section ─► chunk
                          │         │                              datasource ─► table ─► column
                       function   INHERITS / OVERRIDES             author ─AUTHORED─► commit ─MODIFIES─► file
```

Node uids are stable and readable: `flask:src/flask/app.py::Flask.run`, `shop:docs/api.rst::§api-reference/etl~1`, `shop:lake/events/::events.customer_id`, `ext:requests.get`.

| Layer | Edges |
|---|---|
| Structure | `CONTAINS` |
| Code | `IMPORTS CALLS INSTANTIATES INHERITS IMPLEMENTS OVERRIDES USES_TYPE DECORATED_BY RAISES READS WRITES REFERENCES` |
| Tests | `TESTS` |
| Docs | `MENTIONS DOCUMENTS LINKS_TO` |
| Data | `FOREIGN_KEY DERIVES_FROM JOINABLE SAME_AS USES_COLUMN` |
| History | `AUTHORED MODIFIES CO_CHANGES` |
| Dependencies | `DEPENDS_ON` |

## Why refs are kept

Extractors cannot resolve a reference to another file, so they emit a ref: *source node, edge type, name, ordered candidates*. Refs are stored permanently. That makes resolution a pure function of the refs table, re-runnable at any time without re-parsing, and it is what lets a reference in repository A bind to a definition in repository B indexed later.

A Python ref's candidates record what the extractor already worked out locally:

| scheme | meaning |
|---|---|
| `q:pkg.mod.name` | absolute name, from the scope chain and import table |
| `m:Type::a.b` | member `a.b` of `Type`, looked up through the MRO and attribute types |
| `s:Type::m` | member of the bases of `Type` (`super()`) |
| `mod:pkg.mod` | module import |
| `n:name` | unbound bare name, used only when unique (`a:name`, an attribute on an untyped receiver, is recorded but never bound: it was right 14% of the time) |

`Type` is a *type reference*: a class, or a callable whose return type should be used, or `T::member` for "whatever that member is or returns". The resolver completes these with global knowledge: re-export chains through `__init__.py`, a depth-first MRO walk, `self.x = Foo()` attribute types, return annotations.

Tree-sitter refs carry a name, the call's qualifier (`fmt` in `fmt.Println`, `this.repo` in `this.repo.get`) and the enclosing class. The resolver tries, in order: the file's import bindings and namespaces, the enclosing class and its bases, field types, the package directory (Go, JVM, C#, Swift), files reached by imports, and finally a name that is unique in the source. Each step has its own confidence. Capitalised qualifiers that name no known type, calls on complex expressions, language builtins and short common method names are never guessed.

## Linking

- **Docs.** While chunking, identifier-shaped tokens are recorded with the style they appeared in: Sphinx role, inline code, code block or prose. The linker matches them against qualified names, then dotted suffixes, then unique bare names, and multiplies style confidence by match confidence. Autodoc directives become `DOCUMENTS`.
- **Embedded SQL.** String literals that parse as SQL yield `READS` / `WRITES` from the enclosing function, and `DERIVES_FROM` lineage for `INSERT … SELECT`. Tables that appear only in SQL text get placeholder nodes so the code-to-data hop exists even without a catalog.
- **Literals.** File paths and table names passed to data-access calls, and column names used alongside a table the function already touches.
- **Joinability.** Columns keep a bottom-k sketch of their distinct values. Same-named key columns, and `x_id` → `xs.id` naming, become `JOINABLE` with confidence raised by estimated value overlap and dropped when values are disjoint.
- **Same table, several descriptions.** DDL, a CSV and a live table with matching names and overlapping columns are tied with `SAME_AS`.
- **Tests.** What each test function calls, instantiates or references in non-test code.

## Query engine

All multi-hop work happens on numpy arrays.

- **BFS** expands a whole frontier per step and keeps, for every node, the highest-confidence parent, so each result can show the path that reached it.
- **Paths.** A reverse BFS from the target gives exact remaining distances; the forward search only steps toward the target. Directories, packages, commits and authors are excluded as intermediates so two things are never "connected" merely by living in one folder.
- **Personalised PageRank** spreads relevance from search hits along typed, weighted edges. Context packing divides by global PageRank so popular hubs do not crowd out what is specific to the task.
- **StrataQL** picks the most selective node pattern as the anchor (pushing `WHERE` equality and prefix filters into indexed lookups), expands outward in both directions, and prunes with single-variable predicates as soon as a variable binds.

## Extending

- **A language:** add its extension to `EXT_LANG` in `extract/treesitter.py`. If its grammar ships a tags query it works; add an import parser to `_IMPORTERS` for import-aware resolution.
- **A file format:** write `extract(ctx) -> Extraction`, register it in `extract/__init__.py`.
- **An embedder:** any `list[str] -> array[n, d]` callable via `--embedder module:function`.
- **After changing an extractor:** bump `EXTRACT_VERSION` in `pipeline.py`; existing graphs re-extract on the next run.

## Compiler oracle (SCIP)

When a source has a SCIP index, its occurrences are loaded into an `oracle` table keyed by *(file, line, name as written)*. During resolution every reference is first looked up there. A hit replaces all heuristics: the target is the node at the definition position the compiler reports (confidence 1.0), or an external symbol named `package.Type.member`. If the compiler binds the name to something the graph does not model (a parameter, a property signature), no edge is made. If the file is covered but the compiler has no symbol at that position, heuristics still run but are capped at 0.5.

Strata's extractors keep doing what a SCIP index does not: classifying the reference (call, inheritance, type use, read, write) and attributing it to the enclosing function.

The same comparison run in reverse is the accuracy test for the heuristic resolver: resolve once with the oracle and once without, and diff the edge sets.

## Not built

Incremental symbol resolution; OCR and media; an approximate-nearest-neighbour index; clustering or replication; local type inference for non-Python languages (use SCIP instead).
