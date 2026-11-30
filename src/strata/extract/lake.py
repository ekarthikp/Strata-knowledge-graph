"""Data-lake table formats: Delta Lake, Apache Iceberg, Hudi and
Hive-partitioned Parquet directories.

A lake table is thousands of files that mean *one* thing, so the indexer treats
the table directory as a single artifact. Only metadata is read: the Delta
transaction log, Iceberg ``metadata.json``, and Parquet footers. No data pages
are scanned, which keeps indexing a multi-terabyte table to a few small reads.

The same code runs on local disks and on object stores through fsspec
(``s3://``, ``gs://``, ``abfs://`` ...).
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from ..model import Extraction, K
from .base import FileCtx
from .data import _KEYISH, add_table, arrow_columns, infer_type

_PART = re.compile(r"^[A-Za-z_][\w.\-]*=[^/]*$")
_SPARK_PART = re.compile(r"^part-\d+.*\.parquet$")
_ICEBERG_META = re.compile(r"(?:^|/)metadata/(?:v(\d+)|(\d+)-[0-9a-f\-]+)\.metadata\.json$")
_DATA_EXT = (".parquet", ".orc", ".avro")


def detect_tables(paths: list[str]) -> dict[str, str]:
    """Map table root directory ('' = source root) -> format."""
    roots: dict[str, str] = {}
    prio = {"delta": 0, "iceberg": 1, "hudi": 2, "parquet_dataset": 3}

    def put(root: str, kind: str) -> None:
        cur = roots.get(root)
        if cur is None or prio[kind] < prio[cur]:
            roots[root] = kind

    for p in paths:
        parts = p.split("/")
        if "_delta_log" in parts[:-1]:
            put("/".join(parts[: parts.index("_delta_log")]), "delta")
            continue
        if ".hoodie" in parts[:-1]:
            put("/".join(parts[: parts.index(".hoodie")]), "hudi")
            continue
        m = _ICEBERG_META.search(p)
        if m:
            put(p[: m.start()].rstrip("/"), "iceberg")
            continue
        if p.endswith(_DATA_EXT):
            idx = next((i for i, c in enumerate(parts[:-1]) if _PART.match(c)), None)
            if idx is not None:
                put("/".join(parts[:idx]), "parquet_dataset")
            elif _SPARK_PART.match(parts[-1]) and len(parts) > 1:
                put("/".join(parts[:-1]), "parquet_dataset")
    # a table nested inside another table root belongs to the outer one
    out: dict[str, str] = {}
    for root in sorted(roots, key=len):
        if not any(root == o or (o == "" and root) or root.startswith(o + "/") for o in out):
            out[root] = roots[root]
    return out


def _name(ctx: FileCtx) -> str:
    rel = ctx.relpath.rstrip("/")
    if rel in ("", "."):
        return ctx.root.rstrip("/").rsplit("/", 1)[-1] or ctx.source
    return rel.rsplit("/", 1)[-1]


def _rel(ctx: FileCtx, path: str) -> str:
    base = ctx.relpath.rstrip("/")
    return path[len(base) + 1 :] if base not in ("", ".") and path.startswith(base + "/") else path


def _root_node(ctx: FileCtx, ex: Extraction, fmt: str) -> None:
    ex.node(ctx.uid, K.DATASOURCE, _name(ctx), ctx.relpath.rstrip("/") or _name(ctx), ctx.relpath, None, None, fmt,
            {"format": fmt, "lake_table": True})  # fmt: skip


def _type_str(t: Any) -> str:
    if isinstance(t, dict):
        k = t.get("type", "struct")
        if k == "array" or k == "list":
            return f"array<{_type_str(t.get('elementType') or t.get('element'))}>"
        if k == "map":
            return f"map<{_type_str(t.get('keyType') or t.get('key'))},{_type_str(t.get('valueType') or t.get('value'))}>"
        return "struct"
    return str(t)


def _partition_values(files: list[tuple[str, int, int]], ctx: FileCtx) -> dict[str, list[str]]:
    vals: dict[str, dict[str, None]] = {}
    for path, _, _ in files:
        for comp in _rel(ctx, path).split("/")[:-1]:
            if _PART.match(comp):
                k, v = comp.split("=", 1)
                d = vals.setdefault(k, {})
                if len(d) < 50:
                    d.setdefault(v)
    return {k: list(v) for k, v in vals.items()}


def extract_delta(ctx: FileCtx, files: list[tuple[str, int, int]]) -> Extraction:
    ex = Extraction(extractor="delta")
    _root_node(ctx, ex, "delta")
    logs = sorted(p for p, _, _ in files if "/_delta_log/" in "/" + p and p.endswith(".json")
                  and p.rsplit("/", 1)[-1][:-5].isdigit())  # fmt: skip
    meta: dict[str, Any] | None = None
    live: dict[str, tuple[int, int | None]] = {}
    ops: Counter = Counter()
    last_op = None
    truncated = len(logs) > 1000
    for lf in logs[-1000:]:
        try:
            with ctx.open(lf) as f:
                raw = f.read().decode("utf-8", "replace")
        except Exception:
            continue
        for line in raw.split("\n"):
            if not line.strip():
                continue
            try:
                act = json.loads(line)
            except ValueError:
                continue
            if "metaData" in act:
                meta = act["metaData"]
            elif "add" in act:
                a = act["add"]
                rows = None
                st = a.get("stats")
                if st:
                    try:
                        rows = (json.loads(st) if isinstance(st, str) else st).get("numRecords")
                    except ValueError:
                        rows = None
                live[a.get("path", "")] = (int(a.get("size") or 0), rows)
            elif "remove" in act:
                live.pop(act["remove"].get("path", ""), None)
            elif "commitInfo" in act:
                last_op = act["commitInfo"].get("operation")
                if last_op:
                    ops[last_op] += 1
    if meta is None:  # metadata only lives in a checkpoint
        cps = sorted(p for p, _, _ in files if "/_delta_log/" in "/" + p and p.endswith(".checkpoint.parquet"))
        if cps:
            try:
                import pyarrow.parquet as pq

                with ctx.open(cps[-1]) as f:
                    t = pq.read_table(f, columns=["metaData"]).to_pylist()
                meta = next((r["metaData"] for r in t if r.get("metaData") and r["metaData"].get("schemaString")), None)
            except Exception as exc:
                ex.error = f"delta checkpoint: {exc}"
    cols: list[tuple[str, dict[str, Any]]] = []
    props: dict[str, Any] = {"format": "delta", "data_files": len(live), "size_bytes": sum(s for s, _ in live.values())}
    if logs:
        props["version"] = int(logs[-1].rsplit("/", 1)[-1][:-5])
    if truncated:
        props["log_truncated"] = True
    if live and all(r is not None for _, r in live.values()):
        props["rows"] = sum(int(r or 0) for _, r in live.values())
    if last_op:
        props["last_operation"] = last_op
        props["operations"] = dict(ops.most_common(6))
    if meta:
        pcols = meta.get("partitionColumns") or []
        if pcols:
            props["partition_columns"] = pcols
        if meta.get("description"):
            props["description"] = str(meta["description"])[:400]
        try:
            schema = json.loads(meta.get("schemaString") or "{}")
        except ValueError:
            schema = {}
        for f in schema.get("fields", []):
            p: dict[str, Any] = {"type": _type_str(f.get("type"))}
            if f.get("nullable") is False:
                p["not_null"] = True
            if f["name"] in pcols:
                p["partition"] = True
            if _KEYISH.search(f["name"]):
                p["key_like"] = True
            comment = (f.get("metadata") or {}).get("comment")
            if comment:
                p["comment"] = str(comment)[:300]
            cols.append((f["name"], p))
    else:
        ex.error = ex.error or "delta: no metaData action found in the transaction log"
    name = (meta or {}).get("name") or _name(ctx)
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, name, name, cols, props, lang="delta")
    return ex


def extract_iceberg(ctx: FileCtx, files: list[tuple[str, int, int]]) -> Extraction:
    ex = Extraction(extractor="iceberg")
    _root_node(ctx, ex, "iceberg")
    metas = []
    for p, _, _ in files:
        m = _ICEBERG_META.search(p)
        if m:
            metas.append((int(m.group(1) or m.group(2)), p))
    if not metas:
        ex.error = "iceberg: no metadata.json"
        return ex
    try:
        with ctx.open(max(metas)[1]) as f:
            md = json.loads(f.read().decode("utf-8", "replace"))
    except Exception as exc:
        ex.error = f"iceberg: {exc}"
        return ex
    schema = md.get("schema") or {}
    for s in md.get("schemas", []):
        if s.get("schema-id") == md.get("current-schema-id"):
            schema = s
    by_id = {f.get("id"): f.get("name") for f in schema.get("fields", [])}
    spec: list[dict] = md.get("partition-spec") or []
    for s in md.get("partition-specs", []):
        if s.get("spec-id") == md.get("default-spec-id"):
            spec = s.get("fields", [])
    pcols = {by_id.get(f.get("source-id")): f.get("transform") for f in spec}
    ident = set(schema.get("identifier-field-ids") or [])
    cols = []
    for f in schema.get("fields", []):
        p: dict[str, Any] = {"type": _type_str(f.get("type"))}
        if f.get("required"):
            p["not_null"] = True
        if f["name"] in pcols:
            p["partition"] = pcols[f["name"]] or True
        if f.get("id") in ident:
            p["pk"] = True
        if f.get("id") in ident or _KEYISH.search(f["name"]):
            p["key_like"] = True
        if f.get("doc"):
            p["comment"] = str(f["doc"])[:300]
        cols.append((f["name"], p))
    props: dict[str, Any] = {"format": "iceberg", "format_version": md.get("format-version"),
                             "metadata_version": max(metas)[0]}  # fmt: skip
    if md.get("location"):
        props["location"] = re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", str(md["location"]))
    snap = next((s for s in md.get("snapshots", []) if s.get("snapshot-id") == md.get("current-snapshot-id")), None)
    if snap:
        summ = snap.get("summary", {})
        for src, dst in (("total-records", "rows"), ("total-data-files", "data_files"), ("total-files-size", "size_bytes")):
            if summ.get(src) is not None:
                try:
                    props[dst] = int(summ[src])
                except (TypeError, ValueError):
                    pass
        props["last_operation"] = summ.get("operation")
    if pcols:
        props["partition_columns"] = [c for c in pcols if c]
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, _name(ctx), _name(ctx), cols, props, lang="iceberg")
    return ex


def extract_parquet_dataset(ctx: FileCtx, files: list[tuple[str, int, int]], fmt: str = "parquet_dataset") -> Extraction:
    ex = Extraction(extractor=fmt)
    _root_node(ctx, ex, fmt)
    data = sorted((p, s) for p, s, _ in files if p.endswith(".parquet") and "/." not in "/" + p)
    props: dict[str, Any] = {"format": fmt, "data_files": len(data), "size_bytes": sum(s for _, s in data)}
    pvals = _partition_values(files, ctx)
    cols: list[tuple[str, dict[str, Any]]] = []
    if data:
        try:
            import pyarrow.parquet as pq

            probe = [data[0][0]] + ([data[-1][0]] if len(data) > 1 else [])
            budget = 8 if ctx.is_remote else 60
            step = max(1, len(data) // budget)
            rows = n = 0
            for i, (p, _) in enumerate(data[::step][:budget]):
                with ctx.open(p) as f:
                    pf = pq.ParquetFile(f)
                    rows += pf.metadata.num_rows
                    n += 1
                    if p == probe[0] or not cols:
                        cols = arrow_columns(pf.schema_arrow)
            if n:
                props["rows"] = int(rows / n * len(data))
                if n < len(data):
                    props["rows_estimated"] = True
        except ImportError:
            ex.error = "pyarrow not installed (pip install pyarrow)"
        except Exception as exc:
            ex.error = f"parquet dataset: {type(exc).__name__}: {exc}"
    have = {c for c, _ in cols}
    for k, vals in pvals.items():
        p = {"type": infer_type(vals), "partition": True, "distinct": len(vals), "examples": vals[:5]}
        if k in have:
            next(pp for c, pp in cols if c == k).update(p)
        else:
            cols.append((k, p))
    if pvals:
        props["partition_columns"] = list(pvals)
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, _name(ctx), _name(ctx), cols, props, lang=fmt)
    return ex


def extract_arrow_file(ctx: FileCtx) -> Extraction:
    """ORC / Feather / Arrow IPC single files (schema + row count)."""
    from .data import _root, _table_name

    ex = Extraction(extractor="arrow")
    fmt = ctx.ext.lstrip(".")
    _root(ctx, ex, fmt)
    try:
        if fmt == "orc":
            import pyarrow.orc as orc

            f = orc.ORCFile(ctx.local_path())
            schema, rows = f.schema, f.nrows
        else:
            import pyarrow as pa

            with pa.memory_map(ctx.local_path(), "r") as src:
                rd = pa.ipc.open_file(src)
                schema = rd.schema
                rows = sum(rd.get_batch(i).num_rows for i in range(rd.num_record_batches))
    except Exception as exc:
        ex.error = f"{fmt}: {type(exc).__name__}: {exc}"
        return ex
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, _table_name(ctx), None, arrow_columns(schema), {"rows": rows})
    return ex


LAKE_EXTRACTORS = {
    "delta": extract_delta,
    "iceberg": extract_iceberg,
    "parquet_dataset": extract_parquet_dataset,
    "hudi": lambda ctx, files: extract_parquet_dataset(ctx, files, "hudi"),
}
