"""Indexing pipeline.

``Indexer.index(uri)`` accepts:

* a local directory or single file
* any git remote (``https://host/org/repo(.git)``, ``git@host:org/repo.git``)
* an object-store / remote filesystem URL understood by fsspec
  (``s3://``, ``gs://``, ``abfs://``, ``hdfs://``, ``memory://`` ...)
* a database URL understood by SQLAlchemy (``postgresql://``, ``mysql://``,
  ``snowflake://``, ``sqlite:///file.db`` ...)

Indexing is incremental: an artifact is re-extracted only when its content
hash changes, and vanished artifacts are removed. Parsing fans out over a
process pool; the single writer keeps SQLite simple and fast. After the
artifact pass, three global passes run: symbol resolution, cross-domain
linking, and embedding.
"""
from __future__ import annotations

import fnmatch
import hashlib
import multiprocessing as mp
import os
import posixpath
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any, Callable, Iterable

from . import extract as extractors
from . import gitsrc
from .extract.base import FileCtx
from .extract.lake import LAKE_EXTRACTORS, detect_tables
from .model import E, EdgeRec, Extraction, K, NodeRec
from .shard import DEFAULT_SHARD_FILES, SHARD_MIN_FILES, folder_of
from .shard import merge as shard_merge
from .shard import plan as shard_plan
from .shard import stage as shard_stage
from .store import Store

IGNORE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox", ".nox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", "target", ".idea", ".vscode", ".next", ".nuxt",
    "site-packages", ".strata", ".gradle", "coverage", ".cache", "bower_components", ".eggs", ".terraform",
    "htmlcov", ".ipynb_checkpoints", "Pods", "DerivedData", ".dart_tool",
}  # fmt: skip
DB_SCHEMES = {
    "postgresql", "postgres", "mysql", "mariadb", "mssql", "oracle", "sqlite", "snowflake", "bigquery",
    "redshift", "duckdb", "trino", "presto", "databricks", "clickhouse", "db2", "teradata", "hive", "awsathena",
    "cockroachdb",
}  # fmt: skip
FS_SCHEMES = {"s3", "s3a", "gs", "gcs", "abfs", "abfss", "az", "adl", "hdfs", "webhdfs", "memory", "ftp", "sftp",
              "oss", "r2", "smb"}  # fmt: skip
#: Bump when extractor output changes so existing graphs re-extract on the next run.
EXTRACT_VERSION = "11"
HASH_LIMIT = 64 * 1024 * 1024
MAX_TEXT_BYTES = 5 * 1024 * 1024
_TEXT_KEYS = {"python", "treesitter", "markdown", "rst", "text", "html", "notebook", "sql", "config", "manifest"}


def _scheme(uri: str) -> str | None:
    m = re.match(r"^([a-z][a-z0-9+.\-]*)://", uri)
    return m.group(1).split("+", 1)[0] if m else None


def _pool_context():
    """``spawn`` is safe when the parent already runs threads (Arrow, BLAS, an
    agent host). It re-imports ``__main__`` though, which is impossible for a
    script piped on stdin or typed into a REPL - fall back to ``fork`` there."""
    main = sys.modules.get("__main__")
    main_file = getattr(main, "__file__", None)
    spawn_ok = main_file is None or os.path.exists(main_file)
    if sys.platform == "win32" or (spawn_ok and not hasattr(sys, "ps1")):
        return mp.get_context("spawn")
    return mp.get_context("fork")


def _work(task: tuple) -> tuple[str, str | None, Extraction | None]:
    """Worker: hash, short-circuit if unchanged, otherwise extract."""
    key, source, root, relpath, options, old_sha, size, mtime = task
    ctx = FileCtx(source, root, relpath, options)
    sha: str | None
    try:
        if size is not None and size <= HASH_LIMIT and not ctx.is_remote:
            sha = hashlib.sha1(ctx.read_bytes()).hexdigest()
        else:
            sha = f"sig:{size}:{mtime}"
    except OSError as exc:
        ex = Extraction(extractor=key, error=f"read failed: {exc}")
        return relpath, None, ex
    if sha == old_sha:
        return relpath, sha, None
    if key in _TEXT_KEYS and size is not None and size > MAX_TEXT_BYTES:
        ex = Extraction(extractor=key)
        ex.node(ctx.uid, K.FILE, ctx.name, relpath, relpath, None, None, None, {"skipped": "too large", "size": size})
        return relpath, sha, ex
    return relpath, sha, extractors.run(key, ctx)


