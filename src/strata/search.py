"""Hybrid retrieval: exact symbol lookup + BM25 + vectors, fused by reciprocal
rank and re-weighted with graph priors (node kind, global importance, test
status). Used directly by agents and as the seeding step of context packing.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

from .embed import VectorIndex
from .graph import Graph
from .model import LABEL_GROUPS, K, Node
from .store import Store
from .textutil import STOPWORDS, first_line, fts_query, looks_like_identifier, split_ident

_KIND_PRIOR = {
    K.CLASS: 1.0, K.INTERFACE: 1.0, K.FUNCTION: 1.0, K.METHOD: 1.0, K.TABLE: 1.0, K.SECTION: 0.9,
    K.ENUM: 0.95, K.TYPE: 0.9, K.CHUNK: 0.9, K.MODULE: 0.8, K.DOCUMENT: 0.85, K.DATASOURCE: 0.85,
    K.CONSTANT: 0.75, K.VARIABLE: 0.65, K.FIELD: 0.65, K.COLUMN: 0.7, K.FILE: 0.6, K.COMMIT: 0.5,
    K.ISSUE: 0.5, K.AUTHOR: 0.5, K.DIR: 0.4, K.REPO: 0.4, K.EXTERNAL: 0.35, K.PACKAGE: 0.4,
}  # fmt: skip


def expand_kinds(kinds: Iterable[str] | None) -> set[str] | None:
    if not kinds:
        return None
    out: set[str] = set()
    for k in kinds:
        k = k.strip().lower()
        if k in LABEL_GROUPS:
            out |= LABEL_GROUPS[k]
        elif k == "test":
            out |= {K.FUNCTION, K.METHOD}
        elif k:
            out.add(k)
    return out or None


@dataclass
class Hit:
    node: Node
    score: float
    why: list[str] = field(default_factory=list)
    snippet: str = ""

    def as_dict(self) -> dict:
        d = self.node.brief()
        d["score"] = round(self.score, 4)
        d["match"] = "+".join(self.why)
        if self.snippet:
            d["snippet"] = self.snippet
        return d


class Searcher:
    def __init__(self, store: Store, graph: Graph):
        self.store = store
        self.graph = graph
        self.vectors = VectorIndex(store)

    def search(self, query: str, kinds: Iterable[str] | None = None, limit: int = 10, source: str | None = None,
               path_prefix: str | None = None, include_tests: bool | None = None, vectors: bool = True) -> list[Hit]:  # fmt: skip
        query = query.strip()
        if not query:
            return []
        kindset = expand_kinds(kinds)
        want_tests = include_tests if include_tests is not None else ("test" in query.lower())
        if kinds and any(k.strip().lower() == "test" for k in kinds):
            want_tests = True
        lists: list[tuple[str, float, list[int]]] = []
        if looks_like_identifier(query) or "/" in query:
            exact = self.store.lookup(query, kindset, limit=20)
            if exact:
                lists.append(("exact", 4.0, [n.id for n in exact]))
        pool = max(100, limit * 12)
        q_and = fts_query(query, require_all=True)
        q_or = fts_query(query)
        if q_and and q_and != q_or:
            hits = self.store.fts_search(q_and, pool, kindset)
            if hits:
                lists.append(("all-terms", 1.6, [h[0] for h in hits]))
        if q_or:
            hits = self.store.fts_search(q_or, pool, kindset)
            if hits:
                lists.append(("bm25", 1.0, [h[0] for h in hits]))
        if vectors:
            vh = self.vectors.search(query, pool)
            if vh:
                lists.append(("vector", 0.7, [h[0] for h in vh]))
        score: dict[int, float] = {}
        why: dict[int, list[str]] = {}
        for label, w, ids in lists:
            for rank, nid in enumerate(ids):
                score[nid] = score.get(nid, 0.0) + w / (50.0 + rank)
                why.setdefault(nid, []).append(label)
        if not score:
            return []
        cand = sorted(score, key=score.get, reverse=True)[: max(60, limit * 6)]  # type: ignore[arg-type]
        nodes = self.store.nodes(cand)
        g = self.graph.refresh()
        rank = g.rank()
        src_id = None
        if source:
            src_id = next((s["id"] for s in self.store.sources() if s["name"] == source), -1)
        qtoks = {t for w in query.replace(".", " ").split() for t in split_ident(w) if len(t) > 1 and t not in STOPWORDS}
        out: list[Hit] = []
        for nid in cand:
            n = nodes.get(nid)
            if n is None or (kindset and n.kind not in kindset):
                continue
            if src_id is not None and n.source_id != src_id:
                continue
            if path_prefix and not (n.path or "").startswith(path_prefix):
                continue
            sc = score[nid] * _KIND_PRIOR.get(n.kind, 0.6)
            if qtoks:  # reward names that cover the query terms
                ntoks = set(split_ident(n.name))
                cover = len(qtoks & ntoks) / len(qtoks)
                if cover:
                    sc *= 1.0 + 0.5 * cover + (0.3 if cover == 1.0 and len(ntoks) <= len(qtoks) + 1 else 0.0)
            is_test = bool(n.props.get("is_test") or n.props.get("in_test_file"))
            if kinds and any(k.strip().lower() == "test" for k in kinds) and not n.props.get("is_test"):
                continue
            if is_test and not want_tests:
                sc *= 0.55
            try:
                sc *= 1.0 + 0.12 * math.log1p(float(rank[g.idx(nid)]))
            except KeyError:
                pass
            out.append(Hit(n, sc, why[nid]))
        out.sort(key=lambda h: h.score, reverse=True)
        out = out[:limit]
        for h in out:
            sig, doc, body = self.store.text(h.node.id)
            h.snippet = (sig or first_line(doc, 160) or first_line(body, 160))[:200]
            if sig and doc:
                h.snippet = f"{sig[:140]}  # {first_line(doc, 80)}"
        return out
