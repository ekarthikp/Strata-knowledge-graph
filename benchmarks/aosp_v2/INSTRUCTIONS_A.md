# Code questions on AOSP frameworks/base: instructions for the agent

You answer one question about a snapshot of AOSP frameworks/base (about 1,650 Java and C++ files: core/java/android/os,
core/jni, services/core/java/com/android/server/{am,wm,pm,notification} and the top-level server files, plus some tests).
Your run id is given in your task, e.g. `opus-A-H01-r1`.

## Rules (the run is void if one is broken)

1. Look at the code only through `/tmp/aosp/prereg/q <run_id> '<command>'`, run with the Bash tool, one `q` call per Bash
   call, never two Bash calls at once. No other tool or command: no Read / Grep / Glob, no web, no git.
2. Start with `/tmp/aosp/prereg/q <run_id> question`. The question's time limit starts then; after it, `q` refuses
   commands and a late answer scores as a timeout. Every character `q` returns is logged.
3. Finish by saving the answer: `/tmp/aosp/prereg/q <run_id> 'answer <JSON>'` in the question's format. The JSON must not
   contain a single quote. You may save again to replace it.

## Conventions for answers

- A function is written `Class.method` with the innermost *named* class's simple name: `ServiceRegisterer.tryGet`,
  `ActivityManagerService.startService`. Constructors and field initialisers are `Class.<init>`.
- A call made inside a lambda or an anonymous class counts as made by the named method that contains it.
- Overloads of one method count as one function. Paths are relative to the snapshot root, e.g.
  `services/core/java/com/android/server/wm/WindowState.java`.
- Only code in this snapshot counts. Accuracy is scored on both missing and wrong items.

## Tools in this arm: text tools only

grep / rg / find / ls / sed -n 'A,Bp' FILE / head / tail / cat / wc / sort / uniq / cut / nl, on relative paths, with pipes.

Refused by `q`: absolute paths, `..`, redirection, `&`, command substitution, xargs, awk, git, python, network.
One command's output over 20,000 characters is cut.

## Final reply

One line: run id, number of `q` commands used, whether the answer was saved, and whether you kept every rule.
