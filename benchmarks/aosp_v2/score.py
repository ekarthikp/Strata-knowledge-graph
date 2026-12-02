"""Score benchmark runs against gold.json. Usage: python3 score.py [runs_dir] [--json out.json]"""
import collections, glob, json, os, re, sys

B = os.path.dirname(os.path.abspath(__file__))
GOLD = json.load(open(os.environ.get("GOLD") or os.path.join(B, "gold.json")))
RUNS = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else "/tmp/aosp/runs"


def nsym(s):
    """Class.method, innermost two components; Foo.Foo / Foo.constructor -> Foo.<init>."""
    s = re.sub(r"\(.*?\)", "", str(s or "")).replace("$", ".").replace("::", ".").replace("#", ".").strip().strip(".")
    s = re.sub(r"\s+", "", s)
    parts = [p for p in s.split(".") if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    a, b = parts[-2], parts[-1]
    if b in (a, "constructor", "ctor", "new", "<clinit>"):
        b = "<init>"
    return f"{a}.{b}"


def base(f):
    return os.path.basename(str(f or "").strip())


def npath(f):
    f = str(f or "").strip().lstrip("./")
    return f


def f1(ans, gold):
    ans, gold = set(ans), set(gold)
    if not gold:
        return 1.0 if not ans else 0.0
    tp = len(ans & gold)
    p = tp / len(ans) if ans else 0.0
    r = tp / len(gold)
    return 2 * p * r / (p + r) if p + r else 0.0


def recall(ans, gold):
    gold = set(gold)
    return len(set(ans) & gold) / len(gold) if gold else 1.0


def lcs(a, b):
    t = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a)):
        for j in range(len(b)):
            t[i + 1][j + 1] = t[i][j] + 1 if a[i] == b[j] else max(t[i][j + 1], t[i + 1][j])
    return t[-1][-1]


def dedup(seq):
    out = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    return out


def rows(a, key=None):
    if isinstance(a, dict) and key and isinstance(a.get(key), list):
        return a[key]
    if isinstance(a, dict):
        for v in a.values():
            if isinstance(v, list):
                return v
    return a if isinstance(a, list) else []


