"""Answers shaped for an agent that would otherwise grep.

Watching models use the graph showed where their context goes: finding the
occurrences of a name is cheap (`rg name`), turning each hit into "which
function is this inside?" is not (they dump every ``def`` line of every file),
and they repeat the search with grep anyway because nothing tells them whether
the graph's list is complete.

So these commands answer in one short line per result, and each one carries its
own text check: the graph's answer is compared with a plain scan of the indexed
files for the same name, and anything the graph does not account for is listed.
"""
from __future__ import annotations

import bisect
import json
import os
import re
from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any, Iterable

from .model import E, K, Node

if TYPE_CHECKING:
    from .api import Strata

SYMBOL_KINDS = (K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE)
_TEXT_KINDS = (K.MODULE, K.FILE, K.DOCUMENT)
_MAX_FILE = 2_000_000
_COMMENT = re.compile(r"^\s*(#|//|--|\*|/\*)")
_IMPORT = re.compile(r"^\s*(from\s+\S+\s+import\b|import\b|use\b|require\b|#include\b|export\s*\{)|\bimport\s*\(|\brequire\s*\(")


def qual(n: Node) -> str:
    """``Class.method`` as written after ``::`` in the uid; ``<module>`` for file-level code."""
    if "::" in n.uid:
        return re.sub(r"#\d+$", "", n.uid.split("::", 1)[1])
    return "<module>" if n.kind in _TEXT_KINDS else n.name


def is_test(n: Node) -> bool:
    return bool(n.props.get("is_test") or n.props.get("in_test_file")) or bool(
        n.path and re.search(r"(^|/)(tests?|spec|__tests__)/|(^|/)(test_[^/]+|[^/]+_test)\.\w+$", n.path))


# a line that starts with a return type and then the name and `(`: `void f(void)`, `static int *f(int a);`
_C_DECL = re.compile(r"^\s*(?P<lead>(?:[A-Za-z_]\w*(?:\s*<[^<>;()]*>)?[\s*&]+)+)(?P<name>[A-Za-z_]\w*)\s*\(")
_NOT_TYPE = frozenset({"return", "else", "case", "goto", "sizeof", "new", "delete", "throw", "await", "yield", "typeof",
                       "print", "not", "and", "or", "in", "is", "if", "while", "for", "do", "assert", "raise", "echo"})


_CFAM_EXT = (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".java", ".cs", ".kt", ".scala", ".m", ".mm")


def _cfam(path: str) -> bool:
    """C-family source, where `type name(` starts a definition or prototype."""
    return (path or "").lower().endswith(_CFAM_EXT)

