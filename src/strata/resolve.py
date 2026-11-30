"""Global symbol resolution: turn extractor refs into typed, scored edges.

Runs after all artifacts are parsed, with whole-graph knowledge the per-file
extractors lack: every definition, the class hierarchy (MRO), re-export chains,
attribute and return types, and each file's resolved import table.

Two resolvers share one driver:

* **Python** refs carry precise candidates (``q:``, ``m:``, ``s:``) and are
  resolved semantically - through re-exports, base classes, attribute types
  and function return types.
* **Generic** (tree-sitter) refs carry a name, an optional qualifier and the
  enclosing class; they are resolved through the import table, the enclosing
  class and its bases, the package directory, and only then by unique name.

Confidence is attached at each step so downstream consumers can filter.
"""
from __future__ import annotations

import json
import posixpath
import re
import sys
import time
from collections import Counter, defaultdict
from typing import Any, Iterable

from .model import E, K, NodeRec
from .store import Store

_CODE_KINDS = (K.MODULE, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD, K.VARIABLE,
               K.CONSTANT, K.FIELD, K.DOCUMENT)  # fmt: skip  (documents: notebooks carry code refs)
_TYPELIKE = frozenset({K.CLASS, K.INTERFACE, K.ENUM, K.TYPE})
_CALLABLE = frozenset({K.FUNCTION, K.METHOD})
_VALUE = frozenset({K.VARIABLE, K.CONSTANT, K.FIELD})
_PHASES = [(E.IMPORTS,), ("MEMBER_OF",), (E.INHERITS, E.IMPLEMENTS), (E.USES_TYPE,),
           (E.CALLS, E.REFERENCES, E.READS, E.WRITES, E.DECORATED_BY, E.RAISES)]  # fmt: skip
_FAMILY = {"javascript": "js", "typescript": "js", "tsx": "js", "c": "c", "cpp": "c", "objc": "c",
           "java": "jvm", "kotlin": "jvm", "scala": "jvm", "groovy": "jvm"}  # fmt: skip
_PKG_SCOPED = {"go", "jvm", "csharp", "swift"}
_JS_EXT = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".d.ts", "/index.ts", "/index.tsx",
           "/index.js", "/index.jsx", "/index.mjs")  # fmt: skip
_DIR_STEMS = {"index", "mod", "__init__", "lib", "main"}
_STDLIB = getattr(sys, "stdlib_module_names", frozenset())
_COMMON_CALLS = frozenset("""append apply assert bind call close concat contains count create debug delete emit equals
error execute filter find format forEach get getValue handle includes index info init insert join keys length load
log map match merge open parse print printf println process push put read reduce remove render replace reset resolve
run save search send set setValue size slice sort split start stop string submit test then toString trim update
values wait warn write""".split())
_BUILTIN_NAMES = frozenset("""setTimeout setInterval clearTimeout clearInterval fetch require parseInt parseFloat
isNaN String Number Boolean Array Object Promise Error Symbol Map Set Date JSON Math len cap make append copy delete
panic recover print println printf sprintf new string int float bool Some None Ok Err vec format write writeln assert
assert_eq assert_ne unwrap expect clone into from default to_string iter collect main init toString equals hashCode
valueOf of get set add put size length push pop map filter reduce forEach then catch finally next close open read
run start stop name test describe it expect beforeEach afterEach""".split())
MIN_EDGE_CONF = 0.2
_MISS = object()


def _family(lang: str | None) -> str:
    return _FAMILY.get(lang or "", lang or "")


