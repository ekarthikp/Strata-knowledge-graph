"""Structured-data extractors: CSV/TSV, Excel, Parquet, JSON/JSONL, SQLite,
live databases (SQLAlchemy) and package manifests.

Data is *profiled*, never copied: each table becomes a ``table`` node with
``column`` children carrying type, null ratio, cardinality, a handful of
example values and a bottom-k sketch of distinct values. The sketch lets the
linker estimate value overlap between columns of different sources and propose
``JOINABLE`` edges without re-reading any data.

Example values are skipped for columns whose name suggests secrets or personal
data, and entirely with ``no_samples=True``.
"""
from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import zlib
from datetime import date, datetime
from typing import Any, Iterable

from ..model import E, Extraction, K
from .base import FileCtx
from .sql import analyze_sql

_SENSITIVE = re.compile(r"pass(word|wd)?|secret|token|api_?key|ssn|social|credit|card|cvv|iban|salary|"
                        r"email|e_mail|phone|mobile|address|birth|dob|passport|licen[cs]e", re.I)  # fmt: skip
_KEYISH = re.compile(r"(^|_)(id|key|code|uuid|guid|sku|no|num|number|ref)$|Id$|ID$|Key$|Code$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{1,2}/\d{1,2}/\d{2,4}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_INT = re.compile(r"^[+-]?\d{1,18}$")
_FLOAT = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$|^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
_BOOL = {"true", "false", "yes", "no", "t", "f", "y", "n"}
_NULL = {"", "null", "none", "nan", "na", "n/a", "nil", "\\n", "#n/a"}
SKETCH_K = 48
SAMPLE_ROWS = 2000


def infer_type(values: Iterable[Any]) -> str:
    kinds: dict[str, int] = {}
    n = 0
    for v in values:
        if v is None:
            continue
        if isinstance(v, bool):
            k = "bool"
        elif isinstance(v, int):
            k = "int"
        elif isinstance(v, float):
            k = "float"
        elif isinstance(v, datetime):
            k = "datetime"
        elif isinstance(v, date):
            k = "date"
        elif isinstance(v, (list, tuple)):
            k = "array"
        elif isinstance(v, dict):
            k = "object"
        else:
            s = str(v).strip()
            if s.lower() in _NULL:
                continue
            if _INT.match(s):
                k = "int"
            elif _FLOAT.match(s):
                k = "float"
            elif s.lower() in _BOOL:
                k = "bool"
            elif _DATETIME.match(s):
                k = "datetime"
            elif _DATE.match(s):
                k = "date"
            else:
                k = "string"
        kinds[k] = kinds.get(k, 0) + 1
        n += 1
    if not n:
        return "empty"
    if len(kinds) == 1:
        return next(iter(kinds))
    if set(kinds) <= {"int", "float"}:
        return "float"
    top, cnt = max(kinds.items(), key=lambda kv: kv[1])
    return top if cnt / n >= 0.95 else "string"


def profile_column(name: str, values: list[Any], no_samples: bool = False) -> dict[str, Any]:
    """Statistics for one column from a sample of its values."""
    total = len(values)
    norm: list[str] = []
    nulls = 0
    for v in values:
        if v is None or (isinstance(v, str) and v.strip().lower() in _NULL) or (isinstance(v, float) and v != v):
            nulls += 1
        else:
            norm.append(str(v).strip())
    dtype = infer_type(values)
    props: dict[str, Any] = {"type": dtype}
    if total:
        props["null_ratio"] = round(nulls / total, 3)
    distinct = set(norm)
    if norm:
        props["distinct"] = len(distinct)
        if len(norm) >= 20 and len(distinct) == len(norm):
            props["unique"] = True
    if dtype in ("int", "float") and norm:
        try:
            nums = [float(x.replace(",", "")) for x in norm]
            props["min"], props["max"] = min(nums), max(nums)
        except ValueError:
            pass
    elif dtype in ("date", "datetime") and norm:
        props["min"], props["max"] = min(norm)[:25], max(norm)[:25]
    sensitive = bool(_SENSITIVE.search(name))
    if sensitive:
        props["sensitive_name"] = True
    if distinct and not no_samples and not sensitive:
        props["examples"] = [x[:40] for x in sorted(distinct, key=lambda s: (len(s), s))[:5]]
    keyish = bool(_KEYISH.search(name)) or props.get("unique")
    if distinct and not no_samples and not sensitive and dtype in ("int", "string") \
            and (keyish or len(distinct) >= max(3, 0.5 * len(norm))):  # fmt: skip
        hashes = sorted({zlib.crc32(x.lower().encode("utf-8", "replace")) for x in distinct})
        props["sketch"] = hashes[:SKETCH_K]
        props["sketch_n"] = len(distinct)
    if keyish:
        props["key_like"] = True
    return props


def add_table(ex: Extraction, parent_uid: str, file_uid: str, relpath: str, name: str, qname: str | None,
              columns: list[tuple[str, dict[str, Any]]], props: dict[str, Any], lang: str = "data") -> str:  # fmt: skip
    uid = f"{file_uid}::{name}"
    k = 2
    existing = {n.uid for n in ex.nodes}
    while uid in existing:
        uid = f"{file_uid}::{name}#{k}"
        k += 1
    sig = name + "(" + ", ".join((c + " " + str(p.get("type", ""))).strip() for c, p in columns[:80]) + ")"
    doc = None
    if columns:
        doc = "columns: " + ", ".join(c for c, _ in columns[:200])
    ex.node(uid, K.TABLE, name, qname or name, relpath, None, None, lang, {**props, "n_columns": len(columns)},
            signature=sig[:3000], doc=doc)  # fmt: skip
    ex.edge(parent_uid, uid, E.CONTAINS)
    seen: set[str] = set()
    for i, (cname, cprops) in enumerate(columns):
        cname = str(cname)
        if not cname or cname in seen:
            continue
        seen.add(cname)
        cuid = f"{uid}.{cname}"
        examples = cprops.get("examples")
        ex.node(cuid, K.COLUMN, cname, f"{qname or name}.{cname}", relpath, None, None, lang,
                {"ordinal": i, **cprops},
                signature=f"{cname} {cprops.get('type', '')}".strip(),
                body=("examples: " + ", ".join(map(str, examples))) if examples else None)  # fmt: skip
        ex.edge(uid, cuid, E.CONTAINS)
    return uid


def _root(ctx: FileCtx, ex: Extraction, fmt: str, props: dict[str, Any] | None = None) -> None:
    ex.node(ctx.uid, K.DATASOURCE, ctx.name, ctx.relpath, ctx.relpath, None, None, fmt, {"format": fmt, **(props or {})})


def _table_name(ctx: FileCtx) -> str:
    n = ctx.name
    for suf in (".gz", ".bz2", ".zip"):
        if n.lower().endswith(suf):
            n = n[: -len(suf)]
    return n.rsplit(".", 1)[0] if "." in n else n


# ----------------------------------------------------------------------- csv
def extract_csv(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="csv")
    no_samples = bool(ctx.options.get("no_samples"))
    head = ctx.read_bytes(limit=4_000_000)
    if ctx.name.lower().endswith(".gz"):
        import gzip

        try:
            head = gzip.decompress(ctx.read_bytes())[:4_000_000] if not ctx.is_remote else head
        except Exception:
            pass
    text = head.decode("utf-8-sig", errors="replace")
    truncated = len(head) >= 4_000_000
    if truncated:
        text = text[: text.rfind("\n")]
    delim = "\t" if ctx.ext in (".tsv", ".tab") else ","
    try:
        delim = csv.Sniffer().sniff(text[:20000], delimiters=",;\t|").delimiter
    except csv.Error:
        pass
    rows: list[list[str]] = []
    try:
        for i, row in enumerate(csv.reader(io.StringIO(text), delimiter=delim)):
            rows.append(row)
            if i >= SAMPLE_ROWS:
                break
    except csv.Error as exc:
        ex.error = f"csv: {exc}"
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        _root(ctx, ex, "csv", {"empty": True})
        return ex
    header = rows[0]
    looks_header = all(c.strip() and not _FLOAT.match(c.strip()) for c in header) and len(set(header)) == len(header)
    if looks_header:
        names, data = [c.strip() for c in header], rows[1:]
    else:
        names, data = [f"col_{i + 1}" for i in range(len(header))], rows
    cols = []
    for i, n in enumerate(names):
        cols.append((n, profile_column(n, [r[i] if i < len(r) else None for r in data], no_samples)))
    props: dict[str, Any] = {"delimiter": delim, "sampled_rows": len(data)}
    if truncated:
        avg = max(1, len(head) // max(1, text.count("\n")))
        try:
            import os

            props["rows"] = int(os.path.getsize(ctx.abspath) / avg)
            props["rows_estimated"] = True
        except OSError:
            pass
    else:
        props["rows"] = max(0, text.count("\n") + (0 if text.endswith("\n") else 1) - (1 if looks_header else 0))
    _root(ctx, ex, "csv")
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, _table_name(ctx), None, cols, props)
    return ex


# --------------------------------------------------------------------- excel
_SHEET_REF = re.compile(r"(?:'([^']+)'|([A-Za-z_][\w.]*))!\$?[A-Z]{1,3}\$?\d+")


def extract_excel(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="excel")
    no_samples = bool(ctx.options.get("no_samples"))
    try:
        import openpyxl
    except ImportError:
        _root(ctx, ex, "excel")
        ex.error = "openpyxl not installed (pip install openpyxl)"
        return ex
    try:
        wb = openpyxl.load_workbook(ctx.local_path(), read_only=True, data_only=False)
    except Exception as exc:
        _root(ctx, ex, "excel")
        ex.error = f"excel: {type(exc).__name__}: {exc}"
        return ex
    _root(ctx, ex, "excel", {"sheets": len(wb.sheetnames)})
    sheet_uid: dict[str, str] = {}
    deps: dict[str, dict[str, int]] = {}
    for ws in wb.worksheets:
        rows: list[tuple] = []
        try:
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if any(c is not None and str(c).strip() for c in row):
                    rows.append(row)
                if i >= SAMPLE_ROWS or len(rows) >= SAMPLE_ROWS:
                    break
        except Exception as exc:
            ex.error = f"excel sheet {ws.title}: {exc}"
        if not rows:
            continue
        # header = first row (within the first 20) that is mostly non-empty text
        hidx = 0
        width = max(len(r) for r in rows)
        for i, r in enumerate(rows[:20]):
            cells = [c for c in r if c is not None and str(c).strip()]
            if len(cells) >= max(1, min(2, width)) and all(isinstance(c, str) and not c.startswith("=") for c in cells) \
                    and len(cells) >= 0.6 * max(len([c for c in rr if c is not None]) for rr in rows[i : i + 5]):  # fmt: skip
                hidx = i
                break
        header = rows[hidx]
        data = rows[hidx + 1 :]
        cols = []
        formulas = 0
        for ci, h in enumerate(header):
            if h is None or not str(h).strip():
                continue
            name = str(h).strip()[:120]
            vals = [r[ci] if ci < len(r) else None for r in data]
            fvals = [v for v in vals if isinstance(v, str) and v.startswith("=")]
            cp = profile_column(name, [v for v in vals if not (isinstance(v, str) and v.startswith("="))], no_samples)
            if fvals:
                formulas += len(fvals)
                cp["formula"] = fvals[0][:200]
                if len(fvals) >= 0.5 * max(1, len([v for v in vals if v is not None])):
                    cp["type"] = "formula"
                for f in fvals[:200]:
                    for m in _SHEET_REF.finditer(f):
                        ref = m.group(1) or m.group(2)
                        if ref != ws.title:
                            deps.setdefault(ws.title, {}).setdefault(ref, 0)
                            deps[ws.title][ref] += 1
            cols.append((name, cp))
        props: dict[str, Any] = {"sheet": ws.title, "header_row": hidx + 1, "sampled_rows": len(data)}
        try:
            if ws.max_row:
                props["rows"] = max(0, int(ws.max_row) - hidx - 1)
        except Exception:
            pass
        if formulas:
            props["formula_cells_sampled"] = formulas
        sheet_uid[ws.title] = add_table(ex, ctx.uid, ctx.uid, ctx.relpath, ws.title, f"{_table_name(ctx)}.{ws.title}",
                                        cols, props)  # fmt: skip
    for sheet, refs in deps.items():
        for ref, n in refs.items():
            if sheet in sheet_uid and ref in sheet_uid:
                ex.edge(sheet_uid[sheet], sheet_uid[ref], E.DERIVES_FROM, 1.0, "extracted", None, n, {"via": "formula"})
    try:
        wb.close()
    except Exception:
        pass
    return ex


# ------------------------------------------------------------------- parquet
def arrow_columns(schema: Any) -> list[tuple[str, dict[str, Any]]]:
    cols = []
    for f in schema:
        p: dict[str, Any] = {"type": str(f.type)[:120]}
        if not f.nullable:
            p["not_null"] = True
        if _KEYISH.search(f.name):
            p["key_like"] = True
        if _SENSITIVE.search(f.name):
            p["sensitive_name"] = True
        cols.append((f.name, p))
    return cols


def extract_parquet(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="parquet")
    _root(ctx, ex, "parquet")
    try:
        import pyarrow.parquet as pq
    except ImportError:
        ex.error = "pyarrow not installed (pip install pyarrow)"
        return ex
    try:
        with ctx.open() as f:
            pf = pq.ParquetFile(f)
            md = pf.metadata
            cols = arrow_columns(pf.schema_arrow)
            # footer statistics give min / max / null counts without reading any data pages
            if md.num_row_groups:
                byname = {c: p for c, p in cols}
                for rg in range(min(md.num_row_groups, 8)):
                    g = md.row_group(rg)
                    for ci in range(g.num_columns):
                        col = g.column(ci)
                        p = byname.get(col.path_in_schema)
                        st = col.statistics
                        if p is None or st is None:
                            continue
                        if st.has_min_max and not p.get("sensitive_name"):
                            lo, hi = str(st.min)[:40], str(st.max)[:40]
                            p["min"] = min(p.get("min", lo), lo)
                            p["max"] = max(p.get("max", hi), hi)
                        if st.null_count is not None:
                            p["nulls"] = p.get("nulls", 0) + st.null_count
            props = {"rows": md.num_rows, "row_groups": md.num_row_groups, "created_by": (md.created_by or "")[:80]}
    except Exception as exc:
        ex.error = f"parquet: {type(exc).__name__}: {exc}"
        return ex
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, _table_name(ctx), None, cols, props)
    return ex


