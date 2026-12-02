"""Vector layer.

The default embedder needs no model download: it is a signed feature-hashing
embedder over word stems, identifier sub-tokens and character trigrams. That
makes it a *lexical-fuzzy* signal (robust to naming style, inflection and
typos), not a semantic one - by design it complements BM25 and graph ranking
rather than replacing a real model.

For true semantic recall plug in any embedding model:

* ``embedder="st:sentence-transformers/all-MiniLM-L6-v2"``  (sentence-transformers)
* ``embedder="pkg.module:function"``  any callable ``list[str] -> array[n, d]``

Vectors are stored as float16 blobs and searched by exact cosine similarity,
which is fast up to a few hundred thousand vectors; beyond that, front the
same table with an ANN index.
"""
from __future__ import annotations

import importlib
import math
import re
import zlib
from typing import Any, Callable, Sequence

import numpy as np

from .model import K
from .store import Store, _unpack_text
from .textutil import STOPWORDS, split_ident

EMBED_KINDS = (K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.SECTION, K.CHUNK, K.TABLE,
               K.DOCUMENT, K.MODULE, K.CONSTANT, K.COMMIT)  # fmt: skip
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _stem(w: str) -> str:
    for suf in ("ization", "ations", "ation", "ingly", "ments", "ment", "ings", "ing", "ies", "ers", "er", "ed", "es", "s"):
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


_FEATS: dict[str, tuple[tuple[int, ...], tuple[float, ...]]] = {}


def _token_feats(tok: str, dim: int) -> tuple[tuple[int, ...], tuple[float, ...]]:
    """Hashed feature columns and signed weights for one sub-token (memoised)."""
    f = _FEATS.get(tok)
    if f is None:
        h = zlib.crc32(_stem(tok).encode())
        cols = [h % dim]
        vals = [1.0 if (h >> 16) & 1 else -1.0]
        if len(tok) >= 5:
            for j in range(len(tok) - 2):
                g = zlib.crc32(b"#" + tok[j : j + 3].encode())
                cols.append(g % dim)
                vals.append(0.25 if (g >> 16) & 1 else -0.25)
        if len(_FEATS) > 400_000:
            _FEATS.clear()
        f = _FEATS[tok] = (tuple(cols), tuple(vals))
    return f


class HashingEmbedder:
    name = "hash-v2-256"
    dim = 256

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        rows: list[int] = []
        cols: list[int] = []
        vals: list[float] = []
        dim = self.dim
        for i, text in enumerate(texts):
            counts: dict[str, int] = {}
            for w in _WORD.findall(text[:3000]):
                for tok in split_ident(w):
                    if len(tok) >= 2 and tok not in STOPWORDS:
                        counts[tok] = counts.get(tok, 0) + 1
            for tok, tf in counts.items():
                c, v = _token_feats(tok, dim)
                wgt = 1.0 + math.log(tf)
                rows.extend([i] * len(c))
                cols.extend(c)
                vals.extend([x * wgt for x in v] if tf > 1 else v)
        out = np.zeros((len(texts), dim), dtype=np.float32)
        if rows:
            np.add.at(out, (np.asarray(rows), np.asarray(cols)), np.asarray(vals, dtype=np.float32))
            nrm = np.linalg.norm(out, axis=1, keepdims=True)
            nrm[nrm == 0] = 1.0
            out /= nrm
        return out


class CallableEmbedder:
    def __init__(self, fn: Callable[[list[str]], Any], name: str):
        self.fn, self.name = fn, name

    def embed(self, texts: Sequence[str]) -> np.ndarray:
        v = np.asarray(self.fn(list(texts)), dtype=np.float32)
        nrm = np.linalg.norm(v, axis=1, keepdims=True)
        nrm[nrm == 0] = 1.0
        return v / nrm


def get_embedder(spec: str | None):
    if not spec or spec == "hash":
        return HashingEmbedder()
    if spec.startswith("st:"):
        from sentence_transformers import SentenceTransformer  # optional dependency

        model = SentenceTransformer(spec[3:])
        return CallableEmbedder(lambda t: model.encode(t, batch_size=64, show_progress_bar=False), spec)
    mod, _, attr = spec.partition(":")
    return CallableEmbedder(getattr(importlib.import_module(mod), attr), spec)


def node_text(name: str, qname: str | None, sig: str, doc: str, body: str) -> str:
    return "\n".join(x for x in (name, qname or "", sig, doc[:1200], body[:900]) if x)


def embed_missing(store: Store, spec: str | None = None, batch: int = 512) -> int:
    emb = get_embedder(spec)
    with store.tx():
        if store.meta_get("embedder") != emb.name:
            store.db.execute("DELETE FROM vectors")
            store.meta_set("embedder", emb.name)
        q = (f"SELECT n.id, n.name, n.qname, t.data FROM nodes n LEFT JOIN texts t ON t.node_id = n.id "
             f"WHERE n.kind IN ({','.join('?' * len(EMBED_KINDS))}) AND n.id NOT IN (SELECT node_id FROM vectors)")  # fmt: skip
        rows = store.db.execute(q, EMBED_KINDS).fetchall()
        for i in range(0, len(rows), batch):
            part = rows[i : i + batch]
            vecs = emb.embed([node_text(r[1], r[2], *(_unpack_text(r[3]) if r[3] else ("", "", ""))) for r in part])
            store.put_vectors((r[0], v.astype(np.float16).tobytes()) for r, v in zip(part, vecs))
        store.db.execute("DELETE FROM vectors WHERE node_id NOT IN (SELECT id FROM nodes)")
    return len(rows)


class VectorIndex:
    """Exact cosine search over all stored vectors (loaded lazily, cached)."""

    def __init__(self, store: Store):
        self.store = store
        self._version = -1
        self.ids = np.zeros(0, dtype=np.int64)
        self.mat = np.zeros((0, 1), dtype=np.float32)
        self._emb = None

    def _ensure(self) -> None:
        v = self.store.graph_version
        if v == self._version:
            return
        rows = self.store.db.execute("SELECT node_id, vec FROM vectors ORDER BY node_id").fetchall()
        if rows:
            self.ids = np.fromiter((r[0] for r in rows), dtype=np.int64, count=len(rows))
            dim = len(rows[0][1]) // 2
            buf = b"".join(r[1] for r in rows if len(r[1]) == dim * 2)
            self.mat = np.frombuffer(buf, dtype=np.float16).reshape(-1, dim).astype(np.float32)
            if len(self.mat) != len(self.ids):  # mixed dimensions after an embedder change mid-run
                self.ids = np.fromiter((r[0] for r in rows if len(r[1]) == dim * 2), dtype=np.int64)
        else:
            self.ids, self.mat = np.zeros(0, dtype=np.int64), np.zeros((0, 1), dtype=np.float32)
        self._emb = None
        self._version = v

    def search(self, query: str, k: int = 50) -> list[tuple[int, float]]:
        self._ensure()
        if not len(self.ids):
            return []
        if self._emb is None:
            name = self.store.meta_get("embedder")
            self._emb = get_embedder(None if not name or name.startswith("hash") else name)
        qv = self._emb.embed([query])[0]
        if qv.shape[0] != self.mat.shape[1] or not np.any(qv):
            return []
        sims = self.mat @ qv
        k = min(k, len(sims))
        top = np.argpartition(-sims, k - 1)[:k]
        top = top[np.argsort(-sims[top])]
        return [(int(self.ids[i]), float(sims[i])) for i in top if sims[i] > 0.05]
