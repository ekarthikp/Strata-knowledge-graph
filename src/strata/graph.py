"""In-memory graph snapshot and algorithms.

The whole edge set is loaded once into two CSR structures (forward and
reverse), each row sorted by edge type. Everything multi-hop runs here on
numpy arrays - frontier-at-a-time BFS, bounded path enumeration, personalised
PageRank - so a 5-hop traversal over a million edges costs milliseconds, with
no per-hop database round trip.

The snapshot is rebuilt lazily whenever the store's ``graph_version`` moves.
Building it from SQLite takes seconds on a large graph (2.8 s for 233k edges),
and every CLI command is a new process, so the arrays are also saved next to
the database (``graph.db.csr``) and memory-mapped by the next process. The
file is stamped with the graph's version and a token renewed at every change;
anything that does not match, or cannot be read or written, means building
from SQLite as before.
"""
from __future__ import annotations

import json
import mmap
import os
import struct
from typing import Iterable, Sequence

import numpy as np

from .model import ALL_EDGE_TYPES, DEPENDENCY_EDGES, E, K, SYMBOL_KINDS
from .store import Store

#: Edge weights for relevance propagation (personalised PageRank).
PPR_WEIGHTS: dict[str, float] = {
    E.CALLS: 1.0, E.INSTANTIATES: 0.9, E.INHERITS: 0.9, E.IMPLEMENTS: 0.9, E.OVERRIDES: 0.8, E.CONTAINS: 0.45,
    E.REFERENCES: 0.5, E.READS: 0.6, E.WRITES: 0.7, E.USES_TYPE: 0.5, E.DECORATED_BY: 0.4, E.RAISES: 0.3,
    E.IMPORTS: 0.25, E.TESTS: 0.7, E.MENTIONS: 0.6, E.DOCUMENTS: 0.9, E.LINKS_TO: 0.3, E.DERIVES_FROM: 0.9,
    E.FOREIGN_KEY: 0.8, E.JOINABLE: 0.5, E.USES_COLUMN: 0.6, E.SAME_AS: 0.9, E.CO_CHANGES: 0.5, E.MODIFIES: 0.15,
    E.AUTHORED: 0.05, E.DEPENDS_ON: 0.1,
}  # fmt: skip