# ---------------------------------------------------------------------- json
def _flatten(obj: dict, prefix: str = "", depth: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in obj.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict) and depth < 2 and len(v) <= 40:
            out.update(_flatten(v, key + ".", depth + 1))
        else:
            out[key] = v
    return out


def records_table(ex: Extraction, ctx: FileCtx, name: str, records: list[dict], props: dict[str, Any]) -> None:
    no_samples = bool(ctx.options.get("no_samples"))
    flat = [_flatten(r) for r in records[:SAMPLE_ROWS]]
    keys: dict[str, None] = {}
    for r in flat:
        for k in r:
            keys.setdefault(k)
    cols = [(k, profile_column(k, [r.get(k) for r in flat], no_samples)) for k in list(keys)[:400]]
    add_table(ex, ctx.uid, ctx.uid, ctx.relpath, name, None, cols, {**props, "sampled_rows": len(flat)})


def extract_json(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="json")
    name = _table_name(ctx)
    if ctx.ext in (".jsonl", ".ndjson"):
        text = ctx.read_text(limit=8_000_000)
        recs = []
        for line in text.split("\n")[:SAMPLE_ROWS]:
            line = line.strip()
            if line:
                try:
                    o = json.loads(line)
                    if isinstance(o, dict):
                        recs.append(o)
                except ValueError:
                    continue
        _root(ctx, ex, "jsonl")
        if recs:
            records_table(ex, ctx, name, recs, {})
        return ex
    raw = ctx.read_bytes(limit=20_000_001)
    if len(raw) > 20_000_000:
        ex.node(ctx.uid, K.FILE, ctx.name, ctx.relpath, ctx.relpath, None, None, "json", {"skipped": "too large"})
        return ex
    try:
        obj = json.loads(raw.decode("utf-8-sig", errors="replace"))
    except ValueError as exc:
        ex.node(ctx.uid, K.FILE, ctx.name, ctx.relpath, ctx.relpath, None, None, "json", {"parse_error": str(exc)[:200]})
        return ex
    tables: dict[str, list[dict]] = {}
    if isinstance(obj, list) and len(obj) >= 2 and all(isinstance(x, dict) for x in obj[:50]):
        tables[name] = obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, list) and len(v) >= 3 and all(isinstance(x, dict) for x in v[:50]):
                tables[str(k)] = v
    if tables:
        _root(ctx, ex, "json")
        for tname, recs in list(tables.items())[:20]:
            records_table(ex, ctx, tname, recs, {"rows": len(recs)})
    else:  # configuration-like JSON: searchable file, no table
        text = raw.decode("utf-8", errors="replace")
        keys = list(obj.keys())[:60] if isinstance(obj, dict) else []
        ex.node(ctx.uid, K.FILE, ctx.name, ctx.relpath, ctx.relpath, 1, text.count("\n") + 1, "json",
                {"keys": keys} if keys else {}, body=text[:6000])  # fmt: skip
        if ctx.name == "package.json" and isinstance(obj, dict):
            _deps(ex, ctx, {**obj.get("dependencies", {}), **obj.get("devDependencies", {})}, "npm")
    return ex


