"""Gold fix log for the pilot, applied after the runs (protocol: never edit gold silently).
Reads gold.json (preregistered, commit f1318d6), writes gold_v2.json. Applies to both arms equally."""
import json
g = json.load(open("gold.json"))
WM = "services/core/java/com/android/server/wm/"
FIXES = []

# F1 H02: Mockito stub call javac could not resolve (Mockito is not on the source path)
g["H02"]["rows"].append({"caller": "DisplayContentTests.testImeChildWindowFocusWhenImeLayeringTargetChanges",
                         "file": "services/tests/wmtests/src/com/android/server/wm/DisplayContentTests.java", "via": ["override:WindowState"]})
FIXES.append(("H02", "callers: 17 rows", "18 rows (+DisplayContentTests.testImeChildWindowFocusWhenImeLayeringTargetChanges)",
              "DisplayContentTests.java:2718 doReturn(true).when(imeAppTarget).isRequestedVisible(ime()); javac left it unresolved (no Mockito)",
              "all four runs listed it"))

# F2 H05: eight implementers javac missed (receiver types it could not resolve), and one abstract class that is not concrete
add = [("anon", "services/core/java/com/android/server/am/ActivityManagerService.java", 5872),
       ("anon", "services/core/java/com/android/server/am/ActivityManagerService.java", 8730),
       ("lambda", "core/java/android/os/IncidentManager.java", 772),
       ("lambda", "core/java/android/os/IncidentManager.java", 794),
       ("lambda", "services/core/java/com/android/server/pm/permission/PermissionManagerService.java", 1715),
       ("anon", "services/core/java/com/android/server/StorageManagerService.java", 2044),
       ("anon", "services/core/java/com/android/server/StorageManagerService.java", 2076),
       ("anon", WM + "WindowManagerService.java", 729)]
for k, f, ln in add:
    g["H05"]["rows"].append({"kind": k, "symbol": "", "file": f, "line": ln})
g["H05"]["rows"] = [r for r in g["H05"]["rows"] if not r["symbol"].endswith("ImportanceToken")]
FIXES.append(("H05", "45 rows incl. abstract ActivityManagerService.ImportanceToken", "52 rows: +8 anonymous classes / lambdas, -ImportanceToken (abstract, the question asks for concrete implementers)",
              "source lines listed in gold_fixes.py, each read by hand; ActivityManagerService.java:1009 `abstract class ImportanceToken`",
              "all six runs listed the 8; Opus runs left out ImportanceToken"))

# F3 H07: constructor calls count as calls (TestDisplayContent.<init> calls setRotation, so every test building a display reaches it)
v = json.load(open("/tmp/aosp/gold_ctor.json"))["H07"]
FIXES.append(("H07", f"tests: {len(g['H07']['tests'])} files", f"tests: {len(v['tests'])} files",
              "build_gold.py dropped `new` edges from the reverse call graph; rebuilt with them (constructor calls are calls by the answer convention Class.<init>)",
              "opus-A-H07 and opus-B-H07 both pointed at TestDisplayContent.<init>"))
g["H07"] = v

# F4 H10: forks the path enumeration missed (asynchronous re-entry into startServiceInnerLocked)
g["H10"]["forks"] += ["ServiceMap.rescheduleDelayedStartsLocked", "ActiveServices.schedulePendingServiceStartLocked"]
FIXES.append(("H10", "forks: deferServiceBringupIfFrozenLocked, requestStartTargetPermissionsReviewIfNeededLocked",
              "+ ServiceMap.rescheduleDelayedStartsLocked, ActiveServices.schedulePendingServiceStartLocked",
              "ActiveServices.java:1261 delayed start -> 712/744 rescheduleDelayedStartsLocked -> startServiceInnerLocked -> 1523 bringUpServiceLocked; "
              "1418-1454 deferred bring-up Runnable run from 1468 schedulePendingServiceStartLocked",
              "opus-A-H10 (both), opus-B-H10 (rescheduleDelayedStartsLocked), sonnet-B-H10"))

json.dump(g, open("gold_v2.json", "w"), indent=1)
with open("GOLD_FIXES.md", "w") as f:
    f.write("# Gold fix log (pilot, 2026-12-02)\n\nFound by: the orchestrating session, while checking items both arms disagreed on. Applied to both arms.\n"
            "Not changed: H04 keeps DisplayContent (the protocol resolves by the receiver's static type; two Opus runs left it out on a runtime argument).\n\n"
            "| Q | old | new | evidence | exposed by |\n|---|---|---|---|---|\n")
    for q, o, n, e, w in FIXES:
        f.write(f"| {q} | {o} | {n} | {e} | {w} |\n")
print(open("GOLD_FIXES.md").read())