class Graph:
    def __init__(self, store: Store):
        self.store = store
        self.version = -1
        self.refresh()

    # ------------------------------------------------------------------ load
    def refresh(self) -> "Graph":
        v = self.store.graph_version
        if v == self.version:
            return self
        stamp = self._stamp(v)
        if not (stamp and self._load_sidecar(stamp)):
            self._build()
            if stamp:
                self._save_sidecar(stamp)
        self._ppr_cache: dict[tuple, tuple] = {}
        self._rank: np.ndarray | None = None
        self.version = v
        return self

    # ------------------------------------------------------- saved snapshot
    _MAGIC = b"STRATACSR\x01"
    _ARRAYS = ("ids", "kind", "fwd0", "fwd1", "fwd2", "fwd3", "rev0", "rev1", "rev2", "rev3",
               "e_src", "e_dst", "e_type", "e_conf", "is_test", "in_tests")  # fmt: skip

    def _sidecar_path(self) -> str | None:
        p = self.store.path
        if not p or p == ":memory:" or os.environ.get("STRATA_GRAPH_CACHE", "1") == "0":
            return None
        return p + ".csr"

    def _stamp(self, version: int) -> dict | None:
        """What a saved snapshot must match: the version alone is not enough (a graph rebuilt from scratch counts
        from 1 again), so also a token renewed at every change and the row counts."""
        if self._sidecar_path() is None:
            return None
        try:
            db = self.store.db
            n, maxid = db.execute("SELECT count(*), coalesce(max(id), 0) FROM nodes").fetchone()
            m = db.execute("SELECT count(*) FROM edges").fetchone()[0]
            return {"format": 1, "version": version, "token": self.store.meta_get("graph_token") or "",
                    "nodes": n, "max_id": maxid, "edges": m}  # fmt: skip
        except Exception:
            return None

    def _load_sidecar(self, stamp: dict) -> bool:
        path = self._sidecar_path()
        ok = False
        try:
            with open(path, "rb") as f:
                if f.read(len(self._MAGIC)) != self._MAGIC:
                    return False
                (hlen,) = struct.unpack("<Q", f.read(8))
                if hlen > 1 << 24:
                    return False
                head = json.loads(f.read(hlen))
                if head.get("stamp") != stamp:
                    return False
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
            ok = False
            arrs = {}
            for spec in head["arrays"]:
                dt = np.dtype(spec["dtype"])
                count = int(np.prod(spec["shape"])) if spec["shape"] else 1
                if spec["offset"] + count * dt.itemsize > len(mm):
                    raise ValueError("truncated")
                arrs[spec["name"]] = np.frombuffer(mm, dtype=dt, count=count, offset=spec["offset"]).reshape(spec["shape"])
            ok = set(arrs) == set(self._ARRAYS)
        except Exception:  # missing, truncated or garbled: build from SQLite instead
            pass
        if not ok:
            try:
                mm.close()  # type: ignore[possibly-undefined]
            except Exception:
                pass
            return False
        self._mm = mm  # the arrays are views of this mapping
        self.n, self.m = int(head["n"]), int(head["m"])
        self.kinds, self.etypes = list(head["kinds"]), list(head["etypes"])
        self.ecode = {t: i for i, t in enumerate(self.etypes)}
        self.ids, self.kind = arrs["ids"], arrs["kind"]
        self.fwd = (arrs["fwd0"], arrs["fwd1"], arrs["fwd2"], arrs["fwd3"])
        self.rev = (arrs["rev0"], arrs["rev1"], arrs["rev2"], arrs["rev3"])
        self.e_src, self.e_dst, self.e_type, self.e_conf = arrs["e_src"], arrs["e_dst"], arrs["e_type"], arrs["e_conf"]
        self.is_test, self.in_tests = arrs["is_test"], arrs["in_tests"]
        return True

    def _save_sidecar(self, stamp: dict) -> None:
        """Write to a temporary file in the same folder and swap it in, so a reader never sees half a file."""
        path = self._sidecar_path()
        tmp = f"{path}.{os.getpid()}.tmp"
        try:
            vals = {"ids": self.ids, "kind": self.kind, "e_src": self.e_src, "e_dst": self.e_dst, "e_type": self.e_type,
                    "e_conf": self.e_conf, "is_test": self.is_test, "in_tests": self.in_tests}  # fmt: skip
            for k in range(4):
                vals[f"fwd{k}"], vals[f"rev{k}"] = self.fwd[k], self.rev[k]
            rel, off = [], 0
            for name in self._ARRAYS:
                a = vals[name]
                off = (off + 63) // 64 * 64
                rel.append((name, np.dtype(a.dtype).str, list(a.shape), off))
                off += a.nbytes
            base = 0
            for _ in range(16):  # the arrays start after the header, whose length depends on the offsets written in it
                specs = [{"name": nm, "dtype": dt, "shape": sh, "offset": base + o} for nm, dt, sh, o in rel]
                head = {"stamp": stamp, "n": self.n, "m": self.m, "kinds": self.kinds, "etypes": self.etypes, "arrays": specs}
                hb = json.dumps(head, separators=(",", ":")).encode()
                need = (len(self._MAGIC) + 8 + len(hb) + 63) // 64 * 64
                if need == base:
                    break
                base = need
            with open(tmp, "wb") as f:
                f.write(self._MAGIC + struct.pack("<Q", len(hb)) + hb)
                for sp, name in zip(specs, self._ARRAYS):
                    f.write(b"\0" * (sp["offset"] - f.tell()))
                    f.write(np.ascontiguousarray(vals[name]).tobytes())
            os.replace(tmp, path)
        except Exception:  # a read-only folder, a full disk: the snapshot is an optimisation only
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _build(self) -> None:
        db = self.store.db
        rows = db.execute("SELECT id, kind FROM nodes ORDER BY id").fetchall()
        self.n = len(rows)
        self.ids = np.fromiter((r[0] for r in rows), dtype=np.int64, count=self.n)
        self.kinds: list[str] = sorted({r[1] for r in rows})
        kcode = {k: i for i, k in enumerate(self.kinds)}
        self.kind = np.fromiter((kcode[r[1]] for r in rows), dtype=np.int16, count=self.n)
        self.etypes: list[str] = list(ALL_EDGE_TYPES)
        ecode = {t: i for i, t in enumerate(self.etypes)}
        erows = db.execute("SELECT src, dst, type, confidence FROM edges").fetchall()
        for r in erows:
            if r[2] not in ecode:
                ecode[r[2]] = len(self.etypes)
                self.etypes.append(r[2])
        self.ecode = ecode
        m = len(erows)
        src = np.searchsorted(self.ids, np.fromiter((r[0] for r in erows), dtype=np.int64, count=m))
        dst = np.searchsorted(self.ids, np.fromiter((r[1] for r in erows), dtype=np.int64, count=m))
        et = np.fromiter((ecode[r[2]] for r in erows), dtype=np.int16, count=m)
        cf = np.fromiter((r[3] for r in erows), dtype=np.float32, count=m)
        ok = (src < self.n) & (dst < self.n)
        if m:
            ok &= (self.ids[np.minimum(src, self.n - 1)] == np.fromiter((r[0] for r in erows), dtype=np.int64, count=m))
            ok &= (self.ids[np.minimum(dst, self.n - 1)] == np.fromiter((r[1] for r in erows), dtype=np.int64, count=m))
        src, dst, et, cf = src[ok], dst[ok], et[ok], cf[ok]
        self.m = len(src)
        self.fwd = self._csr(src, dst, et, cf)
        self.rev = self._csr(dst, src, et, cf)
        self.e_src, self.e_dst, self.e_type, self.e_conf = src, dst, et, cf
        test_ids = [r[0] for r in db.execute("SELECT id FROM nodes WHERE props LIKE '%\"is_test\"%'")]
        self.is_test = np.zeros(self.n, dtype=bool)
        if test_ids:
            self.is_test[self.idx_many(test_ids)] = True
        self.in_tests = self.is_test.copy()  # tests plus helpers / fixtures living in test files
        aux = [r[0] for r in db.execute("SELECT id FROM nodes WHERE props LIKE '%\"in_test_file\"%'")]
        if aux:
            self.in_tests[self.idx_many(aux)] = True

    def _csr(self, a: np.ndarray, b: np.ndarray, et: np.ndarray, cf: np.ndarray):
        order = np.lexsort((b, et, a))
        a, b, et, cf = a[order], b[order], et[order], cf[order]
        indptr = np.zeros(self.n + 1, dtype=np.int64)
        np.add.at(indptr, a + 1, 1)
        np.cumsum(indptr, out=indptr)
        return indptr, b.astype(np.int32), et, cf

    # ------------------------------------------------------------- id mapping
    def idx(self, node_id: int) -> int:
        i = int(np.searchsorted(self.ids, node_id))
        if i >= self.n or self.ids[i] != node_id:
            raise KeyError(node_id)
        return i

    def idx_many(self, node_ids: Iterable[int]) -> np.ndarray:
        arr = np.asarray(list(node_ids), dtype=np.int64)
        if not len(arr):
            return np.zeros(0, dtype=np.int64)
        i = np.searchsorted(self.ids, arr)
        i = np.minimum(i, self.n - 1)
        return i[self.ids[i] == arr]

    def node_id(self, i: int) -> int:
        return int(self.ids[i])

    def kind_of(self, i: int) -> str:
        return self.kinds[self.kind[i]]

    def kind_mask(self, kinds: Iterable[str]) -> np.ndarray:
        codes = [self.kinds.index(k) for k in kinds if k in self.kinds]
        return np.isin(self.kind, codes) if codes else np.zeros(self.n, dtype=bool)

    def type_mask(self, types: Iterable[str] | None) -> np.ndarray | None:
        if not types:
            return None
        mask = np.zeros(len(self.etypes), dtype=bool)
        for t in types:
            c = self.ecode.get(t.upper())
            if c is not None:
                mask[c] = True
        return mask

    # --------------------------------------------------------------- adjacency
    def neighbors(self, i: int, direction: str = "out", tmask: np.ndarray | None = None, min_conf: float = 0.0):
        """Yield (neighbor_idx, etype_code, confidence, forward) for node ``i``."""
        for csr, fwd in (((self.fwd, True),) if direction == "out" else ((self.rev, False),) if direction == "in"
                         else ((self.fwd, True), (self.rev, False))):  # fmt: skip
            indptr, nb, et, cf = csr
            s, e = indptr[i], indptr[i + 1]
            for j in range(s, e):
                if (tmask is None or tmask[et[j]]) and cf[j] >= min_conf:
                    yield int(nb[j]), int(et[j]), float(cf[j]), fwd

    def _expand(self, csr, frontier: np.ndarray, tmask: np.ndarray | None, min_conf: float):
        indptr, nb, et, cf = csr
        s = indptr[frontier]
        counts = indptr[frontier + 1] - s
        total = int(counts.sum())
        if total == 0:
            z = np.zeros(0, dtype=np.int64)
            return z, z, np.zeros(0, dtype=np.int16), np.zeros(0, dtype=np.float32)
        starts = np.cumsum(counts) - counts
        offs = np.repeat(s - starts, counts) + np.arange(total)
        src = np.repeat(frontier, counts)
        n2, t2, c2 = nb[offs], et[offs], cf[offs]
        keep = c2 >= min_conf
        if tmask is not None:
            keep &= tmask[t2]
        return src[keep], n2[keep].astype(np.int64), t2[keep], c2[keep]

    def degree(self, direction: str = "in", types: Iterable[str] | None = None) -> np.ndarray:
        tmask = self.type_mask(types)
        sel = np.ones(self.m, dtype=bool) if tmask is None else tmask[self.e_type]
        tgt = self.e_dst if direction == "in" else self.e_src
        return np.bincount(tgt[sel], minlength=self.n)

    # --------------------------------------------------------------------- bfs
    def bfs(self, starts: Sequence[int], direction: str = "out", types: Iterable[str] | None = None,
            max_depth: int = 3, min_conf: float = 0.0, max_nodes: int = 200_000,
            block: np.ndarray | None = None) -> dict:  # fmt: skip
        """Breadth-first closure. Returns arrays over all nodes:
        ``depth`` (-1 = unreached), ``parent``, ``ptype`` (edge type code),
        ``pfwd`` (edge direction on the path) and ``pconf`` (path confidence)."""
        tmask = self.type_mask(types)
        depth = np.full(self.n, -1, dtype=np.int16)
        parent = np.full(self.n, -1, dtype=np.int64)
        ptype = np.full(self.n, -1, dtype=np.int16)
        pfwd = np.zeros(self.n, dtype=bool)
        pconf = np.zeros(self.n, dtype=np.float32)
        frontier = np.unique(np.asarray(list(starts), dtype=np.int64))
        depth[frontier] = 0
        pconf[frontier] = 1.0
        order = [frontier]
        reached = len(frontier)
        truncated = False
        for d in range(1, max_depth + 1):
            parts = []
            if direction in ("out", "both"):
                parts.append((*self._expand(self.fwd, frontier, tmask, min_conf), True))
            if direction in ("in", "both"):
                parts.append((*self._expand(self.rev, frontier, tmask, min_conf), False))
            src = np.concatenate([p[0] for p in parts])
            nb = np.concatenate([p[1] for p in parts])
            if not len(nb):
                break
            ty = np.concatenate([p[2] for p in parts])
            cf = np.concatenate([p[3] for p in parts])
            fw = np.concatenate([np.full(len(p[0]), p[4], dtype=bool) for p in parts])
            new = depth[nb] < 0
            if block is not None:
                new &= ~block[nb]
            if not new.any():
                break
            src, nb, ty, cf, fw = src[new], nb[new], ty[new], cf[new], fw[new]
            score = pconf[src] * cf
            o = np.lexsort((-score, nb))  # best-confidence parent first for each node
            src, nb, ty, fw, score = src[o], nb[o], ty[o], fw[o], score[o]
            uniq, first = np.unique(nb, return_index=True)
            if reached + len(uniq) > max_nodes:
                keepn = max(0, max_nodes - reached)
                uniq, first = uniq[:keepn], first[:keepn]
                truncated = True
            depth[uniq] = d
            parent[uniq] = src[first]
            ptype[uniq] = ty[first]
            pfwd[uniq] = fw[first]
            pconf[uniq] = score[first]
            order.append(uniq)
            reached += len(uniq)
            frontier = uniq
            if truncated or not len(frontier):
                break
        return {"depth": depth, "parent": parent, "ptype": ptype, "pfwd": pfwd, "pconf": pconf,
                "order": np.concatenate(order), "truncated": truncated}  # fmt: skip

    def path_to(self, res: dict, i: int) -> list[tuple[int, str | None, bool]]:
        """Reconstruct the BFS path ending at ``i``: [(node, edge_type_into_node, forward)]."""
        out = []
        cur = i
        guard = 0
        while cur >= 0 and guard < 64:
            t = res["ptype"][cur]
            out.append((int(cur), self.etypes[t] if t >= 0 else None, bool(res["pfwd"][cur])))
            cur = int(res["parent"][cur])
            guard += 1
        return out[::-1]

    # ------------------------------------------------------------------- paths
    def paths(self, a: int, b: int, types: Iterable[str] | None = None, max_depth: int = 6, k: int = 5,
              direction: str = "both", min_conf: float = 0.0, slack: int = 1, budget: int = 200_000,
              block: np.ndarray | None = None) -> list[list]:  # fmt: skip
        """Up to ``k`` shortest simple paths from ``a`` to ``b``.

        A reverse BFS from ``b`` gives exact remaining distances, so the
        forward search only ever steps towards the target."""
        if a == b:
            return [[(a, None, True, 1.0)]]
        back = {"out": "in", "in": "out", "both": "both"}[direction]
        if block is not None:
            block = block.copy()
            block[[a, b]] = False
        dist = self.bfs([b], back, types, max_depth, min_conf, block=block)["depth"]
        if dist[a] < 0:
            return []
        limit = min(max_depth, int(dist[a]) + slack)
        tmask = self.type_mask(types)
        results: list[tuple[int, float, list]] = []
        path: list[tuple[int, str | None, bool, float]] = [(a, None, True, 1.0)]
        on_path = {a}
        steps = 0

        def dfs(node: int, used: int, conf: float) -> None:
            nonlocal steps
            if len(results) >= k * 4 or steps > budget:
                return
            if node == b:
                results.append((used, conf, list(path)))
                return
            cands = []
            for nb, et, cf, fwd in self.neighbors(node, direction, tmask, min_conf):
                steps += 1
                dn = dist[nb]
                if nb in on_path or dn < 0 or used + 1 + dn > limit:
                    continue
                cands.append((int(dn), -cf, nb, et, fwd, cf))
            cands.sort()
            seen_nb: set[int] = set()
            for _dn, _nc, nb, et, fwd, cf in cands[:64]:
                if nb in seen_nb:
                    continue
                seen_nb.add(nb)
                path.append((nb, self.etypes[et], fwd, cf))
                on_path.add(nb)
                dfs(nb, used + 1, conf * cf)
                on_path.discard(nb)
                path.pop()

        dfs(a, 0, 1.0)
        results.sort(key=lambda r: (r[0], -r[1]))
        return [r[2] for r in results[:k]]

    # --------------------------------------------------------------------- ppr
    def _ppr_arrays(self, weights: dict[str, float], back: float):
        key = (tuple(sorted(weights.items())), back)
        hit = self._ppr_cache.get(key)
        if hit is None:
            w_by_code = np.zeros(len(self.etypes), dtype=np.float64)
            for t, w in weights.items():
                c = self.ecode.get(t)
                if c is not None:
                    w_by_code[c] = w
            w = w_by_code[self.e_type] * self.e_conf
            S = np.concatenate([self.e_src, self.e_dst])
            D = np.concatenate([self.e_dst, self.e_src])
            W = np.concatenate([w, w * back])
            keep = W > 0
            S, D, W = S[keep], D[keep], W[keep]
            out = np.bincount(S, weights=W, minlength=self.n)
            W = W / np.maximum(out[S], 1e-12)
            hit = (S, D, W)
            if len(self._ppr_cache) > 8:
                self._ppr_cache.clear()
            self._ppr_cache[key] = hit
        return hit

    def ppr(self, seeds: dict[int, float], weights: dict[str, float] | None = None, alpha: float = 0.25,
            iters: int = 24, back: float = 0.6) -> np.ndarray:  # fmt: skip
        """Personalised PageRank from weighted seed nodes (indices)."""
        S, D, W = self._ppr_arrays(weights or PPR_WEIGHTS, back)
        s = np.zeros(self.n, dtype=np.float64)
        for i, w in seeds.items():
            s[i] += max(w, 0.0)
        tot = s.sum()
        if tot <= 0:
            return s
        s /= tot
        r = s.copy()
        for _ in range(iters):
            r = alpha * s + (1 - alpha) * np.bincount(D, weights=r[S] * W, minlength=self.n)
        return r

    def rank(self) -> np.ndarray:
        """Global importance: PageRank over dependency edges (flows to the
        thing depended upon), so load-bearing symbols score high."""
        if self._rank is None:
            w = {t: PPR_WEIGHTS.get(t, 0.3) for t in DEPENDENCY_EDGES if t not in (E.MENTIONS, E.TESTS)}
            w[E.CONTAINS] = 0.05
            S, D, W = self._ppr_arrays(w, 0.0)
            s = np.full(self.n, 1.0 / max(self.n, 1))
            r = s.copy()
            for _ in range(30):
                r = 0.15 * s + 0.85 * np.bincount(D, weights=r[S] * W, minlength=self.n)
            self._rank = r / max(r.mean(), 1e-12)
        return self._rank

    def symbol_mask(self) -> np.ndarray:
        return self.kind_mask(SYMBOL_KINDS | {K.MODULE})