# -------------------------------------------------------------------- sqlite
def _profile_rows(names: list[str], rows: list[tuple], no_samples: bool) -> dict[str, dict[str, Any]]:
    return {n: profile_column(n, [r[i] for r in rows], no_samples) for i, n in enumerate(names)}


def extract_sqlite(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="sqlite")
    _root(ctx, ex, "sqlite")
    no_samples = bool(ctx.options.get("no_samples"))
    path = ctx.local_path()
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        objs = db.execute("SELECT name, type, sql FROM sqlite_master WHERE type IN ('table','view') "
                          "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()  # fmt: skip
    except sqlite3.Error as exc:
        ex.error = f"sqlite: {exc}"
        return ex
    small = True
    try:
        import os

        small = os.path.getsize(path) < 300_000_000
    except OSError:
        pass
    tuid: dict[str, str] = {}
    pk: dict[str, str] = {}
    fks: list[tuple[str, str, str, str | None]] = []
    views: list[tuple[str, str]] = []
    for name, typ, sql in objs[:2000]:
        q = '"' + name.replace('"', '""') + '"'
        try:
            info = db.execute(f"PRAGMA table_info({q})").fetchall()
        except sqlite3.Error:
            continue
        sample: list[tuple] = []
        if not no_samples:
            try:
                sample = db.execute(f"SELECT * FROM {q} LIMIT 500").fetchall()
            except sqlite3.Error:
                sample = []
        prof = _profile_rows([c[1] for c in info], sample, no_samples) if sample else {}
        cols = []
        for _cid, cname, ctype, notnull, _dflt, ispk in info:
            p = prof.get(cname, {})
            p["type"] = (ctype or p.get("type") or "").lower() or "any"
            if notnull:
                p["not_null"] = True
            if ispk:
                p["pk"] = True
                p["key_like"] = True
                pk.setdefault(name, cname)
            cols.append((cname, p))
        props: dict[str, Any] = {"table_kind": typ}
        if small and typ == "table":
            try:
                props["rows"] = db.execute(f"SELECT count(*) FROM {q}").fetchone()[0]
            except sqlite3.Error:
                pass
        tuid[name] = add_table(ex, ctx.uid, ctx.uid, ctx.relpath, name, name, cols, props, lang="sqlite")
        if typ == "view" and sql:
            views.append((name, sql))
        try:
            for fk in db.execute(f"PRAGMA foreign_key_list({q})").fetchall():
                fks.append((name, fk[3], fk[2], fk[4]))
        except sqlite3.Error:
            pass
    db.close()
    cols_by_table = {n.uid for n in ex.nodes if n.kind == K.COLUMN}
    for table, col, rtable, rcol in fks:
        rcol = rcol or pk.get(rtable)
        if table in tuid and rtable in tuid and rcol:
            s, d = f"{tuid[table]}.{col}", f"{tuid[rtable]}.{rcol}"
            if s in cols_by_table and d in cols_by_table:
                ex.edge(s, d, E.FOREIGN_KEY, 1.0)
    for vname, sql in views:
        for st in analyze_sql(sql, "sqlite"):
            if st.kind != "create_view":
                continue
            for src in st.sources:
                if src in tuid:
                    ex.edge(tuid[vname], tuid[src], E.DERIVES_FROM, 1.0)
            for col, pairs in st.col_lineage.items():
                for stable, scol in pairs:
                    s, d = f"{tuid[vname]}.{col}", f"{tuid.get(stable, '')}.{scol}"
                    if s in cols_by_table and d in cols_by_table:
                        ex.edge(s, d, E.DERIVES_FROM, 1.0)
    return ex


# ----------------------------------------------------------- live databases
_SYS_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "sys", "mysql", "performance_schema"}


