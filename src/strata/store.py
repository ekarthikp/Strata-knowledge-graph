"""Persistent graph store.

One SQLite file holds the whole graph: nodes, edges, unresolved references,
full-text index and vectors. SQLite is used as a storage engine only - graph
algorithms run on an in-memory CSR snapshot (see :mod:`strata.graph`).

Design points
-------------
* **Artifact ownership.** Every node belongs to the artifact (file, table
  directory, history stream) that produced it, so re-indexing one changed file
  is ``delete artifact -> insert artifact`` with nothing else touched.
* **Manual id allocation** keeps bulk inserts free of read-back queries.
* **Refs are kept**, not thrown away after resolution, so symbol resolution
  can be re-run globally without re-parsing anything. They are stored packed:
  one zlib-compressed block per artifact (a reference is only ever read in bulk).
* **Text is stored once.** The full-text index keeps no copy of what it indexes
  (a contentless FTS5 table); signatures, docstrings and bodies live in ``texts``,
  compressed. A database is a fraction of the size of a naive layout: on 890k lines
  of AOSP Java and C++, 125 MB against 313 MB.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from .model import Extraction, K, Node, NodeRec
from .textutil import camel_subtokens, ident_tokens

SCHEMA_VERSION = 2

_DDL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, uri TEXT, kind TEXT, root TEXT,
  props TEXT, indexed_at REAL);
CREATE TABLE IF NOT EXISTS artifacts(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, path TEXT NOT NULL, sha TEXT,
  size INTEGER, mtime_ns INTEGER, extractor TEXT, indexed_at REAL, error TEXT,
  UNIQUE(source_id, path));
CREATE TABLE IF NOT EXISTS nodes(
  id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, name TEXT NOT NULL,
  qname TEXT, source_id INTEGER, artifact_id INTEGER, path TEXT, start_line INTEGER,
  end_line INTEGER, lang TEXT, props TEXT);
CREATE INDEX IF NOT EXISTS nodes_kind ON nodes(kind);
CREATE INDEX IF NOT EXISTS nodes_name ON nodes(name);
CREATE INDEX IF NOT EXISTS nodes_qname ON nodes(qname);
CREATE INDEX IF NOT EXISTS nodes_artifact ON nodes(artifact_id);
CREATE INDEX IF NOT EXISTS nodes_path ON nodes(path);
CREATE TABLE IF NOT EXISTS edges(
  id INTEGER PRIMARY KEY, src INTEGER NOT NULL, dst INTEGER NOT NULL, type TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 1.0, origin TEXT NOT NULL DEFAULT 'extracted',
  artifact_id INTEGER, line INTEGER, count INTEGER NOT NULL DEFAULT 1, props TEXT,
  UNIQUE(src, dst, type));
CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, type);
CREATE INDEX IF NOT EXISTS edges_type ON edges(type);
CREATE INDEX IF NOT EXISTS edges_origin ON edges(origin);
CREATE INDEX IF NOT EXISTS edges_artifact ON edges(artifact_id);
CREATE TABLE IF NOT EXISTS refpacks(
  artifact_id INTEGER PRIMARY KEY, n INTEGER NOT NULL, types TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS texts(node_id INTEGER PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS vectors(node_id INTEGER PRIMARY KEY, vec BLOB NOT NULL);
"""

# Index only: the text itself is in `texts`. (contentless_delete needs SQLite 3.43; older builds keep a content copy.)
_FTS_COLS = "name, qname, tokens, signature, doc, body"
_FTS_DDL = ("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(" + _FTS_COLS +
            ", content='', contentless_delete=1, tokenize='porter unicode61')")  # fmt: skip
_FTS_DDL_OLD = "CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(" + _FTS_COLS + ", tokenize='porter unicode61')"


def _pack_text(sig: str, doc: str, body: str) -> bytes | None:
    if not (sig or doc or body):
        return None
    raw = "\x00".join((sig, doc, body)).encode("utf-8")
    return b"z" + zlib.compress(raw, 6) if len(raw) > 96 else b"r" + raw


