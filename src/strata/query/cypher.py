"""StrataQL: a read-only Cypher subset executed on the in-memory graph.

Agents already write Cypher fluently, so the query surface is the familiar
pattern language rather than a new DSL::

    MATCH (t:test)-[:TESTS]->(f:function)-[:CALLS*1..3]->(g)-[:READS|WRITES]->(tb:table)
    WHERE tb.name = "orders" AND f.path STARTS WITH "src/"
    RETURN DISTINCT t.qname, f.qname, g.qname LIMIT 20

Supported: multiple MATCH patterns, labels (kinds and groups such as
``:symbol``, ``:callable``, ``:test``), property maps, typed / directed /
undirected relationships, variable-length paths ``*m..n``, path variables,
WHERE with AND/OR/NOT, comparisons, ``=~``, ``IN``, ``STARTS WITH``,
``ENDS WITH``, ``CONTAINS``, ``IS [NOT] NULL``; RETURN with DISTINCT,
aggregates (count, collect, min, max, sum, avg), ORDER BY, SKIP, LIMIT.

Deliberate differences from Neo4j Cypher, chosen so agents cannot blow up a
query by accident:

* a variable-length relationship without a path variable matches each
  reachable *endpoint* once (shortest hop distance), not every distinct path;
* every query runs under a step budget and a timeout and reports
  ``truncated`` instead of running away;
* there is no write syntax at all.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterator

import numpy as np

from ..graph import Graph
from ..model import ALL_KINDS, CALLABLE_KINDS, LABEL_GROUPS
from ..store import Store


class CypherError(ValueError):
    pass


_TOKEN = re.compile(
    r"""\s+|//[^\n]*|
    (?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")|
    (?P<num>\d+(?:\.\d+)?)|
    (?P<id>[A-Za-z_][A-Za-z0-9_]*|`[^`]+`)|
    (?P<op><=|>=|<>|!=|=~|\.\.|[()\[\]{}:,.|*\-<>=+$])""",
    re.X,
)
_KEYWORDS = {"MATCH", "WHERE", "RETURN", "DISTINCT", "ORDER", "BY", "ASC", "DESC", "SKIP", "LIMIT", "AND", "OR",
             "NOT", "IN", "IS", "NULL", "STARTS", "ENDS", "WITH", "CONTAINS", "AS", "TRUE", "FALSE", "OPTIONAL"}  # fmt: skip
_AGGS = {"count", "collect", "min", "max", "sum", "avg"}
_UNSUPPORTED = {"DELETE", "DETACH", "SET", "CREATE", "MERGE", "REMOVE", "UNWIND", "CALL", "FOREACH", "UNION"}
_SQL_COLS = {"name", "qname", "uid", "path", "kind", "lang"}


@dataclass
class NodePat:
    var: str | None
    labels: list[str]
    props: dict[str, Any]


@dataclass
class RelPat:
    var: str | None
    types: list[str]
    direction: str  # out | in | both (as written, left to right)
    lo: int = 1
    hi: int = 1
    varlen: bool = False


@dataclass
class PathPat:
    var: str | None
    nodes: list[NodePat] = field(default_factory=list)
    rels: list[RelPat] = field(default_factory=list)


@dataclass
class Query:
    patterns: list[PathPat]
    where: Any
    returns: list[tuple[Any, str]]
    distinct: bool
    order: list[tuple[Any, bool]]
    skip: int
    limit: int | None


class _Parser:
    def __init__(self, text: str):
        self.text = text
        self.toks: list[tuple[str, Any, int]] = []
        pos = 0
        while pos < len(text):
            m = _TOKEN.match(text, pos)
            if not m:
                raise CypherError(f"unexpected character {text[pos]!r} at position {pos}")
            if m.lastgroup == "str":
                raw = m.group("str")
                self.toks.append(("str", bytes(raw[1:-1], "utf-8").decode("unicode_escape") if "\\" in raw else raw[1:-1], pos))
            elif m.lastgroup == "num":
                s = m.group("num")
                self.toks.append(("num", float(s) if "." in s else int(s), pos))
            elif m.lastgroup == "id":
                s = m.group("id")
                if s.startswith("`"):
                    self.toks.append(("id", s[1:-1], pos))
                elif s.upper() in _KEYWORDS:
                    self.toks.append(("kw", s.upper(), pos))
                else:
                    self.toks.append(("id", s, pos))
            elif m.lastgroup == "op":
                self.toks.append(("op", m.group("op"), pos))
            pos = m.end()
        self.i = 0

    # -- token helpers
    def peek(self, k: int = 0) -> tuple[str, Any, int]:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else ("eof", None, len(self.text))

    def at(self, kind: str, val: Any = None, k: int = 0) -> bool:
        t = self.peek(k)
        return t[0] == kind and (val is None or t[1] == val)

    def take(self, kind: str, val: Any = None) -> Any:
        t = self.peek()
        if t[0] != kind or (val is not None and t[1] != val):
            want = val if val is not None else kind
            raise CypherError(f"expected {want!r} at position {t[2]}, found {t[1]!r}")
        self.i += 1
        return t[1]

    def opt(self, kind: str, val: Any = None) -> bool:
        if self.at(kind, val):
            self.i += 1
            return True
        return False

    def name(self) -> str:
        t = self.peek()
        if t[0] in ("id", "kw"):
            self.i += 1
            return str(t[1])
        raise CypherError(f"expected a name at position {t[2]}, found {t[1]!r}")

    # -- grammar
    def parse(self) -> Query:
        patterns: list[PathPat] = []
        if self.at("kw", "OPTIONAL"):
            raise CypherError("OPTIONAL MATCH is not supported")
        self.take("kw", "MATCH")
        patterns.append(self.pattern())
        while True:
            if self.opt("op", ","):
                patterns.append(self.pattern())
            elif self.at("kw", "MATCH"):
                self.i += 1
                patterns.append(self.pattern())
            else:
                break
        where = None
        if self.opt("kw", "WHERE"):
            where = self.expr()
        t = self.peek()
        if (t[0] == "id" and str(t[1]).upper() in _UNSUPPORTED) or (t[0] == "kw" and t[1] == "WITH"):
            raise CypherError(f"{str(t[1]).upper()} is not supported: StrataQL is read-only "
                              "(MATCH ... [WHERE ...] RETURN ... [ORDER BY ...] [SKIP n] [LIMIT n])")
        self.take("kw", "RETURN")
        distinct = self.opt("kw", "DISTINCT")
        returns = [self.ret_item()]
        while self.opt("op", ","):
            returns.append(self.ret_item())
        order: list[tuple[Any, bool]] = []
        if self.opt("kw", "ORDER"):
            self.take("kw", "BY")
            while True:
                e = self.expr()
                desc = False
                if self.opt("kw", "DESC"):
                    desc = True
                else:
                    self.opt("kw", "ASC")
                order.append((e, desc))
                if not self.opt("op", ","):
                    break
        skip, limit = 0, None
        if self.opt("kw", "SKIP"):
            skip = int(self.take("num"))
        if self.opt("kw", "LIMIT"):
            limit = int(self.take("num"))
        if not self.at("eof"):
            t = self.peek()
            raise CypherError(f"unexpected {t[1]!r} at position {t[2]} (write clauses and WITH/UNWIND are not supported)")
        return Query(patterns, where, returns, distinct, order, skip, limit)

    def ret_item(self) -> tuple[Any, str]:
        start = self.peek()[2]
        e = self.expr()
        end = self.peek()[2]
        alias = self.text[start:end].strip()
        if self.opt("kw", "AS"):
            alias = self.name()
        return e, alias

    def pattern(self) -> PathPat:
        pvar = None
        if self.at("id") and self.at("op", "=", 1):
            pvar = self.name()
            self.take("op", "=")
        pp = PathPat(pvar)
        pp.nodes.append(self.node())
        while self.at("op", "-") or self.at("op", "<"):
            pp.rels.append(self.rel())
            pp.nodes.append(self.node())
        return pp

    def node(self) -> NodePat:
        self.take("op", "(")
        var = None
        if self.at("id"):
            var = self.name()
        labels: list[str] = []
        if self.opt("op", ":"):
            labels.append(self.name().lower())
            while self.opt("op", "|"):
                self.opt("op", ":")
                labels.append(self.name().lower())
        props: dict[str, Any] = {}
        if self.opt("op", "{"):
            while not self.at("op", "}"):
                k = self.name()
                self.take("op", ":")
                props[k] = self.literal()
                if not self.opt("op", ","):
                    break
            self.take("op", "}")
        self.take("op", ")")
        return NodePat(var, labels, props)

    def rel(self) -> RelPat:
        left = self.opt("op", "<")
        self.take("op", "-")
        var, types, lo, hi, varlen = None, [], 1, 1, False
        if self.opt("op", "["):
            if self.at("id"):
                var = self.name()
            if self.opt("op", ":"):
                types.append(self.name().upper())
                while self.opt("op", "|"):
                    self.opt("op", ":")
                    types.append(self.name().upper())
            if self.opt("op", "*"):
                varlen = True
                lo, hi = 1, 8
                if self.at("num"):
                    lo = hi = int(self.take("num"))
                    if self.opt("op", ".."):
                        hi = int(self.take("num")) if self.at("num") else 8
                elif self.opt("op", ".."):
                    hi = int(self.take("num")) if self.at("num") else 8
                if lo > hi or hi > 12:
                    raise CypherError("variable-length bounds must satisfy lo <= hi <= 12")
            self.take("op", "]")
        self.take("op", "-")
        right = self.opt("op", ">")
        if left and right:
            raise CypherError("a relationship cannot point both ways")
        return RelPat(var, types, "in" if left else "out" if right else "both", lo, hi, varlen)

    def literal(self) -> Any:
        t = self.peek()
        if t[0] in ("str", "num"):
            self.i += 1
            return t[1]
        if t[0] == "op" and t[1] == "-" and self.at("num", None, 1):
            self.i += 2
            return -self.toks[self.i - 1][1]
        if t[0] == "kw" and t[1] in ("TRUE", "FALSE", "NULL"):
            self.i += 1
            return {"TRUE": True, "FALSE": False, "NULL": None}[t[1]]
        if t[0] == "op" and t[1] == "[":
            self.i += 1
            items = []
            while not self.at("op", "]"):
                items.append(self.literal())
                if not self.opt("op", ","):
                    break
            self.take("op", "]")
            return items
        raise CypherError(f"expected a literal at position {t[2]}, found {t[1]!r}")

    def expr(self) -> Any:
        e = self.and_()
        while self.opt("kw", "OR"):
            e = ("or", e, self.and_())
        return e

    def and_(self) -> Any:
        e = self.not_()
        while self.opt("kw", "AND"):
            e = ("and", e, self.not_())
        return e

    def not_(self) -> Any:
        if self.opt("kw", "NOT"):
            return ("not", self.not_())
        return self.cmp()

    def cmp(self) -> Any:
        a = self.operand()
        t = self.peek()
        if t[0] == "op" and t[1] in ("=", "<>", "!=", "<", ">", "<=", ">=", "=~"):
            self.i += 1
            return ("cmp", t[1], a, self.operand())
        if t[0] == "kw":
            if t[1] == "IN":
                self.i += 1
                return ("cmp", "in", a, self.operand())
            if t[1] == "CONTAINS":
                self.i += 1
                return ("cmp", "contains", a, self.operand())
            if t[1] in ("STARTS", "ENDS"):
                self.i += 1
                self.take("kw", "WITH")
                return ("cmp", "starts" if t[1] == "STARTS" else "ends", a, self.operand())
            if t[1] == "IS":
                self.i += 1
                neg = self.opt("kw", "NOT")
                self.take("kw", "NULL")
                return ("isnull", a, neg)
        return a

    def operand(self) -> Any:
        t = self.peek()
        if t[0] == "op" and t[1] == "(":
            self.i += 1
            e = self.expr()
            self.take("op", ")")
            return e
        if t[0] == "id":
            if self.at("op", "(", 1):
                fn = self.name().lower()
                self.take("op", "(")
                distinct = self.opt("kw", "DISTINCT")
                args: list[Any] = []
                if self.opt("op", "*"):
                    args.append(("star",))
                elif not self.at("op", ")"):
                    args.append(self.expr())
                    while self.opt("op", ","):
                        args.append(self.expr())
                self.take("op", ")")
                return ("func", fn, args, distinct)
            var = self.name()
            if self.opt("op", "."):
                return ("prop", var, self.name())
            return ("var", var)
        return ("lit", self.literal())


def _vars(e: Any) -> set[str]:
    if not isinstance(e, tuple):
        return set()
    if e[0] in ("prop", "var"):
        return {e[1]}
    out: set[str] = set()
    for x in e[1:]:
        if isinstance(x, tuple):
            out |= _vars(x)
        elif isinstance(x, list):
            for y in x:
                out |= _vars(y)
    return out


def _has_agg(e: Any) -> bool:
    if not isinstance(e, tuple):
        return False
    if e[0] == "func" and e[1] in _AGGS:
        return True
    return any(_has_agg(x) if isinstance(x, tuple) else any(_has_agg(y) for y in x) if isinstance(x, list) else False
               for x in e[1:])  # fmt: skip


def _conjuncts(e: Any) -> list[Any]:
    if isinstance(e, tuple) and e[0] == "and":
        return _conjuncts(e[1]) + _conjuncts(e[2])
    return [e] if e is not None else []


class _Budget(Exception):
    pass


class Cypher:
    def __init__(self, store: Store, graph: Graph):
        self.store = store
        self.g = graph

    # ------------------------------------------------------------ public api
    def run(self, text: str, default_limit: int = 50, max_steps: int = 2_000_000, timeout: float = 15.0,
            min_conf: float = 0.0) -> dict[str, Any]:  # fmt: skip
        t0 = time.time()
        q = _Parser(text).parse()
        g = self.g.refresh()
        self._nodes: dict[int, Any] = {}
        self._steps = 0
        self._max_steps = max_steps
        self._deadline = t0 + timeout
        self._min_conf = min_conf
        self._q = q
        conj = _conjuncts(q.where)
        self._single: dict[str, list[Any]] = {}
        self._multi: list[tuple[set[str], Any]] = []
        for c in conj:
            vs = _vars(c)
            if len(vs) == 1:
                self._single.setdefault(next(iter(vs)), []).append(c)
            else:
                self._multi.append((vs, c))
        node_vars = {n.var for p in q.patterns for n in p.nodes if n.var}
        self._node_vars = node_vars
        self._late = [c for var, cs in self._single.items() if var not in node_vars for c in cs]
        limit = q.limit if q.limit is not None else default_limit
        agg = any(_has_agg(e) for e, _ in q.returns)
        truncated = False
        rows: list[tuple] = []
        keyed: dict[tuple, list] = {}
        seen: set = set()
        need = None if (agg or q.order) else q.skip + limit
        try:
            for b in self._match_all(q.patterns, 0, {}):
                if not all(self._truth(c, b) for vs, c in self._multi):
                    continue
                if self._late and not all(self._truth(c, b) for c in self._late):
                    continue
                if agg:
                    self._accumulate(keyed, q.returns, b)
                    continue
                row = tuple(self._project(e, b) for e, _ in q.returns)
                if q.distinct:
                    k = _hashable(row)
                    if k in seen:
                        continue
                    seen.add(k)
                if q.order:
                    rows.append((tuple(self._order_key(e, b, row, q) for e, _ in q.order), row))
                else:
                    rows.append(row)
                if need is not None and len(rows) >= need:
                    truncated = q.limit is None
                    break
                if len(rows) >= 200_000:
                    truncated = True
                    break
        except _Budget:
            truncated = True
        if agg:
            if not keyed and all(_has_agg(e) for e, _ in q.returns):
                keyed[()] = [[], [None] * len(q.returns)]  # count(*) over nothing is 0, not no rows
            final = [self._finish(q.returns, st) for st in keyed.values()]
            if q.order:
                cols = [a for _, a in q.returns]
                keys = []
                for e, _ in q.order:
                    idx = self._order_col(e, q, cols)
                    keys.append(idx)
                for idx, (_, desc) in reversed(list(zip(keys, q.order))):
                    final.sort(key=lambda r: _sortable(r[idx]), reverse=desc)
            out_rows = final
        elif q.order:
            for i, (_, desc) in reversed(list(enumerate(q.order))):
                rows.sort(key=lambda r: _sortable(r[0][i]), reverse=desc)
            out_rows = [r[1] for r in rows]
        else:
            out_rows = rows
        total = len(out_rows)
        out_rows = out_rows[q.skip : q.skip + limit]
        res = {
            "columns": [a for _, a in q.returns],
            "rows": [list(r) for r in out_rows],
            "row_count": len(out_rows),
            "truncated": truncated or (total > q.skip + limit and q.limit is None),
            "stats": {"steps": self._steps, "ms": round((time.time() - t0) * 1000, 1)},
        }
        if q.limit is None and total > limit:
            res["note"] = f"no LIMIT given: showing first {limit} rows"
        return res

    # --------------------------------------------------------------- matching
    def _tick(self, n: int = 1) -> None:
        self._steps += n
        if self._steps > self._max_steps or (self._steps & 0x3FF) < n and time.time() > self._deadline:
            raise _Budget()

    def _label_mask(self, labels: list[str]) -> np.ndarray | None:
        if not labels:
            return None
        g = self.g
        mask = np.zeros(g.n, dtype=bool)
        for lb in labels:
            if lb == "test":
                mask |= g.is_test & g.kind_mask(CALLABLE_KINDS)
            elif lb in LABEL_GROUPS:
                mask |= g.kind_mask(LABEL_GROUPS[lb])
            elif lb in ALL_KINDS:
                mask |= g.kind_mask([lb])
            else:
                raise CypherError(f"unknown label :{lb}. Kinds: {', '.join(sorted(ALL_KINDS))}; "
                                  f"groups: {', '.join(sorted(LABEL_GROUPS))}, test")  # fmt: skip
        return mask

    def _node(self, i: int):
        n = self._nodes.get(i)
        if n is None:
            n = self.store.node(self.g.node_id(i))
            if len(self._nodes) > 300_000:
                self._nodes.clear()
            self._nodes[i] = n
        return n

    def _sql_filters(self, np_: NodePat) -> tuple[list[str], list[Any], bool]:
        """Index-friendly conditions for anchor selection. Returns (sql, params, selective)."""
        conds: list[str] = []
        params: list[Any] = []
        selective = False
        for k, v in np_.props.items():
            if k in _SQL_COLS:
                conds.append(f"{k}=?")
                params.append(v)
                selective = selective or k in ("uid", "qname", "name", "path")
        for c in self._single.get(np_.var or "", []):
            if not (isinstance(c, tuple) and c[0] == "cmp" and c[2][0] == "prop" and c[2][2] in _SQL_COLS and c[3][0] == "lit"):
                continue
            col, val, op = c[2][2], c[3][1], c[1]
            if op == "=":
                conds.append(f"{col}=?")
                params.append(val)
                selective = selective or col in ("uid", "qname", "name", "path")
            elif op == "in" and isinstance(val, list) and val:
                conds.append(f"{col} IN ({','.join('?' * len(val))})")
                params += val
                selective = selective or col in ("uid", "qname", "name", "path")
            elif op in ("starts", "ends", "contains") and isinstance(val, str):
                esc = val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                conds.append(f"{col} LIKE ? ESCAPE '\\'")
                params.append({"starts": esc + "%", "ends": "%" + esc, "contains": "%" + esc + "%"}[op])
        return conds, params, selective

    def _candidates(self, np_: NodePat, b: dict) -> tuple[float, Any]:
        """(estimated count, lazily evaluated candidate index array)."""
        if np_.var and np_.var in b:
            return 1.0, lambda: np.asarray([b[np_.var]], dtype=np.int64)
        g = self.g
        conds, params, selective = self._sql_filters(np_)
        mask = self._label_mask(np_.labels)

        def load() -> np.ndarray:
            if conds:
                ids = [r[0] for r in self.store.db.execute(f"SELECT id FROM nodes WHERE {' AND '.join(conds)}", params)]
                idx = g.idx_many(ids)
                return idx[mask[idx]] if mask is not None else idx
            if mask is not None:
                return np.nonzero(mask)[0]
            return np.arange(g.n, dtype=np.int64)

        if selective:
            return 5.0, load
        if conds:
            return min(2000.0, g.n / 20), load
        if mask is not None:
            return float(mask.sum()), load
        return float(g.n) * 2, load

    def _node_ok(self, np_: NodePat, i: int, b: dict, mask: np.ndarray | None) -> bool:
        if np_.var and np_.var in b and b[np_.var] != i:
            return False
        if mask is not None and not mask[i]:
            return False
        if np_.props:
            n = self._node(i)
            for k, v in np_.props.items():
                if n is None or n.get(k) != v:
                    return False
        if np_.var and np_.var not in b:
            conds = self._single.get(np_.var)
            if conds:
                b2 = dict(b)
                b2[np_.var] = i
                return all(self._truth(c, b2) for c in conds)
        return True

    def _match_all(self, patterns: list[PathPat], k: int, b: dict) -> Iterator[dict]:
        if k == len(patterns):
            yield b
            return
        for b2 in self._match_path(patterns[k], b):
            yield from self._match_all(patterns, k + 1, b2)

    def _match_path(self, pp: PathPat, b: dict) -> Iterator[dict]:
        ests = [self._candidates(n, b) for n in pp.nodes]
        a = min(range(len(ests)), key=lambda i: ests[i][0])
        masks = [self._label_mask(n.labels) for n in pp.nodes]
        tmasks = [self.g.type_mask(r.types) for r in pp.rels]
        for r in pp.rels:
            for t in r.types:
                if t not in self.g.ecode:
                    raise CypherError(f"unknown relationship type :{t}. Types: {', '.join(sorted(self.g.ecode))}")
        need_path = pp.var is not None
        for start in ests[a][1]():
            start = int(start)
            self._tick()
            if not self._node_ok(pp.nodes[a], start, b, masks[a]):
                continue
            b0 = dict(b)
            if pp.nodes[a].var:
                b0[pp.nodes[a].var] = start
            for b1, right_steps in self._walk(pp, a, start, +1, b0, masks, tmasks, need_path):
                for b2, left_steps in self._walk(pp, a, start, -1, b1, masks, tmasks, need_path):
                    if need_path:
                        steps = [(s[1], s[0], s[2], s[3], not s[4]) for s in reversed(left_steps)] + right_steps
                        b3 = dict(b2)
                        b3[pp.var] = ("path", start if not left_steps else left_steps[-1][1], steps)
                        yield b3
                    else:
                        yield b2

    def _walk(self, pp: PathPat, pos: int, node: int, sign: int, b: dict, masks, tmasks, need_path: bool,
              acc: list | None = None) -> Iterator[tuple[dict, list]]:  # fmt: skip
        """Extend the match from pattern position ``pos`` towards one end."""
        acc = acc or []
        nxt = pos + sign
        if nxt < 0 or nxt >= len(pp.nodes):
            yield b, acc
            return
        ri = pos if sign > 0 else pos - 1
        rel = pp.rels[ri]
        d = rel.direction
        if sign < 0 and d != "both":
            d = "in" if d == "out" else "out"
        target = pp.nodes[nxt]
        if rel.varlen and not need_path and not rel.var:
            res = self.g.bfs([node], d, rel.types or None, rel.hi, self._min_conf)
            depth = res["depth"]
            order = res["order"]
            self._tick(len(order))
            sel = order[(depth[order] >= rel.lo) & (depth[order] <= rel.hi)]
            if masks[nxt] is not None:
                sel = sel[masks[nxt][sel]]
            for j in sel:
                j = int(j)
                if not self._node_ok(target, j, b, None):
                    continue
                b2 = b
                if target.var and target.var not in b:
                    b2 = dict(b)
                    b2[target.var] = j
                yield from self._walk(pp, nxt, j, sign, b2, masks, tmasks, need_path, acc)
            return
        if rel.varlen:
            yield from self._varlen(pp, nxt, node, d, rel, tmasks[ri], sign, b, masks, tmasks, need_path, acc)
            return
        for nb, et, cf, fwd in self.g.neighbors(node, d, tmasks[ri], self._min_conf):
            self._tick()
            if not self._node_ok(target, nb, b, masks[nxt]):
                continue
            b2 = b
            if (target.var and target.var not in b) or rel.var:
                b2 = dict(b)
                if target.var:
                    b2[target.var] = nb
                if rel.var:
                    edge = ("rel", node if fwd else nb, nb if fwd else node, et, cf)
                    if rel.var in b and b[rel.var] != edge:
                        continue
                    b2[rel.var] = edge
                    conds = self._single.get(rel.var)
                    if conds and not all(self._truth(c, b2) for c in conds):
                        continue
            step = [(node, nb, self.g.etypes[et], cf, fwd)] if need_path else []
            yield from self._walk(pp, nxt, nb, sign, b2, masks, tmasks, need_path, acc + step)

    def _varlen(self, pp, nxt, start, d, rel, tmask, sign, b, masks, tmasks, need_path, acc) -> Iterator[tuple[dict, list]]:
        target = pp.nodes[nxt]
        stack: list[tuple[int, list, frozenset]] = [(start, [], frozenset([start]))]
        while stack:
            node, steps, seen = stack.pop()
            depth = len(steps)
            if depth >= rel.lo and (depth > 0 or rel.lo == 0) and self._node_ok(target, node, b, masks[nxt]):
                b2 = b
                if target.var and target.var not in b:
                    b2 = dict(b)
                    b2[target.var] = node
                yield from self._walk(pp, nxt, node, sign, b2, masks, tmasks, need_path, acc + steps)
            if depth >= rel.hi:
                continue
            for nb, et, cf, fwd in self.g.neighbors(node, d, tmask, self._min_conf):
                self._tick()
                if nb in seen:
                    continue
                stack.append((nb, steps + [(node, nb, self.g.etypes[et], cf, fwd)], seen | {nb}))

    # ------------------------------------------------------------- evaluation
    def _prop(self, val: Any, key: str) -> Any:
        if isinstance(val, (int, np.integer)):
            i = int(val)
            if key == "rank":
                return round(float(self.g.rank()[i]), 3)
            n = self._node(i)
            if n is None:
                return None
            if key == "source":
                return self.store.source_name(n.source_id)
            if key in ("doc", "signature", "body", "code"):
                sig, doc, body = self.store.text(n.id)
                return {"doc": doc, "signature": sig, "body": body, "code": body}[key] or None
            if key in ("in_degree", "out_degree"):
                csr = self.g.rev if key == "in_degree" else self.g.fwd
                return int(csr[0][i + 1] - csr[0][i])
            return n.get(key)
        if isinstance(val, tuple) and val and val[0] == "rel":
            _, s, d, et, cf = val
            if key == "type":
                return self.g.etypes[et]
            if key == "confidence":
                return round(float(cf), 3)
            row = self.store.edge(self.g.node_id(s), self.g.node_id(d), self.g.etypes[et])
            if row is None:
                return None
            return {"origin": row[4], "line": row[5], "count": row[6]}.get(key)
        if isinstance(val, tuple) and val and val[0] == "path" and key == "length":
            return len(val[2])
        if isinstance(val, dict):
            return val.get(key)
        return None

    def _eval(self, e: Any, b: dict) -> Any:
        tag = e[0]
        if tag == "lit":
            return e[1]
        if tag == "var":
            if e[1] not in b:
                raise CypherError(f"unknown variable {e[1]!r}")
            return b[e[1]]
        if tag == "prop":
            if e[1] not in b:
                raise CypherError(f"unknown variable {e[1]!r}")
            return self._prop(b[e[1]], e[2])
        if tag == "func":
            fn, args = e[1], e[2]
            if fn in _AGGS:
                raise CypherError(f"aggregate {fn}() is only allowed in RETURN")
            vals = [self._eval(a, b) for a in args]
            v = vals[0] if vals else None
            if fn == "type":
                return self._prop(v, "type")
            if fn == "id":
                return self._prop(v, "uid")
            if fn == "labels":
                k = self._prop(v, "kind")
                return [k] if k else []
            if fn in ("length", "size"):
                if isinstance(v, tuple) and v and v[0] == "path":
                    return len(v[2])
                return len(v) if v is not None and hasattr(v, "__len__") else None
            if fn in ("lower", "tolower"):
                return v.lower() if isinstance(v, str) else v
            if fn in ("upper", "toupper"):
                return v.upper() if isinstance(v, str) else v
            if fn == "coalesce":
                return next((x for x in vals if x is not None), None)
            if fn == "exists":
                return v is not None
            if fn == "nodes" and isinstance(v, tuple) and v[0] == "path":
                return [self._label(v[1])] + [self._label(s[1]) for s in v[2]]
            if fn == "relationships" and isinstance(v, tuple) and v[0] == "path":
                return [s[2] for s in v[2]]
            if fn == "tostring":
                return None if v is None else str(self._out(v))
            raise CypherError(f"unknown function {fn}()")
        if tag in ("cmp", "and", "or", "not", "isnull"):
            return self._truth(e, b)
        raise CypherError(f"cannot evaluate {tag}")

    def _truth(self, e: Any, b: dict) -> bool:
        tag = e[0]
        if tag == "and":
            return self._truth(e[1], b) and self._truth(e[2], b)
        if tag == "or":
            return self._truth(e[1], b) or self._truth(e[2], b)
        if tag == "not":
            return not self._truth(e[1], b)
        if tag == "isnull":
            return (self._eval(e[1], b) is None) != e[2]
        if tag == "cmp":
            op = e[1]
            x, y = self._eval(e[2], b), self._eval(e[3], b)
            if op == "in":
                return isinstance(y, (list, tuple)) and x in y
            if x is None or y is None:
                return False
            try:
                if op == "=":
                    return x == y
                if op in ("<>", "!="):
                    return x != y
                if op == "<":
                    return x < y
                if op == ">":
                    return x > y
                if op == "<=":
                    return x <= y
                if op == ">=":
                    return x >= y
                if op == "=~":
                    return re.fullmatch(str(y), str(x)) is not None
                if op == "contains":
                    return str(y) in str(x) if not isinstance(x, list) else y in x
                if op == "starts":
                    return str(x).startswith(str(y))
                if op == "ends":
                    return str(x).endswith(str(y))
            except (TypeError, re.error):
                return False
        return bool(self._eval(e, b))

    def _out(self, v: Any) -> Any:
        if isinstance(v, (int, np.integer)) and not isinstance(v, bool):
            return v
        if isinstance(v, tuple) and v:
            if v[0] == "rel":
                _, s, d, et, cf = v
                return {"type": self.g.etypes[et], "from": self._node(s).uid, "to": self._node(d).uid,
                        "confidence": round(float(cf), 3)}  # fmt: skip
            if v[0] == "path":
                parts = [self._label(v[1])]
                for _a, nb, et, _cf, fwd in v[2]:
                    parts.append(f"-[{et}]->" if fwd else f"<-[{et}]-")
                    parts.append(self._label(nb))
                return " ".join(parts)
        if isinstance(v, list):
            return [self._out(x) for x in v]
        return v

    def _label(self, i: int) -> str:
        n = self._node(i)
        return (n.qname or n.name) if n and n.kind not in ("chunk", "section", "commit") else (n.uid if n else "?")

    # ------------------------------------------------------------- aggregates
    def _project(self, e: Any, b: dict) -> Any:
        """Evaluate a RETURN expression; bare node variables become brief dicts."""
        if e[0] == "var" and e[1] in self._node_vars:
            n = self._node(b[e[1]])
            return n.brief() if n else None
        return self._out(self._eval(e, b))

    def _accumulate(self, keyed: dict, returns: list, b: dict) -> None:
        key_vals = []
        for e, _ in returns:
            if not _has_agg(e):
                key_vals.append(self._project(e, b))
        k = _hashable(tuple(key_vals))
        st = keyed.get(k)
        if st is None:
            st = keyed[k] = [key_vals, [None] * len(returns)]
        for i, (e, _) in enumerate(returns):
            if not _has_agg(e):
                continue
            if e[0] != "func" or e[1] not in _AGGS:
                raise CypherError("aggregates cannot be nested inside other expressions")
            fn, args, distinct = e[1], e[2], e[3]
            v = True if (args and args[0] == ("star",)) else (self._project(args[0], b) if args else True)
            if v is None:
                continue
            cur = st[1][i]
            if fn == "count":
                if distinct:
                    cur = cur or set()
                    cur.add(_hashable(v))
                else:
                    cur = (cur or 0) + 1
            elif fn == "collect":
                cur = cur if cur is not None else ([], set())
                hk = _hashable(v)
                if (not distinct or hk not in cur[1]) and len(cur[0]) < 200:
                    cur[0].append(v)
                    cur[1].add(hk)
            elif fn == "min":
                cur = v if cur is None or _sortable(v) < _sortable(cur) else cur
            elif fn == "max":
                cur = v if cur is None or _sortable(v) > _sortable(cur) else cur
            elif fn in ("sum", "avg"):
                cur = cur or [0.0, 0]
                if isinstance(v, (int, float)):
                    cur[0] += v
                    cur[1] += 1
            st[1][i] = cur

    def _finish(self, returns: list, st: list) -> tuple:
        key_vals, aggs = st
        out = []
        ki = 0
        for i, (e, _) in enumerate(returns):
            if not _has_agg(e):
                out.append(key_vals[ki])
                ki += 1
                continue
            cur, fn = aggs[i], e[1]
            if fn == "count":
                out.append(len(cur) if isinstance(cur, set) else (cur or 0))
            elif fn == "collect":
                out.append(cur[0] if cur else [])
            elif fn == "sum":
                out.append(cur[0] if cur else 0)
            elif fn == "avg":
                out.append(round(cur[0] / cur[1], 4) if cur and cur[1] else None)
            else:
                out.append(cur)
        return tuple(out)

    def _order_col(self, e: Any, q: Query, cols: list[str]) -> int:
        if e[0] == "var" and e[1] in cols:
            return cols.index(e[1])
        for i, (re_, _) in enumerate(q.returns):
            if re_ == e:
                return i
        raise CypherError("with aggregation, ORDER BY must name a returned column or alias")

    def _order_key(self, e: Any, b: dict, row: tuple, q: Query) -> Any:
        cols = [a for _, a in q.returns]
        if e[0] == "var" and e[1] in cols and e[1] not in b:
            return row[cols.index(e[1])]
        return self._out(self._eval(e, b))


def _hashable(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return tuple(_hashable(x) for x in v)
    if isinstance(v, dict):
        return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
    if isinstance(v, set):
        return frozenset(v)
    return v


def _sortable(v: Any) -> tuple:
    if v is None:
        return (2, 0)
    if isinstance(v, bool):
        return (0, int(v))
    if isinstance(v, (int, float)):
        return (0, v)
    return (1, str(v))