def mask_url(url: str) -> str:
    return re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", url)


def extract_database(url: str, source: str, options: dict[str, Any] | None = None) -> Extraction:
    """Reflect a live database through SQLAlchemy (any dialect it supports).

    Only catalog metadata is read. Credentials never enter the graph."""
    ex = Extraction(extractor="database")
    root_uid = f"{source}:@database"
    try:
        import sqlalchemy as sa
    except ImportError:
        ex.error = "sqlalchemy not installed (pip install sqlalchemy)"
        ex.node(root_uid, K.DATASOURCE, source, source, None, None, None, "database", {"url": mask_url(url)})
        return ex
    eng = sa.create_engine(url)
    insp = sa.inspect(eng)
    ex.node(root_uid, K.DATASOURCE, source, source, None, None, None, eng.dialect.name,
            {"url": mask_url(url), "format": "database", "dialect": eng.dialect.name})  # fmt: skip
    tuid: dict[tuple[str | None, str], str] = {}
    fks: list[tuple] = []
    views: list[tuple] = []
    default = insp.default_schema_name
    schemas = [s for s in insp.get_schema_names() if s.lower() not in _SYS_SCHEMAS] or [default]
    for schema in schemas:
        try:
            tables = [(t, "table") for t in insp.get_table_names(schema=schema)]
            tables += [(v, "view") for v in insp.get_view_names(schema=schema)]
        except Exception:
            continue
        for tname, typ in tables[:5000]:
            try:
                columns = insp.get_columns(tname, schema=schema)
                pkc = set(insp.get_pk_constraint(tname, schema=schema).get("constrained_columns") or [])
            except Exception:
                continue
            cols = []
            for c in columns:
                p: dict[str, Any] = {"type": str(c.get("type"))[:80].lower()}
                if not c.get("nullable", True):
                    p["not_null"] = True
                if c["name"] in pkc:
                    p["pk"] = True
                    p["key_like"] = True
                elif _KEYISH.search(c["name"]):
                    p["key_like"] = True
                if c.get("comment"):
                    p["comment"] = str(c["comment"])[:300]
                cols.append((c["name"], p))
            q = tname if schema in (None, default) else f"{schema}.{tname}"
            tuid[(schema, tname)] = add_table(ex, root_uid, root_uid, "", q, q, cols, {"table_kind": typ},
                                              lang=eng.dialect.name)  # fmt: skip
            if typ == "table":
                try:
                    for fk in insp.get_foreign_keys(tname, schema=schema):
                        for a, b in zip(fk["constrained_columns"], fk["referred_columns"]):
                            fks.append(((schema, tname), a, (fk.get("referred_schema") or schema, fk["referred_table"]), b))
                except Exception:
                    pass
            else:
                try:
                    views.append(((schema, tname), insp.get_view_definition(tname, schema=schema)))
                except Exception:
                    pass
    uids = {n.uid for n in ex.nodes}
    for t, a, rt, b in fks:
        if t in tuid and rt in tuid:
            s, d = f"{tuid[t]}.{a}", f"{tuid[rt]}.{b}"
            if s in uids and d in uids:
                ex.edge(s, d, E.FOREIGN_KEY, 1.0)
    by_name = {k[1].lower(): v for k, v in tuid.items()}
    for key, sql in views:
        if not sql:
            continue
        text = sql if re.match(r"\s*create\b", sql, re.I) else f"CREATE VIEW {key[1]} AS {sql}"
        for st in analyze_sql(text, eng.dialect.name if eng.dialect.name != "postgresql" else "postgres"):
            for src in st.sources:
                d = by_name.get(src.rsplit(".", 1)[-1].lower())
                if d and d != tuid[key]:
                    ex.edge(tuid[key], d, E.DERIVES_FROM, 1.0)
            for col, pairs in st.col_lineage.items():
                for stable, scol in pairs:
                    d = by_name.get(stable.rsplit(".", 1)[-1].lower())
                    s2, d2 = f"{tuid[key]}.{col}", f"{d}.{scol}"
                    if d and s2 in uids and d2 in uids:
                        ex.edge(s2, d2, E.DERIVES_FROM, 1.0)
    eng.dispose()
    return ex