class Indexer:
    def __init__(self, store: Store, workers: int | None = None, cache_dir: str | None = None,
                 options: dict[str, Any] | None = None, log: Callable[[str], None] | None = None):  # fmt: skip
        self.store = store
        self.workers = workers if workers is not None else max(1, min(8, (os.cpu_count() or 2)))
        self.cache_dir = cache_dir or os.environ.get("STRATA_CACHE") or str(Path.home() / ".cache" / "strata" / "repos")
        self.options = options or {}
        self.log = log or (lambda _m: None)
        self.dirty = False
        if store.meta_get("extract_version") != EXTRACT_VERSION:
            # extractors changed since this graph was built: re-examine every artifact once
            store.db.execute("UPDATE artifacts SET sha=NULL, mtime_ns=NULL")
            store.meta_set("extract_version", EXTRACT_VERSION)

    # ----------------------------------------------------------------- entry
    def index(self, uri: str, name: str | None = None, history: bool = True, max_commits: int = 2000,
              ref: str | None = None, depth: int | None = None, include: Iterable[str] | None = None,
              exclude: Iterable[str] | None = None, gitignore: bool = True, finalize: bool = True,
              scip: str | None = None) -> dict[str, Any]:  # fmt: skip
        """``scip``: path to a SCIP index for this source (``index.scip`` in the
        source root is picked up automatically)."""
        t0 = time.time()
        scheme = _scheme(uri)
        if scheme in DB_SCHEMES:
            rep = self._index_database(uri, name)
        elif scheme in FS_SCHEMES:
            rep = self._index_tree(uri, name or uri.rstrip("/").rsplit("/", 1)[-1], "lake", uri, remote=True,
                                   include=include, exclude=exclude)  # fmt: skip
        elif gitsrc.is_git_url(uri) and not os.path.isdir(uri):
            self.log(f"cloning {uri}")
            root = gitsrc.clone_or_update(uri, self.cache_dir, ref=ref, depth=depth)
            rep = self._index_tree(root, name or gitsrc.repo_name(uri), "git", uri, history=history,
                                   max_commits=max_commits, include=include, exclude=exclude, gitignore=gitignore)  # fmt: skip
        else:
            path = os.path.abspath(os.path.expanduser(uri))
            if not os.path.exists(path):
                raise FileNotFoundError(f"nothing to index at {uri!r}")
            if os.path.isfile(path):
                rep = self._index_tree(os.path.dirname(path), name or Path(path).stem, "file", path,
                                       only=[os.path.basename(path)])  # fmt: skip
            else:
                kind = "git" if gitsrc.is_repo(path) else "dir"
                rep = self._index_tree(path, name or os.path.basename(path.rstrip("/")) or "root", kind, path,
                                       history=history, max_commits=max_commits, include=include, exclude=exclude,
                                       gitignore=gitignore)  # fmt: skip
        self._load_scip(rep, scip)
        if rep["indexed"] or rep["removed"] or rep.get("history") or rep.get("scip"):
            self.dirty = True
        if finalize:
            rep["finalize"] = self.finalize()
        rep["seconds"] = round(time.time() - t0, 2)
        return rep

    def _load_scip(self, rep: dict[str, Any], scip_path: str | None) -> None:
        from . import scip as scip_mod

        row = self.store.db.execute("SELECT id, root FROM sources WHERE name=?", (rep["source"],)).fetchone()
        if not row:
            return
        sid, root = row
        if scip_path is None and root and os.path.isfile(os.path.join(root, "index.scip")):
            scip_path = os.path.join(root, "index.scip")
        if scip_path is None:
            return
        if not os.path.isfile(scip_path):
            raise FileNotFoundError(f"SCIP index not found: {scip_path}")
        with open(scip_path, "rb") as f:
            sha = hashlib.sha1(f.read()).hexdigest()
        key = f"scip:{sid}"
        if self.store.meta_get(key) == sha:
            return
        info = scip_mod.load(self.store, sid, scip_path, root=root if root and os.path.isdir(root) else None)
        self.store.meta_set(key, sha)
        rep["scip"] = {k: v for k, v in info.items() if k != "sha"}
        self.log(f"  SCIP: {info['references']} references, {info['definitions']} definitions")

    # ------------------------------------------------------------- listing
    def _list_local(self, root: str, gitignore: bool, only: list[str] | None) -> list[tuple[str, int, int]]:
        if only:
            paths = only
        else:
            paths = gitsrc.ls_files(root) if gitignore else None
            if paths is None:
                paths = []
                for d, dirs, files in os.walk(root):
                    dirs[:] = [x for x in dirs if x not in IGNORE_DIRS]
                    rel = os.path.relpath(d, root)
                    for f in files:
                        paths.append(f if rel == "." else f"{rel}/{f}".replace(os.sep, "/"))
        out = []
        for p in paths:
            if any(part in IGNORE_DIRS for part in p.split("/")[:-1]):
                continue
            try:
                st = os.stat(os.path.join(root, p))
            except OSError:
                continue
            if not os.path.isfile(os.path.join(root, p)):
                continue
            out.append((p, st.st_size, st.st_mtime_ns))
        return out

    def _list_remote(self, uri: str) -> list[tuple[str, int, int]]:
        import fsspec

        fs, base = fsspec.core.url_to_fs(uri)
        base = base.rstrip("/")
        out = []
        for path, info in fs.find(base, detail=True).items():
            rel = path[len(base) :].lstrip("/") if path.startswith(base) else path
            if not rel or info.get("type") == "directory":
                continue
            mt = info.get("mtime") or info.get("LastModified") or info.get("last_modified") or info.get("created") or 0
            if hasattr(mt, "timestamp"):
                mt = mt.timestamp()
            try:
                mt = int(float(mt) * 1e9)
            except (TypeError, ValueError):
                mt = 0
            out.append((rel, int(info.get("size") or 0), mt))
        return out

    # ----------------------------------------------------------------- tree
    def _index_tree(self, root: str, name: str, kind: str, uri: str, history: bool = False, max_commits: int = 2000,
                    include: Iterable[str] | None = None, exclude: Iterable[str] | None = None, gitignore: bool = True,
                    remote: bool = False, only: list[str] | None = None) -> dict[str, Any]:  # fmt: skip
        s = self.store
        name = re.sub(r"[^\w.\-]+", "_", name)
        sid = s.upsert_source(name, uri if not remote else re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", uri), kind, root)
        listing = self._list_remote(uri) if remote else self._list_local(root, gitignore, only)
        inc, exc = list(include or ()), list(exclude or ())
        if inc:
            listing = [f for f in listing if any(fnmatch.fnmatch(f[0], g) for g in inc)]
        if exc:
            listing = [f for f in listing if not any(fnmatch.fnmatch(f[0], g) for g in exc)]
        tables = detect_tables([p for p, _, _ in listing])
        table_files: dict[str, list[tuple[str, int, int]]] = {r: [] for r in tables}
        plain: list[tuple[str, int, int, str]] = []
        roots = sorted(tables, key=len, reverse=True)
        for p, size, mt in listing:
            r = next((r for r in roots if r == "" or p.startswith(r + "/")), None)
            if r is not None:
                table_files[r].append((p, size, mt))
                continue
            key = extractors.pick(p)
            if key is not None:
                plain.append((p, size, mt, key))
        existing = s.artifacts(sid)
        seen: set[str] = set()
        rep = {"source": name, "files": len(plain), "lake_tables": len(tables), "indexed": 0, "unchanged": 0,
               "removed": 0, "errors": 0, "degraded": 0}  # fmt: skip
        told: set[str] = set()
        # structural nodes
        root_uid = f"{name}:."
        table_dirs = {r for r in tables if r}
        dirs: set[str] = set()
        for p in [x[0] for x in plain] + [r for r in tables if r]:
            d = posixpath.dirname(p)
            while d and d not in dirs:
                dirs.add(d)
                d = posixpath.dirname(d)
        dirs -= table_dirs
        with s.tx():
            recs = [NodeRec(root_uid, K.REPO if kind == "git" else K.DIR, name, name, "", props={"uri": uri if not remote else name, "source_kind": kind})]
            recs += [NodeRec(f"{name}:{d}/", K.DIR, d.rsplit("/", 1)[-1], d, d) for d in sorted(dirs)]
            ids = s.ensure_nodes(recs, source_id=sid)
            s.db.execute("DELETE FROM edges WHERE type='CONTAINS' AND artifact_id IS NULL AND origin='extracted' "
                         "AND src IN (SELECT id FROM nodes WHERE source_id=? AND kind IN ('dir','repo'))", (sid,))  # fmt: skip
            s.add_edges((ids[f"{name}:{posixpath.dirname(d)}/"] if posixpath.dirname(d) else ids[root_uid],
                         ids[f"{name}:{d}/"], E.CONTAINS, 1.0, "extracted", None, None, 1, None) for d in sorted(dirs))  # fmt: skip
            stale = s.db.execute("SELECT id, uid FROM nodes WHERE source_id=? AND kind='dir' AND artifact_id IS NULL",
                                 (sid,)).fetchall()  # fmt: skip
            keep = {f"{name}:{d}/" for d in dirs}
            for nid, uid in stale:
                if uid not in keep:
                    s._delete_nodes_where("id=?", (nid,))

        def parent_uid(p: str) -> str:
            d = posixpath.dirname(p.rstrip("/"))
            return f"{name}:{d}/" if d else root_uid

        def store_result(relpath: str, sha: str | None, size: int, mt: int, ex: Extraction | None) -> None:
            if ex is None:
                rep["unchanged"] += 1
                old = existing.get(relpath)
                if old and old[3] != mt:
                    s.touch_artifact(old[0], mt)
                return
            if ex.nodes:
                ex.edges.append(EdgeRec(parent_uid(relpath), ex.nodes[0].uid, E.CONTAINS))
            if ex.error:
                rep["errors"] += 1
                self.log(f"  ! {relpath}: {ex.error[:160]}")
            if ex.degraded:
                rep["degraded"] += 1
                lang = ex.extractor.split(":", 1)[-1]
                rep.setdefault("degraded_by", {})[lang] = rep.get("degraded_by", {}).get(lang, 0) + 1
                if ex.degraded not in told:
                    told.add(ex.degraded)
                    self.log(f"  ! WARNING: {ex.degraded}")
            s.write_extraction(sid, relpath, sha, size, mt, ex)
            rep["indexed"] += 1

        # ---- plain files
        tasks = []
        sizes: dict[str, tuple[int, int]] = {}
        for p, size, mt, key in plain:
            seen.add(p)
            old = existing.get(p)
            if old and old[2] == size and old[3] == mt and old[1]:
                rep["unchanged"] += 1
                continue
            sizes[p] = (size, mt)
            tasks.append((key, name, root, p, self.options, old[1] if old else None, size, mt))
        self.log(f"{name}: {len(plain)} files, {len(tasks)} to examine, {len(tables)} lake tables")
        mode = str(self.options.get("shard") or "auto")
        if tasks and not remote and self.workers > 1 and (mode == "on" or (mode == "auto" and len(tasks) >= SHARD_MIN_FILES)):
            self._index_sharded(tasks, sid, name, root, root_uid, rep, told)
            tasks = []
        if tasks:
            use_pool = self.workers > 1 and len(tasks) >= 24 and not remote
            done: set[str] = set()

            def tracked(results):
                for item in results:
                    done.add(item[0])
                    yield item

            if use_pool:
                try:
                    with ProcessPoolExecutor(max_workers=self.workers, mp_context=_pool_context()) as pool:
                        chunk = max(1, min(32, len(tasks) // (self.workers * 4) or 1))
                        self._drain(tracked(pool.map(_work, tasks, chunksize=chunk)), sizes, store_result)
                except BrokenProcessPool:  # e.g. host kills children: finish in-process rather than fail
                    self.log("  ! worker pool failed; continuing in-process")
                    self._drain(map(_work, [t for t in tasks if t[3] not in done]), sizes, store_result)
            else:
                self._drain(map(_work, tasks), sizes, store_result)
        # ---- lake tables (one artifact per table directory)
        for r, fmt in tables.items():
            rel = (r or ".") + "/"
            seen.add(rel)
            files = table_files[r]
            sig = hashlib.sha1(repr(sorted(files)[:50000]).encode()).hexdigest()
            old = existing.get(rel)
            if old and old[1] == sig:
                rep["unchanged"] += 1
                continue
            ctx = FileCtx(name, root, rel, self.options)
            try:
                ex = LAKE_EXTRACTORS[fmt](ctx, files)
            except Exception as exc_:
                ex = Extraction(extractor=fmt, error=f"{type(exc_).__name__}: {exc_}")
                ex.node(ctx.uid, K.DATASOURCE, r or name, r or name, rel, props={"format": fmt, "extract_error": True})
            store_result(rel, sig, sum(f[1] for f in files), max((f[2] for f in files), default=0), ex)
        # ---- removals
        for p, (aid, *_rest) in existing.items():
            if p not in seen and not p.startswith("@") and not only:
                s.delete_artifact(aid)
                rep["removed"] += 1
        # ---- history
        if history and not remote and gitsrc.is_repo(root):
            head = gitsrc.head(root)
            sig = f"{head}:{max_commits}"
            old = existing.get("@history")
            if head and (not old or old[1] != sig or rep["indexed"] or rep["removed"]):
                hx = gitsrc.history(root, name, {p for p, *_ in plain}, max_commits)
                s.write_extraction(sid, "@history", sig, None, None, hx)
                rep["history"] = sum(1 for n in hx.nodes if n.kind == K.COMMIT)
                if hx.error:
                    self.log(f"  ! history: {hx.error[:160]}")
        return rep

    def _index_sharded(self, tasks: list[tuple], sid: int, name: str, root: str, root_uid: str,
                       rep: dict[str, Any], told: set[str]) -> None:  # fmt: skip
        """Parse and write folder groups in parallel, one staging database each, then copy them in."""
        import tempfile
        from concurrent.futures import as_completed

        s = self.store
        by_path = {t[3]: t for t in tasks}
        cap = int(self.options.get("shard_files") or DEFAULT_SHARD_FILES)
        size = max(1, min(cap, -(-len(tasks) // (self.workers * 2))))  # about two shards per worker, so none idles
        groups = shard_plan([t[3] for t in tasks], size)
        base = os.path.dirname(os.path.abspath(s.path)) if s.path != ":memory:" else None
        tmp = tempfile.mkdtemp(prefix="strata-shards-", dir=base)
        jobs = [(os.path.join(tmp, f"{i:04d}.db"), name, root, [by_path[p] for p in g]) for i, g in enumerate(groups)]
        self.log(f"  {len(groups)} shards of up to {max(len(g) for g in groups)} files, {min(self.workers, len(jobs))} at a time")
        contains = folder_of(name, root_uid)
        t0, n = time.time(), 0
        spent = {"parse": 0.0, "merge": 0.0}

        def take(out: dict[str, Any]) -> None:
            nonlocal n
            for relpath, mt in out["unchanged"]:
                rep["unchanged"] += 1
                old = s.db.execute("SELECT id, mtime_ns FROM artifacts WHERE source_id=? AND path=?", (sid, relpath)).fetchone()
                if old and old[1] != mt:
                    s.touch_artifact(old[0], mt)
            for relpath, err in out["errors"]:
                rep["errors"] += 1
                self.log(f"  ! {relpath}: {err[:160]}")
            for _relpath, extractor, why in out["degraded"]:
                rep["degraded"] += 1
                lang = extractor.split(":", 1)[-1]
                rep.setdefault("degraded_by", {})[lang] = rep.get("degraded_by", {}).get(lang, 0) + 1
                if why not in told:
                    told.add(why)
                    self.log(f"  ! WARNING: {why}")
            tm = time.time()
            rep["indexed"] += shard_merge(s, sid, out["path"], contains)
            spent["merge"] += time.time() - tm
            spent["parse"] += out.get("seconds", 0.0)
            n += len(out["written"]) + len(out["unchanged"])
            self.log(f"  {n} files  ({n / max(time.time() - t0, 1e-6):.0f}/s)")

        # shards are copied in plan order (a finished one waits for those before it): row ids then follow the
        # listing order exactly as with one writer
        done: set[str] = set()
        ready: dict[str, dict[str, Any]] = {}
        nxt = 0

        def flush() -> None:
            nonlocal nxt
            while nxt < len(jobs) and jobs[nxt][0] in ready:
                take(ready.pop(jobs[nxt][0]))
                done.add(jobs[nxt][0])
                nxt += 1

        try:
            with ProcessPoolExecutor(max_workers=min(self.workers, len(jobs)), mp_context=_pool_context()) as pool:
                for fut in as_completed([pool.submit(shard_stage, j) for j in jobs]):
                    out = fut.result()
                    ready[out["path"]] = out
                    flush()
        except BrokenProcessPool:
            self.log("  ! shard pool failed; continuing in-process")
            for j in jobs[nxt:]:
                if j[0] not in done:
                    ready[j[0]] = ready.get(j[0]) or shard_stage(j)
                    flush()
        finally:
            for f in os.listdir(tmp):
                try:
                    os.remove(os.path.join(tmp, f))
                except OSError:
                    pass
            try:
                os.rmdir(tmp)
            except OSError:
                pass
        rep["shards"] = len(groups)
        wall = time.time() - t0
        rep["shard_seconds"] = {"wall": round(wall, 2), "parse_total": round(spent["parse"], 2), "merge": round(spent["merge"], 2)}
        # merging runs in this process while later shards parse: on many cores it is the part that does not shrink
        self.log(f"  sharded pass {wall:.1f}s: parsing {spent['parse']:.1f}s summed over the shard processes, "
                 f"merging {spent['merge']:.1f}s in this one")

    def _drain(self, results, sizes, store_result) -> None:
        batch = []
        n, t0 = 0, time.time()
        for item in results:
            batch.append(item)
            if len(batch) >= 200:
                with self.store.tx():
                    for relpath, sha, ex in batch:
                        store_result(relpath, sha, *sizes[relpath], ex)
                n += len(batch)
                batch = []
                if n % 1000 == 0:
                    self.log(f"  {n} files  ({n / max(time.time() - t0, 1e-6):.0f}/s)")
        if batch:
            with self.store.tx():
                for relpath, sha, ex in batch:
                    store_result(relpath, sha, *sizes[relpath], ex)

    # ------------------------------------------------------------- database
    def _index_database(self, url: str, name: str | None) -> dict[str, Any]:
        from .extract.data import extract_database, mask_url

        name = re.sub(r"[^\w.\-]+", "_", name or url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] or "database")
        sid = self.store.upsert_source(name, mask_url(url), "database", "")
        ex = extract_database(url, name, self.options)
        sig = hashlib.sha1(repr([(n.uid, n.signature) for n in ex.nodes]).encode()).hexdigest()
        old = self.store.artifacts(sid).get("@database")
        if old and old[1] == sig:
            return {"source": name, "files": 0, "indexed": 0, "unchanged": 1, "removed": 0, "errors": 0}
        self.store.write_extraction(sid, "@database", sig, None, None, ex)
        return {"source": name, "files": 0, "indexed": 1, "unchanged": 0, "removed": 0,
                "errors": 1 if ex.error else 0, "tables": sum(1 for n in ex.nodes if n.kind == K.TABLE)}  # fmt: skip

    # ------------------------------------------------------------- finalize
    def finalize(self, force: bool = False) -> dict[str, Any]:
        """Global passes. Skipped when nothing changed since the last run."""
        if not (self.dirty or force):
            return {"skipped": "no changes"}
        from .embed import embed_missing
        from .link import Linker
        from .resolve import Resolver

        out: dict[str, Any] = {}
        t = time.time()
        out["resolve"] = Resolver(self.store).run()
        self.log(f"resolved {out['resolve'].get('resolved', 0)} refs in {time.time() - t:.1f}s")
        t = time.time()
        out["link"] = Linker(self.store).run()
        self.log(f"linked in {time.time() - t:.1f}s")
        # Vectors only for a real embedder (or a graph that already has them): the built-in hashing embedder was
        # measured to add nothing over BM25, and its vectors were a tenth of the database.
        spec = self.options.get("embedder") or self.store.meta_get("embedder")
        if spec and not self.options.get("no_vectors"):
            t = time.time()
            out["vectors"] = embed_missing(self.store, None if str(spec).startswith("hash") else spec)
            self.log(f"embedded {out['vectors']} nodes in {time.time() - t:.1f}s")
        self.store.bump_version()
        self.dirty = False
        return out
