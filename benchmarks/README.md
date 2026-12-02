# Benchmarks

| Script | What it measures | Needs |
|---|---|---|
| `swebench_lite_localization.py` | File and function localisation on SWE-bench Lite from the issue text alone (LocAgent's Acc@k) | the dataset as JSON, one clone per repository |
| `rust_compiler_oracle.py` | Rust `CALLS` edges against what rustc resolved (MIR dump) | `cargo`; `build` compiles the workspace and its dependencies |
| `clang_oracle.py` | C and C++ `CALLS` edges against the calls clang resolved (JSON syntax-tree dump; nothing is linked or run) | `clang` / `clang++` on the path, include directories and defines of the project |
| `compare_calls.py` | Strata's and Graphify's call edges against the same compiler list, with one scorer | a Strata graph and a Graphify `graph.json` of the same code |
| `JavacCalls.java` + `callscore.py` | Java `CALLS` edges against the methods javac resolved (parse and attribute only) | a JDK; missing dependencies only cost the calls into them |

    python benchmarks/clang_oracle.py build --root DIR --out calls.json [--lang c++] [-I include] [-D X] [--headers]
    python benchmarks/clang_oracle.py score --root DIR --calls calls.json --show 20
    java benchmarks/JavacCalls.java ROOT calls.json src/main/java
    python benchmarks/callscore.py --calls calls.json --root ROOT --langs java

`callscore.py` matches by position (the caller is the function whose lines contain the call, the callee the
function whose lines contain the definition), treats a function written once per `#if` branch as one function,
and leaves out of precision the edges the compiler resolved no same-named call for (untaken `#if` code,
uninstantiated templates) - it prints how many.

`results/swebench_lite_strata.jsonl` holds Strata's ranked files and functions for all 300 tasks
(the run reported in the top-level README), so the table can be re-scored without re-running:

    python benchmarks/swebench_lite_localization.py score --pred benchmarks/results/swebench_lite_strata.jsonl

Scoring drops the 26 tasks LocAgent drops (reference patch edits no existing function), leaving 274.
