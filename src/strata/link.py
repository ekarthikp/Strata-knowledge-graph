"""Cross-domain linking: the pass that makes one graph out of code, docs,
data and tests.

Everything produced here has ``origin='inferred'`` (or ``resolved`` for
explicit SQL lineage) and a confidence that reflects the evidence:

* **docs -> code/data**  ``MENTIONS`` / ``DOCUMENTS`` from identifiers found in
  prose, scored by how they were written (Sphinx role > inline code > prose)
  and how uniquely they match;
* **code -> data**  ``READS`` / ``WRITES`` from SQL embedded in string
  literals (parsed, not pattern-matched), table and file names passed to data
  access calls, and ``USES_COLUMN`` from column-name literals;
* **data -> data**  ``DERIVES_FROM`` lineage, ``FOREIGN_KEY``, ``JOINABLE``
  (same key name, FK naming conventions, value-sketch overlap) and ``SAME_AS``
  between descriptions of one table in different places;
* **tests -> code**  ``TESTS`` from what each test actually exercises.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from typing import Any

from .extract.sql import analyze_sql
from .model import E, K, NodeRec
from .store import Store
from .textutil import is_distinctive_identifier, gc_paused

_LINK_TYPES = (E.MENTIONS, E.DOCUMENTS, E.LINKS_TO, E.DERIVES_FROM, E.FOREIGN_KEY, "T_READS", "T_WRITES",
               "LINEAGE", "COL_LINEAGE", "SQL", "STR")  # fmt: skip
_SYMBOL_KINDS = (K.MODULE, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD, K.CONSTANT, K.VARIABLE,
                 K.FIELD)  # fmt: skip
_WRITE_HINT = re.compile(r"write|save|insert|upsert|append|to_|put|sink|dump|store|export|create|overwrite|merge", re.I)
_DATA_HINT = re.compile(r"table|read|load|query|sql|select|scan|write|save|insert|sink|source|open|to_|from_|"
                        r"execute|fetch|dataset|parquet|csv|excel|delta|ref", re.I)  # fmt: skip
_DATA_FILE = re.compile(r"\.(csv|tsv|xlsx?|parquet|json|jsonl|ndjson|db|sqlite3?|orc|feather|sql|ya?ml|pdf|md)$", re.I)
_GENERIC_COLS = {"id", "name", "type", "status", "date", "value", "key", "code", "created_at", "updated_at",
                 "description", "title", "timestamp", "time", "count", "amount", "total", "uuid", "index"}  # fmt: skip
_NUMERIC = {"int", "float", "integer", "bigint", "smallint", "long", "double", "decimal", "numeric", "real", "int64",
            "int32", "number"}  # fmt: skip


def _norm_col(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _type_family(t: str | None) -> str:
    t = (t or "").lower()
    base = re.split(r"[\s(<\[]", t, maxsplit=1)[0]
    if base in _NUMERIC or base.startswith(("int", "uint", "float", "decimal", "numeric")):
        return "num"
    if base.startswith(("date", "time")):
        return "time"
    if base in ("", "any", "empty", "formula"):
        return "?"
    return "str"


def _singulars(word: str) -> set[str]:
    w = word.lower()
    out = {w}
    if w.endswith("ies"):
        out.add(w[:-3] + "y")
    if w.endswith("es"):
        out.add(w[:-2])
    if w.endswith("s"):
        out.add(w[:-1])
    return out


class Linker:
    def __init__(self, store: Store):
        self.s = store
        self.db = store.db

    def _load(self) -> None:
        self.sym_q: dict[str, list[int]] = defaultdict(list)
        self.sym_suffix: dict[str, list[int]] = defaultdict(list)
        self.sym_name: dict[str, list[int]] = defaultdict(list)
        self.kind: dict[int, str] = {}
        self.is_test: set[int] = set()
        q = (f"SELECT id, kind, name, qname, props FROM nodes WHERE kind IN ({','.join('?' * len(_SYMBOL_KINDS))})")
        for nid, kind, name, qname, props in self.db.execute(q, _SYMBOL_KINDS):
            self.kind[nid] = kind
            if props and ('"is_test"' in props or '"in_test_file"' in props):
                self.is_test.add(nid)
            if qname:
                self.sym_q[qname].append(nid)
                parts = qname.split(".")
                if kind != K.MODULE:
                    for k in (2, 3):
                        if len(parts) > k:
                            self.sym_suffix[".".join(parts[-k:])].append(nid)
            if kind in (K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD, K.CONSTANT):
                self.sym_name[name].append(nid)
        self.tab_q: dict[str, list[int]] = defaultdict(list)
        self.tab_name: dict[str, list[int]] = defaultdict(list)
        self.tab_art: dict[int, int | None] = {}
        self.tab_src: dict[int, int | None] = {}
        self.tab_label: dict[int, str] = {}
        for nid, name, qname, aid, sid in self.db.execute(
                "SELECT id, name, qname, artifact_id, source_id FROM nodes WHERE kind='table'"):  # fmt: skip
            self.kind[nid] = K.TABLE
            self.tab_q[(qname or name).lower()].append(nid)
            self.tab_name[name.lower()].append(nid)
            self.tab_art[nid], self.tab_src[nid] = aid, sid
            self.tab_label[nid] = name
        self.cols: dict[int, dict[str, int]] = defaultdict(dict)  # table -> lower col -> id
        self.col_name: dict[str, list[int]] = defaultdict(list)
        self.col_table: dict[int, int] = {}
        self.col_props: dict[int, dict[str, Any]] = {}
        self.col_label: dict[int, str] = {}
        for tid, cid, cname, props in self.db.execute(
                "SELECT e.src, n.id, n.name, n.props FROM edges e JOIN nodes n ON n.id=e.dst "
                "WHERE e.type='CONTAINS' AND n.kind='column'"):  # fmt: skip
            self.kind[cid] = K.COLUMN
            self.cols[tid][cname.lower()] = cid
            self.col_name[cname].append(cid)
            self.col_table[cid] = tid
            self.col_label[cid] = cname
            self.col_props[cid] = json.loads(props) if props else {}
        self.file_path: dict[tuple[int | None, str], int] = {}
        self.file_base: dict[str, list[int]] = defaultdict(list)
        self.data_tables: dict[int, list[int]] = defaultdict(list)  # datasource/file -> tables
        for nid, sid, path, kind in self.db.execute(
                "SELECT id, source_id, path, kind FROM nodes WHERE kind IN ('module','document','datasource','file') "
                "AND path IS NOT NULL"):  # fmt: skip
            self.file_path[(sid, path.rstrip("/"))] = nid
            self.file_base[path.rstrip("/").rsplit("/", 1)[-1].lower()].append(nid)
            self.kind.setdefault(nid, kind)
        for src, dst in self.db.execute(
                "SELECT e.src, e.dst FROM edges e JOIN nodes n ON n.id=e.dst JOIN nodes p ON p.id=e.src "
                "WHERE e.type='CONTAINS' AND n.kind='table' AND p.kind IN ('datasource','module','file')"):  # fmt: skip
            self.data_tables[src].append(dst)

    # ------------------------------------------------------------- helpers
    def _pair(self, a: int, b: int) -> tuple[int, int]:
        """A symmetric link's direction, by uid: row ids depend on the order files were written in."""
        cache = self.__dict__.setdefault("_uids", {})
        for i in (a, b):
            if i not in cache:
                r = self.db.execute("SELECT uid FROM nodes WHERE id=?", (i,)).fetchone()
                cache[i] = r[0] if r else ""
        return (a, b) if (cache[a], a) <= (cache[b], b) else (b, a)

    def _put(self, src: int, dst: Any, etype: str, conf: float, line: int | None = None, count: int = 1,
             origin: str = "inferred", props: dict | None = None) -> None:  # fmt: skip
        if src == dst or conf <= 0:
            return
        key = (src, dst, etype)
        cur = self.out.get(key)
        if cur is None:
            self.out[key] = [round(min(conf, 1.0), 3), count, line, origin, props]
        else:
            cur[0] = max(cur[0], round(min(conf, 1.0), 3))
            cur[1] += count

    def _tables(self, name: str, src_art: int | None, src_source: int | None, create: bool = True) -> list[tuple[Any, float]]:
        name = name.strip().strip('`"[]')
        if not name or "__expr__" in name or len(name) > 120 or not re.match(r"^[\w.$\-]+$", name):
            return []
        low = name.lower()
        ids = self.tab_q.get(low) or self.tab_name.get(low.rsplit(".", 1)[-1])
        if ids:
            same = [i for i in ids if self.tab_art.get(i) == src_art] or \
                [i for i in ids if self.tab_src.get(i) == src_source] or ids  # fmt: skip
            same = same[:4]
            return [(i, 1.0 if len(same) == 1 else 0.8) for i in same]
        if not create:
            return []
        return [(("table", low), 0.7)]  # table known only from the SQL text

    def _column(self, table_ids: list, col: str) -> list[int]:
        out = []
        for t in table_ids:
            if isinstance(t, int):
                c = self.cols.get(t, {}).get(col.lower())
                if c is not None:
                    out.append(c)
        return out

    def _mention(self, name: str, style: str) -> tuple[list[int], float]:
        n = name.replace("::", ".").replace("#", ".")
        ids = self.sym_q.get(n)
        if ids:
            return ids[:3], 1.0
        strong = style in ("role", "code")
        if "." in n:
            parts = n.split(".")
            for k in (3, 2):
                if len(parts) >= k:
                    ids = self.sym_suffix.get(".".join(parts[-k:]))
                    if ids:
                        ids = [i for i in ids if i not in self.is_test] or ids
                        if len(ids) == 1:
                            return ids, 0.9
                        if len(ids) <= 3 and strong:
                            return ids, 0.5
            low = n.lower()
            t = self.tab_q.get(low)
            if t:
                return t[:3], 0.9
            tname, _, cname = low.rpartition(".")
            tids = self.tab_q.get(tname) or self.tab_name.get(tname.rsplit(".", 1)[-1], [])
            cids = self._column(tids, cname)
            if cids:
                return cids[:3], 0.9
            return [], 0.0
        ids = self.sym_name.get(n)
        if ids:
            ids = [i for i in ids if i not in self.is_test] or ids
            tops = [i for i in ids if self.kind[i] != K.METHOD] or ids
            if len(tops) == 1 and (strong or is_distinctive_identifier(n)):
                return tops, 0.8
            if len(tops) <= 3 and strong:
                return tops, 0.4
            return [], 0.0
        t = self.tab_name.get(n.lower())
        if t and (strong or is_distinctive_identifier(n)) and len(n) >= 4:
            return t[:3], 0.7
        c = self.col_name.get(n)
        if c and len(c) <= 3 and is_distinctive_identifier(n):
            return c, 0.5
        return [], 0.0

    # ----------------------------------------------------------------- run
    def run(self) -> dict[str, Any]:
        with gc_paused():
            return self._run()

    def _run(self) -> dict[str, Any]:
        t0 = time.time()
        stats: Counter = Counter()
        with self.s.tx():
            self.db.execute("DELETE FROM edges WHERE origin='inferred' OR (origin='resolved' AND type IN "
                            "('DERIVES_FROM','FOREIGN_KEY','LINKS_TO','DOCUMENTS'))")  # fmt: skip
            self._load()
            self.out: dict[tuple, list] = {}
            fn_tables: dict[int, set] = defaultdict(set)
            str_refs: list[tuple[int, str, str, int | None, int | None]] = []
            link_refs = list(self.s.iter_refs(_LINK_TYPES))
            where: dict[str, tuple] = {}
            uids = sorted({r[1] for r in link_refs})
            for k in range(0, len(uids), 900):
                part = uids[k:k + 900]
                for u, i, a, sd in self.db.execute(f"SELECT uid, id, artifact_id, source_id FROM nodes WHERE uid IN "
                                                   f"({','.join('?' * len(part))})", part):  # fmt: skip
                    where[u] = (i, a, sd)
            for _aid, src_uid, rtype, name, cands, line, count, props in link_refs:
                if src_uid not in where:
                    continue
                src, art, sid = where[src_uid]
                stats[f"refs:{rtype}"] += 1
                if rtype in (E.MENTIONS, E.DOCUMENTS):
                    style = props.get("style", "plain")
                    for _, value, conf in cands:
                        ids, mconf = self._mention(value, style)
                        if ids:
                            for i in ids:
                                self._put(src, i, rtype, conf * mconf, line, count,
                                          "resolved" if rtype == E.DOCUMENTS and mconf >= 0.9 else "inferred")  # fmt: skip
                            stats[f"linked:{rtype}"] += 1
                            break
                elif rtype == E.LINKS_TO:
                    dst = self.file_path.get((sid, cands[0][1].rstrip("/"))) if cands else None
                    if dst is not None:
                        self._put(src, dst, E.LINKS_TO, 1.0, line, count, "resolved")
                        stats["linked:LINKS_TO"] += 1
                elif rtype in ("T_READS", "T_WRITES"):
                    for t, conf in self._tables(cands[0][1], art, sid):
                        self._put(src, t, E.READS if rtype == "T_READS" else E.WRITES, conf, line, count, "resolved")
                        fn_tables[src].add(t)
                elif rtype == E.DERIVES_FROM or rtype == E.FOREIGN_KEY:
                    scheme, value, conf = cands[0]
                    if scheme == "t":
                        for t, c2 in self._tables(value, art, sid):
                            self._put(src, t, rtype, conf * c2, line, count, "resolved")
                    elif scheme == "c":
                        tname, _, cname = value.rpartition(".")
                        tids = [t for t, _ in self._tables(tname, art, sid, create=False)]
                        for c in self._column(tids, cname):
                            self._put(src, c, rtype, conf, line, count, "resolved")
                    elif scheme == "tpk":
                        for t, _ in self._tables(value, art, sid, create=False):
                            pk = next((c for c in self.cols.get(t, {}).values() if self.col_props[c].get("pk")), None)
                            if pk is not None:
                                self._put(src, pk, rtype, conf, line, count, "resolved")
                elif rtype == "LINEAGE":
                    for tgt, c1 in self._tables(props.get("target", ""), art, sid):
                        for srct, c2 in self._tables(cands[0][1], art, sid):
                            self._put(tgt, srct, E.DERIVES_FROM, 0.9 * c1 * c2, line, count, "resolved",
                                      {"via": "insert-select"})  # fmt: skip
                elif rtype == "COL_LINEAGE":
                    tt, _, tc = props.get("target", "").rpartition(".")
                    st, _, sc = cands[0][1].rpartition(".")
                    for a in self._column([t for t, _ in self._tables(tt, art, sid, create=False)], tc):
                        for b in self._column([t for t, _ in self._tables(st, art, sid, create=False)], sc):
                            self._put(a, b, E.DERIVES_FROM, 0.9, line, count, "resolved")
                elif rtype == "SQL":
                    for st in analyze_sql(props.get("sql", "")):
                        stats["sql_statements"] += 1
                        if st.target and st.kind != "select":
                            for t, conf in self._tables(st.target, art, sid):
                                self._put(src, t, E.WRITES, 0.9 * conf, line, count)
                                fn_tables[src].add(t)
                                for s2 in st.sources:
                                    for t2, c2 in self._tables(s2, art, sid):
                                        self._put(t, t2, E.DERIVES_FROM, 0.8 * conf * c2, line, 1, "inferred",
                                                  {"via": "embedded-sql"})  # fmt: skip
                        for s2 in st.sources:
                            for t, conf in self._tables(s2, art, sid):
                                self._put(src, t, E.READS, 0.9 * conf, line, count)
                                fn_tables[src].add(t)
                elif rtype == "STR":
                    str_refs.append((src, name, props.get("call", ""), sid, line))
            self._strings(str_refs, fn_tables, stats)
            self._tests(stats)
            self._joinable(stats)
            self._same_as(stats)
            n = self._flush()
        stats["edges"] = n
        stats["seconds"] = round(time.time() - t0, 2)
        return dict(stats)

    def _strings(self, refs: list, fn_tables: dict[int, set], stats: Counter) -> None:
        deferred = []
        for src, lit, call, sid, line in refs:
            low = lit.lower()
            hinted = bool(_DATA_HINT.search(call))
            write = bool(_WRITE_HINT.search(call))
            hit = False
            if _DATA_FILE.search(low) or "/" in lit:
                path = lit.lstrip("./")
                dst = self.file_path.get((sid, path))
                conf = 0.75
                if dst is None:
                    cands = [f for f in self.file_base.get(low.rsplit("/", 1)[-1], [])
                             if self.kind.get(f) in (K.DATASOURCE, K.DOCUMENT, K.FILE)]  # fmt: skip
                    if len(cands) == 1:
                        dst, conf = cands[0], 0.6
                if dst is not None and self.kind.get(dst) in (K.DATASOURCE, K.DOCUMENT, K.FILE):
                    etype = E.WRITES if write else E.READS
                    self._put(src, dst, etype, conf, line)
                    for t in self.data_tables.get(dst, [])[:6]:
                        self._put(src, t, etype, conf * 0.95, line)
                        fn_tables[src].add(t)
                    stats["linked:file_literal"] += 1
                    hit = True
            if not hit and (hinted or "." in lit) and call != "[]":
                ids = self.tab_q.get(low) or (self.tab_name.get(low) if hinted else None)
                if ids and len(low) >= 3:
                    for t in ids[:3]:
                        self._put(src, t, E.WRITES if write else E.READS, 0.6 if hinted else 0.45, line)
                        fn_tables[src].add(t)
                    stats["linked:table_literal"] += 1
                    hit = True
            if not hit and lit in self.col_name:
                deferred.append((src, lit, line))
        for src, lit, line in deferred:
            cids = self.col_name[lit]
            mine = [c for c in cids if self.col_table.get(c) in fn_tables.get(src, ())]
            if mine:
                for c in mine[:3]:
                    self._put(src, c, E.USES_COLUMN, 0.7, line)
                stats["linked:column_literal"] += 1
            elif len(cids) <= 3 and is_distinctive_identifier(lit) and _norm_col(lit) not in _GENERIC_COLS:
                for c in cids:
                    self._put(src, c, E.USES_COLUMN, 0.4, line)
                stats["linked:column_literal"] += 1

    def _tests(self, stats: Counter) -> None:
        tests = [r[0] for r in self.db.execute(
            "SELECT id FROM nodes WHERE kind IN ('function','method') AND props LIKE '%\"is_test\"%'")]  # fmt: skip
        if not tests:
            return
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS _tests(id INTEGER PRIMARY KEY)")
        self.db.execute("DELETE FROM _tests")
        self.db.executemany("INSERT OR IGNORE INTO _tests VALUES(?)", [(t,) for t in tests])
        rows = self.db.execute(
            "SELECT e.src, e.dst, e.confidence, e.line FROM edges e JOIN _tests t ON t.id=e.src "
            "JOIN nodes d ON d.id=e.dst WHERE e.type IN ('CALLS','INSTANTIATES','REFERENCES') "
            "AND d.kind IN ('function','method','class','interface') AND e.confidence >= 0.4").fetchall()  # fmt: skip
        for src, dst, conf, line in rows:
            if dst in self.is_test:
                continue
            self._put(src, dst, E.TESTS, 0.8 * conf, line)
            stats["linked:TESTS"] += 1

    @staticmethod
    def _overlap(a: dict, b: dict) -> float | None:
        """Estimated set *containment* of the smaller column in the larger one.

        Joinability is a containment question (LSH Ensemble, Zhu et al. 2016;
        JOSIE, Zhu et al. 2019): 20 distinct customer ids that all occur among
        60 customers are perfectly joinable although their Jaccard similarity
        is only 0.33. Jaccard is estimated from the bottom-k sketches, then
        converted with the two distinct counts:  |A∩B| = J(|A|+|B|)/(1+J)."""
        sa, sb = a.get("sketch"), b.get("sketch")
        if not sa or not sb:
            return None
        k = min(max(len(sa), len(sb)), 48)
        union = sorted(set(sa) | set(sb))[:k]
        both = set(sa) & set(sb)
        jac = sum(1 for h in union if h in both) / max(1, len(union))
        na, nb = a.get("sketch_n") or len(sa), b.get("sketch_n") or len(sb)
        inter = jac * (na + nb) / (1 + jac)
        return max(0.0, min(1.0, inter / max(1, min(na, nb))))

    def _joinable(self, stats: Counter) -> None:
        groups: dict[str, list[int]] = defaultdict(list)
        for cid, props in self.col_props.items():
            name = self.col_label[cid]
            n = _norm_col(name)
            if n and n not in _GENERIC_COLS and (props.get("key_like") or props.get("pk") or props.get("unique")):
                groups[n].append(cid)
        for n, cids in groups.items():
            if len(cids) < 2 or len(cids) > 40:
                continue
            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    a, b = cids[i], cids[j]
                    if self.col_table[a] == self.col_table[b]:
                        continue
                    pa, pb = self.col_props[a], self.col_props[b]
                    fa, fb = _type_family(pa.get("type")), _type_family(pb.get("type"))
                    if "?" not in (fa, fb) and fa != fb:
                        continue
                    ov = self._overlap(pa, pb)
                    if ov is None:
                        conf, props = 0.5, {"basis": "name+type"}
                    elif ov >= 0.02:
                        conf, props = min(0.95, 0.6 + 0.35 * ov * 2), {"basis": "name+values", "overlap": round(ov, 3)}
                    else:
                        continue  # same name but disjoint values: not joinable
                    self._put(*self._pair(a, b), E.JOINABLE, conf, props=props)
                    stats["linked:JOINABLE"] += 1
        # naming convention: orders.customer_id -> customers.id
        pk_of: dict[int, int] = {}
        for tid, cols in self.cols.items():
            pk = next((c for c in cols.values() if self.col_props[c].get("pk")), None) or cols.get("id")
            if pk is not None:
                pk_of[tid] = pk
        by_singular: dict[str, list[int]] = defaultdict(list)
        for tid in pk_of:
            for sgl in _singulars(self.tab_label[tid]):
                by_singular[sgl].append(tid)
        existing_fk = {(s, d) for (s, d, t) in self.out if t == E.FOREIGN_KEY}
        existing_fk |= set(self.db.execute("SELECT src, dst FROM edges WHERE type='FOREIGN_KEY'").fetchall())
        for cid, name in self.col_label.items():
            m = re.match(r"^(.+?)(?:_id|Id|ID|_key|_fk)$", name)
            if not m:
                continue
            for tid in by_singular.get(m.group(1).lower().rstrip("_"), [])[:4]:
                pk = pk_of[tid]
                if tid == self.col_table[cid] or (cid, pk) in existing_fk:
                    continue
                ov = self._overlap(self.col_props[cid], self.col_props[pk])
                if ov is not None and ov < 0.02:
                    continue
                conf = 0.6 if ov is None else min(0.95, 0.65 + 0.6 * ov)
                self._put(cid, pk, E.JOINABLE, conf, props={"basis": "fk-naming", **({"overlap": round(ov, 3)} if ov is not None else {})})
                stats["linked:JOINABLE"] += 1

    def _same_as(self, stats: Counter) -> None:
        for name, tids in self.tab_name.items():
            if len(tids) < 2 or len(tids) > 6:
                continue
            for i in range(len(tids)):
                for j in range(i + 1, len(tids)):
                    a, b = tids[i], tids[j]
                    if self.tab_art.get(a) == self.tab_art.get(b) and self.tab_art.get(a) is not None:
                        continue
                    ca, cb = set(self.cols.get(a, {})), set(self.cols.get(b, {}))
                    if ca and cb:
                        jac = len(ca & cb) / len(ca | cb)
                        if jac < 0.4:
                            continue
                        conf = 0.5 + 0.45 * jac
                    else:
                        conf = 0.5
                    self._put(*self._pair(a, b), E.SAME_AS, conf, props={"basis": "name+columns"})
                    stats["linked:SAME_AS"] += 1

    def _flush(self) -> int:
        need = {dst for (_s, dst, _t) in self.out if isinstance(dst, tuple)} | \
               {src for (src, _d, _t) in self.out if isinstance(src, tuple)}  # fmt: skip
        ids: dict[tuple, int] = {}
        if need:
            recs = [NodeRec(f"table:{n}", K.TABLE, n.rsplit(".", 1)[-1], n, lang="sql",
                            props={"inferred": True, "defined_in": "sql-text"}, shared=True) for _, n in sorted(need)]  # fmt: skip
            got = self.s.ensure_nodes(recs)
            ids = {("table", uid.split(":", 1)[1]): nid for uid, nid in got.items()}
        rows = []
        for (src, dst, etype), (conf, count, line, origin, props) in self.out.items():
            s = ids.get(src) if isinstance(src, tuple) else src
            d = ids.get(dst) if isinstance(dst, tuple) else dst
            if s is None or d is None or s == d:
                continue
            rows.append((s, d, etype, conf, origin, None, line, count, json.dumps(props) if props else None))
        self.s.add_edges(rows)
        # placeholder tables nobody refers to any more
        dead = ("SELECT id FROM nodes WHERE kind='table' AND artifact_id IS NULL AND uid LIKE 'table:%' "
                "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
        self.s.delete_texts_of(dead)
        self.db.execute("DELETE FROM nodes WHERE kind='table' AND artifact_id IS NULL AND uid LIKE 'table:%' "
                        "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
        self.s._uid_cache.clear()
        return len(rows)
