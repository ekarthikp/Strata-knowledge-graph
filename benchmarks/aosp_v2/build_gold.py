"""Gold answers for the Strata benchmark v2 pilot (AOSP frameworks/base subset).

Built from the javac reference graph (oracle/JavacGraph.java, run with android.jar absent and the rest of
core/java and services/core/java on the source path) plus hand-picked registration and JNI tables.
Nothing here reads Strata or any agent output.
"""
import collections, json, os, pickle, re, subprocess, sys
sys.path.insert(0, os.path.dirname(__file__))
from g import G, in_snap  # noqa: F401  (G is needed to unpickle)

g = pickle.load(open("/tmp/aosp/oracle/g.pkl", "rb"))
M = g.M
SNAP = "/tmp/aosp/snap"
is_test = lambda f: "/tests/" in f
gold, notes = {}, {}


def one(cls, name, line=None):
    ks = [k for k in g.find(cls, name) if line is None or M[k]["line"] == line]
    assert len(ks) == 1, (cls, name, ks)
    return ks[0]


def callers_cha(x):
    """Callers of x, plus callers of every method x overrides (a call through the base can reach x)."""
    out = set(g.callers.get(x, ()))
    for b in g.overrides.get(x, ()):
        out |= g.callers.get(b, set())
    return out


def rclose(k, depth=None):
    dist, front = {k: 0}, [k]
    while front and (depth is None or dist[front[0]] < depth):
        nxt = []
        for x in front:
            for c in callers_cha(x):
                if c not in dist:
                    dist[c] = dist[x] + 1
                    nxt.append(c)
        front = nxt
    return dist


def fileof(k):
    return M[k]["file"] if k in M else k.rsplit(":", 1)[0]


def symof(k):
    if k in M:
        return g.sym(k)
    f = k.rsplit(":", 1)[0]  # field initialiser / static block: ClassName.<init>
    return os.path.basename(f)[:-5] + ".<init>"


def enclosing(file, line):
    best = None
    for k, m in M.items():
        if m["file"] == file and m["line"] <= line <= m["end"] and (best is None or m["line"] > M[best]["line"]):
            best = k
    if best is None:
        return None
    return M[best]["named"] if M[best]["named"] in M else best


# ---------------- H01: transitive callers, depth 3
t = one("android.os.ServiceManager", "checkService")
d = rclose(t, 3)
rows = {}
for k, dep in d.items():
    if k == t:
        continue
    s_ = (symof(k), fileof(k))
    if s_ not in rows or dep < rows[s_]["depth"]:
        rows[s_] = {"symbol": s_[0], "file": s_[1], "depth": dep}
gold["H01"] = {"target": "android.os.ServiceManager.checkService (core/java/android/os/ServiceManager.java:274)",
               "rows": sorted(rows.values(), key=lambda r: (r["depth"], r["symbol"]))}

# ---------------- H02: override-aware callers
b = one("com.android.server.wm.InsetsTarget", "isRequestedVisible")
over = set()
todo = [b]
while todo:
    x = todo.pop()
    for y in g.overridden_by.get(x, ()):
        if y not in over and in_snap(M[y]["file"]):
            over.add(y)
            todo.append(y)
rows = {}
for c in g.callers.get(b, ()):
    rows.setdefault((symof(c), fileof(c)), {"caller": symof(c), "file": fileof(c), "via": set()})["via"].add("base")
for o in over:
    cls = M[o]["cls"].rsplit(".", 1)[-1].split("$")[-1]
    for c in g.callers.get(o, ()):
        rows.setdefault((symof(c), fileof(c)), {"caller": symof(c), "file": fileof(c), "via": set()})["via"].add("override:" + cls)
gold["H02"] = {"target": "com.android.server.wm.InsetsTarget.isRequestedVisible",
               "overrides": sorted(g.sym(o) for o in over),
               "rows": [dict(r, via=sorted(r["via"])) for r in sorted(rows.values(), key=lambda r: r["caller"])]}