def score(qid, a):
    g = GOLD[qid]
    if qid == "H01":
        gs = {(r["symbol"], base(r["file"])) for r in g["rows"]}
        ar = [r for r in rows(a) if isinstance(r, dict)]
        an = {(nsym(r.get("symbol")), base(r.get("file"))) for r in ar}
        sf = f1(an, gs)
        ff = f1({npath(r.get("file")) for r in ar}, {r["file"] for r in g["rows"]})
        gd = {(r["symbol"], base(r["file"])): r["depth"] for r in g["rows"]}
        matched = [(k, r) for r in ar for k in [(nsym(r.get("symbol")), base(r.get("file")))] if k in gd]
        dep = sum(1 for k, r in matched if str(r.get("depth")) == str(gd[k])) / len(matched) if matched else 0.0
        return 0.5 * sf + 0.5 * ff, {"symbol_f1": sf, "file_f1": ff, "depth_exact": dep}
    if qid == "H02":
        gs = {(r["caller"], base(r["file"])) for r in g["rows"]}
        ar = [r for r in rows(a) if isinstance(r, dict)]
        an = {(nsym(r.get("caller")), base(r.get("file"))) for r in ar}
        go = {(r["caller"], base(r["file"])) for r in g["rows"] if any(v.startswith("override") for v in r["via"])}
        sf = f1(an, gs)
        return sf, {"symbol_f1": sf, "via_override_recall": recall(an, go)}
    if qid == "H03":
        per = []
        ar = [r for r in rows(a) if isinstance(r, dict)]
        for gm in g["methods"]:
            name = gm["method"].split(".")[-1]
            cls = gm["method"].split(".")[0]
            hit = [r for r in ar if name in str(r.get("method", "")) and cls in str(r.get("method", ""))]
            if not hit:
                per.append(0.0)
                continue
            r = hit[0]
            ans = str(r.get("answer", "")).strip().lower()
            if ans != gm["answer"]:
                per.append(0.0)
            elif ans == "no":
                per.append(1.0)
            else:
                per.append(f1({nsym(c) for c in r.get("callers", [])}, set(gm["callers"])))
        return sum(per) / len(per), {"per_method": per}
    if qid == "H04":
        defs = rows(a, "definitions")
        an = {str(d.get("class", "")).split(".")[-1].split("$")[-1] for d in defs if isinstance(d, dict)}
        sf = f1(an, {r["class"] for r in g["rows"]})
        return sf, {"symbol_f1": sf, "reason": a.get("reason", "") if isinstance(a, dict) else ""}
    if qid == "H05":
        gc = {r["symbol"].split(".")[-1] for r in g["rows"] if r["kind"] in ("class", "inherited")}
        gl = [(base(r["file"]), r["line"], r["kind"]) for r in g["rows"] if r["kind"] in ("anon", "lambda")]
        ar = [r for r in rows(a) if isinstance(r, dict)]
        ac = {str(r.get("symbol", "")).replace("$", ".").split(".")[-1] for r in ar if r.get("kind") in ("class", "inherited")}
        al = [(base(r.get("file")), int(r.get("line") or -99)) for r in ar if r.get("kind") in ("anon", "lambda")]
        used, tp_l = set(), 0
        for f, ln in al:
            for i, (gf, gln, _) in enumerate(gl):
                if i not in used and gf == f and abs(gln - ln) <= 2:
                    used.add(i)
                    tp_l += 1
                    break
        tp = len(ac & gc) + tp_l
        n_ans, n_gold = len(ac) + len(al), len(gc) + len(gl)
        p, r = (tp / n_ans if n_ans else 0), tp / n_gold
        sf = 2 * p * r / (p + r) if p + r else 0.0
        ga = [i for i, x in enumerate(gl) if x[2] == "anon"]
        return sf, {"symbol_f1": sf, "anon_recall": len([i for i in ga if i in used]) / len(ga) if ga else 1.0,
                    "lambda_recall": len([i for i, x in enumerate(gl) if x[2] == "lambda" and i in used]) / max(1, sum(1 for x in gl if x[2] == "lambda"))}
    if qid == "H06":
        a = a if isinstance(a, dict) else {}
        gu = {nsym(x) for x in g["java_callers"]} | set(g["native_callees"])
        au = {nsym(x) for x in a.get("java_callers", [])} | {str(x).split("::")[-1].split("(")[0].strip() for x in a.get("native_callees", [])}
        ni = a.get("native_impl") or {}
        impl = 1.0 if str(ni.get("symbol", "")).strip() == g["native_impl"]["symbol"] and base(ni.get("file")) == base(g["native_impl"]["file"]) else 0.0
        sf = f1(au, gu)
        return 0.5 * sf + 0.5 * impl, {"union_f1": sf, "impl_exact": impl}
    if qid == "H07":
        a = a if isinstance(a, dict) else {}
        ff = f1({npath(x) for x in a.get("files", [])}, set(g["files"]))
        tf = f1({npath(x) for x in a.get("tests", [])}, set(g["tests"]))
        dist = g["file_distance"]
        cut = sorted(dist.values())[min(9, len(dist) - 1)]
        rel = {f for f, d in dist.items() if d <= cut}
        top = [npath(x) for x in a.get("top10", [])][:10]
        p10 = sum(1 for x in top if x in rel) / 10
        return 0.5 * ff + 0.5 * tf, {"file_f1": ff, "test_f1": tf, "top10_precision": p10}
    if qid == "H08":
        ar = [r for r in rows(a) if isinstance(r, dict)][:3]
        files = [npath(r.get("file")) for r in ar]
        h1 = 1.0 if files[:1] and files[0] in g["files"] else 0.0
        h3 = 1.0 if any(f in g["files"] for f in files) else 0.0
        # symbol F1 over the guesses placed in the right file (wrong files already cost Hit@1 / Hit@3)
        sf = f1({nsym(r.get("symbol")) for r in ar if npath(r.get("file")) in g["files"]}, set(g["symbols"]))
        return (h1 + h3 + sf) / 3, {"hit1": h1, "hit3": h3, "symbol_f1": sf}
    if qid == "H09":
        def ni(x):
            return str(x or "").replace("$", ".").split(".")[-1].strip()

        def nimpl(x):
            x = str(x or "")
            return "<anonymous>" if ("anon" in x.lower() or re.search(r"\$\d", x)) else ni(x)

        gold_items = set()
        for r in g["rows"]:
            i = ni(r["interface"])
            gold_items |= {f"reg:{i}={nimpl(r['impl'])}", f"at:{i}={r['registered_at']}"} | {f"use:{i}={u}" for u in r["invoked_from"]}
        ans_items = set()
        for r in rows(a):
            if not isinstance(r, dict):
                continue
            i = ni(r.get("interface"))
            ans_items |= {f"reg:{i}={nimpl(r.get('impl'))}", f"at:{i}={nsym(r.get('registered_at'))}"} | {f"use:{i}={nsym(u)}" for u in r.get("invoked_from", [])}
        sf = f1(ans_items, gold_items)
        reg = f1({x for x in ans_items if x.startswith("reg:")}, {x for x in gold_items if x.startswith("reg:")})
        use = f1({x for x in ans_items if x.startswith("use:")}, {x for x in gold_items if x.startswith("use:")})
        return sf, {"item_f1": sf, "registered_f1": reg, "invoked_f1": use}
    if qid == "H10":
        a = a if isinstance(a, dict) else {}
        steps = sorted([s for s in a.get("path", []) if isinstance(s, dict)], key=lambda s: s.get("step", 0))
        ap = dedup([nsym(s.get("symbol")) for s in steps])
        gp = dedup(g["path"])
        n = lcs(ap, gp)
        p, r = (n / len(ap) if ap else 0), n / len(gp)
        pf = 2 * p * r / (p + r) if p + r else 0.0
        ff = f1({nsym(x) for x in a.get("forks", [])}, set(g["forks"]))
        return 0.5 * pf + 0.5 * ff, {"path_f1": pf, "fork_f1": ff}
    raise KeyError(qid)


