"""Architecture recovery: group files into components by how they actually
depend on each other, and describe each component without an LLM.

Motivation: GraphRAG (Edge et al., 2024) showed that questions about a corpus
*as a whole* ("what are the main parts and how do they relate?") are answered
far better from community-level summaries of a graph than from retrieved
passages. Strata applies the same idea to code, with two differences: the
graph is the resolved dependency graph rather than LLM-extracted entities, and
the summaries are computed (directory, key symbols by PageRank, distinctive
vocabulary, inter-component dependencies) rather than generated.

Communities are found with the Louvain method (Blondel et al., 2008) on the
weighted, undirected file graph. The implementation is deterministic: nodes
are visited in a fixed order and ties break towards the smaller community id.
"""
from __future__ import annotations

import math
import posixpath
import re
from collections import Counter, defaultdict
from typing import Any

from .graph import Graph
from .model import E, K
from .store import Store
from .textutil import STOPWORDS, split_ident

_EDGE_W = {E.CALLS: 1.0, E.INSTANTIATES: 1.0, E.INHERITS: 2.0, E.IMPLEMENTS: 2.0, E.IMPORTS: 0.5, E.REFERENCES: 0.4,
           E.READS: 0.5, E.WRITES: 0.7, E.USES_TYPE: 0.4, E.OVERRIDES: 1.0, E.CO_CHANGES: 1.5}  # fmt: skip
_DEP_TYPES = (E.CALLS, E.INSTANTIATES, E.INHERITS, E.IMPLEMENTS, E.IMPORTS, E.REFERENCES, E.READS, E.WRITES, E.USES_TYPE)


def louvain(n: int, edges: dict[tuple[int, int], float], resolution: float = 1.0, max_levels: int = 10) -> list[int]:
    """Community id for each of ``n`` nodes. ``edges`` maps (i, j), i < j, to weight."""
    comm_of = list(range(n))  # original node -> current super node
    adj: list[dict[int, float]] = [defaultdict(float) for _ in range(n)]
    for (i, j), w in edges.items():
        if i != j and w > 0:
            adj[i][j] += w
            adj[j][i] += w
    self_loops = [0.0] * n
    for _level in range(max_levels):
        m2 = sum(sum(a.values()) for a in adj) + 2 * sum(self_loops)
        if m2 <= 0:
            break
        nn = len(adj)
        deg = [sum(adj[i].values()) + 2 * self_loops[i] for i in range(nn)]
        com = list(range(nn))
        tot = deg[:]
        moved_any = False
        for _sweep in range(50):
            moved = False
            for i in range(nn):
                ci = com[i]
                links: dict[int, float] = defaultdict(float)
                for j, w in adj[i].items():
                    links[com[j]] += w
                tot[ci] -= deg[i]
                best, best_gain = ci, links.get(ci, 0.0) - resolution * tot[ci] * deg[i] / m2
                for c in sorted(links):
                    gain = links[c] - resolution * tot[c] * deg[i] / m2
                    if gain > best_gain + 1e-12:
                        best, best_gain = c, gain
                tot[best] += deg[i]
                if best != ci:
                    com[i] = best
                    moved = moved_any = True
            if not moved:
                break
        if not moved_any:
            break
        ids = {c: k for k, c in enumerate(sorted(set(com)))}
        com = [ids[c] for c in com]
        comm_of = [com[c] for c in comm_of]
        k = len(ids)
        nadj: list[dict[int, float]] = [defaultdict(float) for _ in range(k)]
        nself = [0.0] * k
        for i in range(nn):
            nself[com[i]] += self_loops[i]
            for j, w in adj[i].items():
                if com[i] == com[j]:
                    nself[com[i]] += w / 2
                else:
                    nadj[com[i]][com[j]] += w
        adj, self_loops = nadj, nself
    return comm_of


def _common_dir(paths: list[str]) -> str:
    if not paths:
        return ""
    dirs = Counter()
    for p in paths:
        parts = posixpath.dirname(p).split("/")
        for k in range(1, len(parts) + 1):
            if parts[0]:
                dirs["/".join(parts[:k])] += 1
    best = ""
    for d, c in dirs.items():
        if c >= 0.6 * len(paths) and len(d) > len(best):
            best = d
    return best