# ---------------- H03: negative / absence, four methods
h3 = []
for cls, name, line, near in (("android.os.UpdateLock", "setReferenceCounted", None, "PowerManager.WakeLock.setReferenceCounted"),
                              ("com.android.server.notification.NotificationUsageStats$SingleNotificationStats", "onCancel", None, "other onCancel methods"),
                              ("android.os.ThreadLocalWorkSource", "restore", None, ""),
                              ("com.android.server.am.BroadcastConstants", "startObserving", None, "")):
    k = one(cls, name, line)
    own = M[k]["file"]
    allsites = [c for c in g.calls if c["callee"] == k]  # every compiled file, not only the snapshot
    outside = sorted({symof(g.named_of(c["caller"], c["named"])) for c in allsites if c["file"] != own and in_snap(c["file"])})
    h3.append({"method": g.sym(k), "file": own, "answer": "yes" if outside else "no", "callers": outside,
               "calls_anywhere_compiled": len(allsites), "nearmiss_hint": near})
gold["H03"] = {"methods": h3}

# ---------------- H04: name collision, which definitions run at one call site
site = ("services/core/java/com/android/server/wm/WindowContainer.java", 1137)
callee = [c for c in g.calls if (c["file"], c["line"]) == site and c["kind"] == "call"]
assert len(callee) == 1, callee
k = callee[0]["callee"]
over = set()
todo = [k]
while todo:
    x = todo.pop()
    for y in g.overridden_by.get(x, ()):
        if y not in over:
            over.add(y)
            todo.append(y)
defs = [k] + sorted(over)
gold["H04"] = {"site": f"{site[0]}:{site[1]}", "name": M[k]["name"],
               "definitions_with_name": sorted({g.sym(x) for x, m in M.items() if m["name"] == M[k]["name"] and in_snap(m["file"])}),
               "rows": [{"class": M[x]["cls"].rsplit(".", 1)[-1], "file": M[x]["file"]} for x in defs],
               "reason": "child is declared as E extends WindowContainer, so the call is virtual on WindowContainer: "
                         "it runs WindowContainer.onDisplayChanged or any override in a subclass, chosen by the child's runtime class."}

# ---------------- H05: implementers of IBinder.DeathRecipient
I = "android.os.IBinder$DeathRecipient"
types = [t for t in g.T if in_snap(t["file"])]
impl_cls = {}
changed = True
targets = {I}
while changed:  # sub-interfaces and classes inheriting from implementers
    changed = False
    for t in types:
        if t["kind"] in ("class", "interface", "enum", "record", "anon") and t["name"] and t["name"] not in targets and set(t["supers"]) & targets:
            if t["kind"] != "anon":
                targets.add(t["name"])
                changed = True
rows = []
for t in types:
    if not set(t["supers"]) & targets:
        continue
    if t["kind"] in ("class", "enum", "record"):
        direct = I in t["supers"]
        rows.append({"kind": "class" if direct else "inherited", "symbol": t["name"].rsplit(".", 1)[-1].replace("$", "."), "file": t["file"], "line": t["line"]})
    elif t["kind"] in ("anon", "lambda", "mref"):
        if I not in t["supers"]:
            continue
        rows.append({"kind": {"mref": "lambda"}.get(t["kind"], t["kind"]), "symbol": t["name"] if t["kind"] != "lambda" else "", "file": t["file"], "line": t["line"]})
gold["H05"] = {"interface": "android.os.IBinder.DeathRecipient", "rows": sorted(rows, key=lambda r: (r["kind"], r["file"], r["line"]))}

# ---------------- H06: JNI boundary
k = one("android.os.Process", "killProcessGroup")
gold["H06"] = {"java_method": "android.os.Process.killProcessGroup (native)",
               "java_callers": sorted({symof(g.named_of(c["caller"], c["named"])) for c in g.sites.get(k, [])}),
               "native_impl": {"symbol": "android_os_Process_killProcessGroup", "file": "core/jni/android_util_Process.cpp"},
               "native_callees": ["jniThrowExceptionFmt", "killProcessGroup"],
               "evidence": 'core/jni/android_util_Process.cpp:1397 {"killProcessGroup", "(II)I", (void*)android_os_Process_killProcessGroup}; body lines 1305-1313'}

# ---------------- H07: change impact with tests
k = one("com.android.server.wm.DisplayRotation", "setRotation")
d = rclose(k)
files = {M[k]["file"]} | {c["file"] for c in g.sites.get(k, [])} | {M[o]["file"] for o in set(g.overridden_by.get(k, ())) | set(g.overrides.get(k, ())) if o in M}
tests = {fileof(x) for x in d if is_test(fileof(x))}
fdist = {}
for x, dep in d.items():
    f = fileof(x)
    fdist[f] = min(fdist.get(f, 99), dep)
