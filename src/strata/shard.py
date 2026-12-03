"""Sharded indexing for large trees.

On a big tree the single writer is half the time of the artifact pass. Sharding
splits the files to parse into runs of neighbouring folders; each run is parsed *and
written* by its own process into its own staging database, so packing,
compression and tokenising run in parallel. The main process then copies each
staging database into the graph with a few ``INSERT ... SELECT`` statements
(run by SQLite in C, not row by row in Python) and deletes it.

The result is the same graph as an unsharded run: the same nodes, edges, text
and references, so every query, the resolver and the linker work unchanged.
Edges between files of different groups are kept as references and bound by
the resolver, which runs over the whole graph exactly as before.
"""
from __future__ import annotations

import os
import posixpath
from typing import Any, Callable

SHARD_MIN_FILES = 200  # "auto" shards when at least this many files need parsing (measured: no cost at 230 files)
DEFAULT_SHARD_FILES = 2000  # most files in one shard; fewer, so every worker gets about two shards


def plan(paths: list[str], max_files: int = DEFAULT_SHARD_FILES) -> list[list[str]]:
    """Cut ``paths`` (in the order the indexer lists them) into consecutive runs of at most
    ``max_files``, preferring to cut where the folder changes.

    The listing comes folder by folder, so a run is a folder or a few neighbouring
    ones. Runs are consecutive so that, copied back in order, nodes get the row ids a
    single writer would have given them, and the graph is identical to an unsharded
    one, down to which of two equal candidates the resolver picks."""
    max_files = max(1, int(max_files))
    soft = max(1, max_files // 2)
    groups: list[list[str]] = []
    run: list[str] = []
    for p in paths:
        if run and (len(run) >= max_files or
                    (len(run) >= soft and posixpath.dirname(p) != posixpath.dirname(run[-1]))):  # fmt: skip
            groups.append(run)
            run = []
        run.append(p)
    if run:
        groups.append(run)
    return groups


def stage(job: tuple) -> dict[str, Any]:
    """Worker: parse one group of files and write them to a staging database."""
    from .pipeline import _work
    from .store import Store

    import time

    t0 = time.time()
    stage_path, name, root, tasks = job
    st = Store(stage_path, staging=True)
    sid = st.upsert_source(name, "", "stage", root)
    out: dict[str, Any] = {"path": stage_path, "unchanged": [], "written": [], "errors": [], "degraded": []}
    batch = 200
    for i in range(0, len(tasks), batch):
        with st.tx():
            for task in tasks[i : i + batch]:
                relpath, sha, ex = _work(task)
                size, mt = task[6], task[7]
                if ex is None:
                    out["unchanged"].append((relpath, mt))
                    continue
                if ex.error:
                    out["errors"].append((relpath, ex.error))
                if ex.degraded:
                    out["degraded"].append((relpath, ex.extractor, ex.degraded))
                st.write_extraction(sid, relpath, sha, size, mt, ex)
                out["written"].append((relpath, ex.nodes[0].uid if ex.nodes else None))
    st.close()
    out["seconds"] = time.time() - t0
    return out


def merge(hub, source_id: int, stage_path: str, contains: Callable[[str], str | None]) -> int:
    """Copy one staging database into ``hub`` (a :class:`strata.store.Store`) and
    delete it. ``contains(relpath)`` gives the uid of the folder that holds a file.
    Returns the number of files copied."""
    from .model import E, NodeRec
    from .store import _NODE_COLS

    d = hub.db
    d.execute("ATTACH DATABASE ? AS st", (stage_path,))
    try:
        with hub.tx():
            written = d.execute("SELECT count(*) FROM st.artifacts").fetchone()[0]
            for (aid,) in d.execute("SELECT id FROM artifacts WHERE source_id=? AND path IN (SELECT path FROM st.artifacts)",
                                    (source_id,)).fetchall():  # fmt: skip
                hub.delete_artifact(aid)
            aoff = d.execute("SELECT coalesce(max(id), 0) FROM artifacts").fetchone()[0]
            noff = max(hub._next_node_id, (d.execute("SELECT coalesce(max(id), 0) FROM nodes").fetchone()[0] or 0) + 1) - 1
            d.execute("INSERT INTO artifacts(id, source_id, path, sha, size, mtime_ns, extractor, indexed_at, error) "
                      "SELECT id + ?, ?, path, sha, size, mtime_ns, extractor, indexed_at, error FROM st.artifacts",
                      (aoff, source_id))  # fmt: skip
            # nodes owned by a file keep their order, so a uid seen twice keeps its first copy, as in one writer
            d.execute(f"INSERT OR IGNORE INTO nodes({_NODE_COLS}) SELECT id + ?, uid, kind, name, qname, ?, artifact_id + ?, "
                      "path, start_line, end_line, lang, props FROM st.nodes WHERE artifact_id IS NOT NULL ORDER BY id",
                      (noff, source_id, aoff))  # fmt: skip
            hub._next_node_id = (d.execute("SELECT coalesce(max(id), 0) FROM nodes").fetchone()[0] or 0) + 1
            d.execute("DROP TABLE IF EXISTS temp.shard_map")
            d.execute("CREATE TEMP TABLE shard_map(s INTEGER PRIMARY KEY, h INTEGER NOT NULL)")
            d.execute("INSERT INTO temp.shard_map SELECT s.id, n.id FROM st.nodes s JOIN main.nodes n ON n.uid = s.uid")
            # shared nodes (externals, packages): merge what the shard learned about the ones the graph has ...
            import json

            for h, props in d.execute("SELECT m.h, s.props FROM st.nodes s JOIN temp.shard_map m ON m.s = s.id "
                                      "WHERE s.artifact_id IS NULL AND s.props IS NOT NULL").fetchall():  # fmt: skip
                hub.merge_props(h, json.loads(props))
            # ... and add the ones it does not have yet
            missing = d.execute("SELECT id, uid, kind, name, qname, path, start_line, end_line, lang, props FROM st.nodes "
                                "WHERE id NOT IN (SELECT s FROM temp.shard_map)").fetchall()  # fmt: skip
            if missing:
                recs = [NodeRec(r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], json.loads(r[9]) if r[9] else {}, shared=True)
                        for r in missing]  # fmt: skip
                ids = hub.ensure_nodes(recs)
                d.executemany("INSERT OR REPLACE INTO temp.shard_map(s, h) VALUES(?,?)",
                              [(r[0], ids[r[1]]) for r in missing if r[1] in ids])  # fmt: skip
            # text and the full-text index of the nodes that were copied (not of a uid that lost to an older copy)
            # (shared nodes added above already got theirs from ensure_nodes)
            owned = "JOIN st.nodes n ON n.id = m.s AND n.artifact_id IS NOT NULL"
            d.execute("INSERT OR REPLACE INTO texts(node_id, data) SELECT t.node_id + ?, t.data FROM st.texts t "
                      f"JOIN temp.shard_map m ON m.s = t.node_id AND m.h = t.node_id + ? {owned}", (noff, noff))  # fmt: skip
            d.execute("INSERT INTO fts(rowid, name, qname, tokens, signature, doc, body) SELECT f.rowid + ?, f.name, "
                      "f.qname, f.tokens, f.signature, f.doc, f.body FROM st.stage_fts f "
                      f"JOIN temp.shard_map m ON m.s = f.rowid AND m.h = f.rowid + ? {owned}", (noff, noff))  # fmt: skip
            d.execute("INSERT INTO edges(src, dst, type, confidence, origin, artifact_id, line, count, props) "
                      "SELECT a.h, b.h, e.type, e.confidence, e.origin, e.artifact_id + ?, e.line, e.count, e.props "
                      "FROM st.edges e JOIN temp.shard_map a ON a.s = e.src JOIN temp.shard_map b ON b.s = e.dst "
                      "WHERE 1 ON CONFLICT(src, dst, type) DO UPDATE SET count=count+excluded.count, "
                      "confidence=max(confidence, excluded.confidence), line=coalesce(line, excluded.line)",
                      (aoff,))  # fmt: skip
            d.execute("INSERT OR REPLACE INTO refpacks(artifact_id, n, types, data) "
                      "SELECT artifact_id + ?, n, types, data FROM st.refpacks", (aoff,))  # fmt: skip
            # each file hangs under its folder (the folder nodes live in the graph, not in the shard)
            rows = []
            for path, first_uid in d.execute("SELECT a.path, (SELECT uid FROM st.nodes n WHERE n.artifact_id = a.id "
                                             "ORDER BY n.id LIMIT 1) FROM st.artifacts a").fetchall():  # fmt: skip
                parent = contains(path)
                if first_uid is None or parent is None:
                    continue
                s, t = hub.id_of(parent), hub.id_of(first_uid)
                if s is not None and t is not None:
                    aid = d.execute("SELECT id FROM artifacts WHERE source_id=? AND path=?", (source_id, path)).fetchone()
                    rows.append((s, t, E.CONTAINS, 1.0, "extracted", aid[0] if aid else None, None, 1, None))
            hub.add_edges(rows)
            d.execute("DROP TABLE temp.shard_map")
            hub._next_node_id = (d.execute("SELECT coalesce(max(id), 0) FROM nodes").fetchone()[0] or 0) + 1
            hub._uid_cache.clear()
    finally:
        d.execute("DETACH DATABASE st")
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            os.remove(stage_path + suffix)
        except OSError:
            pass
    return written


def folder_of(name: str, root_uid: str) -> Callable[[str], str]:
    """The uid of the folder node that contains ``relpath`` (as the indexer names folders)."""

    def f(relpath: str) -> str:
        d = posixpath.dirname(relpath.rstrip("/"))
        return f"{name}:{d}/" if d else root_uid

    return f