def _unpack_text(b: bytes) -> tuple[str, str, str]:
    raw = zlib.decompress(b[1:]) if b[:1] == b"z" else b[1:]
    parts = raw.decode("utf-8", "replace").split("\x00")
    return (parts + ["", "", ""])[0], (parts + ["", "", ""])[1], "\x00".join(parts[2:]) if len(parts) > 2 else ""

_NODE_COLS = "id, uid, kind, name, qname, source_id, artifact_id, path, start_line, end_line, lang, props"

_KIND_RANK = {
    K.CLASS: 0, K.INTERFACE: 0, K.FUNCTION: 1, K.METHOD: 1, K.TABLE: 1, K.MODULE: 2, K.ENUM: 2,
    K.TYPE: 2, K.DOCUMENT: 3, K.DATASOURCE: 3, K.CONSTANT: 3, K.VARIABLE: 4, K.FIELD: 4,
    K.COLUMN: 4, K.SECTION: 5, K.FILE: 5, K.DIR: 6, K.REPO: 6, K.CHUNK: 7, K.PACKAGE: 8,
    K.EXTERNAL: 9, K.COMMIT: 9, K.AUTHOR: 9, K.ISSUE: 9, K.COMPONENT: 0, K.PORT: 2, K.ELEMENT: 5,
}  # fmt: skip


def _dumps(obj: Any) -> str | None:
    return json.dumps(obj, separators=(",", ":"), default=str) if obj else None


def _row_to_node(r: Sequence[Any]) -> Node:
    return Node(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10],
                json.loads(r[11]) if r[11] else {})  # fmt: skip


