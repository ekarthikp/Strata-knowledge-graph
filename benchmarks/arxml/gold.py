import sys, re, json, glob, os
sys.path.insert(0, "/tmp/arb")
from ecuc import load
S = "/tmp/arb/snap/"
def by(c, d): return {p.rsplit("/",1)[-1]: v for p, v in c.items() if v["def"] == d}
def p1(v, k): return (v["params"].get(k) or [None])[0]
def leaf(x): return x.rstrip("/").rsplit("/",1)[-1]
G = {}
n1 = load(S + "a-comstack/app/sample_node1/comstack.arxml")
perf = load(S + "a-comstack/com/performance/com.arxml")
os1 = load(S + "atk2-sc1/sample/sample1.arxml")
sd = by(n1, "ComSignal")["SIGNAL_D"]
G["a01"] = [f"{k}={p1(sd,k)}" for k in ("ComBitSize","ComSignalType","ComTransferProperty","ComSignalInitValue","ComSignalDataInvalidValue","ComTimeout")]
ps = by(perf, "ComSignal")
G["a02"] = sorted(n for n, v in ps.items() if p1(v,"ComTransferProperty") == "PENDING")
G["a03"] = sorted(n for n, v in ps.items() if p1(v,"ComBitSize") == "1")
def chain(sig):
    ip = [(n, v) for n, v in by(n1,"ComIPdu").items() if any(leaf(r)==sig for r in v["refs"].get("ComIPduSignalRef",[]))]
    (ipn, ipv), = ip
    pdu = leaf(ipv["refs"]["ComPduIdRef"][0])
    out = [f"ipdu={ipn}", f"direction={p1(ipv,'ComIPduDirection')}", f"pdu={pdu}"]
    for p, v in n1.items():
        if v["def"] == "PduRSrcPdu" and any(leaf(r)==pdu for r in v["refs"].get("PduRSrcPduRef",[])):
            out.append(f"routingpath={leaf(p.rsplit('/',1)[0])}")
    for kind, ref, cid in (("CanIfTxPduCfg","CanIfTxPduRef","CanIfTxPduCanId"),("CanIfRxPduCfg","CanIfRxPduRef","CanIfRxPduCanId")):
        for n, v in by(n1, kind).items():
            if any(leaf(r)==pdu for r in v["refs"].get(ref,[])):
                out += [f"canif={n}", f"canid={p1(v,cid)}"]
    return out
G["a04"] = chain("SIGNAL_J")
G["a05"] = chain("SIGNAL_M")
src = open(S + "a-comstack/app/sample_node1/Rte_Cbk.c").read().splitlines()
def defline(lines, fn, pat=None):
    pat = pat or rf"^\s*void\s+{fn}\s*\("
    return [i+1 for i, l in enumerate(lines) if re.search(pat, l) and not l.rstrip().endswith(";")]
G["a06"] = []
for k in ("ComNotification","ComInvalidNotification","ComTimeoutNotification","ComErrorNotification"):
    f = p1(sd, k)
    if f:
        (ln,) = defline(src, f)
        G["a06"].append(f"{k}={f}@a-comstack/app/sample_node1/Rte_Cbk.c:{ln}")
G["a07"] = []
for p, v in os1.items():
    if v["def"] == "OsAlarm":
        a = p.rsplit("/",1)[-1]
        for q, w in os1.items():
            if q.startswith(p + "/OsAlarmAction/"):
                d = w["def"]
                if d == "OsAlarmActivateTask": G["a07"].append(f"{a}=ACTIVATETASK:{leaf(w['refs']['OsAlarmActivateTaskRef'][0])}")
                if d == "OsAlarmSetEvent": G["a07"].append(f"{a}=SETEVENT:{leaf(w['refs']['OsAlarmSetEventTaskRef'][0])}/{leaf(w['refs']['OsAlarmSetEventRef'][0])}")
                if d == "OsAlarmCallback": G["a07"].append(f"{a}=CALLBACK:{p1(w,'OsAlarmCallbackName')}")
                if d == "OsAlarmIncrementCounter": G["a07"].append(f"{a}=INCREMENTCOUNTER:{leaf(w['refs']['OsAlarmIncrementCounterRef'][0])}")
G["a08"] = sorted(f"{n}={p1(v,'OsTaskPriority')}" for n, v in by(os1,"OsTask").items() if any(leaf(r)=="CntRes" for r in v["refs"].get("OsTaskResourceRef",[])))
csrc = open(S + "atk2-sc1/sample/sample1.c").read().splitlines()
G["a09"] = []
for p, v in os1.items():
    if v["def"] == "OsAlarmCallback":
        f = p1(v, "OsAlarmCallbackName")
        (ln,) = defline(csrc, f, rf"^ALARMCALLBACK\(\s*{f}\s*\)")
        G["a09"].append(f"{f}@atk2-sc1/sample/sample1.c:{ln}")
G["a10"] = []
for p, v in os1.items():
    if v["def"] == "OsScheduleTableTaskActivation":
        parts = p.split("/"); tbl, ep = parts[-3], os1["/".join(parts[:-1])]
        G["a10"].append(f"{tbl}@{p1(ep,'OsScheduleTblExpPointOffset')}:{leaf(v['refs']['OsScheduleTableActivateTaskRef'][0])}")
G["a11"] = sorted(f"{n}={p1(v,'CanIfRxPduCanId')}:{leaf(v['refs']['CanIfRxPduRef'][0])}" for n, v in by(n1,"CanIfRxPduCfg").items())
G["a12"] = []
for f in sorted(glob.glob(S + "a-comstack/**/*.arxml", recursive=True)):
    c = load(f); s = by(c, "ComSignal").get("SIGNAL_A")
    if s: G["a12"].append(f"{f[len(S):]}={p1(s,'ComBitSize')}")
json.dump(G, open("/tmp/arb/private/gold.json","w"), indent=1)
for k, v in G.items(): print(k, len(v), v[:6])
