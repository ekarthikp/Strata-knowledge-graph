# Gold fix log (pilot, 2026-12-02)

Found by: the orchestrating session, while checking items both arms disagreed on. Applied to both arms.
Not changed: H04 keeps DisplayContent (the protocol resolves by the receiver's static type; two Opus runs left it out on a runtime argument).

| Q | old | new | evidence | exposed by |
|---|---|---|---|---|
| H02 | callers: 17 rows | 18 rows (+DisplayContentTests.testImeChildWindowFocusWhenImeLayeringTargetChanges) | DisplayContentTests.java:2718 doReturn(true).when(imeAppTarget).isRequestedVisible(ime()); javac left it unresolved (no Mockito) | all four runs listed it |
| H05 | 45 rows incl. abstract ActivityManagerService.ImportanceToken | 52 rows: +8 anonymous classes / lambdas, -ImportanceToken (abstract, the question asks for concrete implementers) | source lines listed in gold_fixes.py, each read by hand; ActivityManagerService.java:1009 `abstract class ImportanceToken` | all six runs listed the 8; Opus runs left out ImportanceToken |
| H07 | tests: 9 files | tests: 56 files | build_gold.py dropped `new` edges from the reverse call graph; rebuilt with them (constructor calls are calls by the answer convention Class.<init>) | opus-A-H07 and opus-B-H07 both pointed at TestDisplayContent.<init> |
| H10 | forks: deferServiceBringupIfFrozenLocked, requestStartTargetPermissionsReviewIfNeededLocked | + ServiceMap.rescheduleDelayedStartsLocked, ActiveServices.schedulePendingServiceStartLocked | ActiveServices.java:1261 delayed start -> 712/744 rescheduleDelayedStartsLocked -> startServiceInnerLocked -> 1523 bringUpServiceLocked; 1418-1454 deferred bring-up Runnable run from 1468 schedulePendingServiceStartLocked | opus-A-H10 (both), opus-B-H10 (rescheduleDelayedStartsLocked), sonnet-B-H10 |