def run_metrics(rid):
    log = [json.loads(l) for l in open(os.path.join(RUNS, rid + ".jsonl"))]
    cmds = [x for x in log if x.get("kind") not in ("answer", "question")]
    files = {f for x in log for f in x.get("files", [])}
    return {"commands": len(cmds), "refused": sum(1 for x in log if str(x.get("kind", "")).startswith("refused")),
            "chars_read": sum(x["chars"] for x in log), "strata_chars": sum(x.get("full_chars", 0) for x in log if x.get("kind") == "strata"),
            "strata_cmds": sum(1 for x in log if x.get("kind") == "strata"), "files_opened": len(files),
            "wall_s": round(log[-1]["t"] - log[0]["t"], 1) if log else 0}


def main():
    out = {}
    for logp in sorted(glob.glob(os.path.join(RUNS, "*.jsonl"))):
        rid = os.path.basename(logp)[:-6]
        model, arm, qid, rep = rid.split("-")
        ap = os.path.join(RUNS, rid + ".answer.json")
        met = run_metrics(rid)
        if not os.path.exists(ap):
            s, det, status = 0.0, {}, "no answer"
        else:
            rec = json.load(open(ap))
            if rec["late"]:
                s, det, status = 0.0, {}, "timeout"
            else:
                try:
                    s, det = score(qid, rec["answer"])
                    status = "ok"
                except Exception as e:  # malformed answer
                    s, det, status = 0.0, {"error": repr(e)}, "malformed"
        out[rid] = dict(model=model, arm=arm, qid=qid, rep=rep, score=round(s, 3), status=status, **met,
                        detail={k: (round(v, 3) if isinstance(v, float) else v) for k, v in det.items()})
    if "--json" in sys.argv:
        json.dump(out, open(sys.argv[sys.argv.index("--json") + 1], "w"), indent=1)
    for rid, r in out.items():
        print(f"{rid:18} {r['score']:.2f} {r['status']:9} cmds {r['commands']:3} read {r['chars_read']:7,} strata {r['strata_cmds']:2} files {r['files_opened']:3} {r['wall_s']:6}s  {r['detail']}")


if __name__ == "__main__":
    main()
