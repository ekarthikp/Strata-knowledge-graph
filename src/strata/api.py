"""High-level API: everything an agent (or a human) does with the graph.

``Strata`` bundles the store, the in-memory graph, hybrid search and the query
engine behind task-shaped operations:

=============  ==============================================================
``overview``   orient: what is in here, what matters most, where to start
``search``     find nodes by name or meaning
``node``       everything about one node, including its source
``neighbors``  direct relationships, grouped by type and direction
``traverse``   multi-hop closure with the path that reached each node
``paths``      how two things are connected
``impact``     blast radius of changing something (code, tests, docs, data)
``context``    token-budgeted, relevance-ranked context for a task
``query``      arbitrary pattern queries (StrataQL / Cypher subset)
=============  ==============================================================

Every result that came from analysis rather than literal source text carries a
confidence, and every node carries a ``path:line`` location, so answers can be
verified against the files.
"""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from typing import Any, Iterable

import numpy as np

from .graph import PPR_WEIGHTS, Graph
from .model import DEPENDENCY_EDGES, FILE_KINDS, SYMBOL_KINDS, E, K, Node
from .query.cypher import Cypher
from .search import Searcher, expand_kinds
from .store import Store
from .textutil import clip, est_tokens, first_line

DEFAULT_DB = os.environ.get("STRATA_DB", ".strata/graph.db")
_HIDDEN_PROPS = {"imports", "attr_types", "sketch", "sketch_n", "stars", "returns_q", "type_q"}
#: Nodes that connect everything to everything; never used as path intermediates.
_HUB_KINDS = (K.DIR, K.REPO, K.PACKAGE, K.EXTERNAL, K.AUTHOR, K.COMMIT, K.ISSUE)
_PATH_EDGES = [t for t in (
    E.CALLS, E.INSTANTIATES, E.INHERITS, E.IMPLEMENTS, E.OVERRIDES, E.REFERENCES, E.READS, E.WRITES, E.USES_TYPE,
    E.DECORATED_BY, E.RAISES, E.IMPORTS, E.TESTS, E.MENTIONS, E.DOCUMENTS, E.LINKS_TO, E.DERIVES_FROM,
    E.FOREIGN_KEY, E.JOINABLE, E.USES_COLUMN, E.SAME_AS, E.CONTAINS, E.CO_CHANGES)]  # fmt: skip
_IMPACT_EDGES = [t for t in DEPENDENCY_EDGES if t not in (E.MENTIONS, E.DOCUMENTS)]
_CONTEXT_KINDS = {K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.CONSTANT, K.CHUNK, K.TABLE,
                  K.VARIABLE, K.SECTION}  # fmt: skip


class NotFound(LookupError):
    pass


