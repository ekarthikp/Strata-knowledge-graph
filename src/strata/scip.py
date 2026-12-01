"""SCIP import: compiler-grade reference resolution for any language.

`SCIP <https://github.com/sourcegraph/scip>`_ is the code-intelligence index
format emitted by compiler-backed indexers (scip-typescript, scip-java,
scip-python, rust-analyzer, scip-clang, scip-go, ...). An index lists, for
every identifier occurrence, the exact symbol it denotes.

Strata uses a SCIP index as an **oracle for its own references**: the
tree-sitter / AST extractors still decide *what kind* of reference something
is (call, inheritance, type use) and *which function it sits in*; SCIP decides
*what it points at*. The result is the same typed graph with heuristic
resolution replaced by the compiler's answer (confidence 1.0), plus external
symbols with their package and version.

The reader below decodes the protobuf wire format directly, so no protobuf
runtime or generated code is needed.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Iterator

from .store import Store

DDL = """
CREATE TABLE IF NOT EXISTS oracle(
  source_id INTEGER NOT NULL, path TEXT NOT NULL, line INTEGER NOT NULL, name TEXT NOT NULL,
  tpath TEXT, tline INTEGER, tname TEXT, ext TEXT);
CREATE INDEX IF NOT EXISTS oracle_key ON oracle(source_id, path, line, name);
CREATE TABLE IF NOT EXISTS oracle_rel(
  source_id INTEGER NOT NULL, spath TEXT, sline INTEGER, sname TEXT, tpath TEXT, tline INTEGER, tname TEXT);
"""

_DESC = re.compile(r"(`(?:[^`]|``)+`|[\w+\-$]+)(\((?:[\w+\-$]*)\)\.|[/#.:!])|\[[^\]]*\]|\((?:`(?:[^`]|``)+`|[\w+\-$]+)\)")


# ------------------------------------------------------------------ protobuf
def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = val = 0
    while True:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7


def fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    """Yield (field_number, wire_type, value) for one protobuf message."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        num, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(buf, i)
        elif wt == 2:
            ln, i = _varint(buf, i)
            v = buf[i : i + ln]
            i += ln
        elif wt == 1:
            v = buf[i : i + 8]
            i += 8
        elif wt == 5:
            v = buf[i : i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wt}")
        yield num, wt, v


def _packed(buf: bytes) -> list[int]:
    out, i = [], 0
    while i < len(buf):
        v, i = _varint(buf, i)
        out.append(v)
    return out


def _occurrence(buf: bytes) -> tuple[int, int, int, str, int]:
    """(start line 0-based, start char, end char or -1 if multi-line, symbol, roles)."""
    line, c0, c1, symbol, roles = -1, 0, -1, "", 0
    rng: list[int] = []
    for num, wt, v in fields(buf):
        if num == 1:
            rng = _packed(v) if wt == 2 else rng + [v]
        elif num == 2:
            symbol = v.decode("utf-8", "replace")
        elif num == 3:
            roles = v
        elif num == 8:  # SingleLineRange {line, start_character, end_character}
            vals = {n2: v2 for n2, _w2, v2 in fields(v)}
            line, c0, c1 = vals.get(1, 0), vals.get(2, 0), vals.get(3, 0)
        elif num == 9:  # MultiLineRange {start_line, start_character, end_line, end_character}
            vals = {n2: v2 for n2, _w2, v2 in fields(v)}
            line, c0, c1 = vals.get(1, 0), vals.get(2, 0), -1
    if len(rng) == 3:
        line, c0, c1 = rng
    elif len(rng) >= 4:
        line, c0, c1 = rng[0], rng[1], (rng[3] if rng[2] == rng[0] else -1)
    return line, c0, c1, symbol, roles


def _symbol_info(buf: bytes) -> tuple[str, list[str]]:
    symbol, impls = "", []
    for num, _wt, v in fields(buf):
        if num == 1:
            symbol = v.decode("utf-8", "replace")
        elif num == 4:
            rs, impl = "", False
            for n2, _w2, v2 in fields(v):
                if n2 == 1:
                    rs = v2.decode("utf-8", "replace")
                elif n2 == 3:
                    impl = bool(v2)
            if rs and impl:
                impls.append(rs)
    return symbol, impls


def parse_symbol(symbol: str) -> tuple[str, str, list[str]] | None:
    """``(package, version, [descriptor names])`` for a global symbol, None for locals."""
    if not symbol or symbol.startswith("local "):
        return None
    parts = symbol.split(" ", 4)
    if len(parts) < 5:
        return None
    _scheme, _manager, package, version, desc = parts
    names = []
    for m in _DESC.finditer(desc):
        if m.group(1) is None:
            continue  # type parameter / parameter: not part of the definition path
        nm = m.group(1).strip("`").replace("``", "`")
        names.append(nm)
    return ("" if package == "." else package), ("" if version == "." else version), names


def display_name(names: list[str]) -> str:
    """Identifier as it appears in source (constructors answer to the class name)."""
    for nm in reversed(names):
        if nm not in ("<constructor>", "<init>", "<clinit>", "constructor", "new"):
            return nm
    return names[-1] if names else ""