# ----------------------------------------------------------------- manifests
def _deps(ex: Extraction, ctx: FileCtx, deps: dict[str, Any], eco: str) -> None:
    for name, spec in list(deps.items())[:500]:
        name = str(name).strip()
        if not name or len(name) > 120:
            continue
        key = name.replace("-", "_").lower() if eco == "pypi" else name
        uid = f"ext:{key}"
        ex.node(uid, K.PACKAGE, key, key, props={"ecosystem": eco, "version_spec": str(spec)[:80], "dist": name},
                shared=True)  # fmt: skip
        ex.edge(ctx.uid, uid, E.DEPENDS_ON, 1.0, "extracted", None, 1, {"spec": str(spec)[:80]})


def _toml(text: str) -> dict[str, Any]:
    """Parse TOML; on Python 3.10 without ``tomli`` fall back to reading just
    the dependency arrays / tables, which is all the manifest extractor needs."""
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            out: dict[str, Any] = {"project": {}}
            m = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.M | re.S)
            if m:
                out["project"]["dependencies"] = re.findall(r"[\"']([^\"']+)[\"']", m.group(1))
            for sect in ("dependencies", "dev-dependencies"):
                sm = re.search(rf"^\[{sect}\]\s*\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
                if sm:
                    out[sect] = {k: v.strip().strip("\"'") for k, v in re.findall(r"^([\w\-]+)\s*=\s*(.+)$", sm.group(1), re.M)}
            return out
    return tomllib.loads(text)


def extract_manifest(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="manifest")
    text = ctx.read_text(limit=2_000_000)
    n = ctx.name
    mprops: dict[str, Any] = {"manifest": True}
    ex.node(ctx.uid, K.FILE, n, ctx.relpath, ctx.relpath, 1, text.count("\n") + 1, "manifest", mprops,
            body=text[:6000])  # fmt: skip
    deps: dict[str, Any] = {}
    eco = "pypi"
    try:
        if n.startswith("requirements") and n.endswith(".txt"):
            for line in text.split("\n"):
                line = line.split("#", 1)[0].strip()
                m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._\-]*)\s*(\[.*?\])?\s*(.*)$", line)
                if m and not line.startswith("-"):
                    deps[m.group(1)] = m.group(3)
        elif n == "pyproject.toml":
            d = _toml(text)
            specs = list(d.get("project", {}).get("dependencies", []) or [])
            for extra in (d.get("project", {}).get("optional-dependencies", {}) or {}).values():
                specs += list(extra)
            for s in specs:
                m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._\-]*)\s*(\[.*?\])?\s*(.*)$", str(s))
                if m:
                    deps[m.group(1)] = m.group(3)
            poetry = d.get("tool", {}).get("poetry", {}).get("dependencies", {}) or {}
            deps.update({k: v for k, v in poetry.items() if k != "python"})
        elif n == "Cargo.toml":
            eco = "cargo"
            # crate name and source root: what `use other_crate::..` in a workspace resolves against
            pm = re.search(r'^\[package\][^\[]*?^name\s*=\s*"([^"]+)"', text, re.M | re.S)
            lm = re.search(r"^\[lib\]([^\[]*)", text, re.M | re.S)
            lname = re.search(r'^name\s*=\s*"([^"]+)"', lm.group(1), re.M) if lm else None
            lpath = re.search(r'^path\s*=\s*"([^"]+)"', lm.group(1), re.M) if lm else None
            if pm or lname:
                mprops["crate"] = (lname.group(1) if lname else pm.group(1)).replace("-", "_")
                mprops["crate_src"] = lpath.group(1).rsplit("/", 1)[0] if lpath and "/" in lpath.group(1) else "src"
                # `[[bin]] path = "crates/core/main.rs"`: a second module tree rooted elsewhere
                bins = {m.group(1).rsplit("/", 1)[0] for sec in re.findall(r"^\[\[bin\]\]([^\[]*)", text, re.M | re.S)
                        for m in [re.search(r'^path\s*=\s*"([^"]+/[^"/]+\.rs)"', sec, re.M)] if m}  # fmt: skip
                bins.discard(mprops["crate_src"])
                if bins:
                    mprops["crate_roots"] = sorted(bins)
            d = _toml(text)
            deps.update(d.get("dependencies", {}) or {})
            deps.update(d.get("dev-dependencies", {}) or {})
        elif n == "go.mod":
            eco = "go"
            for m in re.finditer(r"^\s*(?:require\s+)?([\w.\-/]+\.[\w.\-/]+)\s+(v[\w.\-+]+)", text, re.M):
                deps[m.group(1)] = m.group(2)
    except Exception as exc:
        ex.error = f"manifest: {exc}"
    _deps(ex, ctx, deps, eco)
    return ex


def extract_config(ctx: FileCtx) -> Extraction:
    """Config / build / infra files: one searchable node, no inner structure."""
    ex = Extraction(extractor="config")
    text = ctx.read_text(limit=200_000)
    ex.node(ctx.uid, K.FILE, ctx.name, ctx.relpath, ctx.relpath, 1, text.count("\n") + 1, ctx.ext.lstrip(".") or "text",
            {"role": "config"}, body=text[:6000])  # fmt: skip
    return ex