class Resolver:
    def __init__(self, store: Store, sample_size: int = 0):
        self.s = store
        self.db = store.db
        self.sample_size = sample_size
        self.unresolved_sample: list[tuple] = []

    # ------------------------------------------------------------------ load
    def _load(self) -> None:
        self.kind: dict[int, str] = {}
        self.name: dict[int, str] = {}
        self.lang: dict[int, str | None] = {}
        self.src_of: dict[int, int | None] = {}
        self.path: dict[int, str | None] = {}
        self.uid2id: dict[str, int] = {}
        self.by_qname: dict[str, list[int]] = defaultdict(list)
        self.py_modules: dict[str, int] = {}
        self.py_imports: dict[int, dict[str, str]] = {}
        self.py_stars: dict[int, list[str]] = {}
        self.attr_types: dict[int, dict[str, str]] = {}
        self.returns: dict[int, str] = {}
        self.var_type: dict[int, str] = {}
        self.is_test: set[int] = set()
        self.in_tests: set[int] = set()
        self.file_by_path: dict[tuple[int | None, str], int] = {}
        q = (f"SELECT id, uid, kind, name, qname, source_id, path, lang, props FROM nodes "
             f"WHERE kind IN ({','.join('?' * len(_CODE_KINDS))})")  # fmt: skip
        for nid, uid, kind, name, qname, sid, path, lang, props in self.db.execute(q, _CODE_KINDS):
            self.kind[nid] = kind
            self.name[nid] = name
            self.lang[nid] = lang
            self.src_of[nid] = sid
            self.path[nid] = path
            self.uid2id[uid] = nid
            if qname and kind != K.DOCUMENT:
                self.by_qname[qname].append(nid)
            if kind == K.MODULE and path:
                self.file_by_path[(sid, path)] = nid
                if lang == "python" and qname:
                    self.py_modules.setdefault(qname, nid)
            if props:
                if '"is_test"' in props:
                    self.is_test.add(nid)
                    self.in_tests.add(nid)
                elif '"in_test_file"' in props:
                    self.in_tests.add(nid)
                if lang == "python" and ('"imports"' in props or '"stars"' in props or '"attr_types"' in props
                                         or '"returns_q"' in props or '"type_q"' in props):  # fmt: skip
                    p = json.loads(props)
                    if "imports" in p:
                        self.py_imports[nid] = p["imports"]
                    if "stars" in p:
                        self.py_stars[nid] = p["stars"]
                    if "attr_types" in p:
                        self.attr_types[nid] = p["attr_types"]
                    if "returns_q" in p:
                        self.returns[nid] = p["returns_q"]
                    if "type_q" in p:
                        self.var_type[nid] = p["type_q"]
        self.py_roots = {q.split(".", 1)[0] for q in self.py_modules}
        # containment
        self.members: dict[int, dict[str, int]] = defaultdict(dict)
        self.parent: dict[int, int] = {}
        for src, dst in self.db.execute("SELECT src, dst FROM edges WHERE type='CONTAINS'"):
            if dst in self.kind and src in self.kind:
                self.parent[dst] = src
                self.members[src].setdefault(self.name[dst], dst)
        # name indexes
        self.py_top: dict[str, list[int]] = defaultdict(list)
        self.py_mem: dict[str, list[int]] = defaultdict(list)
        self.g_name: dict[tuple[str, str], list[int]] = defaultdict(list)
        self.g_file: dict[int, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        self.g_dir: dict[tuple, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
        self.file_of: dict[int, int] = {}
        self.stem_suffix: dict[tuple, list[int]] = defaultdict(list)
        self.dir_suffix: dict[tuple, set[str]] = defaultdict(set)
        self.dir_files: dict[tuple, list[int]] = defaultdict(list)
        self.inc_suffix: dict[tuple, list[int]] = defaultdict(list)
        for nid, kind in self.kind.items():
            lang = self.lang[nid]
            sid, path = self.src_of[nid], self.path[nid]
            if kind == K.MODULE:
                if lang != "python" and path:
                    fam = _family(lang)
                    stem = path.rsplit(".", 1)[0] if "." in path.rsplit("/", 1)[-1] else path
                    if stem.endswith(".d"):
                        stem = stem[:-2]
                    parts = stem.split("/")
                    keys = [parts]
                    if parts[-1] in _DIR_STEMS and len(parts) > 1:
                        keys.append(parts[:-1])
                    for ps in keys:
                        for k in range(1, min(len(ps), 6) + 1):
                            self.stem_suffix[(sid, fam, "/".join(ps[-k:]))].append(nid)
                    if fam == "c":
                        full = path.split("/")
                        for k in range(1, min(len(full), 5) + 1):
                            self.inc_suffix[(sid, "/".join(full[-k:]))].append(nid)
                    d = posixpath.dirname(path)
                    self.dir_files[(sid, d)].append(nid)
                    dparts = d.split("/") if d else []
                    for k in range(1, min(len(dparts), 6) + 1):
                        self.dir_suffix[(sid, "/".join(dparts[-k:]))].add(d)
                continue
            par = self.parent.get(nid)
            if lang == "python":
                if par is not None and self.kind.get(par) in _TYPELIKE:
                    self.py_mem[self.name[nid]].append(nid)
                elif kind in _TYPELIKE or kind in _CALLABLE:
                    if par is not None and self.kind.get(par) == K.MODULE:
                        self.py_top[self.name[nid]].append(nid)
                continue
            fid = self.file_by_path.get((sid, path)) if path else None
            if fid is None:
                continue
            self.file_of[nid] = fid
            fam = _family(lang)
            nm = self.name[nid]
            self.g_name[(fam, nm)].append(nid)
            self.g_file[fid][nm].append(nid)
            if par == fid or self.kind.get(par or -1) not in (_CALLABLE | _VALUE):
                self.g_dir[(sid, posixpath.dirname(path or ""), fam)][nm].append(nid)
        self.bases: dict[int, list[int]] = defaultdict(list)
        self._mro: dict[int, list[int]] = {}
        self._qc: dict[str, Any] = {}
        self._tc: dict[str, int | None] = {}
        self.imports_of: dict[int, dict[str, Any]] = {}
        self.field_type: dict[int, int] = {}

    # --------------------------------------------------------- python lookup
    def mro(self, cid: int) -> list[int]:
        m = self._mro.get(cid)
        if m is None:
            m = []
            seen: set[int] = set()
            stack = [cid]
            while stack:  # depth-first, left-to-right, first occurrence wins
                c = stack.pop(0)
                if c in seen:
                    continue
                seen.add(c)
                m.append(c)
                stack = list(self.bases.get(c, ())) + stack
            self._mro[cid] = m
        return m

    def _member(self, cid: int, name: str, skip_self: bool = False) -> int | None:
        for c in self.mro(cid)[1 if skip_self else 0 :]:
            m = self.members.get(c)
            if m and name in m:
                return m[name]
        return None

    def _attr_class(self, cid: int, attr: str) -> int | None:
        """Class of attribute ``attr`` of class ``cid`` (via annotations,
        constructor assignments, property return types)."""
        for c in self.mro(cid):
            t = self.attr_types.get(c, {}).get(attr)
            if t:
                r = self._type(t)
                if r is not None:
                    return r
            m = self.members.get(c, {}).get(attr)
            if m is not None:
                t2 = self.var_type.get(m) or self.returns.get(m)
                if t2:
                    r = self._type(t2)
                    if r is not None:
                        return r
                ft = self.field_type.get(m)
                if ft is not None:
                    return ft
        return None

    def _member_chain(self, cid: int, parts: list[str], skip_self: bool = False) -> int | None:
        cur = cid
        for p in parts[:-1]:
            nxt = self._attr_class(cur, p)
            if nxt is None:
                return None
            cur, skip_self = nxt, False
        return self._member(cur, parts[-1], skip_self)

    def _type(self, tref: str, depth: int = 0) -> int | None:
        """Class denoted by a type reference (class, or return type of callable)."""
        if depth == 0 and tref in self._tc:
            return self._tc[tref]
        if depth == 0:
            self._tc[tref] = None  # cycle guard
        out: int | None = None
        if "::" in tref:  # "T::a.b": the type of member a.b of T (attribute type or return type)
            left, _, tail = tref.rpartition("::")
            cur = self._type(left, depth + 1) if depth < 4 else None
            for p in tail.split("."):
                cur = self._attr_class(cur, p) if cur is not None else None
            if depth == 0:
                self._tc[tref] = cur
            return cur
        r = self._q(tref)
        if r is not None and not r[1]:
            nid = r[0]
            k = self.kind[nid]
            if k in _TYPELIKE:
                out = nid
            elif depth < 4:
                t2 = self.returns.get(nid) if k in _CALLABLE else self.var_type.get(nid)
                if t2 and t2 != tref:
                    out = self._type(t2, depth + 1)
        if depth == 0:
            self._tc[tref] = out
        return out

    def _q(self, q: str, depth: int = 0) -> tuple[int, list[str]] | None:
        """Resolve a dotted qualified name to ``(node, unresolved_tail)``."""
        hit = self._qc.get(q, _MISS)
        if hit is not _MISS:
            return hit
        self._qc[q] = None  # cycle guard
        out = self._q_uncached(q, depth)
        self._qc[q] = out
        return out

    def _q_uncached(self, q: str, depth: int) -> tuple[int, list[str]] | None:
        ids = self.by_qname.get(q)
        if ids:
            return ids[0], []
        if depth > 6:
            return None
        parts = q.split(".")
        for i in range(len(parts) - 1, 0, -1):
            pids = self.by_qname.get(".".join(parts[:i]))
            if not pids:
                continue
            pid, rest = pids[0], parts[i:]
            k = self.kind[pid]
            if k == K.MODULE:
                imp = self.py_imports.get(pid)
                if imp and rest[0] in imp:
                    target = ".".join([imp[rest[0]]] + rest[1:])
                    if target != q:
                        r = self._q(target, depth + 1)
                        if r is not None:
                            return r
                for st in self.py_stars.get(pid, ()):
                    r = self._q(".".join([st] + rest), depth + 1)
                    if r is not None:
                        return r
                return None
            if k in _TYPELIKE:
                m = self._member_chain(pid, rest)
                return (m, []) if m is not None else (pid, rest)
            if k in _VALUE:
                t = self.var_type.get(pid)
                cid = self._type(t) if t else None
                if cid is not None:
                    m = self._member_chain(cid, rest)
                    if m is not None:
                        return m, []
                return pid, rest
            return pid, rest
        return None

    def _name_only(self, ids: Iterable[int], src: int, conf: float) -> list[tuple[Any, float, bool]]:
        ids = list(ids)
        if not ids:
            return []
        sid = self.src_of.get(src)
        same = [i for i in ids if self.src_of.get(i) == sid] or ids
        nontest = [i for i in same if i not in self.is_test] or same
        if len(nontest) == 1:
            return [(nontest[0], conf, False)]
        if len(nontest) <= 3:
            return [(i, round(conf / len(nontest), 3), False) for i in nontest]
        return []

    def _py(self, src: int, cands: list) -> list[tuple[Any, float, bool]]:
        for scheme, value, conf in cands:
            if scheme == "q":
                r = self._q(value)
                if r is not None:
                    return [(r[0], conf * (0.9 if r[1] else 1.0), bool(r[1]))]
                if value.split(".", 1)[0] not in self.py_roots:
                    return [(("ext", value), conf, False)]
            elif scheme in ("m", "s"):
                tref, _, tail = value.rpartition("::")
                cid = self._type(tref)
                if cid is None:
                    if "::" not in tref and tref.split(".", 1)[0] not in self.py_roots and self._q(tref) is None:
                        return [(("ext", f"{tref}.{tail}"), conf * 0.8, False)]
                    continue
                m = self._member_chain(cid, tail.split("."), skip_self=(scheme == "s"))
                return [(m, conf, False)] if m is not None else []
            elif scheme == "a":
                return self._name_only(self.py_mem.get(value, ()), src, conf)
            elif scheme == "n":
                return self._name_only(self.py_top.get(value, ()), src, conf)
            elif scheme == "u":
                nid = self.uid2id.get(value)
                if nid is not None:
                    return [(nid, conf, False)]
        return []

    # -------------------------------------------------------- generic lookup
    def _closest(self, fid: int, cands: list[int]) -> list[int]:
        if len(cands) <= 1:
            return cands
        base = (self.path.get(fid) or "").split("/")

        def common(c: int) -> int:
            p = (self.path.get(c) or "").split("/")
            n = 0
            for a, b in zip(base, p):
                if a != b:
                    break
                n += 1
            return n

        best = max(common(c) for c in cands)
        return [c for c in cands if common(c) == best]

    def _spec(self, fid: int, spec: str, fam: str) -> tuple[list[int], str | None, float]:
        """Resolve an import spec to (files, package_dir, confidence)."""
        sid = self.src_of[fid]
        fdir = posixpath.dirname(self.path[fid] or "")
        wild = spec.endswith(".*")
        if wild:
            spec = spec[:-2]
        if fam in ("js", "ruby", "php", "dart", "c", "lua") and (spec.startswith(".") or fam == "c"):
            base = posixpath.normpath(posixpath.join(fdir, spec))
            exts = _JS_EXT if fam == "js" else ("", ".rb", ".php", ".dart", ".lua")
            bases = [base]
            if fam == "js":  # ESM TypeScript imports './x.js' but the source file is x.ts
                stripped = re.sub(r"\.(?:[cm]?js|jsx)$", "", base)
                if stripped != base:
                    bases.append(stripped)
            for bs in bases:
                for e in exts:
                    hit = self.file_by_path.get((sid, bs + e))
                    if hit is not None:
                        return [hit], None, 1.0
            if fam != "c":
                return [], None, 0.0
        if fam in ("jvm", "csharp", "php"):
            ids = self.by_qname.get(spec.replace("\\", "."))
            if ids and not wild:
                f = [self.file_of[i] for i in ids if i in self.file_of]
                if f:
                    return list(dict.fromkeys(f)), None, 1.0
        if fam == "js":
            if spec.startswith("package:"):
                spec = spec.split("/", 1)[-1]
            parts = [p for p in spec.split("/") if p and p not in ("@", "~", "src", ".", "..")]
            if parts:
                parts[-1] = re.sub(r"\.(d\.ts|[cm]?[jt]sx?)$", "", parts[-1])
        elif fam == "go" or fam == "c" or fam == "ruby":
            parts = [p for p in spec.split("/") if p and p not in (".", "..")]
            if fam != "go" and parts:
                parts[-1] = parts[-1].rsplit(".", 1)[0] if fam == "ruby" else parts[-1]
        else:
            parts = [p for p in re.split(r"[/.:\\]+", spec) if p and p not in ("crate", "self", "super")]
        if not parts:
            return [], None, 0.0
        if fam == "c":  # include path suffix, extension included
            hits = self._closest(fid, list(self.inc_suffix.get((sid, "/".join(parts[-5:])), ())))
            if hits:
                stem = (self.path[hits[0]] or "").rsplit(".", 1)[0]
                impl = [f for e in (".c", ".cc", ".cpp", ".cxx", ".m", ".mm")
                        if (f := self.file_by_path.get((sid, stem + e))) is not None]
                return hits[:1] + impl, None, 0.9
            return [], None, 0.0
        if fam == "go":
            if "." not in parts[0] and len(parts) < 2 and (sid, parts[0]) not in self.dir_files:
                return [], None, 0.0
            for k in range(len(parts), 0, -1):
                suffix = "/".join(parts[-k:])
                dirs = self.dir_suffix.get((sid, suffix))
                if dirs:
                    d = sorted(dirs, key=len)[0]
                    return self.dir_files.get((sid, d), []), d, 0.9 if k > 1 else 0.7
                if "." not in parts[0]:
                    break
            return [], None, 0.0
        if wild or fam == "csharp":
            for k in range(len(parts), 0, -1):
                dirs = self.dir_suffix.get((sid, "/".join(parts[-k:])))
                if dirs and (k > 1 or len(parts) == 1):
                    d = sorted(dirs, key=len)[0]
                    return self.dir_files.get((sid, d), []), d, 0.8
            return [], None, 0.0
        minlen = 1
        for ps, conf in ((parts, 0.9), (parts[:-1], 0.85), (parts[:-2], 0.7)):
            if len(ps) < minlen:
                break
            for k in range(min(len(ps), 6), 0, -1):
                hits = self.stem_suffix.get((sid, fam, "/".join(ps[-k:])))
                if hits and k == len(ps[-6:]):
                    hits = self._closest(fid, list(dict.fromkeys(hits)))
                    if len(hits) <= 3:
                        return hits, None, conf if len(hits) == 1 else conf * 0.6
                break
        return [], None, 0.0

    def _ext_pkg(self, spec: str, fam: str) -> str | None:
        spec = spec.rstrip("*").rstrip(".")
        if not spec or spec.startswith("."):
            return None
        if fam == "js":
            p = spec.split("/")
            return "/".join(p[:2]) if spec.startswith("@") and len(p) > 1 else p[0]
        if fam == "go":
            return spec
        if fam in ("jvm", "csharp"):
            return ".".join(spec.split(".")[:2])
        if fam == "c":
            return None
        return re.split(r"[/.:\\]+", spec)[0] or None

    def _wanted(self, rtype: str, ids: Iterable[int]) -> list[int]:
        if rtype == E.CALLS:
            ok = _CALLABLE | _TYPELIKE
        elif rtype in (E.INHERITS, E.IMPLEMENTS, E.USES_TYPE, "MEMBER_OF"):
            ok = _TYPELIKE
        else:
            return list(ids)
        return [i for i in ids if self.kind[i] in ok]

    def _in_files(self, files: Iterable[int], name: str, rtype: str) -> list[int]:
        out: list[int] = []
        for f in files:
            out.extend(self.g_file.get(f, {}).get(name, ()))
        return self._wanted(rtype, out)

    def _generic(self, src: int, rtype: str, name: str, props: dict) -> list[tuple[Any, float, bool]]:
        lang = props.get("lang")
        fam = _family(lang)
        if props.get("macro_call"):  # `write!`, `println!`: only ever bound to a macro defined in the file
            return []
        fid = src if self.kind.get(src) == K.MODULE else self.file_of.get(src)
        if fid is None:
            return []
        imp = self.imports_of.get(fid)
        qual: str | None = props.get("qual")
        cls = self.uid2id.get(props["cls"]) if props.get("cls") else None
        sid = self.src_of[fid]
        fdir = posixpath.dirname(self.path[fid] or "")

        def one(ids: list[int], conf: float) -> list[tuple[Any, float, bool]]:
            ids = list(dict.fromkeys(ids))
            if len(ids) == 1:
                return [(ids[0], conf, False)]
            if len(ids) > 1 and len({self.parent.get(i) for i in ids}) == 1:
                return [(ids[0], conf * 0.9, False)]  # overloads of one function: bind to the first
            if 1 < len(ids) <= 3:
                return [(i, round(conf * 0.6 / len(ids), 3), False) for i in ids]
            return []

        if qual:
            segs = [s for s in qual.split(".") if s] or ["?"]
            head = segs[0]
            if head in ("this", "self", "super", "base", "Self", "@", "cls"):
                if cls is not None:
                    cur: int | None = cls
                    for attr in segs[1:]:  # this.repo.get -> type of field repo
                        cur = self._attr_class(cur, attr) if cur is not None else None
                    if cur is not None:
                        m = self._member(cur, name, skip_self=(head in ("super", "base") and len(segs) == 1))
                        if m is not None:
                            return [(m, 0.9 if len(segs) == 1 else 0.8, False)]
                    if len(segs) == 1:
                        return []
            else:
                if imp:
                    if head in imp["ns"]:
                        r = one(self._in_files(imp["ns"][head], name, rtype), 0.9)
                        if r:
                            return r
                    if head in imp["bind"]:
                        files, imported = imp["bind"][head]
                        for c in self._in_files(files, imported if imported != "default" else head, E.USES_TYPE):
                            m = self._member(c, name)
                            if m is not None:
                                return [(m, 0.9, False)]
                        r = one(self._in_files(files, name, rtype), 0.75)
                        if r:
                            return r
                # qualifier names a type visible here: Type.method / Type::method
                tcands = self._wanted(E.USES_TYPE, self.g_file.get(fid, {}).get(head, [])) or \
                    self._wanted(E.USES_TYPE, self.g_dir.get((sid, fdir, fam), {}).get(head, []))  # fmt: skip
                for c in tcands[:2]:
                    m = self._member(c, name)
                    if m is not None:
                        return [(m, 0.85, False)]
                if cls is not None and len(segs) == 1 and head != "?" and not head[:1].isupper():  # Go `p.grow()`
                    m = self.members.get(cls, {}).get(name)
                    if m is not None and fam in ("go", "rust"):
                        return [(m, 0.7, False)]
                if cls is not None and len(segs) >= 1 and head != "?":  # field of own class: repo.get()
                    fc = self._attr_class(cls, head)
                    for attr in segs[1:]:
                        fc = self._attr_class(fc, attr) if fc is not None else None
                    if fc is not None:
                        m = self._member(fc, name)
                        if m is not None:
                            return [(m, 0.75, False)]
            # Unknown receiver. A capitalised head (`Parser::new()`, `Objects.hash()`) names a type
            # that is not in this source: an external call, never guess.
            if head[:1].isupper() and head not in ("?",):
                return []
            if len(name) < 5 or name in _COMMON_CALLS or name in _BUILTIN_NAMES:
                return []
            if imp and imp["files"]:  # exactly one method with this distinctive name among the imports
                ms = [i for i in self._in_files(imp["files"], name, rtype) if self.kind[i] == K.METHOD]
                if len(ms) == 1:
                    return [(ms[0], 0.45, False)]
            # otherwise only a distinctive, source-wide unique *method* name is worth an edge
            cands = [i for i in self.g_name.get((fam, name), ()) if self.kind[i] == K.METHOD
                     and self.src_of.get(i) == sid]  # fmt: skip
            return [(cands[0], 0.4, False)] if len(cands) == 1 else []
        if imp and name in imp["bind"]:
            files, imported = imp["bind"][name]
            r = one(self._in_files(files, imported if imported != "default" else name, rtype), 0.95)
            if r:
                return r
            if imported == "default" and len(files) == 1:  # default export: the file's main definition
                f = next(iter(files))
                tops = [i for ids in self.g_file.get(f, {}).values() for i in ids
                        if self.parent.get(i) == f and self.kind[i] in (_CALLABLE | _TYPELIKE)]
                tops = self._wanted(rtype, tops)
                if len(tops) == 1:
                    return [(tops[0], 0.7, False)]
        if cls is not None:  # inherited member, implicit this
            m = self._member(cls, name)
            if m is not None and self.kind[m] in (_CALLABLE if rtype == E.CALLS else _CALLABLE | _VALUE | _TYPELIKE):
                return [(m, 0.8, False)]
        if fam in _PKG_SCOPED or fam == "c":
            r = one(self._wanted(rtype, self.g_dir.get((sid, fdir, fam), {}).get(name, [])), 0.85)
            if r:
                return r
        if imp and imp["files"]:
            r = one(self._in_files(imp["files"], name, rtype), 0.75)
            if r:
                return r
        # last resort: a name defined exactly once in this source (never a language builtin,
        # and production code is not bound to something that only exists in tests)
        if name in _BUILTIN_NAMES:
            return []
        cands = self._wanted(rtype, [i for i in self.g_name.get((fam, name), ()) if self.src_of.get(i) == sid])
        cands = [i for i in cands if self.kind.get(self.parent.get(i, -1)) == K.MODULE] or cands
        if src not in self.in_tests:
            cands = [i for i in cands if i not in self.in_tests]
        if len(cands) == 1:
            return [(cands[0], 0.5, False)]
        if len(cands) == 2:
            return [(i, 0.2, False) for i in cands]
        return []

    # --------------------------------------------------------------- emit
    def _edge_type(self, rtype: str, k: str, partial: bool) -> str | None:
        if rtype == E.CALLS:
            if k in _TYPELIKE:
                return E.REFERENCES if partial else E.INSTANTIATES
            if k in _CALLABLE:
                return E.REFERENCES if partial else E.CALLS
            if k in _VALUE:
                return E.READS
            return E.CALLS if k == K.EXTERNAL else None
        if rtype == E.REFERENCES:
            if k in _VALUE:
                return E.READS
            return E.REFERENCES if (k in _CALLABLE or k in _TYPELIKE) else None
        if rtype in (E.READS, E.WRITES):
            if k in _VALUE:
                return rtype
            return E.REFERENCES if (k in _CALLABLE or k in _TYPELIKE) else None
        if rtype in (E.INHERITS, E.IMPLEMENTS, E.RAISES):
            return rtype if (k in _TYPELIKE or k == K.EXTERNAL) else None
        if rtype == E.USES_TYPE:
            if k in _VALUE:  # type alias / TypeVar defined as a module variable
                return E.READS
            return rtype if k in _TYPELIKE else None
        if rtype == E.DECORATED_BY:
            if k in _VALUE:
                return E.READS
            return rtype if (k in _CALLABLE or k in _TYPELIKE or k == K.EXTERNAL) else None
        return None

    def _put(self, src: int, dst: Any, etype: str, conf: float, line: int | None, count: int) -> None:
        if conf < MIN_EDGE_CONF:  # three-way name ambiguity and worse is noise, not knowledge
            return
        key = (src, dst, etype)
        cur = self._out.get(key)
        if cur is None:
            self._out[key] = [conf, count, line]
        else:
            cur[0] = max(cur[0], conf)
            cur[1] += count

    def run(self) -> dict[str, Any]:
        t0 = time.time()
        stats: Counter = Counter()
        with self.s.tx():
            self.db.execute("DELETE FROM edges WHERE origin='resolved'")
            self._load()
            self._out: dict[tuple, list] = {}
            for phase in _PHASES:
                q = (f"SELECT src_uid, type, name, candidates, line, count, props FROM refs "
                     f"WHERE type IN ({','.join('?' * len(phase))})")  # fmt: skip
                for src_uid, rtype, name, cands_s, line, count, props_s in self.db.execute(q, phase).fetchall():
                    src = self.uid2id.get(src_uid)
                    if src is None:
                        continue
                    cands = json.loads(cands_s) if cands_s else []
                    props = json.loads(props_s) if props_s else {}
                    stats["refs"] += 1
                    if rtype == E.IMPORTS:
                        ok = self._import(src, name, cands, props, line)
                    elif rtype == "MEMBER_OF":
                        ok = self._member_of(src, name, props)
                    else:
                        ok = self._ref(src, rtype, name, cands, props, line, count)
                    stats["resolved" if ok else "unresolved"] += 1
                    if not ok:
                        stats[f"unresolved:{rtype}"] += 1
                        if len(self.unresolved_sample) < self.sample_size:
                            self.unresolved_sample.append((src_uid, rtype, name, cands_s, line))
            self._overrides()
            n = self._flush()
            self.s.meta_set("unresolved_refs", str(stats["unresolved"]))
        stats["edges"] = n
        stats["seconds"] = round(time.time() - t0, 2)
        return dict(stats)

    def _import(self, src: int, name: str, cands: list, props: dict, line: int | None) -> bool:
        if cands and cands[0][0] == "mod":
            for _, value, _c in cands:
                mid = self.py_modules.get(value)
                if mid is not None:
                    if mid != src:
                        self._put(src, mid, E.IMPORTS, 1.0, line, 1)
                    return True
            root = cands[0][1].split(".", 1)[0]
            if root in self.py_roots:
                return self._q(cands[0][1]) is not None
            self._put(src, ("pkg", root), E.IMPORTS, 1.0, line, 1)
            return True
        if not cands or cands[0][0] != "spec":
            return False
        spec = cands[0][1]
        fam = _family(props.get("lang"))
        files, pkgdir, conf = self._spec(src, spec, fam)
        tab = self.imports_of.setdefault(src, {"files": set(), "bind": {}, "ns": {}})
        if not files:
            pkg = self._ext_pkg(spec, fam)
            if pkg:
                self._put(src, ("pkg", pkg), E.IMPORTS, 1.0, line, 1)
                return True
            return False
        fset = set(files)
        tab["files"] |= fset
        for local, imported in (props.get("names") or {}).items():
            tab["bind"][local] = (fset, imported)
        if props.get("ns"):
            tab["ns"][props["ns"]] = fset
        if pkgdir is not None:
            did = self.s.id_of(f"{self.s.source_name(self.src_of[src])}:{pkgdir}/")
            if did is not None:
                self._put(src, did, E.IMPORTS, conf, line, 1)
                return True
        for f in files[:12]:
            if f != src:
                self._put(src, f, E.IMPORTS, conf, line, 1)
        return True

    def _member_of(self, src: int, owner: str, props: dict) -> bool:
        r = self._generic(self.file_of.get(src, src), "MEMBER_OF", owner, {"lang": props.get("lang")})
        if not r:
            return False
        cid = r[0][0]
        self.members[cid].setdefault(self.name[src], src)
        self.parent[src] = cid
        self._put(cid, src, E.CONTAINS, 0.9, None, 1)
        return True

    def _ref(self, src: int, rtype: str, name: str, cands: list, props: dict, line: int | None, count: int) -> bool:
        generic = any(c[0] == "g" for c in cands)
        targets: list[tuple[Any, float, bool]] = []
        if generic:
            direct = next((c for c in cands if c[0] == "u"), None)
            if direct is not None and direct[1] in self.uid2id:
                targets = [(self.uid2id[direct[1]], direct[2], False)]
            else:
                targets = self._generic(src, rtype, name, props)
        else:
            targets = self._py(src, cands)
        ok = False
        for dst, conf, partial in targets:
            if isinstance(dst, tuple):
                if rtype in (E.CALLS, E.INHERITS, E.IMPLEMENTS, E.DECORATED_BY, E.RAISES):
                    self._put(src, dst, rtype, conf, line, count)
                    ok = True
                elif rtype in (E.REFERENCES, E.USES_TYPE, E.READS, E.WRITES):
                    ok = True  # reference to an external name: known, deliberately not stored
                continue
            k = self.kind[dst]
            if k == K.MODULE:
                ok = True
                continue
            etype = self._edge_type(rtype, k, partial)
            if etype is None:
                continue
            if dst == src and etype != E.CALLS:
                ok = True
                continue
            if props.get("via") == "import" and etype == E.READS:
                etype = E.REFERENCES
            self._put(src, dst, etype, conf, line, count)
            ok = True
            if etype in (E.INHERITS, E.IMPLEMENTS):
                if dst not in self.bases[src]:
                    self.bases[src].append(dst)
                    self._mro.clear()
            elif etype == E.USES_TYPE and self.kind.get(src) == K.FIELD:
                self.field_type.setdefault(src, dst)
            elif etype == E.INSTANTIATES:
                init = (self._member(dst, "__init__") or self.members.get(dst, {}).get("constructor")
                        or self.members.get(dst, {}).get(self.name[dst]))  # fmt: skip
                if init is not None and self.kind.get(init) == K.METHOD:
                    self._put(src, init, E.CALLS, conf, line, count)
        return ok

    def _overrides(self) -> None:
        for cid, bases in list(self.bases.items()):
            if not bases:
                continue
            chain = self.mro(cid)[1:]
            for mname, mid in self.members.get(cid, {}).items():
                if self.kind.get(mid) != K.METHOD:
                    continue
                for b in chain:
                    bm = self.members.get(b, {}).get(mname)
                    if bm is not None and self.kind.get(bm) == K.METHOD:
                        self._put(mid, bm, E.OVERRIDES, 1.0, None, 1)
                        break

    def _flush(self) -> int:
        ext: dict[tuple, None] = {}
        for (_s, dst, _t) in self._out:
            if isinstance(dst, tuple):
                ext.setdefault(dst)
        recs: dict[str, NodeRec] = {}
        ext_uid: dict[tuple, str] = {}
        contains: list[tuple[str, str]] = []
        for kind, q in ext:
            if not q or len(q) > 160 or not re.match(r"^[@\w./\-$:]+$", q):
                continue
            if kind == "pkg":
                uid = f"ext:{q}"
                recs.setdefault(uid, NodeRec(uid, K.PACKAGE, q, q, props={"stdlib": True} if q in _STDLIB else {},
                                             shared=True))  # fmt: skip
            else:
                root = q.split(".", 1)[0]
                puid = f"ext:{root}"
                recs.setdefault(puid, NodeRec(puid, K.PACKAGE, root, root,
                                              props={"stdlib": True} if root in _STDLIB else {}, shared=True))  # fmt: skip
                if "." in q:
                    uid = f"ext:{q}"
                    recs.setdefault(uid, NodeRec(uid, K.EXTERNAL, q.rsplit(".", 1)[-1], q, shared=True))
                    contains.append((puid, uid))
                else:
                    uid = puid
            ext_uid[(kind, q)] = uid
        ids = self.s.ensure_nodes(recs.values()) if recs else {}
        rows = []
        for (src, dst, etype), (conf, count, line) in self._out.items():
            if isinstance(dst, tuple):
                uid = ext_uid.get(dst)
                d = ids.get(uid) if uid else None
                if d is None:
                    continue
            else:
                d = dst
            rows.append((src, d, etype, round(float(conf), 3), "resolved", None, line, count, None))
        seen = set()
        for puid, uid in contains:
            if (puid, uid) not in seen and puid in ids and uid in ids:
                seen.add((puid, uid))
                rows.append((ids[puid], ids[uid], E.CONTAINS, 1.0, "resolved", None, None, 1, None))
        self.s.add_edges(rows)
        self._gc_externals()
        self.s._uid_cache.clear()
        return len(rows)

    def _gc_externals(self) -> None:
        """Drop external symbols nobody references any more, then empty packages."""
        d = self.db
        dead = ("SELECT id FROM nodes WHERE kind='external' AND artifact_id IS NULL "
                "AND id NOT IN (SELECT dst FROM edges WHERE type!='CONTAINS')")
        d.execute(f"DELETE FROM edges WHERE dst IN ({dead})")
        d.execute(f"DELETE FROM fts WHERE rowid IN ({dead})")
        d.execute("DELETE FROM nodes WHERE kind='external' AND artifact_id IS NULL "
                  "AND id NOT IN (SELECT dst FROM edges)")
        deadp = ("SELECT id FROM nodes WHERE kind='package' AND artifact_id IS NULL "
                 "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
        d.execute(f"DELETE FROM fts WHERE rowid IN ({deadp})")
        d.execute("DELETE FROM nodes WHERE kind='package' AND artifact_id IS NULL "
                  "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