gold["H07"] = {"target": "com.android.server.wm.DisplayRotation.setRotation", "files": sorted(files), "tests": sorted(tests),
               "file_distance": dict(sorted(fdist.items(), key=lambda x: (x[1], x[0])))}

# ---------------- H08: bug localisation (fix 75f4458cb2, run on its parent 91edc7f69a)
gold["H08"] = {"fix_commit": "75f4458cb2", "parent": "91edc7f69a86fc2566e812e6132c2fa035a668a4",
               "files": ["services/core/java/com/android/server/wm/ContentRecorder.java"],
               "symbols": ["ContentRecorder.retrieveRecordedWindowContainer"]}

# ---------------- H09: LocalServices registrations from com.android.server (top level) and .notification
regs = [  # file, line, interface, implementation (as written in the source)
    ("services/core/java/com/android/server/DropBoxManagerService.java", 413, "DropBoxManagerInternal", "DropBoxManagerInternalImpl"),
    ("services/core/java/com/android/server/SensorNotificationService.java", 67, "SensorNotificationService", "SensorNotificationService"),
    ("services/core/java/com/android/server/StorageManagerService.java", 2018, "StorageManagerInternal", "StorageManagerInternalImpl"),
    ("services/core/java/com/android/server/GestureLauncherService.java", 221, "GestureLauncherService", "GestureLauncherService"),
    ("services/core/java/com/android/server/CachedDeviceStateService.java", 66, "CachedDeviceState.Readonly", "Readonly"),
    ("services/core/java/com/android/server/UiModeManagerService.java", 546, "UiModeManagerInternal", "LocalService"),
    ("services/core/java/com/android/server/BatteryService.java", 491, "BatteryManagerInternal", "LocalService"),
    ("services/core/java/com/android/server/SerialService.java", 83, "SerialManagerInternal", "<anonymous>"),
    ("services/core/java/com/android/server/BinderCallsStatsService.java", 271, "BinderCallsStatsService.Internal", "Internal"),
    ("services/core/java/com/android/server/LooperStatsService.java", 210, "LooperStats", "LooperStats"),
    ("services/core/java/com/android/server/notification/NotificationManagerService.java", 2856, "NotificationManagerInternal", "<anonymous>"),
]
uses = collections.defaultdict(set)
for root, _, fs in os.walk(SNAP):
    for fn in fs:
        if not fn.endswith(".java"):
            continue
        path = os.path.join(root, fn)
        rel = os.path.relpath(path, SNAP)
        if is_test(rel):
            continue
        lines = open(path, errors="replace").read().split("\n")
        for i, l in enumerate(lines):
            for _, _, iface, _ in regs:
                if re.search(r"\b" + re.escape(iface) + r"\.class", l):
                    ctx = " ".join(lines[max(0, i - 2):i + 1])
                    if re.search(r"getService\s*\(|getLocalService\s*\(", ctx) and not re.search(r"addService|publishLocalService", ctx):
                        e = enclosing(rel, i + 1)
                        uses[iface].add(symof(e) if e else rel)
gold["H09"] = {"registry": "com.android.server.LocalServices", "rows": [
    {"interface": iface, "impl": impl, "registered_at": symof(enclosing(f, ln)), "file": f, "line": ln, "invoked_from": sorted(uses[iface])}
    for f, ln, iface, impl in regs]}

# ---------------- H10: multi-hop path
gold["H10"] = {"entry": "ActivityManagerService.startService", "sink": "ActiveServices.bringUpServiceLocked",
               "path": ["ActivityManagerService.startService", "ActiveServices.startServiceLocked", "ActiveServices.startServiceInnerLocked",
                        "ActiveServices.bringUpServiceLocked"],
               "forks": ["ActiveServices.deferServiceBringupIfFrozenLocked", "ActiveServices.requestStartTargetPermissionsReviewIfNeededLocked"],
               "evidence": "ActivityManagerService.java:13738 -> ActiveServices.java:918/929/939 (overload chain) -> 1157 -> 1301 -> 1523; "
                           "forks at ActiveServices.java:1135 (frozen package: bring-up deferred, later 1440) and 1148 (permission review: bring-up after review, 1347)"}

json.dump(gold, open(os.path.join(os.path.dirname(__file__), "gold.json"), "w"), indent=1, default=sorted)
for q, v in gold.items():
    n = len(v.get("rows", v.get("methods", v.get("java_callers", v.get("files", [])))))
    print(q, n)