def architecture(store: Store, g: Graph, min_files: int = 2, top: int = 20) -> dict[str, Any]:
    """Components of the code base, what each is about, and how they depend on each other."""
    db = store.db
    files = db.execute("SELECT id, source_id, path, props FROM nodes WHERE kind='module' AND path IS NOT NULL").fetchall()
    fid = {(sid, path): i for i, (_id, sid, path, _p) in enumerate(files)}
    is_test = [bool(p and '"is_test"' in p) for _id, _s, _pa, p in files]
    node_file: dict[int, int] = {}
    for nid, sid, path in db.execute("SELECT id, source_id, path FROM nodes WHERE path IS NOT NULL AND kind IN "
                                     "('module','class','interface','enum','type','function','method','variable','constant','field')"):  # fmt: skip
        f = fid.get((sid, path))
        if f is not None:
            node_file[nid] = f
    und: dict[tuple[int, int], float] = defaultdict(float)
    directed: dict[tuple[int, int], int] = defaultdict(int)
    q = f"SELECT src, dst, type, confidence, count FROM edges WHERE type IN ({','.join('?' * len(_EDGE_W))}) AND confidence >= 0.5"
    for src, dst, etype, conf, cnt in db.execute(q, list(_EDGE_W)):
        a, b = node_file.get(src), node_file.get(dst)
        if a is None or b is None or a == b or is_test[a] or is_test[b]:
            continue
        und[(a, b) if a < b else (b, a)] += _EDGE_W[etype] * conf * (1 + math.log(max(cnt, 1)))
        if etype in _DEP_TYPES:
            directed[(a, b)] += 1
    n = len(files)
    com = louvain(n, und)
    members: dict[int, list[int]] = defaultdict(list)
    for i, c in enumerate(com):
        if not is_test[i]:
            members[c].append(i)
    groups = [m for m in members.values() if len(m) >= min_files]
    loose = [i for m in members.values() if len(m) < min_files for i in m]
    groups.sort(key=lambda m: -len(m))
    rank = g.rank()
    # vocabulary: sub-tokens of symbol names per component, scored against the rest (tf-idf)
    sym_rows = db.execute("SELECT id, source_id, path, name, qname, kind FROM nodes WHERE kind IN "
                          "('class','interface','function','method','enum') AND path IS NOT NULL").fetchall()  # fmt: skip
    comp_of_file = {i: gi for gi, m in enumerate(groups) for i in m}
    vocab: list[Counter] = [Counter() for _ in groups]
    best_syms: list[list[tuple[float, str, str]]] = [[] for _ in groups]
    for nid, sid, path, name, qname, kind in sym_rows:
        gi = comp_of_file.get(fid.get((sid, path), -1))
        if gi is None:
            continue
        for t in split_ident(name):
            if len(t) > 2 and t not in STOPWORDS and not t.isdigit():
                vocab[gi][t] += 1
        if kind != K.METHOD or not name.startswith("_"):
            try:
                best_syms[gi].append((float(rank[g.idx(nid)]), qname or name, kind))
            except KeyError:
                pass
    df = Counter(t for v in vocab for t in v)
    flow = [[0, 0, 0] for _ in groups]  # references inside / leaving / entering each component
    for (a, b), c in directed.items():
        ga, gb = comp_of_file.get(a), comp_of_file.get(b)
        if ga is not None and ga == gb:
            flow[ga][0] += c
        else:
            if ga is not None:
                flow[ga][1] += c
            if gb is not None:
                flow[gb][2] += c
    file_idx = g.idx_many([f[0] for f in files])
    frank = [float(rank[i]) for i in file_idx] if len(file_idx) == len(files) else [0.0] * len(files)
    out_comps = []
    labels: list[str] = []
    used: Counter = Counter()
    for gi, m in enumerate(groups[:top]):
        paths = [files[i][2] for i in m]
        d = _common_dir(paths)
        kws = sorted(vocab[gi], key=lambda t: -vocab[gi][t] * math.log(1 + len(groups) / df[t]))[:8]
        label = d or (re.sub(r"\.\w+$", "", posixpath.basename(paths[0])) if len(paths) == 1 else "+".join(kws[:2]) or f"component-{gi}")
        used[label] += 1
        if used[label] > 1:
            label = f"{label} ({'+'.join(kws[:2]) or used[label]})"
        labels.append(label)
        internal, outgoing, incoming = flow[gi]
        top_files = [files[i][2] for i in sorted(m, key=lambda i: -frank[i])[:6]]
        out_comps.append({
            "id": gi, "label": label, "files": len(m), "directory": d or None, "keywords": kws,
            "key_symbols": [{"name": q, "kind": k} for _r, q, k in sorted(best_syms[gi], reverse=True)[:6]],
            "main_files": top_files,
            "cohesion": round(internal / max(internal + outgoing + incoming, 1), 2),
            "depends_on": [], "used_by": [],
        })
    dep: dict[tuple[int, int], int] = defaultdict(int)
    for (a, b), c in directed.items():
        ga, gb = comp_of_file.get(a), comp_of_file.get(b)
        if ga is not None and gb is not None and ga != gb and ga < len(out_comps) and gb < len(out_comps):
            dep[(ga, gb)] += c
    for (ga, gb), c in sorted(dep.items(), key=lambda kv: -kv[1]):
        if len(out_comps[ga]["depends_on"]) < 6:
            out_comps[ga]["depends_on"].append({"component": labels[gb], "references": c})
        if len(out_comps[gb]["used_by"]) < 6:
            out_comps[gb]["used_by"].append({"component": labels[ga], "references": c})
    return {
        "files": sum(1 for t in is_test if not t), "components": out_comps,
        "more_components": max(0, len(groups) - top), "ungrouped_files": len(loose),
        "method": "Louvain communities over the resolved file dependency graph (edges with confidence >= 0.5; tests excluded)",
    }