class Strata:
    def __init__(self, db: str | None = None, read_only: bool = False):
        self.store = Store(db or DEFAULT_DB, read_only=read_only)
        self._graph: Graph | None = None
        self._search: Searcher | None = None

    # ---------------------------------------------------------------- plumbing
    @property
    def graph(self) -> Graph:
        if self._graph is None:
            self._graph = Graph(self.store)
        return self._graph.refresh()

    @property
    def searcher(self) -> Searcher:
        if self._search is None:
            self._search = Searcher(self.store, self.graph)
        return self._search

    def close(self) -> None:
        self.store.close()

    def index(self, *uris: str, log=None, workers: int | None = None, options: dict | None = None, **kw: Any) -> list[dict]:
        from .pipeline import Indexer

        ix = Indexer(self.store, workers=workers, options=options, log=log)
        self._structure = None
        reports = [ix.index(u, finalize=False, **kw) for u in uris]
        fin = ix.finalize()
        for r in reports:
            r["finalize"] = fin
        return reports

    def resolve(self, ref: str | int | Node, kinds: Iterable[str] | None = None) -> Node:
        """Turn a uid / qualified name / dotted suffix / bare name / path into one node."""
        if isinstance(ref, Node):
            return ref
        if isinstance(ref, int):
            n = self.store.node(ref)
            if n is None:
                raise NotFound(f"no node with id {ref}")
            return n
        cands = self.store.lookup(ref, expand_kinds(kinds))
        if not cands:
            last = ref.replace("::", ".").replace(":", ".").rsplit(".", 1)[-1]
            hits = self.searcher.search(last if last != ref else ref, kinds=kinds, limit=5)
            sug = "; ".join(f"{h.node.qname or h.node.name} [{h.node.path}:{h.node.start_line}]" if h.node.path
                            else (h.node.qname or h.node.name) for h in hits)  # fmt: skip
            raise NotFound(f"nothing matches {ref!r}." + (f" Did you mean: {sug}" if sug else " Try: strata search <words>"))
        if len(cands) > 1:
            g = self.graph
            rank = g.rank()

            def score(n: Node) -> float:
                try:
                    return float(rank[g.idx(n.id)])
                except KeyError:
                    return 0.0

            top = [n for n in cands if not n.props.get("is_test") and not n.props.get("in_test_file")] or cands
            first_kind = top[0].kind
            same = [n for n in top if n.kind == first_kind] if ref == top[0].uid or "." in ref or ":" in ref else top
            cands = sorted(same or top, key=score, reverse=True) + [n for n in cands if n not in (same or top)]
        return cands[0]

    def _alternatives(self, ref: Any, chosen: Node) -> list[str]:
        if not isinstance(ref, str):
            return []
        return [n.uid for n in self.store.lookup(ref, limit=6) if n.id != chosen.id][:5]

    def _brief(self, n: Node | None, **extra: Any) -> dict[str, Any]:
        if n is None:
            return {"uid": "?"}
        d = n.brief()
        d.update(extra)
        return d

    # ---------------------------------------------------------------- search
    def search(self, query: str, kinds: Iterable[str] | None = None, limit: int = 10, source: str | None = None,
               path_prefix: str | None = None, include_tests: bool | None = None) -> list[dict]:  # fmt: skip
        return [h.as_dict() for h in self.searcher.search(query, kinds, limit, source, path_prefix, include_tests)]

    # ------------------------------------------------------------------ node
    def node(self, ref: str | int | Node, code: bool = True, relations: int = 8, max_code_chars: int = 12000) -> dict:
        n = self.resolve(ref)
        sig, doc, body = self.store.text(n.id)
        d: dict[str, Any] = self._brief(n)
        d["source"] = self.store.source_name(n.source_id)
        if n.lang:
            d["lang"] = n.lang
        props = {k: v for k, v in n.props.items() if k not in _HIDDEN_PROPS}
        if props:
            d["props"] = props
        if sig:
            d["signature"] = sig
        if doc:
            d["doc"] = clip(doc, 2000)
        if code and body:
            d["code" if n.kind in SYMBOL_KINDS else "text"] = clip(body, max_code_chars)
        chain = []
        cur = n.id
        for _ in range(8):
            r = self.store.db.execute("SELECT src FROM edges WHERE dst=? AND type='CONTAINS' LIMIT 1", (cur,)).fetchone()
            if not r:
                break
            p = self.store.node(r[0])
            if p is None:
                break
            chain.append(p.qname or p.name)
            cur = p.id
        if chain:
            d["within"] = chain
        if relations:
            d["relations"] = self.neighbors(n, limit=relations)["groups"]
        alt = self._alternatives(ref, n)
        if alt:
            d["other_matches"] = alt
        return d

    # -------------------------------------------------- answers with a text check
    @property
    def structure(self):
        from .structure import Structure

        if getattr(self, "_structure", None) is None:
            self._structure = Structure(self)
        return self._structure

    def callers(self, ref: str, depth: int = 1, min_conf: float = 0.0, tests: bool = True, check: bool = True) -> dict:
        """Who calls ``ref`` (to ``depth`` hops), plus a scan of the source text for call sites the graph did not bind."""
        return self.structure.callers(ref, depth, min_conf, tests, check)

    def callees(self, ref: str, depth: int = 1, min_conf: float = 0.0, tests: bool = True) -> dict:
        """What ``ref`` calls or constructs (to ``depth`` hops); calls into outside code listed apart."""
        return self.structure.callees(ref, depth, min_conf, tests)

    def refs(self, name: str, limit: int = 300) -> dict:
        """Every textual occurrence of ``name`` with the symbol it sits in: grep, already attributed."""
        return self.structure.refs(name, limit)

    def where(self, *locations: str) -> list[dict]:
        """The function / method / class each ``path:line`` is inside."""
        return self.structure.where(locations)

    def table_users(self, table: str, tests: bool = True, check: bool = True) -> dict:
        """Functions whose SQL reads or writes ``table``, plus other places that mention it."""
        return self.structure.table_users(table, tests, check)

    def connections(self, file: str, other: str | None = None, limit: int = 12) -> dict:
        """How a file is connected to the rest (what it uses, what uses it, each with the evidence),
        or how two files are connected: direct links, the shortest chain, and what both depend on."""
        from .structure import Connections

        c = getattr(self, "_connections", None)
        if c is None:
            c = self._connections = Connections(self)
        try:
            return c.between(file, other, limit=max(limit, 20)) if other else c.of(file, limit)
        except LookupError as exc:
            raise NotFound(str(exc)) from None

    def code_map(self, source: str | None = None) -> dict:
        """Data behind ``strata map``: a reading order, the areas and their dependencies, and findings."""
        from .viz import build_map

        return build_map(self, source)

    def neighbors(self, ref: str | int | Node, types: Iterable[str] | None = None, direction: str = "both",
                  limit: int = 25, min_conf: float = 0.0) -> dict:  # fmt: skip
        """Direct relationships grouped as ``"<TYPE> out"`` / ``"<TYPE> in"``."""
        n = self.resolve(ref)
        tl = [t.upper() for t in types] if types else None
        groups: dict[str, dict[str, Any]] = {}
        for dirn in (("out", "in") if direction == "both" else (direction,)):
            col, other = ("src", "dst") if dirn == "out" else ("dst", "src")
            q = f"SELECT type, count(*) FROM edges WHERE {col}=? AND confidence>=?"
            params: list[Any] = [n.id, min_conf]
            if tl:
                q += f" AND type IN ({','.join('?' * len(tl))})"
                params += tl
            for etype, total in self.store.db.execute(q + " GROUP BY type", params).fetchall():
                rows = self.store.db.execute(
                    f"SELECT {other}, confidence, origin, line, count FROM edges WHERE {col}=? AND type=? AND confidence>=? "
                    f"ORDER BY confidence DESC, count DESC LIMIT ?", (n.id, etype, min_conf, limit)).fetchall()  # fmt: skip
                nodes = self.store.nodes(r[0] for r in rows)
                items = []
                for oid, conf, origin, line, count in rows:
                    it = self._brief(nodes.get(oid))
                    if conf < 1.0:
                        it["confidence"] = round(conf, 2)
                    if origin == "inferred":
                        it["inferred"] = True
                    if line:
                        it["at_line"] = line
                    if count > 1:
                        it["count"] = count
                    items.append(it)
                groups[f"{etype} {dirn}"] = {"total": total, "items": items}
        return {"node": self._brief(n), "groups": groups}

    # -------------------------------------------------------------- traversal
    def _hub_mask(self) -> np.ndarray:
        return self.graph.kind_mask(_HUB_KINDS)

    def _path_str(self, g: Graph, steps: list[tuple[int, str | None, bool]], nodes: dict[int, Node]) -> str:
        parts = []
        for i, (idx, etype, fwd) in enumerate(steps):
            n = nodes.get(g.node_id(idx))
            label = (n.qname or n.name) if n is not None and n.kind not in (K.CHUNK, K.SECTION) else (n.uid if n else "?")
            if i:
                parts.append(f"-[{etype}]->" if fwd else f"<-[{etype}]-")
            parts.append(label)
        return " ".join(parts)

    def traverse(self, ref: str | int | Node, types: Iterable[str] | None = None, direction: str = "out",
                 depth: int = 3, min_conf: float = 0.0, kinds: Iterable[str] | None = None, limit: int = 60,
                 include_tests: bool = True) -> dict:  # fmt: skip
        """Multi-hop closure from a node. Each result carries the best
        (highest-confidence) path by which it was reached."""
        n = self.resolve(ref)
        g = self.graph
        start = g.idx(n.id)
        res = g.bfs([start], direction, [t.upper() for t in types] if types else None, max(1, min(depth, 12)), min_conf,
                    block=self._hub_mask() if not types else None)  # fmt: skip
        order = res["order"][1:]
        kindset = expand_kinds(kinds)
        if kindset:
            order = order[g.kind_mask(kindset)[order]]
        if not include_tests:
            order = order[~g.is_test[order]]
        by_depth = Counter(int(d) for d in res["depth"][order])
        sel = sorted((int(i) for i in order), key=lambda i: (int(res["depth"][i]), -float(res["pconf"][i])))[:limit]
        need: set[int] = set()
        paths = {}
        for i in sel:
            p = g.path_to(res, i)
            paths[i] = p
            need.update(g.node_id(s[0]) for s in p)
        nodes = self.store.nodes(need)
        items = []
        for i in sel:
            it = self._brief(nodes.get(g.node_id(i)), depth=int(res["depth"][i]))
            conf = float(res["pconf"][i])
            if conf < 0.999:
                it["confidence"] = round(conf, 2)
            if len(paths[i]) > 2:
                it["via"] = self._path_str(g, paths[i], nodes)
            else:
                it["edge"] = paths[i][-1][1] if paths[i][-1][2] else f"{paths[i][-1][1]} (incoming)"
            items.append(it)
        return {"start": self._brief(n), "direction": direction, "total": int(len(order)),
                "by_depth": dict(sorted(by_depth.items())), "truncated": bool(res["truncated"]) or len(order) > limit,
                "items": items}  # fmt: skip

    def _call_chains(self, a: int, b: int, max_depth: int, k: int, min_conf: float) -> list[list]:
        """Shortest call chains from ``a`` to ``b``: each step is a call, or the dispatch from a base method to
        a method that overrides it (``self.send()`` written against a base class reaching a subclass's ``send``)."""
        g = self.graph
        tmask = g.type_mask(["CALLS", "OVERRIDES"])
        block = self._hub_mask()

        def steps(node: int):
            for nb, et, cf, fwd in g.neighbors(node, "both", tmask, min_conf):
                t = g.etypes[et]
                if (t == "CALLS" and fwd) or (t == "OVERRIDES" and not fwd):
                    if block is None or not block[nb] or nb == b:
                        yield nb, t if t == "CALLS" else "OVERRIDDEN_BY", cf

        preds: dict[int, list[tuple[int, str, float]]] = {a: []}
        frontier, depth = [a], 0
        while frontier and b not in preds and depth < max_depth:
            nxt: dict[int, list] = {}
            for node in frontier:
                for nb, t, cf in steps(node):
                    if nb in preds:
                        continue
                    nxt.setdefault(nb, []).append((node, t, cf))
            preds.update(nxt)
            frontier, depth = list(nxt), depth + 1
        if b not in preds:
            return []
        out: list[list] = []

        def back(node: int, tail: list) -> None:
            if len(out) >= k:
                return
            if node == a:
                out.append([(a, None, True, 1.0)] + tail)
                return
            for p, t, cf in preds[node][:k]:
                back(p, [(node, t, True, cf)] + tail)

        back(b, [])
        return out

    def paths(self, a: str | int | Node, b: str | int | Node, types: Iterable[str] | None = None, max_depth: int = 6,
              k: int = 3, direction: str = "both", min_conf: float = 0.0, all_edges: bool = False) -> dict:  # fmt: skip
        """How are two things connected? By default the shortest call chains from ``a`` to ``b`` (calls, plus
        dispatch to overriding methods), trying ``b`` to ``a`` when there is none. ``types`` or ``all_edges``
        searches other relationships (imports, containment, docs, data) instead."""
        na, nb = self.resolve(a), self.resolve(b)
        g = self.graph
        callable_ends = na.kind in (K.FUNCTION, K.METHOD) and nb.kind in (K.FUNCTION, K.METHOD)
        if not types and not all_edges and callable_ends:  # (a doc, file, table or column: any relationship)
            # a call chain is narrow (calls only), so look deeper than the general search: overload chains and
            # small delegating methods add hops (startService -> startService -> startServiceLocked x3 -> ...)
            cdepth = max(1, min(max(max_depth, 10), 14))
            found = self._call_chains(g.idx(na.id), g.idx(nb.id), cdepth, k, min_conf)
            flipped = False
            if not found:
                found = self._call_chains(g.idx(nb.id), g.idx(na.id), cdepth, k, min_conf)
                flipped = bool(found)
            need = {g.node_id(s[0]) for p in found for s in p}
            nodes = self.store.nodes(need)
            out = []
            for p in found:
                conf = 1.0
                for s in p[1:]:
                    conf *= s[3]
                out.append({"length": len(p) - 1, "confidence": round(conf, 3),
                            "path": self._path_str(g, [(s[0], s[1], s[2]) for s in p], nodes),
                            "nodes": [self._brief(nodes.get(g.node_id(s[0]))) for s in p]})  # fmt: skip
            src, dst = (nb, na) if flipped else (na, nb)
            res = {"from": self._brief(src), "to": self._brief(dst), "kind": "call chain", "paths": out}
            if flipped:
                res["note"] = "no call chain in the order asked; these run from the second to the first"
            if not out:
                res["note"] = (f"no call chain within {cdepth} calls either way; "
                               "pass all_edges (CLI --all-edges) to look for any connection")
            return res
        found = g.paths(g.idx(na.id), g.idx(nb.id), [t.upper() for t in types] if types else _PATH_EDGES,
                        max(1, min(max_depth, 10)), k, direction, min_conf, block=self._hub_mask())  # fmt: skip
        need = {g.node_id(s[0]) for p in found for s in p}
        nodes = self.store.nodes(need)
        out = []
        for p in found:
            conf = 1.0
            for s in p:
                conf *= s[3]
            out.append({"length": len(p) - 1, "confidence": round(conf, 3),
                        "path": self._path_str(g, [(s[0], s[1], s[2]) for s in p], nodes),
                        "nodes": [self._brief(nodes.get(g.node_id(s[0]))) for s in p]})  # fmt: skip
        res: dict[str, Any] = {"from": self._brief(na), "to": self._brief(nb), "paths": out}
        if not out:
            res["note"] = f"no path within {max_depth} hops" + ("" if types else " over semantic edges")
        return res

    # ----------------------------------------------------------------- impact
    def impact(self, ref: str | int | Node, depth: int = 3, min_conf: float = 0.5, limit: int = 60) -> dict:
        """What is affected if this changes: dependents (with the path), tests
        to run, docs to update, downstream data, and files that historically
        change together but are not statically linked."""
        n = self.resolve(ref)
        g = self.graph
        db = self.store.db
        start_ids = {n.id}
        if n.kind in (K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.MODULE, K.TABLE, K.DATASOURCE, K.DOCUMENT, K.FILE):
            frontier = [n.id]
            for _ in range(4):  # the thing and everything defined inside it
                if not frontier:
                    break
                q = f"SELECT dst FROM edges WHERE type='CONTAINS' AND src IN ({','.join('?' * len(frontier))})"
                frontier = [r[0] for r in db.execute(q, frontier) if r[0] not in start_ids]
                start_ids.update(frontier)
                if len(start_ids) > 5000:
                    break
        starts = g.idx_many(start_ids)
        inside = set(int(i) for i in starts)
        block = self._hub_mask()
        method_code = g.kinds.index(K.METHOD) if K.METHOD in g.kinds else -1
        ov_mask = g.type_mask([E.OVERRIDES])
        # reached: idx -> (depth, confidence, path [(idx, edge_into, fwd)], overridden base or None)
        reached: dict[int, tuple[int, float, list, int | None]] = {}
        seen_starts = set(inside)
        rounds: list[tuple[list[int], int, float, dict[int, int]]] = [(list(inside), 0, 1.0, {})]
        truncated = False
        for _round in range(3):
            if not rounds:
                break
            cur_starts, offset, factor, origin_of = rounds.pop(0)
            res = g.bfs(cur_starts, "in", _IMPACT_EDGES, max(1, min(depth, 10)), min_conf, block=block)
            truncated = truncated or bool(res["truncated"])
            order = res["order"]
            new_nodes = []
            for i in order:
                i = int(i)
                d = int(res["depth"][i])
                if d == 0 or i in inside or i in reached:
                    continue
                p = g.path_to(res, i)
                reached[i] = (d + offset, float(res["pconf"][i]) * factor, p, origin_of.get(p[0][0]))
                new_nodes.append(i)
            # a caller of Base.m may really be calling an override we already depend on
            bases: dict[int, int] = {}
            for i in (cur_starts if _round == 0 else []) + new_nodes:
                if g.kind[i] != method_code:
                    continue
                for nb, _et, _cf, _fw in g.neighbors(i, "out", ov_mask):
                    if nb not in seen_starts and nb not in reached:
                        bases[nb] = i
            if bases:
                seen_starts.update(bases)
                rounds.append((list(bases), offset + 1, factor * 0.7, bases))
        ids = [g.node_id(i) for i in reached]
        pids: set[int] = set(ids)
        for _d, _c, p, via in reached.values():
            pids.update(g.node_id(s[0]) for s in p)
            if via is not None:
                pids.add(g.node_id(via))
        pnodes = self.store.nodes(pids)
        tests, direct, transitive = [], [], []
        files: Counter = Counter()
        for i, (d, conf, p, via) in reached.items():
            nd = pnodes.get(g.node_id(i))
            if nd is None:
                continue
            if nd.path:
                files[nd.path] += 1
            entry = (i, nd, d, conf)
            if nd.props.get("is_test") or nd.props.get("in_test_file"):
                tests.append(entry)
            elif d == 1:
                direct.append(entry)
            else:
                transitive.append(entry)
        # Tests are what people act on, and a test usually reaches the code through helpers and fixtures
        # (a test base class, a builder, a fake): look for them well past ``depth``.
        deep_tests = 0
        if depth < 12:
            # (no hub blocking here: fixtures and test base classes are hubs, and they are exactly the way in)
            res = g.bfs(list(inside) + [int(b) for b in seen_starts if b not in inside], "in", [E.CALLS, E.INSTANTIATES],
                        12, min_conf, block=None)
            cand = [int(i) for i in res["order"] if int(res["depth"][int(i)]) > 0 and int(i) not in reached and int(i) not in inside]
            cnodes = self.store.nodes({g.node_id(i) for i in cand})
            for i in cand:
                nd = cnodes.get(g.node_id(i))
                if nd is None or not (nd.props.get("is_test") or nd.props.get("in_test_file")):
                    continue
                p = g.path_to(res, i)
                reached[i] = (int(res["depth"][i]), float(res["pconf"][i]), p, None)
                for st in p:
                    if g.node_id(st[0]) not in pnodes:
                        pn = self.store.node(g.node_id(st[0]))
                        if pn is not None:
                            pnodes[pn.id] = pn
                tests.append((i, nd, int(res["depth"][i]), float(res["pconf"][i])))
                if nd.path:
                    files[nd.path] += 1
                deep_tests += 1
        for lst in (direct, transitive, tests):
            lst.sort(key=lambda e: (e[2], -e[3]))

        def render(lst: list, cap: int) -> list[dict]:
            out = []
            for i, nd, d, conf in lst[:cap]:
                it = self._brief(nd, depth=d)
                if conf < 0.999:
                    it["confidence"] = round(conf, 2)
                _d, _c, p, via = reached[i]
                # BFS path is stored target-first; show it dependent -> ... -> changed thing.
                # The edge between p[j-1] and p[j] is recorded on p[j] and really points p[j] -> p[j-1].
                m = len(p)
                steps = [(p[m - 1][0], None, True)] + [(p[m - 1 - j][0], p[m - j][1], True) for j in range(1, m)]
                it["because"] = self._path_str(g, steps, pnodes)
                if via is not None:
                    vn = pnodes.get(g.node_id(via))
                    it["because"] += f"  (overridden by {(vn.qname or vn.name) if vn else '?'}: dynamic dispatch)"
                out.append(it)
            return out

        sid_list = list(start_ids)[:900]
        ph = ",".join("?" * len(sid_list))
        docs = []
        for src, conf, etype in db.execute(
                f"SELECT src, max(confidence), type FROM edges WHERE type IN ('MENTIONS','DOCUMENTS') AND dst IN ({ph}) "
                f"AND confidence >= ? GROUP BY src ORDER BY 2 DESC LIMIT 25", sid_list + [min(min_conf, 0.4)]):  # fmt: skip
            dn = self.store.node(src)
            if dn:
                docs.append(self._brief(dn, confidence=round(conf, 2), relation=etype))
        cochange = []
        if n.path:
            frow = db.execute("SELECT id FROM nodes WHERE path=? AND source_id IS ? AND kind IN ('module','document','file','datasource')",
                              (n.path, n.source_id)).fetchone()  # fmt: skip
            if frow:
                for oid, conf, cnt in db.execute(
                        "SELECT CASE WHEN src=? THEN dst ELSE src END, confidence, count FROM edges "
                        "WHERE type='CO_CHANGES' AND (src=? OR dst=?) ORDER BY confidence DESC LIMIT 12",
                        (frow[0], frow[0], frow[0])):  # fmt: skip
                    on = self.store.node(oid)
                    if on and on.path and on.path not in files:
                        cochange.append({"path": on.path, "coupling": round(conf, 2), "commits_together": cnt})
        _tf: dict[str, list] = {}
        for _i, nd, d, _c in tests:
            if nd.path:
                e = _tf.setdefault(nd.path, [d, 0])
                e[0] = min(e[0], d)
                e[1] += 1
        out: dict[str, Any] = {
            "target": self._brief(n),
            "summary": {"direct": len(direct), "transitive": len(transitive), "tests": len(tests),
                        "test_files": len({nd.path for _i, nd, _d, _c in tests if nd.path}),
                        "tests_found_past_depth": deep_tests,
                        "files": len(files), "docs": len(docs), "max_depth": depth, "min_confidence": min_conf},
            # every test file, nearest first: what a person passes to the test runner. Kept ahead of the long
            # per-method lists so it survives when a reader (or a tool's output cap) stops partway.
            "test_files": [{"path": f, "tests": c, "distance": dmin} for f, (dmin, c) in
                           sorted(_tf.items(), key=lambda kv: (kv[1][0], kv[0]))],
            "direct_dependents": render(direct, limit),
            "transitive_dependents": render(transitive, limit),
            "tests_to_run": render(tests, limit),
            "files": [{"path": p, "affected_symbols": c} for p, c in files.most_common(25)],
            "docs_to_review": docs,
            "historically_coupled_files": cochange,
        }
        if truncated:
            out["truncated"] = True
        return out

    # ---------------------------------------------------------------- context
    def context(self, task: str, budget_tokens: int = 6000, seeds: Iterable[str] | None = None,
                kinds: Iterable[str] | None = None, include_tests: bool = False) -> dict:  # fmt: skip
        """Relevance-ranked context for a task under a token budget.

        Search finds entry points, personalised PageRank spreads relevance
        along typed edges, and the best nodes are packed - full source for the
        strongest, signatures for the rest - together with the edges between
        them so the reader sees how the pieces connect."""
        g = self.graph
        hits = self.searcher.search(task, kinds=kinds, limit=14, include_tests=include_tests or None)
        seed_w: dict[int, float] = {}
        seed_nodes: list[Node] = []
        top = hits[0].score if hits else 1.0
        for h in hits:
            try:
                seed_w[g.idx(h.node.id)] = h.score / top
                seed_nodes.append(h.node)
            except KeyError:
                continue
        for s in seeds or ():
            try:
                sn = self.resolve(s)
                seed_w[g.idx(sn.id)] = 2.0
                seed_nodes.insert(0, sn)
            except (NotFound, KeyError):
                continue
        if not seed_w:
            return {"text": f"No matches for: {task}", "tokens": 0, "items": [], "seeds": []}
        ppr = g.ppr(seed_w)
        # relevance, not popularity: discount globally central hubs
        ppr = ppr / np.power(np.maximum(g.rank(), 0.25), 0.4)
        score = ppr / max(float(ppr.max()), 1e-12)
        for i, w in seed_w.items():
            score[i] = 0.5 * score[i] + 0.5 * min(w, 1.0)
        kindset = expand_kinds(kinds) or _CONTEXT_KINDS
        mask = g.kind_mask(kindset)
        if not include_tests:
            mask &= ~g.in_tests
        score = np.where(mask, score, 0.0)
        k = min(80, int((score > 0).sum()))
        if k == 0:
            return {"text": f"No matches for: {task}", "tokens": 0, "items": [], "seeds": []}
        top_idx = np.argpartition(-score, k - 1)[:k]
        top_idx = top_idx[np.argsort(-score[top_idx])]
        nodes = self.store.nodes(g.node_id(int(i)) for i in top_idx)
        remaining = budget_tokens
        chosen: list[tuple[Node, str, float, str]] = []  # node, mode, score, text
        for rank_i, i in enumerate(top_idx):
            nd = nodes.get(g.node_id(int(i)))
            if nd is None:
                continue
            if nd.props.get("in_test_file") and not include_tests:
                continue
            sig, doc, body = self.store.text(nd.id)
            if nd.kind in (K.CHUNK,):
                full = body
                brief = first_line(body, 200)
            elif nd.kind == K.SECTION:
                full = brief = nd.qname or nd.name
            else:
                full = body or "\n".join(x for x in (sig, doc) if x)
                brief = sig or first_line(body, 200) or nd.name
                if doc and brief:
                    brief += f"  # {first_line(doc, 100)}"
            head = est_tokens(nd.qname or nd.name) + 22  # heading line, fence, share of the file header
            ft, bt = est_tokens(full) + head, est_tokens(brief) + head
            if full and ft <= remaining and (rank_i < 10 or ft <= 350) and ft <= max(400, budget_tokens * 0.4):
                chosen.append((nd, "full", float(score[i]), full))
                remaining -= ft
            elif brief and bt <= remaining:
                chosen.append((nd, "signature", float(score[i]), brief))
                remaining -= bt
            if remaining < 60:
                break
        # edges among the chosen nodes
        ids = [c[0].id for c in chosen]
        rel_lines: list[str] = []
        if len(ids) > 1:
            ph = ",".join("?" * len(ids))
            label = {c[0].id: (c[0].qname or c[0].name) if c[0].kind not in (K.CHUNK, K.SECTION) else c[0].uid for c in chosen}
            rows = self.store.db.execute(
                f"SELECT src, dst, type, confidence FROM edges WHERE src IN ({ph}) AND dst IN ({ph}) AND type!='CONTAINS' "
                f"ORDER BY confidence DESC LIMIT 60", ids + ids).fetchall()  # fmt: skip
            for s, d, t, cf in rows:
                line = f"{label[s]} -[{t}]-> {label[d]}" + (f"  (conf {cf:.2f})" if cf < 0.95 else "")
                cost = est_tokens(line) + 1
                if cost > remaining:
                    break
                rel_lines.append(line)
                remaining -= cost
        text = self._render_context(task, chosen, rel_lines)
        while est_tokens(text) > budget_tokens and len(chosen) > 1:  # estimates drift: trim to the budget
            if rel_lines:
                rel_lines = rel_lines[: len(rel_lines) // 2]
            else:
                chosen.pop()
            text = self._render_context(task, chosen, rel_lines)
        return {"text": text, "tokens": est_tokens(text), "budget": budget_tokens,
                "items": [self._brief(c[0], mode=c[1], score=round(c[2], 3)) for c in chosen],
                "seeds": [s.uid for s in seed_nodes[:8]]}  # fmt: skip

    def _render_context(self, task: str, chosen: list, rel_lines: list[str]) -> str:
        by_file: dict[str, list] = defaultdict(list)
        for c in chosen:
            by_file[c[0].path or self.store.source_name(c[0].source_id) or "(no file)"].append(c)
        best = {f: max(c[2] for c in cs) for f, cs in by_file.items()}
        out = [f"# Context for: {task}", ""]
        for f in sorted(by_file, key=lambda f: -best[f]):
            out.append(f"## {f}")
            for nd, mode, sc, text in sorted(by_file[f], key=lambda c: (c[0].start_line or 0)):
                loc = f"{nd.start_line}-{nd.end_line}" if nd.start_line and nd.end_line and nd.end_line != nd.start_line \
                    else (str(nd.start_line) if nd.start_line else "")  # fmt: skip
                title = nd.qname or nd.name
                out.append(f"### {nd.kind} `{title}`" + (f"  L{loc}" if loc else "") + f"  [{mode}, relevance {sc:.2f}]")
                if nd.kind in (K.CHUNK, K.SECTION):
                    out.append(text)
                else:
                    out.append(f"```{nd.lang or ''}\n{text}\n```")
            out.append("")
        if rel_lines:
            out.append("## How these connect")
            out.extend(rel_lines)
        return "\n".join(out).rstrip() + "\n"

    # ----------------------------------------------------------------- locate
    @staticmethod
    def _locate_params(query: str, overrides: dict | None) -> dict:
        """An issue-sized text carries far more lexical evidence than a one-line task, so it
        gets a wider seed pool and leans harder on the text match than on graph spreading
        (settings chosen on the development split of benchmarks/swebench_lite_localization.py)."""
        P = {"pool": 40, "alpha": 0.5, "decay": 0.5, "damp": 0.0, "top_n": 4}
        if len(query) > 240 or query.count("\n") >= 2:
            P.update(pool=80, alpha=0.7)
        P.update(overrides or {})
        return P

    def _locate_scores(self, query: str, mode: str, include_tests: bool, use_history: bool, P: dict):
        g = self.graph
        kinds = [K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.MODULE, K.CONSTANT, K.CHUNK,
                 K.SECTION, K.TABLE, K.DOCUMENT]  # fmt: skip
        hits = self.searcher.search(query, kinds=kinds, limit=P["pool"], include_tests=include_tests or None,
                                    vectors=(mode != "bm25"), identifiers=P.get("identifiers", True))  # fmt: skip
        score = np.zeros(g.n, dtype=np.float64)
        if not hits:
            return g, score
        top = hits[0].score
        seeds: dict[int, float] = {}
        for h in hits:
            try:
                i = g.idx(h.node.id)
            except KeyError:
                continue
            seeds[i] = h.score / top
            score[i] = h.score / top
        if mode == "graph" and seeds:
            w = dict(PPR_WEIGHTS)
            w[E.MODIFIES] = w[E.AUTHORED] = 0.0
            if not use_history:
                w[E.CO_CHANGES] = 0.0
            ppr = g.ppr(seeds, w)
            ppr = ppr / np.power(np.maximum(g.rank(), 0.25), P["damp"])
            ppr = ppr / max(float(ppr.max()), 1e-12)
            score = P["alpha"] * score + (1 - P["alpha"]) * ppr
        return g, score

    def locate(self, query: str, limit: int = 10, mode: str = "graph", include_tests: bool = False,
               use_history: bool = True, include_docs: bool = False, _params: dict | None = None) -> list[dict]:  # fmt: skip
        """Rank the files (and the symbols inside them) most likely to be
        relevant to an issue, task or question.

        ``mode``: ``bm25`` (lexical only), ``hybrid`` (lexical + vectors) or
        ``graph`` (hybrid seeds, then relevance spread along typed edges).
        Long inputs (an issue with a traceback) are mined for identifiers,
        file paths and stack frames rather than treated as a bag of words.
        """
        P = self._locate_params(query, _params)
        g, score = self._locate_scores(query, mode, include_tests, use_history, P)
        allowed = {K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.MODULE, K.CONSTANT, K.TABLE,
                   K.FIELD, K.VARIABLE}  # fmt: skip
        if include_docs:
            allowed |= {K.CHUNK, K.SECTION, K.DOCUMENT}
        mask = g.kind_mask(allowed)
        if not include_tests:
            mask &= ~g.in_tests
        score = np.where(mask, score, 0.0)
        k = min(400, int((score > 0).sum()))
        if k == 0:
            return []
        idx = np.argpartition(-score, k - 1)[:k]
        idx = idx[np.argsort(-score[idx])]
        nodes = self.store.nodes(g.node_id(int(i)) for i in idx)
        per_file: dict[tuple, list[tuple[float, Node]]] = defaultdict(list)
        for i in idx:
            nd = nodes.get(g.node_id(int(i)))
            if nd is None or not nd.path:
                continue
            if not include_tests and (nd.props.get("is_test") or nd.props.get("in_test_file")):
                continue
            per_file[(nd.source_id, nd.path)].append((float(score[i]), nd))
        ranked = []
        for (sid, path), items in per_file.items():
            fs = sum(sc * (P["decay"] ** j) for j, (sc, _n) in enumerate(items[: P["top_n"]]))
            ranked.append((fs, sid, path, items))
        ranked.sort(key=lambda r: -r[0])
        out = []
        for fs, sid, path, items in ranked[:limit]:
            syms = [self._brief(n, score=round(sc, 3)) for sc, n in items[:4] if n.kind != K.MODULE]
            out.append({"path": path, "source": self.store.source_name(sid), "score": round(fs, 4), "symbols": syms})
        return out

    def locate_symbols(self, query: str, limit: int = 10, mode: str = "graph", include_tests: bool = False,
                       use_history: bool = True, kinds: Iterable[str] = (K.FUNCTION, K.METHOD),
                       _params: dict | None = None) -> list[dict]:  # fmt: skip
        """Like :meth:`locate`, but ranks individual functions / methods."""
        P = self._locate_params(query, _params)
        g, score = self._locate_scores(query, mode, include_tests, use_history, P)
        mask = g.kind_mask(set(kinds))
        if not include_tests:
            mask &= ~g.in_tests
        score = np.where(mask, score, 0.0)
        k = min(limit * 3, int((score > 0).sum()))
        if k == 0:
            return []
        idx = np.argpartition(-score, k - 1)[:k]
        idx = idx[np.argsort(-score[idx])]
        nodes = self.store.nodes(g.node_id(int(i)) for i in idx)
        out = []
        for i in idx:
            nd = nodes.get(g.node_id(int(i)))
            if nd is not None and nd.path:
                out.append(self._brief(nd, score=round(float(score[i]), 4)))
            if len(out) >= limit:
                break
        return out

    # ---------------------------------------------------------------- overview
    def overview(self, top: int = 15) -> dict:
        s = self.store
        db = s.db
        st = s.stats()
        g = self.graph
        out: dict[str, Any] = {
            "sources": [{"name": x["name"], "kind": x["kind"], "uri": x["uri"]} for x in s.sources()],
            "nodes": st["nodes"], "edges": st["edges"],
            "nodes_by_kind": st["nodes_by_kind"], "edges_by_type": st["edges_by_type"],
            "edges_by_origin": st["edges_by_origin"],
        }
        out["languages"] = dict(db.execute(
            "SELECT lang, count(*) FROM nodes WHERE kind='module' AND lang IS NOT NULL GROUP BY lang ORDER BY 2 DESC").fetchall())
        areas = db.execute(
            "SELECT s.name, CASE WHEN instr(n.path,'/')>0 THEN substr(n.path,1,instr(n.path,'/')-1) ELSE '.' END AS top, "
            "sum(n.kind IN ('module')), sum(n.kind IN ('class','interface','function','method')), "
            "sum(n.kind IN ('document')), sum(n.kind IN ('table')) FROM nodes n JOIN sources s ON s.id=n.source_id "
            "WHERE n.path IS NOT NULL AND n.path != '' GROUP BY 1, 2 ORDER BY 4 DESC LIMIT 30").fetchall()  # fmt: skip
        out["areas"] = [{"source": a[0], "dir": a[1], "modules": a[2], "symbols": a[3], "documents": a[4], "tables": a[5]}
                        for a in areas if (a[2] or a[3] or a[4] or a[5])]  # fmt: skip
        rank = g.rank()
        mask = g.kind_mask({K.CLASS, K.INTERFACE, K.FUNCTION, K.METHOD}) & ~g.is_test
        if mask.any():
            sc = np.where(mask, rank, 0.0)
            k = min(top * 3, int(mask.sum()))
            idx = np.argpartition(-sc, k - 1)[:k]
            idx = idx[np.argsort(-sc[idx])]
            nodes = s.nodes(g.node_id(int(i)) for i in idx)
            central = []
            for i in idx:
                nd = nodes.get(g.node_id(int(i)))
                if nd is None or nd.props.get("in_test_file") or nd.name.startswith("__"):
                    continue
                central.append(self._brief(nd, importance=round(float(rank[i]), 1)))
                if len(central) >= top:
                    break
            out["most_central_symbols"] = central
        eps = db.execute("SELECT path FROM nodes WHERE kind='module' AND props LIKE '%\"is_entrypoint\"%' LIMIT 20").fetchall()
        if eps:
            out["entry_points"] = [e[0] for e in eps]
        tables = db.execute("SELECT qname, path, props FROM nodes WHERE kind='table' AND uid NOT LIKE 'table:%' LIMIT 25").fetchall()
        if tables:
            import json as _json

            out["tables"] = [{"name": t[0], "in": t[1], **{k: v for k, v in (_json.loads(t[2]) if t[2] else {}).items()
                                                            if k in ("rows", "format", "n_columns", "table_kind")}}
                             for t in tables]  # fmt: skip
        docs = db.execute("SELECT qname, path FROM nodes WHERE kind='document' ORDER BY length(path) LIMIT 15").fetchall()
        if docs:
            out["documents"] = [{"title": d[0], "path": d[1]} for d in docs]
        unresolved = st.get("unresolved_refs", 0)
        out["quality"] = {"unresolved_references": unresolved,
                          "note": "edges carry confidence; filter with min_conf or r.confidence in queries"}  # fmt: skip
        return out

    def architecture(self, top: int = 20) -> dict:
        """Components of the code base and how they depend on each other."""
        from .components import architecture

        g = self.graph
        if getattr(self, "_arch_version", None) != g.version:
            self._arch = architecture(self.store, g, top=max(top, 20))
            self._arch_version = g.version
        res = dict(self._arch)
        res["components"] = res["components"][:top]
        return res

    # ------------------------------------------------------------------ query
    def query(self, cypher: str, limit: int = 50, min_conf: float = 0.0, timeout: float = 15.0) -> dict:
        return Cypher(self.store, self.graph).run(cypher, default_limit=limit, min_conf=min_conf, timeout=timeout)

    def stats(self) -> dict:
        return self.store.stats()

    def refresh(self, log=None) -> list[dict]:
        """Incrementally re-index every local source already in the graph."""
        from .pipeline import Indexer

        ix = Indexer(self.store, log=log)
        self._structure = None
        reports = []
        for src in self.store.sources():
            if src["kind"] in ("git", "dir") and src["root"] and os.path.isdir(src["root"]):
                reports.append(ix.index(src["root"], name=src["name"], finalize=False))
        fin = ix.finalize()
        for r in reports:
            r["finalize"] = fin
        return reports

    def schema(self) -> dict:
        from .model import ALL_EDGE_TYPES, ALL_KINDS, LABEL_GROUPS

        return {
            "node_kinds": ALL_KINDS,
            "label_groups": {**{k: sorted(v) for k, v in LABEL_GROUPS.items()}, "test": "functions / methods that are tests"},
            "edge_types": ALL_EDGE_TYPES,
            "node_properties": ["uid", "kind", "name", "qname", "path", "start_line", "end_line", "lang", "source",
                                "signature", "doc", "code", "rank", "in_degree", "out_degree",
                                "+ kind specific: complexity, is_test, async, decorators, bases, type, rows, "
                                "null_ratio, distinct, pk, sha, date ..."],
            "edge_properties": ["type", "confidence", "origin (extracted|resolved|inferred|history)", "line", "count"],
            "edge_meaning": {
                "CALLS": "callable -> callable", "INSTANTIATES": "callable -> class", "INHERITS": "class -> base",
                "OVERRIDES": "method -> base method", "READS/WRITES": "code -> variable|field|table|datasource",
                "TESTS": "test -> code under test", "MENTIONS/DOCUMENTS": "doc chunk|section -> symbol|table|column",
                "DERIVES_FROM": "table|column -> upstream table|column (lineage)",
                "FOREIGN_KEY": "column -> referenced column", "JOINABLE": "column <-> column (inferred)",
                "USES_COLUMN": "code -> column", "SAME_AS": "table <-> same table described elsewhere",
                "MODIFIES": "commit -> file", "AUTHORED": "author -> commit", "CO_CHANGES": "file <-> file",
                "CONTAINS": "dir -> file -> class -> method; document -> section -> chunk; table -> column",
            },
            "examples": [
                'MATCH (f:callable)-[:CALLS*1..3]->(g {name:"execute"}) RETURN DISTINCT f.qname LIMIT 20',
                'MATCH (t:test)-[:TESTS]->(f {qname:"pkg.mod.func"}) RETURN t.qname, t.path',
                'MATCH (f:callable)-[:READS|WRITES]->(t:table {name:"orders"}) RETURN f.qname, f.path',
                'MATCH (c:column)-[:DERIVES_FROM*1..5]->(s:column {name:"amount"}) RETURN c.qname',
                'MATCH (d:chunk)-[m:MENTIONS]->(s {name:"Engine"}) WHERE m.confidence >= 0.7 RETURN d.uid, d.path',
                'MATCH (a:author)-[:AUTHORED]->(:commit)-[:MODIFIES]->(f {path:"src/app.py"}) RETURN a.name, count(*) AS n ORDER BY n DESC',
                'MATCH (m:method)<-[:CALLS]-(x) RETURN m.qname, count(x) AS callers ORDER BY callers DESC LIMIT 10',
            ],
        }
