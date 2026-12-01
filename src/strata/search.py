"""Hybrid retrieval: exact symbol lookup + BM25 + vectors, fused by reciprocal
rank and re-weighted with graph priors (node kind, global importance, test
status). Used directly by agents and as the seeding step of context packing.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable

from .embed import VectorIndex
from .graph import Graph
from .model import LABEL_GROUPS, K, Node
from .store import Store
from .textutil import STOPWORDS, first_line, fts_query, is_distinctive_identifier, looks_like_identifier, split_ident

_QUERY_PATH = re.compile(r"[\w./\-]*[\w\-]+\.(?:py|pyi|js|jsx|ts|tsx|go|rs|java|kt|rb|php|cs|c|cc|cpp|h|hpp|scala|swift|sql|md|rst)\b")
_MD_TICK = re.compile(r"`([^`\n]{2,80})`")
_QUERY_IDENT = re.compile(r"`[^`]+`|[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")

_KIND_PRIOR = {
    K.CLASS: 1.0, K.INTERFACE: 1.0, K.FUNCTION: 1.0, K.METHOD: 1.0, K.TABLE: 1.0, K.SECTION: 0.9,
    K.ENUM: 0.95, K.TYPE: 0.9, K.CHUNK: 0.9, K.MODULE: 0.8, K.DOCUMENT: 0.85, K.DATASOURCE: 0.85,
    K.CONSTANT: 0.75, K.VARIABLE: 0.65, K.FIELD: 0.65, K.COLUMN: 0.7, K.FILE: 0.6, K.COMMIT: 0.5,
    K.ISSUE: 0.5, K.AUTHOR: 0.5, K.DIR: 0.4, K.REPO: 0.4, K.EXTERNAL: 0.35, K.PACKAGE: 0.4,
}  # fmt: skip


_PATH_IN_TEXT = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z]{1,4})\b")
_TRACE_FN = re.compile(r"\bin ([A-Za-z_]\w+)\s*$", re.M)
_ERRORISH = re.compile(r"\b[A-Z]\w*(?:Error|Exception|Warning)\b")


_VENDORED = re.compile(r"(?:^|/)(?:vendor|vendored|_vendor|_vendored|third_party|thirdparty|3rdparty|extern|externals?"
                       r"|node_modules|site-packages|bower_components)/")


def analyze_long_query(text: str) -> dict:
    """Break an issue-sized text into retrieval signals.

    Issue reports bury the useful evidence - identifiers, file paths, the
    frames of a traceback - in prose. A bag of the first N words wastes it,
    so the pieces are pulled out and searched separately."""
    lines = [l for l in text.split("\n") if l.strip()]
    title = lines[0].strip() if lines else text[:200]
    idents: Counter = Counter()
    for m in _QUERY_IDENT.finditer(text):
        tok = m.group(0).strip("`.()")
        if len(tok) >= 4 and (is_distinctive_identifier(tok) or (tok[0].isupper() and not tok.isupper() and tok[1:].lower() != tok[1:])):
            idents[tok] += 1
    for m in _MD_TICK.finditer(text):
        tok = m.group(1).strip().strip("()")
        if 3 <= len(tok) <= 80 and re.fullmatch(r"[A-Za-z_][\w.]*", tok):
            idents[tok] += 2
    for m in _TRACE_FN.finditer(text):
        idents[m.group(1)] += 2
    for m in _ERRORISH.finditer(text):
        idents[m.group(0)] += 1
    paths = list(dict.fromkeys(m.group(1) for m in _PATH_IN_TEXT.finditer(text)))[:12]
    words: Counter = Counter()
    for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text[:6000]):
        for t in split_ident(w):
            if len(t) > 2 and t not in STOPWORDS and not t.isdigit():
                words[t] += 1
    title_toks = [t for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", title) for t in split_ident(w)
                  if len(t) > 2 and t not in STOPWORDS]
    ident_toks = [t for name, _c in idents.most_common(30) for t in split_ident(name) if len(t) > 2 and t not in STOPWORDS]
    body = list(dict.fromkeys(title_toks + ident_toks + [t for t, _c in words.most_common(40)]))[:48]
    return {
        "title": " OR ".join(f'"{t}"' for t in dict.fromkeys(title_toks)) or None,
        "body": " OR ".join(f'"{t}"' for t in body) or None,
        "idents": [n for n, _c in idents.most_common(25)],
        "paths": paths,
    }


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

    def _exact(self, tok: str, kindset: set[str] | None) -> list[int]:
        """Nodes whose name (or dotted qualified name) is exactly ``tok``. Index-only, so it is
        cheap enough to run for every identifier in a long issue text."""
        last = tok.replace("::", ".").rsplit(".", 1)[-1]
        if last != tok:
            norm = tok.replace("::", ".")
            rows = []
            parts = norm.split(".")
            # People write the public spelling (``flask.Config.from_file``), not the defining
            # module's (``flask.config.Config.from_file``): drop leading segments until one binds.
            for k in range(len(parts), 1, -1):
                tail = ".".join(parts[-k:])
                rows = self.store.db.execute(
                    "SELECT id, kind FROM nodes WHERE qname=? LIMIT 6", (tail,)).fetchall() or self.store.db.execute(
                    "SELECT id, kind FROM nodes WHERE name=? AND qname LIKE ? LIMIT 6", (last, "%." + tail)).fetchall()
                if rows:
                    break
        else:
            rows = self.store.db.execute("SELECT id, kind FROM nodes WHERE name=? LIMIT 12", (tok,)).fetchall()
            if len(rows) > 6:  # a name shared by many definitions identifies none of them
                return []
        return [r[0] for r in rows if kindset is None or r[1] in kindset]

    def search(self, query: str, kinds: Iterable[str] | None = None, limit: int = 10, source: str | None = None,
               path_prefix: str | None = None, include_tests: bool | None = None, vectors: bool = True,
               identifiers: bool = True, max_terms: int = 64, paths: bool = True) -> list[Hit]:  # fmt: skip
        query = query.strip()
        if not query:
            return []
        kindset = expand_kinds(kinds)
        want_tests = include_tests if include_tests is not None else ("test" in query.lower())
        if kinds and any(k.strip().lower() == "test" for k in kinds):
            want_tests = True
        lists: list[tuple[str, float, list[int]]] = []
        if len(query) > 240 or query.count("\n") >= 2:
            return self._rank(query, self._long_lists(query, kindset, max(150, limit * 12)), kinds, kindset, limit,
                              source, path_prefix, want_tests)
        if looks_like_identifier(query) or "/" in query:
            exact = self.store.lookup(query, kindset, limit=20)
            if exact:
                lists.append(("exact", 4.0, [n.id for n in exact]))
        long_query = len(query) > 200
        if paths and " " in query:
            # file paths quoted in an issue or traceback ("File .../db/models/query.py, line 12")
            found: list[int] = []
            for raw in list(dict.fromkeys(_QUERY_PATH.findall(query)))[:25]:
                parts = raw.strip("./").split("/")
                for k in range(len(parts)):  # drop leading directories until something matches
                    suffix = "/".join(parts[k:])
                    if "/" not in suffix and k > 0:
                        break
                    rows = self.store.db.execute(
                        "SELECT id FROM nodes WHERE kind IN ('module','document','datasource','file') AND "
                        "(path=? OR path LIKE ?) LIMIT 4", (suffix, "%/" + suffix)).fetchall()  # fmt: skip
                    if rows:
                        if len(rows) <= 3:
                            found.extend(r[0] for r in rows)
                        break
            if found:
                lists.append(("path", 3.0, list(dict.fromkeys(found))))
        if identifiers and " " in query:
            # identifiers named inside a longer query are the strongest clue there is
            # ("fix url_for with SERVER_NAME" -> url_for, SERVER_NAME)
            named: list[int] = []
            counts: dict[str, int] = {}
            for tok in _QUERY_IDENT.findall(query):
                tok = tok.strip("`.()")
                if len(tok) >= 4 and (is_distinctive_identifier(tok) or (tok[0].isupper() and tok[1:].islower() is False)):
                    counts[tok] = counts.get(tok, 0) + 1
            # most frequently mentioned first; bounded so a long issue cannot stall the search
            for tok in sorted(counts, key=lambda t: -counts[t])[:40]:
                named.extend(self._exact(tok, kindset))
            if named:
                lists.append(("named", 3.0, list(dict.fromkeys(named))))
        pool = max(100, limit * 12)
        q_and = fts_query(query, require_all=True) if not long_query else None
        q_or = fts_query(query, max_terms=max_terms)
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
        return self._rank(query, lists, kinds, kindset, limit, source, path_prefix, want_tests)

    def _long_lists(self, text: str, kindset: set[str] | None, pool: int) -> list[tuple[str, float, list[int]]]:
        a = analyze_long_query(text)
        lists: list[tuple[str, float, list[int]]] = []
        if a["paths"]:
            ids: list[int] = []
            for p in a["paths"]:
                ids.extend(n.id for n in self.store.lookup(p, None, limit=3) if n.path and n.path.endswith(p.lstrip("./")))
            if ids:
                lists.append(("path", 3.0, list(dict.fromkeys(ids))))
        named: list[int] = []
        for tok in a["idents"]:
            last = tok.rsplit(".", 1)[-1]
            ids = [n.id for n in self.store.lookup(tok, kindset, limit=4) if n.name == last]
            named.extend(ids or (self._exact(tok, kindset)[:4] if "." in tok else []))
        if named:
            lists.append(("named", 3.0, list(dict.fromkeys(named))))
        if a["title"]:
            hits = self.store.fts_search(a["title"], pool, kindset)
            if hits:
                lists.append(("title", 1.5, [h[0] for h in hits]))
        if a["body"]:
            hits = self.store.fts_search(a["body"], pool, kindset)
            if hits:
                lists.append(("bm25", 1.0, [h[0] for h in hits]))
        return lists

    def _rank(self, query: str, lists: list, kinds, kindset: set[str] | None, limit: int, source: str | None,
              path_prefix: str | None, want_tests: bool) -> list[Hit]:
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
        head = query if len(query) <= 240 else query.strip().split("\n", 1)[0][:240]
        qtoks = {t for w in head.replace(".", " ").split() for t in split_ident(w) if len(t) > 1 and t not in STOPWORDS}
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
            if n.path and _VENDORED.search(n.path):
                sc *= 0.5  # a bundled third-party copy is rarely what a question is about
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
