# Benchmark v2: agents with and without Strata on AOSP frameworks/base

Ten structural questions (H01-H10 of the "Strata benchmark v2" protocol) on a 1,650-file, 890k-line subset of AOSP
`frameworks/base` at commit `1cdfff5` (2025-03-26): `core/java/android/os`, `core/jni`,
`services/core/java/com/android/server/{am,wm,pm,notification}` with the top-level server files, and some tests.
Arm A: grep / find / file reading. Arm B: the same plus Strata. Sonnet and Opus, 3 repeats, 120 runs.

| File | What it is |
|---|---|
| `qs/H01.md` ... `qs/H10.md` | the prompts, with answer formats |
| `INSTRUCTIONS_A.md`, `INSTRUCTIONS_B.md` | what each arm's agent was told (they differ only in the tool section) |
| `q` | the gatekeeper every command went through: allowed commands, the time limit, characters logged |
| `JavacGraph.java`, `g.py`, `build_gold.py` | reference answers from javac (call graph, type hierarchy, overrides), plus hand-built JNI and registry tables |
| `gold.json` | the reference answers as preregistered (committed before any run) |
| `gold_fixes.py`, `GOLD_FIXES.md`, `gold_v2.json` | the four corrections made after the first repeat, with evidence; both arms rescored |
| `score.py` | scoring as the protocol defines it (symbol / file F1, hit@k, ordered-hop LCS, ...) |
| `runplan.json`, `runplan_r2r3.json` | randomised arm order per question, committed before the runs |
| `results/` | every saved answer, per-run scores and metrics, agent token counts, rule breaches |

Repeat 1 ran on Strata `bf4acf8` plus the Part B fixes; repeats 2 and 3 on the version with the fixes it exposed
(lambda parameter types, qualified supertypes, comments not counted as arguments, overloads with many arguments, deeper
call-chain search).

The reference answers for H01, H02, H05 and H07 come from javac without android.jar or AIDL-generated code: it resolved
86% of calls, so those answers are approximate (each was hand-checked on samples; misses found later are in the fix
log). To rerun: check out the subset into `/tmp/aosp/snap`, index it with Strata, build the oracle, then `build_gold.py`;
the scripts carry those paths at the top.