class Store:
    def __init__(self, path: str | Path, read_only: bool = False, staging: bool = False):
        """``staging``: a throw-away shard database (see :mod:`strata.shard`). Its full-text rows go to a
        plain table, so the main graph can copy them in one statement, and it skips durability."""
        self.path = str(path)
        self.read_only = read_only
        self.staging = staging
        if read_only:
            self.db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, isolation_level=None,
                                      check_same_thread=False)
        else:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            if staging:
                self.db.execute("PRAGMA journal_mode=OFF")
                self.db.execute("PRAGMA synchronous=OFF")
            else:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=NORMAL")
            old_refs = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='refs' AND type='table'").fetchone()
            self.db.executescript(_DDL)
            if not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='fts'").fetchone():
                try:
                    self.db.execute(_FTS_DDL)
                except sqlite3.OperationalError:  # SQLite older than 3.43
                    self.db.execute(_FTS_DDL_OLD)
            if staging:
                self.db.execute("CREATE TABLE IF NOT EXISTS stage_fts(rowid INTEGER PRIMARY KEY, name, qname, tokens, "
                                "signature, doc, body)")  # fmt: skip
            if old_refs:
                self._migrate_v1()
            if self.meta_get("schema_version") is None:
                self.meta_set("schema_version", str(SCHEMA_VERSION))
        # a schema-1 graph opened read-only cannot be upgraded: read it in its old layout
        self._legacy = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='refs' AND type='table'").fetchone() is not None
        self.db.execute("PRAGMA cache_size=-65536")
        self.db.execute("PRAGMA temp_store=MEMORY")
        self._next_node_id = (self.db.execute("SELECT max(id) FROM nodes").fetchone()[0] or 0) + 1
        self._uid_cache: dict[str, int] = {}
        self._source_names: dict[int, str] = {}
        self._in_tx = False

    # ------------------------------------------------------------------ infra
    def _migrate_v1(self) -> None:
        """Schema 1 (a row per reference, text copied into the FTS table) -> packed refs and stored text."""
        import logging

        logging.getLogger("strata").warning("upgrading the graph database to the compact layout (one-off)")
        d = self.db
        d.execute("BEGIN IMMEDIATE")
        by_art: dict[int, list] = {}
        for aid, src, rtype, name, cands, line, count, props in d.execute(
                "SELECT artifact_id, src_uid, type, name, candidates, line, count, props FROM refs ORDER BY id"):  # fmt: skip
            by_art.setdefault(aid or 0, []).append(
                (src, rtype, name, json.loads(cands) if cands else [], line, count, json.loads(props) if props else None))
        for aid, rows in by_art.items():
            self._put_refpack(aid, rows)
        cols = [r[1] for r in d.execute("PRAGMA table_info(fts)")]
        has_content = d.execute("SELECT 1 FROM sqlite_master WHERE name='fts_content'").fetchone() is not None
        if has_content and "body" in cols:
            rows = d.execute("SELECT rowid, name, qname, tokens, signature, doc, body FROM fts").fetchall()
            d.executemany("INSERT OR REPLACE INTO texts(node_id, data) VALUES(?,?)",
                          [(r[0], t) for r in rows if (t := _pack_text(r[4] or "", r[5] or "", r[6] or ""))])  # fmt: skip
            d.execute("DROP TABLE fts")
            try:
                d.execute(_FTS_DDL)
            except sqlite3.OperationalError:
                d.execute(_FTS_DDL_OLD)
            d.executemany(f"INSERT INTO fts(rowid, {_FTS_COLS}) VALUES(?,?,?,?,?,?,?)", rows)
        d.execute("DROP TABLE refs")
        self.meta_set("schema_version", str(SCHEMA_VERSION))
        d.execute("COMMIT")
        d.execute("VACUUM")

    def _put_refpack(self, artifact_id: int, rows: list) -> None:
        """Store the references of one artifact as one compressed block. A row is
        (src_uid, type, name, candidates, line, count, props); uids lose the artifact's common prefix."""
        if not rows:
            return
        pre = rows[0][0]
        for r in rows[1:]:
            while not r[0].startswith(pre):
                pre = pre[:-1]
        body = {"p": pre, "r": [[r[0][len(pre):], r[1], r[2], r[3], r[4], r[5], r[6]] for r in rows]}
        blob = zlib.compress(json.dumps(body, separators=(",", ":"), default=str).encode("utf-8"), 6)
        types = "," + ",".join(sorted({r[1] for r in rows})) + ","
        self.db.execute("INSERT OR REPLACE INTO refpacks(artifact_id, n, types, data) VALUES(?,?,?,?)",
                        (artifact_id, len(rows), types, blob))  # fmt: skip

    def iter_refs(self, types: Iterable[str] | None = None) -> Iterator[tuple]:
        """Every stored reference: (artifact_id, src_uid, type, name, candidates, line, count, props),
        candidates and props already decoded."""
        want = set(types) if types else None
        if self._legacy:
            for aid, src, rtype, name, cands, line, count, props in self.db.execute(
                    "SELECT artifact_id, src_uid, type, name, candidates, line, count, props FROM refs"):  # fmt: skip
                if want is None or rtype in want:
                    yield aid, src, rtype, name, json.loads(cands) if cands else [], line, count, json.loads(props) if props else {}
            return
        q = "SELECT artifact_id, types, data FROM refpacks"
        for aid, tys, blob in self.db.execute(q).fetchall():
            if want is not None and not any(f",{t}," in tys for t in want):
                continue
            body = json.loads(zlib.decompress(blob))
            pre = body["p"]
            for src, rtype, name, cands, line, count, props in body["r"]:
                if want is None or rtype in want:
                    yield aid, pre + src, rtype, name, cands or [], line, count, props or {}

    def ref_count(self) -> int:
        if self._legacy:
            return int(self.db.execute("SELECT count(*) FROM refs").fetchone()[0])
        return int(self.db.execute("SELECT coalesce(sum(n), 0) FROM refpacks").fetchone()[0])

    def delete_texts_of(self, sub: str, params: tuple = ()) -> None:
        """Drop the full-text entries and stored text of the nodes selected by ``sub``."""
        self.db.execute(f"DELETE FROM fts WHERE rowid IN ({sub})", params)
        self.db.execute(f"DELETE FROM texts WHERE node_id IN ({sub})", params)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def tx(self) -> Iterator[None]:
        """Write transaction; nestable (inner blocks join the outer one)."""
        if self._in_tx:
            yield
            return
        self.db.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            self._uid_cache.clear()
            self._next_node_id = (self.db.execute("SELECT max(id) FROM nodes").fetchone()[0] or 0) + 1
            raise
        else:
            self.db.execute("COMMIT")
        finally:
            self._in_tx = False

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value))  # fmt: skip

    @property
    def graph_version(self) -> int:
        return int(self.meta_get("graph_version", "0") or 0)

    def bump_version(self) -> int:
        v = self.graph_version + 1
        self.meta_set("graph_version", str(v))
        # renewed at every change: a saved graph snapshot (see strata.graph) must match it, not just the version,
        # which starts from 1 again when a graph is rebuilt from scratch
        import os

        self.meta_set("graph_token", os.urandom(8).hex())
        return v

    # ---------------------------------------------------------------- sources
    def upsert_source(self, name: str, uri: str, kind: str, root: str, props: dict | None = None) -> int:
        self.db.execute(
            "INSERT INTO sources(name, uri, kind, root, props, indexed_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET uri=excluded.uri, kind=excluded.kind, root=excluded.root, "
            "props=coalesce(excluded.props, props), indexed_at=excluded.indexed_at",
            (name, uri, kind, root, _dumps(props), time.time()),
        )
        return self.db.execute("SELECT id FROM sources WHERE name=?", (name,)).fetchone()[0]

    def sources(self) -> list[dict[str, Any]]:
        rows = self.db.execute("SELECT id, name, uri, kind, root, props, indexed_at FROM sources ORDER BY id")
        return [dict(id=r[0], name=r[1], uri=r[2], kind=r[3], root=r[4],
                     props=json.loads(r[5]) if r[5] else {}, indexed_at=r[6]) for r in rows]  # fmt: skip

    def source_name(self, source_id: int | None) -> str | None:
        if source_id is None:
            return None
        if source_id not in self._source_names:
            self._source_names = {r[0]: r[1] for r in self.db.execute("SELECT id, name FROM sources")}
        return self._source_names.get(source_id)

    def source_root(self, source_id: int | None) -> str | None:
        r = self.db.execute("SELECT root FROM sources WHERE id=?", (source_id,)).fetchone()
        return r[0] if r else None

    def remove_source(self, name: str) -> bool:
        r = self.db.execute("SELECT id FROM sources WHERE name=?", (name,)).fetchone()
        if not r:
            return False
        sid = r[0]
        with self.tx():
            for (aid,) in self.db.execute("SELECT id FROM artifacts WHERE source_id=?", (sid,)).fetchall():
                self.delete_artifact(aid)
            self._delete_nodes_where("source_id=?", (sid,))
            self.db.execute("DELETE FROM sources WHERE id=?", (sid,))
        self._source_names.clear()
        return True

    # -------------------------------------------------------------- artifacts
    def artifacts(self, source_id: int) -> dict[str, tuple[int, str | None, int | None, int | None]]:
        rows = self.db.execute("SELECT path, id, sha, size, mtime_ns FROM artifacts WHERE source_id=?", (source_id,))
        return {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}

    def touch_artifact(self, artifact_id: int, mtime_ns: int) -> None:
        self.db.execute("UPDATE artifacts SET mtime_ns=? WHERE id=?", (mtime_ns, artifact_id))

    def _delete_nodes_where(self, where: str, params: tuple) -> None:
        sub = f"SELECT id FROM nodes WHERE {where}"
        self.db.execute(f"DELETE FROM edges WHERE src IN ({sub})", params)
        self.db.execute(f"DELETE FROM edges WHERE dst IN ({sub})", params)
        self.delete_texts_of(sub, params)
        self.db.execute(f"DELETE FROM vectors WHERE node_id IN ({sub})", params)
        self.db.execute(f"DELETE FROM nodes WHERE {where}", params)
        self._uid_cache.clear()

    def delete_artifact(self, artifact_id: int) -> None:
        with self.tx():
            self._delete_nodes_where("artifact_id=?", (artifact_id,))
            self.db.execute("DELETE FROM edges WHERE artifact_id=?", (artifact_id,))
            self.db.execute("DELETE FROM refpacks WHERE artifact_id=?", (artifact_id,))
            self.db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))

    def write_extraction(self, source_id: int, path: str, sha: str | None, size: int | None,
                         mtime_ns: int | None, ex: Extraction) -> int:  # fmt: skip
        """Replace everything previously produced for ``path`` with ``ex``."""
        with self.tx():
            old = self.db.execute("SELECT id FROM artifacts WHERE source_id=? AND path=?",
                                  (source_id, path)).fetchone()  # fmt: skip
            if old:
                self.delete_artifact(old[0])
            cur = self.db.execute(
                "INSERT INTO artifacts(source_id, path, sha, size, mtime_ns, extractor, indexed_at, error) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (source_id, path, sha, size, mtime_ns, ex.extractor, time.time(), ex.error),
            )
            aid = cur.lastrowid
            assert aid is not None
            own = [n for n in ex.nodes if not n.shared]
            shared = [n for n in ex.nodes if n.shared]
            local = self._insert_nodes(own, source_id, aid)
            if shared:
                local.update(self.ensure_nodes(shared))
            edge_rows = []
            ref_rows = []
            for e in ex.edges:
                s = local.get(e.src) or self.id_of(e.src)
                d = local.get(e.dst) or self.id_of(e.dst)
                if s is None:
                    continue
                if d is None:  # target not stored yet: keep as a ref and bind later
                    ref_rows.append((e.src, e.type, e.dst.rsplit(":", 1)[-1], [["u", e.dst, e.confidence]],
                                     e.line, e.count, {"origin": e.origin, **(e.props or {})}))  # fmt: skip
                    continue
                edge_rows.append((s, d, e.type, e.confidence, e.origin, aid, e.line, e.count, _dumps(e.props)))
            self.add_edges(edge_rows)
            for r in ex.refs:
                ref_rows.append((r.src, r.type, r.name, r.candidates, r.line, r.count, r.props or None))
            self._put_refpack(aid, ref_rows)
            return aid

    # ------------------------------------------------------------------ nodes
    def _insert_nodes(self, recs: list[NodeRec], source_id: int | None, artifact_id: int | None) -> dict[str, int]:
        if not recs:
            return {}
        mapping: dict[str, int] = {}
        rows, fts_rows, text_rows = [], [], []
        for n in recs:
            if n.uid in mapping:  # duplicate uid inside one extraction: first wins
                continue
            nid = self._next_node_id
            self._next_node_id += 1
            mapping[n.uid] = nid
            rows.append((nid, n.uid, n.kind, n.name, n.qname, source_id, artifact_id, n.path, n.start, n.end,
                         n.lang, _dumps(n.props)))  # fmt: skip
            toks = ident_tokens(n.name, n.qname)
            if n.body and n.kind not in (K.CHUNK, K.SECTION):
                extra = camel_subtokens(n.body)
                if extra:
                    toks = f"{toks} {extra}"
            fts_rows.append((nid, n.name, n.qname or "", toks, n.signature or "", n.doc or "", n.body or ""))
            t = _pack_text(n.signature or "", n.doc or "", n.body or "")
            if t is not None:
                text_rows.append((nid, t))
        mapping_ids = {i: u for u, i in mapping.items()}
        cur = self.db.executemany(f"INSERT OR IGNORE INTO nodes({_NODE_COLS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if cur.rowcount != len(rows):  # uid collision with another artifact: re-read the survivors
            survivors: dict[str, int] = {}
            for uid in mapping:
                r = self.db.execute("SELECT id FROM nodes WHERE uid=?", (uid,)).fetchone()
                if r:
                    survivors[uid] = r[0]
            inserted = set(survivors.values())
            fts_rows = [f for f in fts_rows if f[0] in inserted and mapping_ids.get(f[0]) in survivors]
            keep = {f[0] for f in fts_rows}
            text_rows = [t for t in text_rows if t[0] in keep]
            mapping = survivors
        fts = "stage_fts" if self.staging else "fts"
        self.db.executemany(f"INSERT INTO {fts}(rowid, name, qname, tokens, signature, doc, body) VALUES(?,?,?,?,?,?,?)",
                            fts_rows)  # fmt: skip
        self.db.executemany("INSERT OR REPLACE INTO texts(node_id, data) VALUES(?,?)", text_rows)
        return mapping

    def ensure_nodes(self, recs: Iterable[NodeRec], source_id: int | None = None) -> dict[str, int]:
        """Insert nodes that are not owned by an artifact (dirs, externals,
        authors); existing ones are left alone apart from a props merge."""
        out: dict[str, int] = {}
        new: list[NodeRec] = []
        new_uids: set[str] = set()
        with self.tx():
            for n in recs:
                nid = self.id_of(n.uid)
                if nid is None:
                    if n.uid not in new_uids:
                        new_uids.add(n.uid)
                        new.append(n)
                else:
                    out[n.uid] = nid
                    if n.props:
                        self.merge_props(nid, n.props)
            if new:
                m = self._insert_nodes(new, source_id, None)
                out.update(m)
                self._uid_cache.update(m)
        return out

    def id_of(self, uid: str) -> int | None:
        nid = self._uid_cache.get(uid)
        if nid is None:
            r = self.db.execute("SELECT id FROM nodes WHERE uid=?", (uid,)).fetchone()
            if r is None:
                return None
            nid = r[0]
            if len(self._uid_cache) > 200_000:
                self._uid_cache.clear()
            self._uid_cache[uid] = nid
        return nid

    def node(self, node_id: int) -> Node | None:
        r = self.db.execute(f"SELECT {_NODE_COLS} FROM nodes WHERE id=?", (node_id,)).fetchone()
        return _row_to_node(r) if r else None

    def node_by_uid(self, uid: str) -> Node | None:
        r = self.db.execute(f"SELECT {_NODE_COLS} FROM nodes WHERE uid=?", (uid,)).fetchone()
        return _row_to_node(r) if r else None

    def nodes(self, ids: Iterable[int]) -> dict[int, Node]:
        ids = list(dict.fromkeys(ids))
        out: dict[int, Node] = {}
        for i in range(0, len(ids), 900):
            part = ids[i : i + 900]
            q = f"SELECT {_NODE_COLS} FROM nodes WHERE id IN ({','.join('?' * len(part))})"
            for r in self.db.execute(q, part):
                out[r[0]] = _row_to_node(r)
        return out

    def select_nodes(self, where: str = "1", params: Sequence[Any] = (), limit: int | None = None) -> list[Node]:
        q = f"SELECT {_NODE_COLS} FROM nodes WHERE {where}"
        if limit is not None:
            q += f" LIMIT {int(limit)}"
        return [_row_to_node(r) for r in self.db.execute(q, params)]

    def merge_props(self, node_id: int, props: dict[str, Any]) -> None:
        r = self.db.execute("SELECT props FROM nodes WHERE id=?", (node_id,)).fetchone()
        if r is None:
            return
        cur = json.loads(r[0]) if r[0] else {}
        cur.update(props)
        self.db.execute("UPDATE nodes SET props=? WHERE id=?", (_dumps(cur), node_id))

    def text(self, node_id: int) -> tuple[str, str, str]:
        if self._legacy:
            r = self.db.execute("SELECT signature, doc, body FROM fts WHERE rowid=?", (node_id,)).fetchone()
            return (r[0] or "", r[1] or "", r[2] or "") if r else ("", "", "")
        r = self.db.execute("SELECT data FROM texts WHERE node_id=?", (node_id,)).fetchone()
        return _unpack_text(r[0]) if r else ("", "", "")

    def lookup(self, ref: str, kinds: Iterable[str] | None = None, limit: int = 20) -> list[Node]:
        """Resolve a human / agent supplied reference (uid, qualified name,
        dotted suffix, bare name or path) to nodes, best match first."""
        ref = ref.strip()
        if not ref:
            return []
        kindset = set(kinds) if kinds else None
        found: dict[int, tuple[int, Node]] = {}

        def add(rows: Iterable[Sequence[Any]], tier: int) -> None:
            for r in rows:
                n = _row_to_node(r)
                if kindset and n.kind not in kindset:
                    continue
                found.setdefault(n.id, (tier, n))

        sel = f"SELECT {_NODE_COLS} FROM nodes WHERE "
        add(self.db.execute(sel + "uid=?", (ref,)), 0)
        if not found:
            add(self.db.execute(sel + "qname=? LIMIT 200", (ref,)), 1)
        if not found and ref.startswith("/") and "." not in ref:  # an AUTOSAR path: /Components/Sensor/Run
            add(self.db.execute(sel + "qname=? AND lang='arxml' ORDER BY path LIMIT 50", (ref.strip("/").replace("/", "."),)), 1)
        if not found and ".arxml:/" in ref:  # one file's element: app/node1/comstack.arxml:/Com/Com/ComConfig_0
            fpath, ar = ref.split(".arxml:/", 1)
            fpath, ar = fpath + ".arxml", "/" + ar
            add(self.db.execute(sel + "qname=? AND lang='arxml' AND path=? LIMIT 5",
                                (ar.strip("/").replace("/", "."), fpath)), 1)  # fmt: skip
        # `src/intake.py:upload_meta`, `src/intake.py::Class.method` - a path, then the symbol inside it
        pm = re.match(r"^(?:\./)?([^:\s]+\.\w+):{1,2}([A-Za-z_$][\w$.]*)$", ref)
        if not found and pm:
            add(self.db.execute(sel + "(path=? OR path LIKE ?) AND (uid LIKE ? OR uid LIKE ?) LIMIT 50",
                                (pm.group(1), "%/" + pm.group(1), "%::" + pm.group(2), "%." + pm.group(2))), 1)  # fmt: skip
        last = ref.replace("::", ".").rsplit(".", 1)[-1]
        if not found and last != ref:
            norm = ref.replace("::", ".")
            add(self.db.execute(sel + "name=? AND (qname LIKE ? OR uid LIKE ?) LIMIT 200",
                                (last, "%." + norm, "%" + ref)), 2)  # fmt: skip
        if not found and last != ref and "/" not in ref:
            # `src.intake.upload_meta` for a symbol filed as `intake.upload_meta` (the name spelled from the
            # repository root, or with a package prefix the index does not use): drop leading segments.
            parts = ref.replace("::", ".").split(".")
            for k in range(1, len(parts) - 1):
                tail = ".".join(parts[k:])
                add(self.db.execute(sel + "name=? AND (qname=? OR qname LIKE ?) LIMIT 50", (last, tail, "%." + tail)), 2)
                if found:
                    break
        if not found:
            add(self.db.execute(sel + "name=? LIMIT 400", (ref,)), 3)
        if not found and ("/" in ref or "." in ref):
            add(self.db.execute(sel + "(path=? OR path LIKE ?) AND kind IN ('file','module','document','datasource','dir') LIMIT 50",
                                (ref, "%/" + ref)), 4)  # fmt: skip
        if not found:
            add(self.db.execute(sel + "name=? COLLATE NOCASE LIMIT 200", (ref,)), 5)
        ranked = sorted(found.values(), key=lambda t: (t[0], _KIND_RANK.get(t[1].kind, 9),
                                                       bool(t[1].props.get("is_test")), len(t[1].uid)))  # fmt: skip
        return [n for _, n in ranked[:limit]]

    # ------------------------------------------------------------------ edges
    def add_edges(self, rows: Iterable[tuple]) -> None:
        """rows: (src, dst, type, confidence, origin, artifact_id, line, count, props_json)."""
        self.db.executemany(
            "INSERT INTO edges(src, dst, type, confidence, origin, artifact_id, line, count, props) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(src, dst, type) DO UPDATE SET "
            "count=count+excluded.count, confidence=max(confidence, excluded.confidence), "
            "line=coalesce(line, excluded.line)",
            rows,
        )

    def delete_edges_by_origin(self, origin: str) -> None:
        self.db.execute("DELETE FROM edges WHERE origin=?", (origin,))

    def edges_of(self, node_id: int, direction: str = "out", types: Iterable[str] | None = None,
                 min_conf: float = 0.0, limit: int | None = None) -> list[tuple]:  # fmt: skip
        """Rows: (src, dst, type, confidence, origin, line, count)."""
        out: list[tuple] = []
        tl = list(types) if types else None
        for col in (("src",) if direction == "out" else ("dst",) if direction == "in" else ("src", "dst")):
            q = f"SELECT src, dst, type, confidence, origin, line, count FROM edges WHERE {col}=? AND confidence>=?"
            p: list[Any] = [node_id, min_conf]
            if tl:
                q += f" AND type IN ({','.join('?' * len(tl))})"
                p += tl
            q += " ORDER BY confidence DESC, count DESC"
            if limit:
                q += f" LIMIT {int(limit)}"
            out.extend(self.db.execute(q, p).fetchall())
        return out

    def edge(self, src: int, dst: int, type_: str) -> tuple | None:
        return self.db.execute(
            "SELECT src, dst, type, confidence, origin, line, count, props FROM edges WHERE src=? AND dst=? AND type=?",
            (src, dst, type_)).fetchone()  # fmt: skip

    # -------------------------------------------------------------------- fts
    def fts_search(self, match: str, limit: int = 50, kinds: Iterable[str] | None = None) -> list[tuple[int, float]]:
        """BM25 search. Returns (node_id, score) with higher = better."""
        q = ("SELECT fts.rowid, bm25(fts, 10.0, 4.0, 5.0, 2.0, 2.0, 1.0) AS s FROM fts "
             "{join} WHERE fts MATCH ? {kind} ORDER BY s LIMIT ?")  # fmt: skip
        params: list[Any] = [match]
        join = kind = ""
        if kinds:
            kl = list(kinds)
            join = "JOIN nodes n ON n.id = fts.rowid"
            kind = f"AND n.kind IN ({','.join('?' * len(kl))})"
            params += kl
        params.append(limit)
        try:
            return [(r[0], -r[1]) for r in self.db.execute(q.format(join=join, kind=kind), params)]
        except sqlite3.OperationalError:
            return []

    # ---------------------------------------------------------------- vectors
    def put_vectors(self, rows: Iterable[tuple[int, bytes]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO vectors(node_id, vec) VALUES(?,?)", rows)

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, Any]:
        d = self.db
        return {
            "nodes": d.execute("SELECT count(*) FROM nodes").fetchone()[0],
            "edges": d.execute("SELECT count(*) FROM edges").fetchone()[0],
            "artifacts": d.execute("SELECT count(*) FROM artifacts").fetchone()[0],
            "unresolved_refs": int(self.meta_get("unresolved_refs", "0") or 0),
            "degraded_files": d.execute("SELECT count(*) FROM nodes WHERE kind='module' AND props LIKE '%\"degraded\"%'").fetchone()[0],
            "nodes_by_kind": dict(d.execute("SELECT kind, count(*) FROM nodes GROUP BY kind ORDER BY 2 DESC").fetchall()),
            "edges_by_type": dict(d.execute("SELECT type, count(*) FROM edges GROUP BY type ORDER BY 2 DESC").fetchall()),
            "edges_by_origin": dict(d.execute("SELECT origin, count(*) FROM edges GROUP BY origin").fetchall()),
            "sources": [s["name"] for s in self.sources()],
            "graph_version": self.graph_version,
        }