class Structure:
    def __init__(self, kg: "Strata"):
        self.kg = kg
        self.db = kg.store.db
        self._spans: dict[tuple, tuple[list[int], list[tuple[int, int, int]]]] = {}
        self._shadow: dict[tuple, bool] = {}

    # ------------------------------------------------------------- locations
    def _file_spans(self, sid: int | None, path: str):
        key = (sid, path)
        if key not in self._spans:
            rows = self.db.execute(
                f"SELECT start_line, end_line, id FROM nodes WHERE source_id IS ? AND path=? AND start_line IS NOT NULL "
                f"AND kind IN ({','.join('?' * len(SYMBOL_KINDS))}) ORDER BY start_line, end_line DESC",
                (sid, path, *SYMBOL_KINDS)).fetchall()  # fmt: skip
            spans = [(r[0], r[1] or r[0], r[2]) for r in rows]
            self._spans[key] = ([s[0] for s in spans], spans)
        return self._spans[key]

    def enclosing(self, sid: int | None, path: str, line: int) -> int | None:
        """Innermost function / method / class whose span contains ``line``."""
        starts, spans = self._file_spans(sid, path)
        i = bisect.bisect_right(starts, line) - 1
        best = None
        while i >= 0:
            st, en, nid = spans[i]
            if st <= line <= en and (best is None or en - st < best[0]):
                best = (en - st, nid)
            if best is not None and line - st > 4000:
                break
            i -= 1
        return best[1] if best else None

    def _module_of(self, sid: int | None, path: str) -> int | None:
        r = self.db.execute("SELECT id FROM nodes WHERE source_id IS ? AND path=? AND kind IN ('module','file','document') "
                            "ORDER BY kind='module' DESC LIMIT 1", (sid, path)).fetchone()  # fmt: skip
        return r[0] if r else None

    def where(self, locations: Iterable[str]) -> list[dict]:
        """``path:line`` -> the symbol that line is inside."""
        out = []
        for loc in locations:
            m = re.match(r"^(.*?):(\d+)$", loc.strip())
            if not m:
                out.append({"at": loc, "error": "expected path:line"})
                continue
            path, line = m.group(1).lstrip("./"), int(m.group(2))
            row = self.db.execute("SELECT source_id, path FROM nodes WHERE (path=? OR path LIKE ?) AND kind IN ('module','file','document') "
                                  "ORDER BY length(path) LIMIT 1", (path, "%/" + path)).fetchone()  # fmt: skip
            if row is None:
                out.append({"at": loc, "error": "no such indexed file"})
                continue
            nid = self.enclosing(row[0], row[1], line)
            n = self.kg.store.node(nid) if nid is not None else None
            out.append({"at": f"{row[1]}:{line}", "symbol": qual(n) if n else "<module>", "kind": n.kind if n else "module",
                        "span": f"{n.start_line}-{n.end_line}" if n else None})  # fmt: skip
        return out

    # ------------------------------------------------------------- text scan
    def mentions(self, name: str, source_id: int | None = None) -> tuple[list[tuple], bool]:
        """Every line of the indexed text files that contains ``name`` as a whole word:
        (source id, path, line number, text, where) with where = code | docstring | doc (a non-code file).
        The flag says whether all sources could be read from disk."""
        hits, complete = self.mentions_many([name], source_id)
        return hits[name], complete

    def mentions_many(self, names: Iterable[str], source_id: int | None = None) -> tuple[dict[str, list[tuple]], bool]:
        """``mentions`` for several names in one pass over the files."""
        names = list(dict.fromkeys(names))
        needles = [(n, n.encode("utf-8"), re.compile(r"(?<![\w$])" + re.escape(n) + r"(?![\w$])")) for n in names]
        hits: dict[str, list[tuple]] = {n: [] for n in names}
        complete = True
        roots: dict[int | None, str | None] = {}
        q = (f"SELECT source_id, path, max(kind='module') FROM nodes WHERE path IS NOT NULL AND kind IN "
             f"({','.join('?' * len(_TEXT_KINDS))}) GROUP BY source_id, path")  # fmt: skip
        for sid, path, is_code in self.db.execute(q, _TEXT_KINDS).fetchall():
            if source_id is not None and sid != source_id:
                continue
            if sid not in roots:
                roots[sid] = self.kg.store.source_root(sid)
            root = roots[sid]
            full = os.path.join(root, path) if root else None
            if not full or not os.path.isfile(full):
                complete = False
                continue
            try:
                if os.path.getsize(full) > _MAX_FILE:
                    continue
                data = open(full, "rb").read()
            except OSError:
                complete = False
                continue
            want = [(n, pat) for n, nb, pat in needles if nb in data]
            if not want:
                continue
            in_str = False  # inside a triple-quoted string (a docstring, nearly always)
            py = path.endswith(".py")
            for i, line in enumerate(data.decode("utf-8", "replace").split("\n"), 1):
                quotes = (line.count('"""') + line.count("'''")) if py else 0
                for n, pat in want:
                    m = pat.search(line) if n in line else None
                    if m:
                        where = "doc" if not is_code else "docstring" if (in_str or quotes) else "code"
                        if where == "docstring" and line.count("{", 0, m.start()) > line.count("}", 0, m.start()):
                            where = "code"  # `{name(...)}` inside a triple-quoted f-string runs
                        hits[n].append((sid, path, i, line.strip(), where))
                if quotes % 2:
                    in_str = not in_str
        for lst in hits.values():
            lst.sort(key=lambda h: (h[1], h[2]))
        return hits, complete

    @staticmethod
    def classify(name: str, text: str, cfam: bool = False) -> str:
        """What one line does with the name: definition, call, import, mention (used as a value), or one of
        the look-alikes that are not the symbol at all - keyword (``name=``), attribute (``x.name``), string."""
        if _COMMENT.match(text):
            return "comment"
        if re.search(r"\b(def|fn|func|function|class|struct|trait|interface)\s+" + re.escape(name) + r"\b", text):
            return "definition"
        m = _C_DECL.match(text) if cfam else None
        if m and m.group("name") == name and m.group("lead").split()[0] not in _NOT_TYPE:
            # `void name(...)` / `static int *name(void);`: a C-family definition or prototype, not a call
            return "declaration" if text.rstrip().endswith(";") else "definition"
        best = None
        rank = {"call": 0, "mention": 1, "import": 2, "keyword": 3, "attribute": 3, "string": 4}
        is_import = bool(_IMPORT.search(text)) or bool(re.fullmatch(r"[\w\s,()\\]+", text) and ("," in text or text.endswith(")")))
        for m in re.finditer(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", text):
            before, after = text[: m.start()], text[m.end():]
            quoted = (before.count('"') - before.count('\\"')) % 2 == 1 or (before.count("'") - before.count("\\'")) % 2 == 1
            if quoted:
                kind = "string"
            elif re.match(r"\s*(?:::<[^>]*>)?\(", after):
                kind = "call"
            elif is_import:
                kind = "import"
            elif re.match(r"\s*=(?!=)", after) and not before.rstrip().endswith("."):
                kind = "keyword"  # `f(name=..)` or an assignment to a variable of that name
            elif re.fullmatch(r"[\w\s,*]*", before) and re.match(r"[\w\s,*]*=(?!=)", after):
                kind = "keyword"  # `a, name, b = ...`
            elif re.match(r"\s*:(?!:)", after):
                kind = "keyword"  # a dict key or an annotated field
            elif before.endswith(".") and not (re.match(r"\s*(?!" + re.escape(name) + r"\b)[A-Za-z_]\w*\s*=\s*[\w.]*\.$", before)
                                              and not after.strip()):  # fmt: skip
                kind = "attribute"  # `row.name` - but `alias = module.name` stays a mention
            else:
                kind = "mention"
            if best is None or rank[kind] < rank[best]:
                best = kind
        return best or "mention"

    # ---------------------------------------------------------------- callers
    def callers(self, ref: str, depth: int = 1, min_conf: float = 0.0, tests: bool = True, check: bool = True) -> dict:
        kg = self.kg
        target = kg.resolve(ref, kinds=[K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE]) if isinstance(ref, str) else kg.resolve(ref)
        types = (E.CALLS, E.INSTANTIATES)
        seen = {target.id}
        frontier = {target.id: target}
        items: list[dict] = []
        for d in range(1, max(1, min(depth, 4)) + 1):
            if not frontier:
                break
            marks = ",".join("?" * len(frontier))
            rows = self.db.execute(
                f"SELECT src, dst, max(confidence), min(line) FROM edges WHERE dst IN ({marks}) AND type IN (?,?) AND confidence>=? "
                f"GROUP BY src, dst", (*frontier, *types, min_conf)).fetchall()  # fmt: skip
            nodes = kg.store.nodes({r[0] for r in rows})
            nxt: dict[int, Node] = {}
            for src, dst, conf, line in sorted(rows, key=lambda r: (nodes[r[0]].path or "", r[3] or 0) if r[0] in nodes else ("", 0)):
                n = nodes.get(src)
                if n is None or (not tests and is_test(n)):
                    continue
                if d > 1 and src in seen:
                    continue
                items.append({"id": src, "path": n.path, "line": line or n.start_line, "symbol": qual(n), "kind": n.kind,
                              "confidence": round(conf, 2), "depth": d, "via": qual(frontier[dst]) if d > 1 else None,
                              "test": is_test(n)})  # fmt: skip
                if src not in seen and n.kind in (K.FUNCTION, K.METHOD):
                    nxt[src] = n
                seen.add(src)
            frontier = nxt
        # Dispatch: a call bound to a method this one overrides can run this one (`self.send()` written in a
        # mixin reaches `Session.send`), and a call bound to an override of this method runs in place of it.
        if target.kind == K.METHOD:
            direct = {it["id"] for it in items if it["depth"] == 1}
            for rel_id, route in self._override_family(target.id):
                rel = kg.store.nodes({rel_id}).get(rel_id)
                if rel is None:
                    continue
                for src, conf, line in self.db.execute(
                        "SELECT src, max(confidence), min(line) FROM edges WHERE dst=? AND type='CALLS' AND confidence>=? "
                        "GROUP BY src", (rel_id, min_conf)).fetchall():  # fmt: skip
                    n = kg.store.nodes({src}).get(src)
                    if n is None or src in direct or src == target.id or (not tests and is_test(n)):
                        continue
                    direct.add(src)
                    items.append({"id": src, "path": n.path, "line": line or n.start_line, "symbol": qual(n), "kind": n.kind,
                                  "confidence": round(conf, 2), "depth": 1, "via": None, "test": is_test(n),
                                  "route": f"{route} {qual(rel)}"})  # fmt: skip
        out: dict[str, Any] = {"target": target, "callers": items, "depth": depth}
        if isinstance(ref, str):
            out["same_name"] = [x for x in kg._alternatives(ref, target) if "::" in x][:4]
        if check:
            first = {it["id"] for it in items if it["depth"] == 1}
            out["check"] = self._check_calls(target, first, tests)
            for it in items:
                if it["depth"] == 1 and it["id"] in out["check"]["lines"]:
                    it["lines"] = out["check"]["lines"][it["id"]]
            if depth > 1:  # the same accounting for each function whose callers were followed
                mids = [it for it in items if it["depth"] == 1 and it["kind"] in (K.FUNCTION, K.METHOD)]
                nodes = kg.store.nodes({it["id"] for it in mids})
                hits, complete = self.mentions_many({nodes[it["id"]].name for it in mids if it["id"] in nodes})
                second = defaultdict(set)
                for r in self.db.execute(
                        f"SELECT src, dst FROM edges WHERE type IN ('CALLS','INSTANTIATES') AND dst IN ({','.join('?' * len(mids))})",
                        [it["id"] for it in mids]) if mids else ():  # fmt: skip
                    second[r[1]].add(r[0])
                deep = []
                for it in mids:
                    n = nodes.get(it["id"])
                    if n is None:
                        continue
                    c = self._check_calls(n, second[it["id"]], tests, hits[n.name], complete)
                    deep.append({"symbol": it["symbol"], "path": it["path"], "call_sites": c["call_sites"], "unbound": c["unbound"],
                                 "elsewhere": c["elsewhere"]})  # fmt: skip
                out["check_depth2"] = deep
        return out

    def _override_family(self, mid: int, limit: int = 12) -> list[tuple[int, str]]:
        """Methods this one overrides ("via base"), and methods that override it ("via override"), transitively."""
        out: list[tuple[int, str]] = []
        for col, other, route in (("src", "dst", "via base"), ("dst", "src", "via override")):
            seen, todo = {mid}, [mid]
            while todo and len(out) < limit:
                cur = todo.pop()
                for (nxt,) in self.db.execute(f"SELECT {other} FROM edges WHERE type='OVERRIDES' AND {col}=?", (cur,)):
                    if nxt not in seen:
                        seen.add(nxt)
                        todo.append(nxt)
                        out.append((nxt, route))
        return out

    def _shadows(self, enc: int, name: str) -> bool:
        """Does function ``enc`` have a parameter or local variable called ``name``?"""
        key = (enc, name)
        if key not in self._shadow:
            sig, _doc, body = self.kg.store.text(enc)
            w = re.escape(name)
            self._shadow[key] = bool(
                (sig and re.search(r"[(,]\s*\*{0,2}" + w + r"\s*[:=,)]", sig))
                or (body and re.search(r"^\s*(?:[\w, ]+,\s*)?" + w + r"\s*(?:,[\w, ]+)?\s*(?::[^=\n]+)?=(?!=)|\bfor\s+[\w, ]*\b" + w + r"\b[\w, ]*\s+in\b|\bas\s+" + w + r"\b",
                                        body, re.M)))  # fmt: skip
        return self._shadow[key]

    def _check_calls(self, target: Node, callers: set[int], tests: bool, hits: list[tuple] | None = None,
                     complete: bool = True) -> dict:  # fmt: skip
        """Account for every line that contains the target's name: which are calls inside the known callers,
        which are calls the graph did not link, and what the rest are."""
        name = target.name
        if hits is None:
            hits, complete = self.mentions(name, None)
        hits = list(hits)
        # `from m import name as other`: calls are then written `other(` in that file
        aliases: list[dict] = []
        for sid, path, line, text, where in list(hits):
            m = re.search(r"(?<![\w$])" + re.escape(name) + r"\s+as\s+([A-Za-z_]\w*)", text) if where == "code" else None
            if m and m.group(1) != name:
                aliases.append({"path": path, "line": line, "alias": m.group(1)})
                extra, _ = self.mentions(m.group(1), sid)
                hits += [(s2, p2, l2, t2.replace(m.group(1) + "(", name + "("), w2) for s2, p2, l2, t2, w2 in extra
                         if p2 == path and l2 != line and re.search(re.escape(m.group(1)) + r"\s*\(", t2)]  # fmt: skip
        same_name = {r[0] for r in self.db.execute("SELECT id FROM nodes WHERE name=? AND id<>?", (name, target.id))}
        nodes_cache: dict[int, Node | None] = {}

        def node_at(sid, path, line):
            enc = self.enclosing(sid, path, line) or self._module_of(sid, path)
            if enc is not None and enc not in nodes_cache:
                nodes_cache[enc] = self.kg.store.node(enc)
            return enc, (nodes_cache.get(enc) if enc is not None else None)

        call_sites = 0
        lines_by_caller: dict[int, list[int]] = defaultdict(list)
        unbound: list[dict] = []
        elsewhere: Counter = Counter()
        counts: Counter = Counter()
        listed: list[dict] = []
        configured: list[dict] = []
        for sid, path, line, text, where in sorted(set(hits), key=lambda h: (h[1], h[2])):
            kind = self.classify(name, text, _cfam(path)) if where == "code" else where
            if path.endswith(".arxml") and kind not in ("comment",):
                kind = "config"  # an AUTOSAR configuration naming the function (a callback): see `configured` above
            if kind == "definition":
                counts["definition"] += 1
                continue
            if kind == "string" and re.search(r"\{[^{}]*(?<![\w$])" + re.escape(name) + r"\s*\(", text):
                kind = "call"  # an f-string placeholder
            enc, en = node_at(sid, path, line)
            if en is not None and not tests and is_test(en):
                continue
            if kind == "mention" and enc is not None and enc != target.id and self._shadows(enc, name):
                kind = "local"  # a parameter or local variable of that function happens to share the name
            if kind == "config":
                counts["config"] += 1
                row = self.db.execute("SELECT props FROM nodes WHERE path=? AND lang='arxml' AND start_line<=? AND end_line>=? "
                                      "ORDER BY start_line DESC, end_line LIMIT 1", (path, line, line)).fetchone()  # fmt: skip
                owner = json.loads(row[0] or "{}").get("ar_path", "") if row else ""
                configured.append({"path": path, "line": line, "text": owner or text.strip()[:96]})
                continue
            if kind != "call":
                counts[kind] += 1
                if kind == "mention":  # the name used as a value: where an indirect call would start
                    listed.append({"path": path, "line": line, "symbol": qual(en) if en else "<module>", "text": text[:96]})
                continue
            call_sites += 1
            if enc in callers:
                lines_by_caller[enc].append(line)
                continue
            bound = None
            if enc is not None and same_name:
                marks = ",".join("?" * len(same_name))
                r = self.db.execute(f"SELECT dst FROM edges WHERE src=? AND type IN ('CALLS','INSTANTIATES') AND dst IN ({marks}) LIMIT 1",
                                    (enc, *same_name)).fetchone()  # fmt: skip
                bound = r[0] if r else None
            if bound is not None:
                b = self.kg.store.node(bound)
                elsewhere[(b.qname or b.name) if b else "?"] += 1
            elif enc == target.id:
                counts["recursive"] += 1
                call_sites -= 1
            else:
                unbound.append({"path": path, "line": line, "symbol": qual(en) if en else "<module>", "text": text[:110]})
        return {"call_sites": call_sites, "unbound": unbound, "elsewhere": dict(elsewhere), "counts": dict(counts),
                "mentions": listed, "configured": configured, "aliases": aliases, "lines": {k: sorted(set(v)) for k, v in lines_by_caller.items()},
                "scanned_all_files": complete}  # fmt: skip

    # ------------------------------------------------------------------- refs
    # ---------------------------------------------------------------- callees
    def callees(self, ref: str, depth: int = 1, min_conf: float = 0.0, tests: bool = True) -> dict:
        """What a function calls (or constructs), to ``depth`` hops; outside code (stdlib, packages) listed apart."""
        kg = self.kg
        target = kg.resolve(ref, kinds=[K.FUNCTION, K.METHOD, K.CLASS, K.INTERFACE]) if isinstance(ref, str) else kg.resolve(ref)
        seen = {target.id}
        frontier = {target.id: target}
        items: list[dict] = []
        outside: dict[str, int] = {}
        for d in range(1, max(1, min(depth, 4)) + 1):
            if not frontier:
                break
            marks = ",".join("?" * len(frontier))
            rows = self.db.execute(
                f"SELECT src, dst, max(confidence), group_concat(DISTINCT line) FROM edges WHERE src IN ({marks}) "
                f"AND type IN ('CALLS','INSTANTIATES') AND confidence>=? GROUP BY src, dst", (*frontier, min_conf)).fetchall()  # fmt: skip
            nodes = kg.store.nodes({r[1] for r in rows})
            nxt: dict[int, Node] = {}
            for src, dst, conf, lines in sorted(rows, key=lambda r: (nodes[r[1]].path or "~", nodes[r[1]].start_line or 0)
                                                 if r[1] in nodes else ("~", 0)):  # fmt: skip
                n = nodes.get(dst)
                if n is None or dst in seen or (not tests and is_test(n)):
                    continue
                seen.add(dst)
                if n.kind in (K.EXTERNAL, K.PACKAGE) or not n.path:
                    if d == 1:
                        outside[n.qname or n.name] = outside.get(n.qname or n.name, 0) + 1
                    continue
                at = sorted({int(x) for x in str(lines or "").split(",") if x.strip().isdigit()})
                items.append({"id": dst, "path": n.path, "line": n.start_line, "symbol": qual(n), "kind": n.kind,
                              "confidence": round(conf, 2), "depth": d, "via": qual(frontier[src]) if d > 1 else None,
                              "called_at": at, "test": is_test(n)})  # fmt: skip
                if n.kind in (K.FUNCTION, K.METHOD):
                    nxt[dst] = n
            frontier = nxt
        return {"target": target, "callees": items, "outside": sorted(outside), "depth": depth}

    def refs(self, name: str, limit: int = 300) -> dict:
        """Every textual occurrence of a name, each with the symbol it is inside and what the graph binds it to."""
        hits, complete = self.mentions(name, None)
        # a qualified name (`E.SAME_AS`, `Class::attr`) is looked up by its last part, keeping the definitions it names
        parts = [p for p in re.split(r"::|\.", name) if p]
        short = parts[-1] if parts else name
        defs = {r[0]: r[1] for r in self.db.execute("SELECT id, coalesce(qname, name) FROM nodes WHERE name=?", (short,))}
        if len(parts) > 1:
            want = ".".join(parts)
            defs = {i: q for i, q in defs.items() if q == want or q.replace("::", ".").endswith("." + want)}
        rows = []
        for sid, path, line, text, where in hits[:limit]:
            kind = self.classify(name, text, _cfam(path)) if where == "code" else where
            if path.endswith(".arxml") and kind not in ("comment",):
                kind = "config"  # an AUTOSAR configuration naming the function (a callback): see `configured` above
            enc = self.enclosing(sid, path, line)
            en = self.kg.store.node(enc) if enc is not None else None
            bound = None
            if kind == "call" and defs:
                src = enc if enc is not None else self._module_of(sid, path)
                marks = ",".join("?" * len(defs))
                r = self.db.execute(f"SELECT dst FROM edges WHERE src=? AND dst IN ({marks}) AND type IN ('CALLS','INSTANTIATES')",
                                    (src, *defs)).fetchall() if src is not None else []  # fmt: skip
                if len(r) == 1:
                    bound = defs[r[0][0]]
            rows.append({"path": path, "line": line, "symbol": qual(en) if en else "<module>", "what": kind, "bound_to": bound,
                         "text": text[:100]})  # fmt: skip
        return {"name": name, "total": len(hits), "shown": len(rows), "definitions": sorted(set(defs.values())),
                "occurrences": rows, "scanned_all_files": complete}  # fmt: skip

    # ------------------------------------------------------------ table users
    def table_users(self, ref: str, tests: bool = True, check: bool = True) -> dict:
        kg = self.kg
        table = kg.resolve(ref, kinds=[K.TABLE])
        rows = self.db.execute("SELECT src, type, min(line), max(confidence) FROM edges WHERE dst=? AND type IN ('READS','WRITES') "
                               "GROUP BY src, type", (table.id,)).fetchall()  # fmt: skip
        nodes = kg.store.nodes({r[0] for r in rows})
        by: dict[int, dict] = {}
        for src, etype, line, conf in rows:
            n = nodes.get(src)
            if n is None or n.kind not in (*SYMBOL_KINDS, *_TEXT_KINDS) or (not tests and is_test(n)):
                continue
            d = by.setdefault(src, {"id": src, "path": n.path, "line": line or n.start_line, "symbol": qual(n), "access": set(),
                                    "test": is_test(n)})  # fmt: skip
            d["access"].add("write" if etype == E.WRITES else "read")
            if line and (d["line"] is None or line < d["line"]):
                d["line"] = line
        users = sorted(by.values(), key=lambda d: (d["path"] or "", d["line"] or 0))
        for d in users:
            d["access"] = "+".join(sorted(d["access"]))
        out: dict[str, Any] = {"table": table, "users": users}
        if check:
            hits, complete = self.mentions(table.name, None)
            extra: dict[tuple, dict] = {}
            for sid, path, line, text, where in hits:
                if where != "code" or _COMMENT.match(text):
                    continue
                enc = self.enclosing(sid, path, line) or self._module_of(sid, path)
                if enc is None or enc in by:
                    continue
                en = kg.store.node(enc)
                if en is None or (not tests and is_test(en)):
                    continue
                sqlish = bool(re.search(r"\b(select|insert|update|delete|from|join|into|table|index)\b", text, re.I))
                e = extra.setdefault((path, qual(en)), {"path": path, "line": line, "symbol": qual(en), "text": text[:110], "sql": sqlish})
                e["sql"] = e["sql"] or sqlish
            out["check"] = {"unlinked": sorted(extra.values(), key=lambda e: (not e["sql"], e["path"], e["line"])),
                            "scanned_all_files": complete}  # fmt: skip
        return out


# ------------------------------------------------------------------ rendering
def _head(n: Node) -> str:
    loc = n.path or ""
    if n.path and n.start_line:
        loc += f":{n.start_line}" + (f"-{n.end_line}" if n.end_line and n.end_line != n.start_line else "")
    return f"{n.qname or n.name}  ({n.kind}" + (f", {loc})" if loc else ")")


def _line(it: dict) -> str:
    lines = ",".join(str(x) for x in it["lines"][:8]) if it.get("lines") else it.get("line")
    s = f"  {it['path']}:{lines}  {it['symbol']}" if it.get("path") else f"  {it['symbol']}"
    if it.get("confidence") is not None and it["confidence"] < 0.7:
        s += f"  (confidence {it['confidence']})"
    return s


def _check_block(name: str, c: dict, what: str = "the direct callers above") -> list[str]:
    """The accounting of every line that contains the name: what a grep for it would show, already sorted."""
    k = c["counts"]
    total = c["call_sites"] + sum(k.values())
    scope = "indexed code and docs" if c["scanned_all_files"] else "the files on disk (some sources could not be read)"
    out = [f"text check - all {total} lines containing the word `{name}` in {scope}, accounted for:"]
    inside = c["call_sites"] - len(c["unbound"]) - sum(c["elsewhere"].values())
    if k.get("definition"):
        out.append(f"  {k['definition']} definition line{'s' if k['definition'] != 1 else ''} (`def {name}` and same-named definitions)")
    out.append(f"  {inside} call{'s' if inside != 1 else ''} `{name}(` - every one inside {what}"
               + (" (all their lines are listed there)" if inside else ""))  # fmt: skip
    for other, n in sorted(c["elsewhere"].items()):
        out.append(f"  {n} call{'s' if n != 1 else ''} to a different definition with the same name: {other}")
    if c["unbound"]:
        out.append(f"  {len(c['unbound'])} call{'s' if len(c['unbound']) != 1 else ''} NOT linked to this definition by the graph - "
                   f"look at these:")  # fmt: skip
        out += [f"    {u['path']}:{u['line']}  {u['symbol']}  | {u['text']}" for u in c["unbound"][:30]]
        if len(c["unbound"]) > 30:
            out.append(f"    ... {len(c['unbound']) - 30} more (strata refs {name})")
    if k.get("import"):
        al = "; aliased: " + ", ".join(f"{a['path']}:{a['line']} as {a['alias']} (its calls are counted above)" for a in c["aliases"][:4]) \
            if c["aliases"] else ", none renamed with `as`"  # fmt: skip
        out.append(f"  {k['import']} import line{'s' if k['import'] != 1 else ''}{al}")
    if c["mentions"]:
        n = len(c["mentions"])
        out.append(f"  {n} use{'s' if n != 1 else ''} as a value, not a call (passed, patched, assigned, compared):")
        out += [f"    {m['path']}:{m['line']}  {m['symbol']}  | {m['text']}" for m in c["mentions"][:12]]
        if n > 12:
            out.append(f"    ... {n - 12} more (strata refs {name})")
    if c.get("configured"):
        n = len(c["configured"])
        out.append(f"  {n} line{'s' if n != 1 else ''} of AUTOSAR configuration naming it (a configured callback or symbol):")
        out += [f"    {m['path']}:{m['line']}  | {m['text']}" for m in c["configured"][:12]]
        if n > 12:
            out.append(f"    ... {n - 12} more (strata refs {name})")
    if k.get("declaration"):
        out.append(f"  {k['declaration']} declaration line{'s' if k['declaration'] != 1 else ''} (prototypes, `... {name}(...);`)")
    if k.get("recursive"):
        out.append(f"  {k['recursive']} recursive call{'s' if k['recursive'] != 1 else ''} inside `{name}` itself")
    look = [f"{k[x]} {label}" for x, label in (("local", "as a parameter or local variable of that name"),
                                               ("keyword", f"as a keyword or key (`{name}=`, `{name}:`)"),
                                               ("attribute", f"as an attribute (`x.{name}`)"), ("string", "inside string literals")) if k.get(x)]  # fmt: skip
    if look:
        out.append("  same spelling, not this symbol: " + ", ".join(look))
    rest = [f"{k[x]} in {label}" for x, label in (("comment", "comments"), ("docstring", "docstrings"), ("doc", "non-code files")) if k.get(x)]
    if rest:
        out.append("  " + ", ".join(rest) + " (not code)")
    if not c["unbound"]:
        out.append(f"  => a grep for `{name}` returns exactly these lines; nothing is left to look up.")
    return out


def render_callees(d: dict) -> str:
    t: Node = d["target"]
    first = [it for it in d["callees"] if it["depth"] == 1]
    out = [f"{_head(t)} calls {len(first)} function{'s' if len(first) != 1 else ''} in the code base"
           + (f" and {len(d['outside'])} outside it" if d["outside"] else "")]  # fmt: skip
    for it in first:
        at = it.get("called_at") or []
        out.append(_line(it) + (f"   (called at line {at[0]})" if at else ""))
    for depth in sorted({it["depth"] for it in d["callees"]} - {1}):
        level = [it for it in d["callees"] if it["depth"] == depth]
        out.append(f"{len(level)} more at {depth} hops (what the above call)")
        out += [_line(it) + f"  <- {it['via']}" for it in level]
    if d["outside"]:
        out.append("outside the code base: " + ", ".join(d["outside"][:40]) + (" ..." if len(d["outside"]) > 40 else ""))
    out.append("(calls on values of unknown type are not linked: strata show <ref> has the source)")
    return "\n".join(out)


def render_callers(d: dict) -> str:
    t: Node = d["target"]
    first = [it for it in d["callers"] if it["depth"] == 1]
    ntest = sum(1 for it in first if it["test"])
    plain = [it for it in first if not it.get("route")]
    routed = [it for it in first if it.get("route")]
    out = [f"{len(plain)} direct caller{'s' if len(plain) != 1 else ''} of {_head(t)}" + (f" - {ntest} in tests" if ntest else "")]
    if d.get("same_name"):
        out.insert(0, "note: other definitions match that name too (" + ", ".join(u.split(":", 1)[1].replace("::", ":") for u in d["same_name"])
                   + ") - this answer is for the first; give path/file.py:name to choose.")  # fmt: skip
    out += [_line(it) for it in plain]
    if routed:
        out.append(f"{len(routed)} more call it through the class hierarchy (the call is written against a method it "
                   f"overrides, which runs this one for objects of its class; or against an override of it):")  # fmt: skip
        out += [_line(it) + f"  ({it['route']})" for it in routed]
    for depth in sorted({it["depth"] for it in d["callers"]} - {1}):
        level = [it for it in d["callers"] if it["depth"] == depth]
        out.append(f"{len(level)} more at {depth} hops (callers of the above)")
        out += [_line(it) + f"  -> {it['via']}" for it in level]
    c = d.get("check")
    if c:
        out += _check_block(t.name, c)
    deep = d.get("check_depth2")
    if deep is not None:
        clean = [x for x in deep if not x["unbound"]]
        out.append(f"text check at 2 hops - the same accounting for each of the {len(deep)} direct callers that are functions: "
                   f"{len(clean)} have no call site outside the list above"
                   + ("." if len(clean) == len(deep) else ";"))  # fmt: skip
        for x in deep:
            if x["unbound"]:
                out.append(f"  {x['symbol']}: {len(x['unbound'])} of {x['call_sites']} call sites NOT linked - look at these:")
                out += [f"    {u['path']}:{u['line']}  {u['symbol']}  | {u['text']}" for u in x["unbound"][:8]]
    return "\n".join(out)


def render_refs(d: dict) -> str:
    out = [f"{d['total']} occurrences of `{d['name']}`" + (f" (showing {d['shown']})" if d["shown"] < d["total"] else "")
           + (f"; defined as: {', '.join(d['definitions'][:6])}" if d["definitions"] else "; no definition with this name is indexed")]  # fmt: skip
    for o in d["occurrences"]:
        what = o["what"] + (f" -> {o['bound_to']}" if o["bound_to"] else "")
        out.append(f"  {o['path']}:{o['line']}  {o['symbol']}  [{what}]  | {o['text']}")
    if not d["scanned_all_files"]:
        out.append("(some sources are not on disk; their files were not scanned)")
    return "\n".join(out)


def render_where(rows: list[dict]) -> str:
    return "\n".join(f"{r['at']}  {r['error']}" if "error" in r else
                     f"{r['at']}  {r['symbol']}  ({r['kind']}" + (f", lines {r['span']})" if r.get("span") else ")") for r in rows)  # fmt: skip


def render_table_users(d: dict) -> str:
    t: Node = d["table"]
    us = d["users"]
    out = [f"{len(us)} function{'s' if len(us) != 1 else ''} with SQL on table {t.name}"
           + (f" - {sum(1 for u in us if u['test'])} in tests" if any(u["test"] for u in us) else "")]  # fmt: skip
    out += [f"  {u['path']}:{u['line']}  {u['symbol']}  [{u['access']}]" for u in us]
    c = d.get("check")
    if c:
        if not c["unlinked"]:
            out.append(f"text check - every line of indexed code containing the word `{t.name}` is inside the functions above "
                       f"or is a comment / docstring.")  # fmt: skip
            out.append(f"  => a grep for `{t.name}` returns nothing else; nothing is left to look up.")
        else:
            out.append(f"text check: {len(c['unlinked'])} more place{'s' if len(c['unlinked']) != 1 else ''} mention `{t.name}` "
                       f"in code without a parsed statement (SQL built at run time, or a string a test compares):")  # fmt: skip
            out += [f"  {u['path']}:{u['line']}  {u['symbol']}  | {u['text']}" for u in c["unlinked"][:30]]
    return "\n".join(out)


def render_neighbors(d: dict, kg: "Strata") -> str:
    """Compact form of ``Strata.neighbors``: one line per neighbour."""
    node = d["node"]
    out = [f"{node.get('qname') or node['name']}  ({node['kind']}" + (f", {node['loc']})" if node.get("loc") else ")")]
    for group, g in d["groups"].items():
        out.append(f"{group} ({g['total']}" + (f", showing {len(g['items'])})" if len(g["items"]) < g["total"] else ")"))
        for it in g["items"]:
            out.append(_brief_line(it))
    if len(out) == 1:
        out.append("(no relationships of the requested kind)")
    return "\n".join(out)


def _brief_line(it: dict) -> str:
    uid = it.get("uid", "")
    sym = re.sub(r"#\d+$", "", uid.split("::", 1)[1]) if "::" in uid else (it.get("qname") or it.get("name") or uid)
    loc = it.get("loc")
    if loc:
        path = loc.split(":", 1)[0]
        line = it.get("at_line") or (loc.split(":", 1)[1].split("-")[0] if ":" in loc else "")
        s = f"  {path}:{line}  {sym}" if line else f"  {path}  {sym}"
    else:
        s = f"  {it.get('kind', '')} {sym}"
    if it.get("confidence") is not None and it["confidence"] < 0.7:
        s += f"  (confidence {it['confidence']})"
    return s


def render_traverse(d: dict) -> str:
    start = d["start"]
    out = [f"{d['total']} reached from {start.get('qname') or start['name']} ({d['direction']})"
           + (" - truncated" if d.get("truncated") else "")]  # fmt: skip
    cur = None
    for it in d["items"]:
        if it.get("depth") != cur:
            cur = it.get("depth")
            out.append(f"depth {cur}:")
        out.append(_brief_line(it))
    return "\n".join(out)


# ------------------------------------------------------------ file connections
_VERB = {
    "CALLS": "calls", "IMPORTS": "includes / imports", "INSTANTIATES": "creates", "INHERITS": "extends",
    "IMPLEMENTS": "implements", "OVERRIDES": "overrides", "USES_TYPE": "uses type", "READS": "reads",
    "WRITES": "writes", "REFERENCES": "refers to", "DECLARES": "declares", "TESTS": "tests",
    "DOCUMENTS": "documents", "MENTIONS": "mentions", "LINKS_TO": "links to", "PROVIDES": "provides",
    "REQUIRES": "requires", "CONNECTS": "is wired to", "SAME_AS": "is another part of", "DECORATED_BY": "is decorated by",
    "RAISES": "raises", "USES_COLUMN": "uses column", "DERIVES_FROM": "derives from", "FOREIGN_KEY": "has a key into",
}  # fmt: skip
_SKIP_TYPES = ("CONTAINS", "AUTHORED", "MODIFIES", "CO_CHANGES", "DEPENDS_ON", "JOINABLE")


class Connections:
    """How files are connected: every edge that crosses from a symbol in one file to a symbol in another."""

    def __init__(self, kg) -> None:
        self.kg = kg
        self.db = kg.store.db
        self._adj: dict[tuple, set[tuple]] | None = None

    def _file(self, ref: str):
        from .model import FILE_KINDS

        hits = self.kg.store.lookup(ref, kinds=FILE_KINDS, limit=5)
        if not hits:
            n = self.kg.resolve(ref)  # a symbol was named: its file
            if n.path is None:
                raise LookupError(f"{ref} is not in a file")
            hits = self.kg.store.lookup(n.path, kinds=FILE_KINDS, limit=5)
            hits = [h for h in hits if h.source_id == n.source_id] or hits
        if not hits:
            raise LookupError(f"no indexed file matches {ref!r}")
        return hits[0]

    def _links(self, f, outgoing: bool) -> list[tuple]:
        """(type, own symbol, other symbol, other path, other kind, line, confidence, count) for one direction."""
        a, b = ("s", "d") if outgoing else ("d", "s")
        skip = ",".join("?" * len(_SKIP_TYPES))
        q = (f"SELECT e.type, {a}.name, {a}.kind, {b}.name, {b}.kind, {b}.path, {b}.qname, e.line, e.confidence, e.count, "
             f"{a}.start_line FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
             f"WHERE {a}.source_id=? AND {a}.path=? AND e.type NOT IN ({skip}) "
             f"AND ({b}.path IS NULL OR {b}.path!=? OR {b}.source_id!=?)")  # fmt: skip
        return self.db.execute(q, (f.source_id, f.path, *_SKIP_TYPES, f.path, f.source_id)).fetchall()

    def _group(self, rows: list[tuple], outgoing: bool) -> list[dict]:
        by: dict[str, dict] = {}
        for etype, own, own_kind, other, other_kind, opath, oq, line, conf, count, own_line in rows:
            key = opath or f"({other_kind}) {oq or other}"
            if opath is None and other_kind not in ("table", "external", "package"):
                continue
            g = by.setdefault(key, {"file": key, "indexed": opath is not None, "links": 0, "kinds": {}, "evidence": []})
            g["links"] += 1
            g["kinds"][etype] = g["kinds"].get(etype, 0) + 1
            file_level = own_kind in ("module", "file", "document", "datasource")
            left = "(file)" if file_level else own
            right = "(file)" if other_kind in ("module", "file", "document", "datasource") else other
            g["evidence"].append({"type": etype, "from": left if outgoing else right, "to": right if outgoing else left,
                                  "line": line or own_line, "confidence": round(conf or 0.0, 2)})  # fmt: skip
        out = sorted(by.values(), key=lambda g: (-g["indexed"], -g["links"], g["file"]))
        for g in out:
            g["evidence"].sort(key=lambda e: (-e["confidence"], e["type"], e["line"] or 0))
        return out

    def of(self, ref: str, limit: int = 12) -> dict:
        f = self._file(ref)
        uses = self._group(self._links(f, True), True)
        used = self._group(self._links(f, False), False)
        for lst in (uses, used):
            for g in lst:
                g["more"] = max(0, len(g["evidence"]) - limit)
                g["evidence"] = g["evidence"][:limit]
        return {"file": f.path, "uses": uses, "used_by": used}

    def _adjacency(self) -> dict[tuple, set[tuple]]:
        if self._adj is None:
            adj: dict[tuple, set[tuple]] = defaultdict(set)
            skip = ",".join("?" * len(_SKIP_TYPES))
            for sa, pa, sb, pb in self.db.execute(
                    f"SELECT DISTINCT s.source_id, s.path, d.source_id, d.path FROM edges e JOIN nodes s ON s.id=e.src "
                    f"JOIN nodes d ON d.id=e.dst WHERE e.type NOT IN ({skip}) AND s.path IS NOT NULL "
                    f"AND d.path IS NOT NULL AND (s.path!=d.path OR s.source_id!=d.source_id)", _SKIP_TYPES):  # fmt: skip
                adj[(sa, pa)].add((sb, pb))
                adj[(sb, pb)].add((sa, pa))
            self._adj = adj
        return self._adj

    def between(self, a: str, b: str, limit: int = 20, max_hops: int = 4) -> dict:
        fa, fb = self._file(a), self._file(b)
        if fa.id == fb.id:
            raise LookupError("both references name the same file")
        ab = [r for r in self._links(fa, True) if r[5] == fb.path]
        ba = [r for r in self._links(fb, True) if r[5] == fa.path]
        out: dict[str, Any] = {"a": fa.path, "b": fb.path, "a_uses_b": [], "b_uses_a": [], "shared": [], "chain": []}
        for key, rows in (("a_uses_b", ab), ("b_uses_a", ba)):
            g = self._group(rows, True)
            if g:
                out[key] = g[0]["evidence"][:limit]
                out[key + "_total"] = g[0]["links"]
        # what both lean on (a header, a table, a base class file) - often the real coupling
        ua = {g["file"]: g for g in self._group(self._links(fa, True), True)}
        ub = {g["file"]: g for g in self._group(self._links(fb, True), True)}
        for k in sorted(set(ua) & set(ub), key=lambda k: -(ua[k]["links"] + ub[k]["links"])):
            if k in (fa.path, fb.path) or not (ua[k]["indexed"] or k.startswith("(table)")):
                continue
            out["shared"].append({"file": k, "a": ua[k]["evidence"][0], "b": ub[k]["evidence"][0],
                                  "a_links": ua[k]["links"], "b_links": ub[k]["links"]})  # fmt: skip
        out["shared"] = out["shared"][:8]
        if not ab and not ba:  # no direct link: the shortest chain of files between them
            adj = self._adjacency()
            start, goal = (fa.source_id, fa.path), (fb.source_id, fb.path)
            prev: dict[tuple, tuple | None] = {start: None}
            frontier = [start]
            for _ in range(max_hops):
                nxt = []
                for cur in frontier:
                    for nb in sorted(adj.get(cur, ())):
                        if nb not in prev:
                            prev[nb] = cur
                            nxt.append(nb)
                if goal in prev or not nxt:
                    break
                frontier = nxt
            if goal in prev:
                hops = []
                cur: tuple | None = goal
                while cur is not None:
                    hops.append(cur)
                    cur = prev[cur]
                hops.reverse()
                for x, y in zip(hops, hops[1:]):
                    ev = self._edge_between(x, y)
                    out["chain"].append({"from": x[1], "to": y[1], **ev})
        return out

    def _edge_between(self, x: tuple, y: tuple) -> dict:
        skip = ",".join("?" * len(_SKIP_TYPES))
        for (sa, pa), (sb, pb), fwd in ((x, y, True), (y, x, False)):
            r = self.db.execute(
                f"SELECT e.type, s.name, s.kind, d.name, d.kind, e.line, e.confidence FROM edges e JOIN nodes s ON s.id=e.src "
                f"JOIN nodes d ON d.id=e.dst WHERE s.source_id=? AND s.path=? AND d.source_id=? AND d.path=? "
                f"AND e.type NOT IN ({skip}) ORDER BY e.confidence DESC LIMIT 1", (sa, pa, sb, pb, *_SKIP_TYPES)).fetchone()  # fmt: skip
            if r:
                fl = ("module", "file", "document", "datasource")
                return {"type": r[0], "symbol": "(file)" if r[2] in fl else r[1], "target": "(file)" if r[4] in fl else r[3],
                        "line": r[5], "confidence": round(r[6] or 0.0, 2), "forward": fwd}  # fmt: skip
        return {}


def _ev_line(e: dict, here: str) -> str:
    verb = _VERB.get(e["type"], e["type"].lower())
    loc = f"{here}:{e['line']}" if e.get("line") else here
    conf = "" if e["confidence"] >= 0.8 else f"  (confidence {e['confidence']})"
    return f"    {loc}  {e['from']} {verb} {e['to']}{conf}"


def _kinds(kinds: dict[str, int]) -> str:
    return ", ".join(f"{n} {_VERB.get(t, t.lower())}" for t, n in sorted(kinds.items(), key=lambda kv: -kv[1]))


def render_connections(res: dict) -> str:
    if "a" in res:
        return _render_between(res)
    f = res["file"]
    lines = [f"{f} uses {sum(1 for g in res['uses'] if g['indexed'])} files, is used by {len(res['used_by'])}"]
    for title, key, here_is_self in (("uses", "uses", True), ("used by", "used_by", False)):
        groups = res[key]
        if not groups:
            continue
        lines.append(f"{title}:")
        for g in groups:
            lines.append(f"  {g['file']}  - {_kinds(g['kinds'])}")
            for e in g["evidence"]:
                lines.append(_ev_line(e, f if here_is_self else (g["file"] if g["indexed"] else f)))
            if g.get("more"):
                lines.append(f"    ... {g['more']} more")
    if len(lines) == 1:
        lines.append("  nothing in the graph links this file to another")
    return "\n".join(lines)


def _render_between(res: dict) -> str:
    a, b = res["a"], res["b"]
    lines: list[str] = []
    for key, x, y in (("a_uses_b", a, b), ("b_uses_a", b, a)):
        ev = res.get(key) or []
        if ev:
            lines.append(f"{x} -> {y}: {res.get(key + '_total', len(ev))} links")
            lines += [_ev_line(e, x) for e in ev]
    if not lines:
        lines.append(f"no direct link between {a} and {b}")
    if res["chain"]:
        lines.append(f"shortest chain ({len(res['chain'])} steps):")
        for h in res["chain"]:
            verb = _VERB.get(h.get("type", ""), "is linked to")
            src, dst = (h["from"], h["to"]) if h.get("forward", True) else (h["to"], h["from"])
            where = f"{src}:{h['line']}" if h.get("line") else src
            lines.append(f"    {where}  {h.get('symbol', '')} {verb} {h.get('target', '')}  ({dst})")
    if res["shared"]:
        lines.append("both depend on:")
        for s in res["shared"]:
            lines.append(f"  {s['file']}  ({s['a_links']} links from the first, {s['b_links']} from the second)")
    return "\n".join(lines)


# ------------------------------------------------------------------ impact
def _short(uid_or_qname: str) -> str:
    """`proj:src/a/b.py::Cls.meth` -> `Cls.meth`; `pkg.mod.Cls.meth` -> `Cls.meth`; `pkg.mod.func` -> `func`."""
    if "::" in uid_or_qname:
        return uid_or_qname.split("::", 1)[1]
    if ":" in uid_or_qname and "/" in uid_or_qname or uid_or_qname.endswith((".py", ".js", ".ts", ".java", ".c", ".h")):
        return "(the whole file)"
    parts = uid_or_qname.split(".")
    if len(parts) >= 2 and parts[-2][:1].isupper():
        return ".".join(parts[-2:])
    return parts[-1]


def _chain(because: str | None) -> str:
    if not because:
        return ""
    names = re.split(r"\s*(?:-\[\w+\]->|<-\[\w+\]-)\s*", because)
    return " -> ".join(_short(n) for n in names if n)


def render_impact(d: dict, top: int = 10) -> str:
    """The impact result as a short summary: counts per section, the nearest items of each, short paths."""
    t, s = d["target"], d["summary"]
    out = [f"impact of {t['qname'] or t['name']}  ({t['kind']}, {t['loc']})",
           f"{s['direct']} direct and {s['transitive']} transitive dependents, {s['tests']} tests, {s['files']} files, "
           f"{s['docs']} docs, {len(d.get('historically_coupled_files', []))} files that change with it "
           f"(depth {s['max_depth']}, confidence >= {s['min_confidence']})"]

    def items(title: str, rows: list, fmt, total: int | None = None) -> None:
        total = len(rows) if total is None else total
        if not total:
            return
        out.append(f"{title} ({total}{f', nearest {top}' if total > top else ''}):")
        out.extend("  " + fmt(r) for r in rows[:top])

    def dep(r: dict) -> str:
        loc = r["loc"].rsplit("-", 1)[0] if r.get("loc") else ""
        via = _chain(r.get("because")) if r.get("depth", 1) > 1 else ""
        low = f"  (confidence {r['confidence']})" if r.get("confidence", 1) < 0.7 else ""
        return f"{loc}  {_short(r['uid'])}" + (f"   via {via}" if via else "") + low

    items("direct dependents", d.get("direct_dependents", []), dep)
    items("transitive dependents", d.get("transitive_dependents", []), dep)
    tests = d.get("tests_to_run", [])
    if s["tests"]:
        by_file: dict[str, int] = defaultdict(int)
        for r in tests:
            by_file[(r.get("loc") or "?").split(":", 1)[0]] += 1
        files = ", ".join(f"{f} ({n})" for f, n in sorted(by_file.items(), key=lambda kv: -kv[1])[:6])
        nf = s.get("test_files", len(by_file))
        out.append(f"tests to run ({s['tests']} in {nf} file{'s' if nf != 1 else ''}) - by file: {files}"
                   + (" ..." if len(by_file) > 6 else ""))
        if s.get("tests_found_past_depth"):
            out.append(f"  ({s['tests_found_past_depth']} of them reach it in more than {s.get('max_depth')} calls, through"
                       " test helpers, fixtures or base classes)")
        tf = d.get("test_files") or []
        if len(tf) > 1:
            shown = tf if top >= 1000 else tf[:max(top, 15)]
            out.append(f"test files ({len(tf)}), nearest first:")
            out.extend(f"  {t['path']}  ({t['tests']} test{'s' if t['tests'] != 1 else ''}, {t['distance']} call"
                       f"{'s' if t['distance'] != 1 else ''} away)" for t in shown)
            if len(shown) < len(tf):
                out.append(f"  ... {len(tf) - len(shown)} more: strata tests <ref> lists every test file")
        out.append("  nearest test methods:")
        out.extend("  " + dep(r) for r in tests[:top])
    items("files to check", d.get("files", []),
          lambda r: f"{r['path']}  ({r['affected_symbols']} affected symbol{'s' if r['affected_symbols'] != 1 else ''})")
    items("docs to review", d.get("docs_to_review", []), lambda r: f"{r['loc']}  {r['name'][:70]}")
    items("files that often change together with it (no static link)", d.get("historically_coupled_files", []),
          lambda r: f"{r.get('path', r)}" + (f"  ({r['co_changes']} commits)" if isinstance(r, dict) and r.get("co_changes") else ""))
    hidden = sum(max(0, len(d.get(k, [])) - top) for k in ("direct_dependents", "transitive_dependents", "tests_to_run",
                                                         "files", "docs_to_review", "historically_coupled_files"))
    if hidden or s["tests"] > len(tests):
        out.append("(the full lists: strata impact <ref> --full, or --json)")
    return "\n".join(out)


# --------------------------------------------------------------- AUTOSAR
def _ar_label(n: Node) -> str:
    return n.props.get("ar_path") or n.qname or n.name


def render_ar(kg, ref, max_in: int = 60, max_children: int = 40) -> str:
    """An ARXML element in full: every property and parameter value, what refers to it, what it contains,
    and the code it is linked to."""
    n = ref if isinstance(ref, Node) else kg.resolve(ref)
    db = kg.store.db
    sig, doc, body = kg.store.text(n.id)
    p = n.props
    kind = p.get("ar") or n.kind
    head = f"{kind} {_ar_label(n)}" + (f"   ({p['def']})" if p.get("def") and not p.get("ecuc") else "")
    out = [head, f"{n.path}:{n.start_line}-{n.end_line}"]
    twins = [r[0] for r in db.execute("SELECT path FROM nodes WHERE qname=? AND lang='arxml' AND id!=? ORDER BY path",
                                      (n.qname, n.id))]  # fmt: skip
    if twins:
        same_dir = [t for t in twins if t.rsplit("/", 1)[0] == (n.path or "").rsplit("/", 1)[0]]
        out.append(f"note: the same path is also defined in {len(twins)} other file{'s' if len(twins) != 1 else ''} "
                   f"({', '.join(twins[:6])}{' ...' if len(twins) > 6 else ''})"
                   + ("; files in one folder are parts of one model" if same_dir else
                      f"; to show one: strata show '{twins[0]}:{_ar_label(n)}'"))  # fmt: skip
    if doc:
        out.append(f"description: {doc}")
    lines = (body or "").split("\n")
    if lines and lines[0].startswith(kind):
        lines = lines[1:]
    if p.get("ecuc"):
        out.append(f"value: {p.get('value', '(none)')}")
        out.append(f"definition: {p.get('def')}" + (f"  ({p['def_type']})" if p.get("def_type") else ""))
        lines = [x for x in lines[1:] if not x.startswith(("definition-ref:", "value:"))]
    out += lines
    rows = db.execute(
        "SELECT e.type, s.id, e.line FROM edges e JOIN nodes s ON s.id=e.src WHERE e.dst=? AND e.type!='CONTAINS' "
        "ORDER BY s.path, e.line", (n.id,)).fetchall()  # fmt: skip
    if rows:
        nodes = kg.store.nodes({r[1] for r in rows})
        out.append(f"referred to by {len(rows)}:")
        for etype, sid, line in rows[:max_in]:
            s = nodes.get(sid)
            if s is None:
                continue
            where = f"{s.path}:{line or s.start_line}"
            what = _ar_label(s) if s.lang == "arxml" else qual(s)
            out.append(f"  {where}  {what}  [{etype.lower()}]")
        if len(rows) > max_in:
            out.append(f"  ... {len(rows) - max_in} more (strata neighbors '{_ar_label(n)}' --dir in -n 500)")
    code = db.execute(
        "SELECT e.type, d.id FROM edges e JOIN nodes d ON d.id=e.dst WHERE e.src=? AND d.lang!='arxml' AND e.type!='CONTAINS'",
        (n.id,)).fetchall()  # fmt: skip
    if code:
        cn = kg.store.nodes({r[1] for r in code})
        out.append("linked code:")
        out += [f"  {cn[d].path}:{cn[d].start_line}  {qual(cn[d])}  [{t.lower()}]" for t, d in code if d in cn]
    kids = db.execute("SELECT d.id FROM edges e JOIN nodes d ON d.id=e.dst WHERE e.src=? AND e.type='CONTAINS'",
                      (n.id,)).fetchall()  # fmt: skip
    if kids:
        kn = kg.store.nodes({r[0] for r in kids})
        groups: dict[str, list[str]] = defaultdict(list)
        for k in kn.values():
            if k.props.get("ecuc"):
                continue  # parameter values are listed above
            groups[k.props.get("def") or k.props.get("ar") or k.kind].append(k.name)
        if groups:
            out.append("contains:")
            for g, names in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                shown = ", ".join(sorted(names)[:max_children])
                out.append(f"  {len(names)} {g}: {shown}" + (" ..." if len(names) > max_children else ""))
            out += _ar_nested(kg, n)
    return "\n".join(out)


def _ar_nested(kg, n, max_nodes: int = 12, max_lines: int = 80) -> list[str]:
    """When an element holds only a few sub-containers (an OS alarm's action, a routing path's source and
    destination), their values too, so one `show` answers the question without a second call per child."""
    db = kg.store.db
    found: list[tuple[int, int]] = []  # (id, depth)
    todo = [(n.id, 0)]
    while todo:
        cur, depth = todo.pop()
        for (kid,) in db.execute("SELECT e.dst FROM edges e JOIN nodes d ON d.id=e.dst WHERE e.src=? AND "
                                 "e.type='CONTAINS' AND d.lang='arxml' AND d.kind!='field' ORDER BY d.start_line", (cur,)):
            found.append((kid, depth + 1))
            if len(found) > max_nodes:
                return []
            todo.append((kid, depth + 1))
    if not found:
        return []
    nodes = kg.store.nodes({i for i, _ in found})
    out = ["nested values:"]
    base = n.qname or ""
    for i, depth in sorted(found, key=lambda x: (nodes[x[0]].start_line or 0) if x[0] in nodes else 0):
        k = nodes.get(i)
        if k is None:
            continue
        rel = (k.qname or k.name)[len(base):].lstrip("/.") if (k.qname or "").startswith(base) else k.name
        out.append(f"  {rel}  ({k.props.get('def') or k.props.get('ar') or k.kind})  line {k.start_line}")
        body = kg.store.text(i)[2] or ""
        for line in body.split("\n")[1:]:
            if line and not line.startswith(("definition-ref:", "definition:")):
                out.append("    " + line)
        if len(out) > max_lines:
            out.append("  ...")
            break
    return out


def ar_values(kg, name: str, value: str | None = None, under: str | None = None, limit: int = 400) -> dict:
    """Every value an AUTOSAR parameter or property takes, across all indexed ARXML: ECU configuration values
    named ``name`` (ComBitSize), and leaf properties of that name on other elements (PERIOD, CATEGORY)."""
    db = kg.store.db
    # `under` is an ARXML path (/Com/Com), a file or folder of the repository (com/performance/com.arxml), or both
    # (file.arxml:/Com/Com)
    prefix = fprefix = None
    if under:
        u = under.strip()
        if ".arxml:/" in u:
            fpart, apart = u.split(".arxml:", 1)
            fprefix, prefix = fpart + ".arxml", apart.rstrip("/") + "/"
        elif u.startswith("/"):
            prefix = u.rstrip("/") + "/"
        else:
            fprefix = u.rstrip("/")
    found: list[tuple[str, str, str, int]] = []  # (value, owner path, file, line)
    for nid, props_s, path, line in db.execute(
            "SELECT id, props, path, start_line FROM nodes WHERE lang='arxml' AND kind='field' AND name=?", (name,)):
        import json as _json

        pr = _json.loads(props_s or "{}")
        ap = pr.get("ar_path", "")
        owner = ap.rsplit("/", 1)[0]
        found.append((str(pr.get("value", "")), owner, path, line))
    if not found:  # a property of other elements: `period`, `category`, `ComBitSize` on a container
        key = name.lower().replace("-", "_")
        import json as _json

        for props_s, path, line in db.execute(
                "SELECT props, path, start_line FROM nodes WHERE lang='arxml' AND kind!='field' AND (props LIKE ? OR props LIKE ?)",
                (f'%"{key}"%', f'%"{name}"%')):  # fmt: skip
            pr = _json.loads(props_s or "{}")
            v = pr.get(key, pr.get(name))
            if v is None:
                continue
            for one in (v if isinstance(v, list) else [v]):
                found.append((str(one), pr.get("ar_path", ""), path, line))
    if prefix:
        found = [f for f in found if (f[1] + "/").startswith(prefix)]
    if fprefix:
        found = [f for f in found if f[2] == fprefix or f[2].startswith(fprefix + "/")]
    total = len(found)
    if value is not None:
        found = [f for f in found if f[0] == value or f[0].lower() == value.lower()]
    by: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for v, owner, path, line in found:
        by[v].append((owner, path, line))
    return {"name": name, "total": total, "matching": len(found), "value": value, "under": under,
            "files": len({f[2] for f in found}), "by_value": dict(sorted(by.items(), key=lambda kv: (-len(kv[1]), kv[0]))),
            "limit": limit}


def render_ar_values(d: dict) -> str:
    if not d["total"]:
        return f"no ARXML parameter or property named `{d['name']}`" + (f" under {d['under']}" if d["under"] else "")
    head = f"`{d['name']}`: {d['total']} values" + (f" under {d['under']}" if d["under"] else "")
    if d["value"] is not None:
        head += f"; {d['matching']} equal {d['value']}"
    out = [head + f", in {d['files']} file{'s' if d['files'] != 1 else ''}"]
    left = d["limit"]
    for v, rows in d["by_value"].items():
        out.append(f"  {v if v != '' else '(empty)'}  ({len(rows)}):")
        for owner, path, line in rows[:left]:
            out.append(f"    {owner}   {path}:{line}")
        left -= min(left, len(rows))
        if left <= 0:
            rest = sum(len(r) for r in d["by_value"].values()) - d["limit"]
            if rest > 0:
                out.append(f"  ... {rest} more (--limit to raise)")
            break
    return "\n".join(out)


def tests_for(kg, refs: list[str], min_conf: float = 0.5) -> dict:
    """The test files that exercise any of ``refs`` (functions, classes or files), nearest first, merged."""
    files: dict[str, dict] = {}
    targets = []
    for ref in refs:
        d = kg.impact(ref, 3, min_conf, limit=100_000)
        targets.append(d["target"])
        for t in d.get("test_files", []):
            e = files.setdefault(t["path"], {"path": t["path"], "tests": 0, "distance": t["distance"], "reaches": []})
            e["tests"] += t["tests"]
            e["distance"] = min(e["distance"], t["distance"])
            e["reaches"].append(d["target"].get("qname") or d["target"].get("name"))
    return {"targets": targets, "test_files": sorted(files.values(), key=lambda e: (e["distance"], e["path"]))}


def render_tests(d: dict) -> str:
    names = ", ".join((t.get("qname") or t.get("name") or "?") for t in d["targets"])
    tf = d["test_files"]
    if not tf:
        return (f"no test reaches {names} through calls the graph knows. Look for tests that build it by reflection or "
                "configuration, or write one.")
    out = [f"{len(tf)} test file{'s' if len(tf) != 1 else ''} exercise {names}  (nearest first; distance = calls between "
           "the test and the code):"]
    out += [f"{t['path']}  ({t['tests']} test{'s' if t['tests'] != 1 else ''}, {t['distance']})" for t in tf]
    return "\n".join(out)


def render_architecture(d: dict) -> str:
    """The components as a short text map: what each holds, its key symbols, and what it depends on."""
    comps = d.get("components", [])
    out = [f"{d.get('files', 0)} files in {len(comps) + int(d.get('more_components') or 0)} components "
           f"({d.get('method', 'community detection')}; a map, not a verified design)"]  # fmt: skip
    for c in comps:
        coh = f", cohesion {c['cohesion']}" if c.get("cohesion") is not None else ""
        out.append(f"[{c['id']}] {c['label']}  ({c['files']} files{coh})")
        if c.get("main_files"):
            out.append("    files:   " + ", ".join(c["main_files"][:5]))
        if c.get("key_symbols"):
            out.append("    symbols: " + ", ".join(k["name"].rsplit(".", 2)[-2] + "." + k["name"].rsplit(".", 1)[-1]
                                               if k["name"].count(".") > 1 else k["name"] for k in c["key_symbols"][:5]))  # fmt: skip
        if c.get("depends_on"):
            out.append("    uses:    " + ", ".join(f"{x['component']} ({x['references']})" for x in c["depends_on"][:4]))
    if d.get("more_components"):
        out.append(f"... {d['more_components']} smaller components (--top to show more)")
    if d.get("ungrouped_files"):
        n = d["ungrouped_files"] if isinstance(d["ungrouped_files"], int) else len(d["ungrouped_files"])
        out.append(f"{n} files belong to no component")
    out.append("(--json for keywords, users and every number)")
    return "\n".join(out)
