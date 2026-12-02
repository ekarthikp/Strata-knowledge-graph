"""SQL understanding: schemas, table lineage and column lineage.

Used three ways:

* ``.sql`` files (DDL, views, ETL scripts, dbt models) become tables, columns,
  foreign keys and ``DERIVES_FROM`` lineage edges;
* SQL found inside string literals of any programming language becomes
  ``READS`` / ``WRITES`` edges from the enclosing function to the tables;
* view definitions read from live databases feed the same lineage builder.

Parsing is done by sqlglot (dialect-tolerant). Column lineage is resolved
through CTEs and sub-queries; anything that cannot be attributed is left out
rather than guessed.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..model import E, Extraction, K
from ..textutil import clip
from .base import FileCtx

try:
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ErrorLevel

    HAVE_SQLGLOT = True
    logging.getLogger("sqlglot").setLevel(logging.ERROR)  # it warns on every string that is not SQL
except ImportError:  # pragma: no cover
    HAVE_SQLGLOT = False

_JINJA_REF = re.compile(r"\{\{\s*ref\(\s*['\"]([^'\"]+)['\"](?:\s*,\s*['\"]([^'\"]+)['\"])?\s*\)\s*\}\}")
_JINJA_SRC = re.compile(r"\{\{\s*source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*\}\}")
_JINJA_CONFIG = re.compile(r"\{\{\s*(?:config|set_\w+|log|print)\s*\(.*?\)\s*\}\}", re.S)
_JINJA_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
_JINJA_STMT = re.compile(r"\{%.*?%\}", re.S)
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)


@dataclass
class Stmt:
    kind: str  # create_table | create_view | insert | update | delete | merge | select
    target: str | None = None
    columns: list[tuple[str, str, dict]] = field(default_factory=list)  # name, type, flags
    sources: list[str] = field(default_factory=list)
    col_lineage: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    fks: list[tuple[str, str, str | None]] = field(default_factory=list)  # col, ref table, ref col
    line: int = 1
    text: str = ""


def render_dbt(sql: str) -> tuple[str, bool]:
    """Replace dbt/Jinja macros with plain identifiers so the SQL parses."""
    if "{{" not in sql and "{%" not in sql:
        return sql, False
    out = _JINJA_COMMENT.sub(" ", sql)
    out = _JINJA_CONFIG.sub(" ", out)
    out = _JINJA_REF.sub(lambda m: m.group(2) or m.group(1), out)
    out = _JINJA_SRC.sub(lambda m: f"{m.group(1)}.{m.group(2)}", out)
    out = _JINJA_STMT.sub(" ", out)
    out = _JINJA_EXPR.sub("1", out)
    return out, True


def _tname(t: Any) -> str:
    parts = [p for p in (getattr(t, "catalog", ""), getattr(t, "db", ""), getattr(t, "name", "")) if p]
    return ".".join(parts)


def _scope_tables(query: Any) -> tuple[list[str], set[str]]:
    ctes = {c.alias_or_name for c in query.find_all(exp.CTE)}
    out: dict[str, None] = {}
    for t in query.find_all(exp.Table):
        n = _tname(t)
        if n and t.name not in ctes:
            out.setdefault(n)
    return list(out), ctes


class _Lineage:
    """Column lineage through CTEs and derived tables, without a schema."""

    def __init__(self, root: Any):
        self.ctes = {c.alias_or_name: c.this for c in root.find_all(exp.CTE)}

    def _sources(self, select: Any) -> dict[str, Any]:
        """alias -> base table name (str) or sub-select expression."""
        m: dict[str, Any] = {}
        frm = [select.args.get("from") or select.args.get("from_")] + list(select.args.get("joins") or [])
        for part in frm:
            if part is None:
                continue
            node = part.this
            if isinstance(node, exp.Table):
                name = _tname(node)
                alias = node.alias_or_name
                m[alias] = self.ctes[node.name] if node.name in self.ctes and not node.db else name
            elif isinstance(node, exp.Subquery):
                m[node.alias_or_name] = node.this
        return m

    def columns(self, select: Any, depth: int = 0) -> dict[str, list[tuple[str, str]]]:
        while isinstance(select, (exp.Subquery, exp.Paren)):
            select = select.this
        if isinstance(select, exp.SetOperation):  # UNION: merge both sides
            left = self.columns(select.this, depth + 1)
            right = self.columns(select.expression, depth + 1)
            for k, v in zip(left, right.values()):
                left[k] = list(dict.fromkeys(left[k] + v))
            return left
        if not isinstance(select, exp.Select) or depth > 8:
            return {}
        srcs = self._sources(select)
        out: dict[str, list[tuple[str, str]]] = {}
        for idx, proj in enumerate(select.expressions):
            if isinstance(proj, exp.Star) or (isinstance(proj, exp.Column) and isinstance(proj.this, exp.Star)):
                continue
            name = proj.alias_or_name or f"_c{idx}"
            found: dict[tuple[str, str], None] = {}
            for col in proj.find_all(exp.Column):
                for pair in self._resolve(col.table, col.name, srcs, depth):
                    found.setdefault(pair)
            out[name] = list(found)
        return out

    def _resolve(self, alias: str, col: str, srcs: dict[str, Any], depth: int) -> list[tuple[str, str]]:
        if not col:
            return []
        if not alias:
            if len(srcs) != 1:
                return []
            alias = next(iter(srcs))
        src = srcs.get(alias)
        if src is None:
            return []
        if isinstance(src, str):
            return [(src, col)]
        inner = self.columns(src, depth + 1)
        if col in inner:
            return inner[col]
        # select * passthrough from a single base table
        sel = src
        while isinstance(sel, (exp.Subquery, exp.Paren)):
            sel = sel.this
        if isinstance(sel, exp.Select) and any(isinstance(p, exp.Star) for p in sel.expressions):
            isrc = self._sources(sel)
            if len(isrc) == 1:
                return self._resolve(next(iter(isrc)), col, isrc, depth + 1)
        return []


def analyze_sql(sql: str, dialect: str | None = None) -> list[Stmt]:
    """Parse SQL text into statement summaries. Never raises."""
    if not HAVE_SQLGLOT or not sql.strip():
        return []
    try:
        trees = sqlglot.parse(sql, read=dialect, error_level=ErrorLevel.IGNORE)
    except Exception:
        return []
    out: list[Stmt] = []
    for tree in trees:
        if tree is None:
            continue
        try:
            st = _stmt(tree)
        except Exception:
            st = None
        if st is not None:
            out.append(st)
    return out


if HAVE_SQLGLOT:
    _ALTER = tuple(c for c in (getattr(exp, "Alter", None), getattr(exp, "AlterTable", None)) if c is not None)
    _TRUNCATE = tuple(c for c in (getattr(exp, "TruncateTable", None),) if c is not None)
else:  # without sqlglot nothing is parsed, but importing this module must still work
    _ALTER = _TRUNCATE = ()


def _stmt(tree: Any) -> Stmt | None:
    # schema changes: no lineage, but they are writes to the table a migration touches
    if _ALTER and isinstance(tree, _ALTER):
        t = tree.this
        return Stmt("alter", _tname(t)) if isinstance(t, exp.Table) else None
    if isinstance(tree, exp.Drop):
        t = tree.this
        return Stmt("drop", _tname(t)) if isinstance(t, exp.Table) and (tree.args.get("kind") or "").upper() == "TABLE" else None
    if _TRUNCATE and isinstance(tree, _TRUNCATE):
        ts = [x for x in (tree.expressions or []) if isinstance(x, exp.Table)]
        return Stmt("truncate", _tname(ts[0])) if ts else None
    if isinstance(tree, exp.Create) and (tree.args.get("kind") or "").upper() == "INDEX":
        t = tree.this.args.get("table") if tree.this is not None else None
        return Stmt("alter", _tname(t)) if isinstance(t, exp.Table) else None
    if isinstance(tree, exp.Create):
        kind = (tree.args.get("kind") or "").upper()
        if kind not in ("TABLE", "VIEW"):
            return None
        this = tree.this
        table = this.this if isinstance(this, exp.Schema) else this
        if not isinstance(table, exp.Table):
            return None
        st = Stmt("create_view" if kind == "VIEW" else "create_table", _tname(table))
        if isinstance(this, exp.Schema):
            for cd in this.expressions:
                if isinstance(cd, exp.ColumnDef):
                    flags: dict[str, Any] = {}
                    for c in cd.args.get("constraints") or []:
                        k = c.args.get("kind")
                        if isinstance(k, exp.PrimaryKeyColumnConstraint):
                            flags["pk"] = True
                        elif isinstance(k, exp.NotNullColumnConstraint):
                            flags["not_null"] = True
                        elif isinstance(k, exp.UniqueColumnConstraint):
                            flags["unique"] = True
                        elif isinstance(k, exp.Reference):
                            ref = k.this
                            rt = ref.this if isinstance(ref, exp.Schema) else ref
                            rc = ref.expressions[0].name if isinstance(ref, exp.Schema) and ref.expressions else None
                            if isinstance(rt, exp.Table):
                                st.fks.append((cd.name, _tname(rt), rc))
                    dtype = cd.args.get("kind")
                    st.columns.append((cd.name, dtype.sql() if dtype is not None else "", flags))
                elif isinstance(cd, exp.ForeignKey):
                    ref = cd.args.get("reference")
                    rs = ref.this if ref is not None else None
                    rt = rs.this if isinstance(rs, exp.Schema) else rs
                    rcols = [e.name for e in rs.expressions] if isinstance(rs, exp.Schema) else []
                    if isinstance(rt, exp.Table):
                        for i, c in enumerate(cd.expressions):
                            st.fks.append((c.name, _tname(rt), rcols[i] if i < len(rcols) else None))
                elif isinstance(cd, exp.PrimaryKey):
                    pk = {e.name for e in cd.expressions}
                    st.columns = [(n, t, {**f, "pk": True} if n in pk else f) for n, t, f in st.columns]
        query = tree.expression
        if query is not None:
            st.sources, _ = _scope_tables(query)
            st.col_lineage = _Lineage(query).columns(query)
            st.col_lineage = {k: v for k, v in st.col_lineage.items() if not k.startswith("_c")}
            if not st.columns:
                st.columns = [(c, "", {}) for c in st.col_lineage]
        st.sources = [s for s in st.sources if s != st.target]
        return st
    if isinstance(tree, exp.Insert):
        this = tree.this
        table = this.this if isinstance(this, exp.Schema) else this
        if not isinstance(table, exp.Table):
            return None
        st = Stmt("insert", _tname(table))
        query = tree.expression
        if query is not None and not isinstance(query, exp.Values):
            st.sources, _ = _scope_tables(query)
            lin = _Lineage(query).columns(query)
            if isinstance(this, exp.Schema) and this.expressions:
                names = [e.name for e in this.expressions]
                st.col_lineage = {n: v for n, v in zip(names, lin.values())}
            else:
                st.col_lineage = lin
        st.sources = [s for s in st.sources if s != st.target]
        return st
    if isinstance(tree, exp.Merge):
        t = tree.this
        if not isinstance(t, exp.Table):
            return None
        st = Stmt("merge", _tname(t))
        using = tree.args.get("using")
        if using is not None:
            st.sources = [_tname(using)] if isinstance(using, exp.Table) else _scope_tables(using)[0]
        return st
    if isinstance(tree, (exp.Update, exp.Delete)):
        t = tree.this
        if not isinstance(t, exp.Table):
            return None
        st = Stmt("update" if isinstance(tree, exp.Update) else "delete", _tname(t))
        st.sources = [s for s in _scope_tables(tree)[0] if s != st.target]
        return st
    if isinstance(tree, (exp.Select, exp.SetOperation, exp.Subquery)) or tree.find(exp.Select) is not None:
        srcs, _ = _scope_tables(tree)
        if srcs:
            return Stmt("select", None, sources=srcs)
    return None


def emit_statements(ex: Extraction, owner_uid: str, file_uid: str, relpath: str, stmts: list[Stmt],
                    default_target: str | None = None) -> None:  # fmt: skip
    """Turn statement summaries into table / column nodes and lineage refs."""
    made: dict[str, str] = {}
    col_uids: set[str] = set()

    def table(name: str, kind: str, cols: list[tuple[str, str, dict]]) -> str:
        uid = made.get(name.lower())
        if uid is None:
            uid = f"{file_uid}::{name}"
            made[name.lower()] = uid
            props: dict[str, Any] = {"table_kind": "view" if kind == "create_view" else "table", "defined_in": "sql"}
            ex.node(uid, K.TABLE, name.rsplit(".", 1)[-1], name, relpath, None, None, "sql", props,
                    signature=f"{name}({', '.join(f'{c} {t}'.strip() for c, t, _ in cols)})"[:2000] if cols else name)  # fmt: skip
            ex.edge(owner_uid, uid, E.CONTAINS)
            for i, (c, t, flags) in enumerate(cols):
                cuid = f"{uid}.{c}"
                ex.node(cuid, K.COLUMN, c, f"{name}.{c}", relpath, None, None, "sql",
                        {"type": t, "ordinal": i, **flags})  # fmt: skip
                ex.edge(uid, cuid, E.CONTAINS)
                col_uids.add(cuid)
        return uid

    for st in stmts:
        target = st.target or (default_target if st.kind == "select" and default_target else None)
        if st.kind in ("create_table", "create_view") or (st.kind == "select" and default_target):
            assert target is not None
            cols = st.columns
            if st.kind == "select" and default_target:
                cols = []
            tuid = table(target, "create_view" if (st.kind != "create_table") else st.kind, cols)
            for src in st.sources:
                ex.ref(tuid, E.DERIVES_FROM, src.rsplit(".", 1)[-1], [["t", src, 1.0]], st.line)
            for col, pairs in st.col_lineage.items():
                cuid = f"{tuid}.{col}"
                if cuid not in col_uids:
                    col_uids.add(cuid)
                    ex.node(cuid, K.COLUMN, col, f"{target}.{col}", relpath, None, None, "sql", {})
                    ex.edge(tuid, cuid, E.CONTAINS)
                for stable, scol in pairs:
                    ex.ref(cuid, E.DERIVES_FROM, scol, [["c", f"{stable}.{scol}", 1.0]], st.line)
            for col, rt, rc in st.fks:
                ex.ref(f"{tuid}.{col}", E.FOREIGN_KEY, rc or rt.rsplit(".", 1)[-1],
                       [["c", f"{rt}.{rc}", 1.0]] if rc else [["tpk", rt, 0.9]], st.line)  # fmt: skip
        elif st.kind in ("insert", "merge", "update", "delete"):
            assert st.target is not None
            ex.ref(owner_uid, "T_WRITES", st.target.rsplit(".", 1)[-1], [["t", st.target, 1.0]], st.line)
            for src in st.sources:
                ex.ref(owner_uid, "T_READS", src.rsplit(".", 1)[-1], [["t", src, 1.0]], st.line)
                ex.ref(owner_uid, "LINEAGE", src.rsplit(".", 1)[-1], [["t", src, 1.0]], st.line,
                       props={"target": st.target})  # fmt: skip
            for col, pairs in st.col_lineage.items():
                for stable, scol in pairs:
                    ex.ref(owner_uid, "COL_LINEAGE", scol, [["c", f"{stable}.{scol}", 1.0]], st.line,
                           props={"target": f"{st.target}.{col}"})  # fmt: skip
        elif st.kind == "select":
            for src in st.sources:
                ex.ref(owner_uid, "T_READS", src.rsplit(".", 1)[-1], [["t", src, 1.0]], st.line)


def extract(ctx: FileCtx) -> Extraction:
    text = ctx.read_text()
    ex = Extraction(extractor="sql")
    n_lines = text.count("\n") + 1
    rendered, is_dbt = render_dbt(text)
    props: dict[str, Any] = {"loc": n_lines}
    if is_dbt:
        props["dbt"] = True
    ex.node(ctx.uid, K.MODULE, ctx.name, ctx.relpath.rsplit(".", 1)[0].replace("/", "."), ctx.relpath, 1, n_lines,
            "sql", props, body=clip(text, 8000))  # fmt: skip
    if not HAVE_SQLGLOT:
        ex.error = "sqlglot not installed (pip install sqlglot)"
        return ex
    if len(text) > 2_000_000:
        ex.error = "sql file too large to parse"
        return ex
    stmts = analyze_sql(rendered, ctx.options.get("sql_dialect"))
    model = None
    if is_dbt or "/models/" in "/" + ctx.relpath:
        if stmts and all(s.kind == "select" for s in stmts):
            model = ctx.name.rsplit(".", 1)[0]
            # a dbt model is "create view <file stem> as <select>": add its column lineage
            try:
                tree = sqlglot.parse_one(rendered, read=ctx.options.get("sql_dialect"), error_level=ErrorLevel.IGNORE)
                stmts[0].col_lineage = {k: v for k, v in _Lineage(tree).columns(tree).items()
                                        if not k.startswith("_c")}
                stmts[0].kind = "create_view"
                stmts[0].target = model
                stmts[0].columns = [(c, "", {}) for c in stmts[0].col_lineage]
                stmts = stmts[:1]
                model = None
            except Exception:
                pass
    emit_statements(ex, ctx.uid, ctx.uid, ctx.relpath, stmts, default_target=model)
    return ex
