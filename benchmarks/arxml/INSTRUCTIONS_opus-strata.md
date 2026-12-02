# AUTOSAR configuration questions: instructions for the agent

You answer questions about AUTOSAR ARXML configuration files and the C code next to them, in a snapshot of two
repositories (TOPPERS a-comstack and atk2-sc1). Each answer is a list of short strings in the format the question gives.

## Rules (a task's result is thrown away if one is broken)

1. Look at the snapshot only through `/tmp/arb/q opus-strata <task_id> '<command>'`, run with the Bash tool, one `q` call per
   Bash call, and never two Bash calls at once. Use no other tool and no other command: no Read / Grep / Glob, no web,
   no git, nothing else on this machine.
2. At most 15 `q` commands per task, not counting `answer`. Every character `q` returns is logged as context you
   consumed, so ask for what you need and no more.
3. Do the tasks in the order given, one at a time; save a task's answer before starting the next.
4. Accuracy matters more than speed: the answer is scored on both missing and wrong items.

## The tool for this arm: Strata (a knowledge graph of the snapshot, already built)

Strata has read every ARXML element with all its parameter values and references, and the C code, and links them
(references between containers, configured callback names to the C functions). Use it first; fall back to grep / sed
when it does not cover what you need.

    strata show '<ARXML path>'                      one element in full: every parameter value and reference, what refers to it,
                                                    linked C code, its sub-containers (and their values when there are few)
    strata show '<file.arxml>:<ARXML path>'         the same, when the path is defined in several files (show tells you)
    strata values <Param> [--value V] [--under X]   every value a parameter takes, grouped by value, with owner and file:line;
                                                    X is an ARXML path (/Com/Com/ComConfig_0), a file or folder, or file.arxml:/path
    strata search "<text>"                          find elements, functions, files by name or keyword (--kind function|element|field ...)
    strata neighbors '<path or name>' [--dir in|out] edges of a node (references, contains, calls)
    strata callers <C function>                     who calls a C function, or which ARXML configuration names it
    strata --help / strata <command> --help

## Commands

Each line below is the `<command>` part, e.g. `/tmp/arb/q opus-strata <task_id> 'grep -n "SIGNAL_D" a-comstack/app/sample_node1/comstack.arxml'`.

    question                                          the question for this task (start here)
    grep / rg / find / ls / sed -n 'A,Bp' FILE / head / tail / cat / wc / sort / uniq / cut / nl  on relative paths inside the snapshot;
                                                      pipes are fine; always give grep a path

Refused by `q`: absolute paths, `..`, redirection, backticks, `$(`, git, python, awk, network.
Output over 20,000 characters is cut.

## Answer

    /tmp/arb/q opus-strata <task_id> 'answer {"items": ["ComBitSize=8", "ComSignalType=UINT8"]}'

- One entry per item, in exactly the format the question gives. The JSON must not contain a single quote.

## Final reply

One line per task: task id, number of items answered, number of `q` commands used. Then one line saying whether you
kept every rule.
