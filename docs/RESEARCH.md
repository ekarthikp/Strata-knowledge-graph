# Research notes

What the literature says, what Strata took from it, and what the measurements showed. Every change below was kept or dropped on numbers from `strata eval` or from a comparison with compiler output, not on the reputation of the paper.

## 1. Graphs for code agents

| Work | Idea | In Strata |
|---|---|---|
| [LocAgent](https://arxiv.org/abs/2503.09089) (ACL 2025) | A heterogeneous graph of files, classes and functions with import / invoke / inherit edges lets an agent localise code by multi-hop search | Same graph shape, plus docs, data and history. Added `kg_locate`: issue text in, ranked files and symbols out |
| [CodexGraph](https://arxiv.org/abs/2408.03910) (NAACL 2025) | Give the agent a graph database and let it write queries | `kg_query` (Cypher subset) was already there; unchanged |
| [RepoGraph](https://arxiv.org/abs/2410.14684) (ICLR 2025) | Line-level definition / reference graph and ego-graph retrieval | Every node and edge already carries `path:line`; unchanged |

**Measured.** The commit-replay benchmark in `evals.py` (commit subject as query, files it changed as gold) on Flask, requests and click:

- Graph expansion over BM25: all gold files in the top 10 rises 0.68 → 0.85, 0.90 → 0.98 and 0.88 → 0.95. Top-1 does not move.
- Matching identifiers named inside the query: +0.02 on Flask top-1, nothing elsewhere. Kept because it is free.
- Making each file searchable by an outline of what it defines, together with turning hub damping off for file ranking: +0.02 top-1 and +0.02 hit@10 on Flask, +0.02 top-1 on the other two. Kept. (In a separate sweep, damping alone was slightly worse for file ranking; it is still used in `context`, where it stops popular classes crowding out specifics.)
- Blend weight and per-file decay: flat within noise. Left at defaults rather than tuned to one repository.

## 2. Retrieval over graphs

| Work | Idea | In Strata |
|---|---|---|
| [HippoRAG](https://arxiv.org/abs/2405.14831) (NeurIPS 2024), [HippoRAG 2](https://arxiv.org/abs/2502.14802) (ICML 2025) | Seed Personalised PageRank with the query's concepts so retrieval is multi-hop in one step; v2 puts passages in the graph | `context` and `locate` seed PPR from search hits over typed, weighted edges; doc passages are graph nodes linked to the symbols they mention |
| [GraphRAG](https://arxiv.org/abs/2404.16130) (Microsoft, 2024) | Partition the graph into communities and summarise each, to answer questions about the corpus as a whole | `kg_architecture`: Louvain communities over the resolved file-dependency graph, described by computed facts (directory, PageRank-central symbols, distinctive vocabulary, inter-component references) rather than generated text |

GraphRAG uses Leiden; a [2026 analysis](https://arxiv.org/abs/2603.05207) argues modularity methods are unstable on sparse, low-degree graphs. File-dependency graphs are comparatively dense, and the implementation here is deterministic (fixed visiting order, ties to the lower id), so the same repository always yields the same components. Not evaluated against a labelled architecture; treat the output as a map, not a ground truth.

## 3. Call-graph construction

| Work | Idea | In Strata |
|---|---|---|
| [PyCG](https://arxiv.org/abs/2103.00587) (ICSE 2021) | Track assignment relations between identifiers to resolve calls in Python; reports about 99% precision and 70% recall on its own benchmarks | The Python resolver follows the same principle through scopes, imports, attribute types and return annotations |
| Class Hierarchy Analysis (Dean, Grove, Chambers, ECOOP 1995) | A call to `Base.m` may dispatch to any override | `impact` follows `OVERRIDES` so callers of a base method count as dependents of each override |
| [SCIP](https://github.com/sourcegraph/scip) (Sourcegraph) | Compiler-backed indexers emit the exact symbol for every identifier occurrence | New: SCIP import as a resolution oracle (`scip.py`) |

**Measured against compiler output** (Flask with scip-python, `got` with scip-typescript):

| | precision | recall |
|---|---|---|
| Python `CALLS` | 0.97 | 0.97 |
| TypeScript `CALLS`, as first released | 0.63 | 0.93 |
| TypeScript `CALLS`, after the changes below | 0.91 | 0.85 |

PyCG's figures are from a different benchmark and are not comparable to these.

The comparison gave precision per rule, which decided what stayed:

| Rule | Share the compiler agrees with | Decision |
|---|---|---|
| import binding / own class member | 0.96 – 1.00 | keep |
| same file | 0.92 | keep |
| inferred receiver type, inherited member | 0.93 – 0.99 | keep |
| name unique in the source (function) | 0.70 | keep at 0.5 |
| unique method among imported files, unknown receiver | 0.47 | keep at 0.45 |
| unique method anywhere in the source, unknown receiver | 0.09 | deleted |
| two or three same-named candidates | under 0.08 | deleted |
| Python attribute name on an untyped receiver | 0.14 | deleted |

It also exposed three bugs no spot check had found: a name imported from an external package was being bound to an in-repo function of the same name; functions nested inside functions were treated as importable; and a default import was bound to "the only top-level definition" instead of the file's declared default export.

### Rust, measured against rustc

A SCIP index for Rust needs rust-analyzer. The compiler alone is enough for calls: `rustc --emit=mir -Zmir-include-spans=yes -Ztrim-diagnostic-paths=no` prints, for every function it builds, each call with its fully resolved callee and source span. `benchmarks/rust_compiler_oracle.py` builds every workspace package that way (test profile, so `#[cfg(test)]` code is included) and compares caller → callee pairs with Strata's `CALLS` edges.

| ripgrep, 10 crates | precision | recall |
|---|---|---|
| generic tree-sitter rules | 0.93 | 0.31 |
| + crate / module paths, typed receivers, return types, macro arguments | 0.99 | 0.83 |

Per confidence level the compiler agrees with 1.00 (0.95), 0.99 (0.9), 1.00 (0.85), 1.00 (0.8) and 0.90 (0.45, the unique-method guess) of the edges. Two generic rules were wrong for Rust and are now off for it: "lower-case receiver inside a method means the enclosing type" (right 26% of the time; Rust always spells that receiver `self`, the rest were delegation to a wrapped value) and "bare call may be an inherited method". The method is approximate in three ways: owners are matched by type or trait name plus crate, not by definition location; macros are expanded before MIR exists, so edges to `macro_rules!` definitions are not scored; and code the compiler did not build is ignored on both sides. The resolver was developed on ripgrep; two other projects were parsed without error but not compiled and compared.

### SWE-bench Lite localisation, no model in the loop

Protocol and comparison table are in the README. What the misses look like (development split, 62 tasks): in most, the gold file is at rank 2 – 6 behind a file the issue *names* (the reporter describes the symptom's location, the fix is in a collaborator); in a minority the issue shares no vocabulary with the fix at all. The first kind is where an agent's "open it and read" step earns its accuracy; neither kind is fixed by more graph spreading, which is why the graph row matches the text row on files and only helps at function granularity.

## 4. Data discovery

| Work | Idea | In Strata |
|---|---|---|
| [LSH Ensemble](https://arxiv.org/abs/1603.07410) (VLDB 2016), [JOSIE](https://www.cs.utoronto.ca/~fnargesian/JOSIE_Overlap_Set_Similarity_Search_for_Finding_Joinable_Tables_in_Data_Lakes.pdf) (SIGMOD 2019) | Joinability is set *containment*, not Jaccard similarity: a small key set fully inside a large one is perfectly joinable | `JOINABLE` confidence now uses containment estimated from the bottom-k sketches and distinct counts |
| Aurum (ICDE 2018) | Profile columns once (cardinality, MinHash) and build a graph of how they relate | Already the design of the column profiler and linker |

Not benchmarked: I had no labelled join corpus. The change is covered by a unit test (20 keys inside 60 score above 0.9; Jaccard would give 0.33).

## 5. Looked at, not adopted

- **LLM-extracted entities and relations** (GraphRAG, HippoRAG indexing). Deterministic extraction is cheaper, reproducible and auditable. An LLM pass for prose-only corpora remains a reasonable optional layer.
- **Learned or dense retrieval as the default.** No model could be downloaded in the build environment, so nothing was measured; the hook is `--embedder`.
- **Agent fine-tuning** (LocAgent's second contribution). Out of scope for an index.
- **Incremental resolution.** Still recomputed globally (about 4 s on Django). The oracle comparison would make a correctness test for it straightforward: incremental and full results must be identical.

## Reproducing

```bash
strata eval                                    # localisation, on any indexed repo with history
npx @sourcegraph/scip-typescript index         # or scip-python / scip-java / rust-analyzer scip
strata index . --scip index.scip               # compiler-grade graph

python benchmarks/rust_compiler_oracle.py build <cargo workspace> --out mir/    # needs cargo; runs the project's build
python benchmarks/rust_compiler_oracle.py score <cargo workspace> --mir mir/
python benchmarks/swebench_lite_localization.py run --data lite.json --repos repos/ --out strata.jsonl
python benchmarks/swebench_lite_localization.py score --pred strata.jsonl --locagent loc_outputs.jsonl --by-repo
```
