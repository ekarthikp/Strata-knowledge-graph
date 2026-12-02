import json, glob, os, re
from collections import defaultdict
B = "/tmp/arb"
gold = json.load(open(f"{B}/private/gold.json"))
def norm(x): return re.sub(r"\s+", "", str(x)).strip("`").lower().replace("./", "")
rows = {}
for arm in sorted(f"{m}-{t}" for m in ("haiku", "sonnet", "opus") for t in ("plain", "strata")):
    log = [json.loads(l) for l in open(f"{B}/log/{arm}.jsonl")] if os.path.exists(f"{B}/log/{arm}.jsonl") else []
    per = []
    for tid, g in sorted(gold.items()):
        f = f"{B}/ans/{arm}/{tid}.json"
        a = {norm(x) for x in json.load(open(f))["items"]} if os.path.exists(f) else set()
        gs = {norm(x) for x in g}
        tp = len(a & gs); p = tp / len(a) if a else 0; r = tp / len(gs)
        f1 = 2 * p * r / (p + r) if p + r else 0
        calls = [x for x in log if x["task"] == tid and not x["cmd"].startswith(("answer", "question"))]
        per.append((tid, round(f1, 2), len(calls), sum(x["chars"] for x in log if x["task"] == tid), sorted(gs - a)[:3], sorted(a - gs)[:3]))
    rows[arm] = per
    n = len([1 for p in per if os.path.exists(f"{B}/ans/{arm}/{p[0]}.json")])
    print(f"{arm:14} answered {n:2}/12  mean F1 {sum(p[1] for p in per)/12:.2f}  exact {sum(p[1]==1 for p in per):2}  calls {sum(p[2] for p in per):3}  chars {sum(p[3] for p in per):7,}")
json.dump(rows, open(f"{B}/private/scores.json", "w"), indent=1)
