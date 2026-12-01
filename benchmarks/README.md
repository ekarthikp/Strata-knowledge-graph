# Benchmarks

| Script | What it measures | Needs |
|---|---|---|
| `swebench_lite_localization.py` | File and function localisation on SWE-bench Lite from the issue text alone (LocAgent's Acc@k) | the dataset as JSON, one clone per repository |
| `rust_compiler_oracle.py` | Rust `CALLS` edges against what rustc resolved (MIR dump) | `cargo`; `build` compiles the workspace and its dependencies |

`results/swebench_lite_strata.jsonl` holds Strata's ranked files and functions for all 300 tasks
(the run reported in the top-level README), so the table can be re-scored without re-running:

    python benchmarks/swebench_lite_localization.py score --pred benchmarks/results/swebench_lite_strata.jsonl

Scoring drops the 26 tasks LocAgent drops (reference patch edits no existing function), leaving 274.