_FILEISH = re.compile(r"\.(d\.ts|[cm]?[jt]sx?|py|pyi|java|kt|go|rs|rb|php|cs|scala|h|hpp|c|cc|cpp)$")


def external_name(package: str, names: list[str]) -> str:
    """Readable ``package.Type.member`` for a symbol defined outside the index."""
    keep = [n.strip('"') for n in names if not n.startswith("<") and not _FILEISH.search(n.strip('"'))]
    pkg = (package or "?").replace(" ", "")
    return ".".join([pkg] + [k for k in keep if k and k != pkg])[:160]


# -------------------------------------------------------------------- import
def _written(lines: list[str] | None, line: int, c0: int, c1: int) -> str | None:
    """The identifier as written at an occurrence (handles import aliases and locals)."""
    if lines is None or c1 <= c0 or not (0 <= line < len(lines)):
        return None
    tok = lines[line][c0:c1].strip("`'\"")
    return tok if tok and len(tok) <= 120 and not any(ch.isspace() for ch in tok) else None


def load(store: Store, source_id: int, scip_path: str, root: str | None = None, path_prefix: str = "") -> dict[str, Any]:
    """Read a SCIP index into the oracle tables for one source.

    With ``root`` (the source checkout) each occurrence is keyed by the name
    *as written in the file*, so aliased imports and document-local symbols
    line up with Strata's own references."""
    import os

    with open(scip_path, "rb") as f:
        data = f.read()
    store.db.executescript("DROP TABLE IF EXISTS oracle_tmp;" + DDL)
    cols = [r[1] for r in store.db.execute("PRAGMA table_info(oracle)")]
    if "tname" not in cols:  # table from an older Strata
        store.db.executescript("DROP TABLE oracle; DROP TABLE IF EXISTS oracle_rel;" + DDL)
    defs: dict[str, tuple[str, int, str | None]] = {}
    refs: list[tuple[str, int, str, str | None]] = []
    impls: list[tuple[str, str]] = []
    n_docs = 0
    for num, _wt, doc in fields(data):
        if num != 2:
            continue
        n_docs += 1
        path = ""
        occs = []
        for n2, _w2, v2 in fields(doc):
            if n2 == 1:
                path = v2.decode("utf-8", "replace")
            elif n2 == 2:
                occs.append(v2)
            elif n2 == 3:
                sym, rel = _symbol_info(v2)
                impls.extend((sym, r) for r in rel)
        lines = None
        if root:
            try:
                with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
                    lines = fh.read().split("\n")
            except OSError:
                lines = None
        path = path_prefix + path
        for o in occs:
            line, c0, c1, symbol, roles = _occurrence(o)
            if line < 0 or not symbol:
                continue
            if symbol.startswith("local "):
                symbol = f"local {path} {symbol[6:]}"  # locals are scoped to their document
            written = _written(lines, line, c0, c1)
            if roles & 1:
                defs.setdefault(symbol, (path, line + 1, written))
            else:
                refs.append((path, line + 1, symbol, written))
    rows = []
    cache: dict[str, tuple[str | None, str | None, int | None, str | None, str | None]] = {}
    for path, line, symbol, written in refs:
        hit = cache.get(symbol)
        if hit is None:
            d = defs.get(symbol)
            if symbol.startswith("local "):
                if d is None:
                    continue
                hit = (None, d[0], d[1], d[2], None)
            else:
                ps = parse_symbol(symbol)
                if ps is None or not ps[2]:
                    continue
                name = display_name(ps[2])
                hit = (name, d[0], d[1], d[2] or name, None) if d is not None else \
                    (name, None, None, None, external_name(ps[0], ps[2]))
            cache[symbol] = hit
        name = written or hit[0]
        if name:
            rows.append((source_id, path, line, name, hit[1], hit[2], hit[3], hit[4]))
    rel_rows = []
    for sym, target in impls:
        a, b = defs.get(sym), defs.get(target)
        pa, pb = parse_symbol(sym), parse_symbol(target)
        if a and b and pa and pb and pa[2] and pb[2]:
            rel_rows.append((source_id, a[0], a[1], a[2] or display_name(pa[2]), b[0], b[1], b[2] or display_name(pb[2])))
    with store.tx():
        store.db.execute("DELETE FROM oracle WHERE source_id=?", (source_id,))
        store.db.execute("DELETE FROM oracle_rel WHERE source_id=?", (source_id,))
        store.db.executemany("INSERT INTO oracle VALUES(?,?,?,?,?,?,?,?)", rows)
        store.db.executemany("INSERT INTO oracle_rel VALUES(?,?,?,?,?,?,?)", rel_rows)
    return {"documents": n_docs, "definitions": len(defs), "references": len(rows), "implementations": len(rel_rows),
            "sha": hashlib.sha1(data).hexdigest()}  # fmt: skip


def has_oracle(store: Store) -> bool:
    r = store.db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='oracle'").fetchone()
    return bool(r) and store.db.execute("SELECT 1 FROM oracle LIMIT 1").fetchone() is not None
