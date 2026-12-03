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

from .textutil import gc_paused
from .model import E, K, NodeRec
from .store import Store

_CODE_KINDS = (K.MODULE, K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD, K.VARIABLE,
               K.CONSTANT, K.FIELD, K.DOCUMENT, K.COMPONENT, K.PORT, K.ELEMENT)  # fmt: skip  (documents: notebooks carry code refs)
_RTE_API = re.compile(r"Rte_(I?Read|DRead|Receive|I?Write|IWriteRef|Send|Switch|I?Invalidate|Mode|Prm|CData|Call|Result|"
                      r"IsUpdated|Feedback|IStatus)_(\w+)$")  # fmt: skip
_RTE_WRITES = frozenset({"Write", "IWrite", "IWriteRef", "Send", "Switch", "Invalidate", "IInvalidate"})
_TYPELIKE = frozenset({K.CLASS, K.INTERFACE, K.ENUM, K.TYPE})
_CALLABLE = frozenset({K.FUNCTION, K.METHOD})
_VALUE = frozenset({K.VARIABLE, K.CONSTANT, K.FIELD})
_PHASES = [("AR_REF", "AR_SYMBOL", "AR_CONNECT", "AR_IMPL"), (E.IMPORTS,), ("MEMBER_OF",), (E.INHERITS, E.IMPLEMENTS), (E.USES_TYPE,),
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
_RUST_STD_METHODS = frozenset("""as_ref as_mut as_str as_bytes as_slice as_path as_os_str as_ptr to_str to_vec to_owned
to_path_buf to_string_lossy into_iter iter_mut into_inner into_bytes into_string is_empty is_some is_none is_ok is_err
unwrap_or unwrap_or_else unwrap_or_default ok_or ok_or_else and_then or_else map_err map_or filter_map flat_map
valid_up_to stderr stdout stdin flush write_all write_fmt read_to_end read_to_string read_line lines bytes chars
first last next peek take skip rev zip chain enumerate extend truncate clear drain retain reserve with_capacity
capacity starts_with ends_with strip_prefix strip_suffix trim_end trim_start parse eq cmp partial_cmp hash fmt
borrow borrow_mut lock deref deref_mut as_deref file_name file_type extension metadata exists is_file is_dir
kind description source cause get_mut get_ref entry or_insert or_insert_with contains_key""".split())
_BUILTIN_NAMES = frozenset("""setTimeout setInterval clearTimeout clearInterval fetch require parseInt parseFloat
isNaN String Number Boolean Array Object Promise Error Symbol Map Set Date JSON Math len cap make append copy delete
panic recover print println printf sprintf new string int float bool Some None Ok Err vec format write writeln assert
assert_eq assert_ne unwrap expect clone into from default to_string iter collect main init toString equals hashCode
valueOf of get set add put size length push pop map filter reduce forEach then catch finally next close open read
run start stop name test describe it expect beforeEach afterEach""".split())
_CTOR_NAMES = frozenset({"constructor", "__init__", "<init>", "new", "init", "__construct", "initialize"})
MIN_EDGE_CONF = 0.2
_MISS = object()


def _family(lang: str | None) -> str:
    return _FAMILY.get(lang or "", lang or "")


# outside classes whose names are lower case (most are capitalised, which is how a class is told from a function)
_LOWER_CLASSES = frozenset({
    "collections.defaultdict", "collections.deque", "numpy.ndarray", "numpy.matrix", "numpy.dtype", "numpy.generic",
    "datetime.date", "datetime.datetime", "datetime.time", "datetime.timedelta", "datetime.timezone", "array.array",
    "threading.local", "sys.stdout", "sys.stderr", "sys.stdin"})


class Resolver:
    def __init__(self, store: Store, sample_size: int = 0, use_oracle: bool = True):
        self.s = store
        self.db = store.db
        self.use_oracle = use_oracle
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
        self.py_alias: dict[str, str] = {}  # path-spelled module name -> the name its symbols are filed under
        self.py_imports: dict[int, dict[str, str]] = {}
        self.py_stars: dict[int, list[str]] = {}
        self.attr_types: dict[int, dict[str, str]] = {}
        self.returns: dict[int, str] = {}
        self.var_type: dict[int, str] = {}
        self.is_test: set[int] = set()
        self.in_tests: set[int] = set()
        self.default_export: dict[int, str] = {}
        self.file_by_path: dict[tuple[int | None, str], int] = {}
        self.span: dict[int, tuple[int, int]] = {}
        self.rs_field_type: dict[int, str] = {}
        self.rs_ret: dict[int, tuple] = {}
        self.rs_tuple: dict[int, list] = {}
        self.namespaces: set[int] = set()  # inline modules: containers, but not types
        # C, C++ and Java: declared types, argument counts, file-local functions, macros
        self.f_ty: dict[int, str] = {}
        self.ret_ty: dict[int, str] = {}
        self.np: dict[int, tuple[int, int]] = {}
        self.pt: dict[int, list[str]] = {}
        self.pg: dict[int, list] = {}  # Java: type arguments of each parameter's type
        self.c_static: set[int] = set()
        self.c_alias: dict[str, set[str]] = defaultdict(set)
        self.c_mx: dict[str, list[str]] = {}
        self.c_decls: dict[int, list[str]] = {}
        self.macro_nodes: set[int] = set()
        self.ctors: set[int] = set()
        self.pkg: dict[int, str] = {}
        # AUTOSAR: ports by name, the interface behind each port, the component a C file implements
        self.ar_ports: dict[str, list[int]] = defaultdict(list)
        self.ar_iface: dict[int, int] = {}
        self.ar_swc_of_file: dict[int, set[int]] = defaultdict(set)
        self.ar_frags: dict[int, list[int]] = {}
        self.ar_dest: dict[str, str] = {}
        q = (f"SELECT id, uid, kind, name, qname, source_id, path, lang, props, start_line, end_line FROM nodes "
             f"WHERE kind IN ({','.join('?' * len(_CODE_KINDS))}) "
             # path order, not write order: where two candidates tie, the choice must not depend on which file
             # happened to be written first (incremental re-indexing and sharded indexing both change that)
             "ORDER BY path, id")  # fmt: skip
        for nid, uid, kind, name, qname, sid, path, lang, props, sl, el in self.db.execute(q, _CODE_KINDS):
            self.kind[nid] = kind
            if sl is not None:
                self.span[nid] = (sl, el if el is not None else sl)
            self.name[nid] = name
            self.lang[nid] = lang
            self.src_of[nid] = sid
            self.path[nid] = path
            self.uid2id[uid] = nid
            if qname and kind != K.DOCUMENT:
                self.by_qname[qname].append(nid)
            if kind == K.PORT:
                self.ar_ports[name].append(nid)
            if kind == K.MODULE and path:
                self.file_by_path[(sid, path)] = nid
                if lang == "python" and qname:
                    self.py_modules.setdefault(qname, nid)
                    # `src/preview.py` without `src/__init__.py` is module `preview` to code run from
                    # inside src/, and `src.preview` to code run from the repository root. Both are in use.
                    alias = path[:-3].replace("/", ".") if path.endswith(".py") else None
                    if alias and alias.endswith(".__init__"):
                        alias = alias[:-9]
                    if alias and alias != qname:
                        self.py_alias.setdefault(alias, qname)
                        self.py_modules.setdefault(alias, nid)
            if props:
                if '"default_export"' in props:
                    self.default_export[nid] = json.loads(props).get("default_export")
                if '"is_test"' in props:
                    self.is_test.add(nid)
                    self.in_tests.add(nid)
                elif '"in_test_file"' in props:
                    self.in_tests.add(nid)
                if '"namespace"' in props:
                    self.namespaces.add(nid)
                if lang in ("java", "cpp", "c"):
                    p = json.loads(props)
                    if "ty" in p:
                        self.f_ty[nid] = p["ty"]
                    if "ret" in p:
                        self.ret_ty[nid] = p["ret"]
                    if "np" in p:
                        self.np[nid] = tuple(p["np"])
                    if "pt" in p:
                        self.pt[nid] = p["pt"]
                    if "pg" in p:
                        self.pg[nid] = p["pg"]
                    if p.get("static"):
                        self.c_static.add(nid)
                    if p.get("constructor"):
                        self.ctors.add(nid)
                    if p.get("macro"):
                        self.macro_nodes.add(nid)
                        if p.get("alias"):
                            self.c_alias[name].add(p["alias"])
                        if p.get("mx"):
                            self.c_mx.setdefault(name, p["mx"])
                    if kind == K.MODULE:
                        if p.get("decls"):
                            self.c_decls[nid] = p["decls"]
                        if p.get("package"):
                            self.pkg[nid] = p["package"]
                if lang == "rust" and kind == K.FIELD and '"rs_type"' in props:
                    self.rs_field_type[nid] = json.loads(props)["rs_type"]
                elif lang == "rust" and '"rs_ret"' in props:
                    self.rs_ret[nid] = tuple(json.loads(props)["rs_ret"])
                elif lang == "rust" and '"rs_tuple"' in props:
                    self.rs_tuple[nid] = json.loads(props)["rs_tuple"]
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
        if self.ar_ports or any(l == "arxml" for l in self.lang.values()):
            for ids in self.by_qname.values():
                if len(ids) > 1:
                    by_dir: dict[str, list[int]] = defaultdict(list)  # parts of one element live in one model folder
                    for i in ids:
                        if self.lang.get(i) == "arxml":
                            by_dir[posixpath.dirname(self.path.get(i) or "")].append(i)
                    for parts in by_dir.values():
                        if len(parts) > 1:
                            parts.sort()
                            for i in parts:
                                self.ar_frags[i] = parts
        # containment
        self.members: dict[int, dict[str, int]] = defaultdict(dict)
        self.parent: dict[int, int] = {}
        self.ovl: dict[tuple[int, str], list[int]] = defaultdict(list)  # every overload of a member
        for src, dst in self.db.execute("SELECT src, dst FROM edges WHERE type='CONTAINS' ORDER BY dst"):
            if dst in self.kind and src in self.kind:
                self.parent[dst] = src
                self.members[src].setdefault(self.name[dst], dst)
                if self.kind[dst] in _CALLABLE:
                    self.ovl[(src, self.name[dst])].append(dst)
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
        self._load_rust()
        self.bases: dict[int, list[int]] = defaultdict(list)
        self._mro: dict[int, list[int]] = {}
        self._qc: dict[str, Any] = {}
        self._tc: dict[str, int | None] = {}
        self._nt: dict[tuple, int | None] = {}
        self._incl: dict[int, set[int]] = {}
        self.imports_of: dict[int, dict[str, Any]] = {}
        self.field_type: dict[int, int] = {}
        # compiler oracle (SCIP), when one has been imported for a source
        self.oracle: dict[tuple, tuple] = {}
        self.oracle_files: set[tuple] = set()
        self.defs_at: dict[tuple, list[tuple[int, int, int, str]]] = defaultdict(list)
        if self.use_oracle and self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='oracle'").fetchone():
            for sid, path, line, name, tpath, tline, tname, ext in self.db.execute(
                    "SELECT source_id, path, line, name, tpath, tline, tname, ext FROM oracle"):
                self.oracle.setdefault((sid, path, line, name), (tpath, tline, tname or name, ext))
                self.oracle_files.add((sid, path))
            if self.oracle:
                for nid, kind in self.kind.items():
                    if kind not in (K.MODULE, K.DOCUMENT) and nid in self.span and self.path[nid]:
                        st, en = self.span[nid]
                        self.defs_at[(self.src_of[nid], self.path[nid])].append((st, en, nid, self.name[nid]))

    # ------------------------------------------------------------------ rust
    def _load_rust(self) -> None:
        """Cargo crates and the module tree: ``crate::a::b`` and ``other_crate::x`` are paths
        through these, not file-name suffixes."""
        self.rs_crates: dict[int | None, dict[str, str]] = defaultdict(dict)  # crate name -> module-tree root dir
        self.rs_mod: dict[tuple, int] = {}  # (source, root dir, module path) -> file
        self.rs_modpath: dict[int, tuple[str, tuple[str, ...] | None]] = {}
        self.rs_crate_files: dict[tuple, list[tuple[tuple[str, ...], int]]] = defaultdict(list)
        self._rs_items: dict[tuple, list[int]] = {}
        rs_files = [(nid, self.src_of[nid], self.path[nid]) for nid, k in self.kind.items()
                    if k == K.MODULE and self.lang[nid] == "rust" and self.path[nid]]  # fmt: skip
        if not rs_files:
            return
        roots: dict[int | None, list[tuple[str, str]]] = defaultdict(list)  # (crate dir, module-tree root dir)
        for sid, path, props in self.db.execute(
                "SELECT source_id, path, props FROM nodes WHERE kind='file' AND name='Cargo.toml' AND props LIKE '%\"crate\"%'"):
            p = json.loads(props)
            d = posixpath.dirname(path)
            lib = posixpath.normpath(posixpath.join(d, p.get("crate_src") or "src"))
            self.rs_crates[sid][p["crate"]] = lib
            roots[sid].append((d, lib))
            roots[sid].extend((d, posixpath.normpath(posixpath.join(d, r))) for r in p.get("crate_roots", ()))
        for nid, sid, path in rs_files:  # no manifest indexed: a directory holding `src/` is a crate
            if not any(d == "" or path.startswith(d + "/") for d, _ in roots[sid]) and "/src/" in "/" + path:
                d = ("/" + path).rsplit("/src/", 1)[0].lstrip("/")
                lib = posixpath.join(d, "src") if d else "src"
                self.rs_crates[sid].setdefault((d.rsplit("/", 1)[-1] or "crate").replace("-", "_"), lib)
                roots[sid].append((d, lib))
        for sid in roots:
            roots[sid].sort(key=lambda t: -len(t[1]))
        for nid, sid, path in rs_files:
            root = next((r for _d, r in roots[sid] if path.startswith(r + "/")), None)
            if root is None:
                d = max((d for d, _r in roots[sid] if d == "" or path.startswith(d + "/")), key=len, default=None)
                if d is not None:
                    self.rs_modpath[nid] = (d, None)  # tests/, examples/, build.rs: a crate of its own
                continue
            parts = path[len(root) + 1 : -3].split("/")
            if parts[-1] == "mod" or (len(parts) == 1 and parts[0] in ("lib", "main")):
                parts = parts[:-1]
            mp = tuple(parts)
            self.rs_modpath[nid] = (root, mp)
            key = (sid, root, mp)
            if key not in self.rs_mod or path.endswith("lib.rs"):
                self.rs_mod[key] = nid
            self.rs_crate_files[(sid, root)].append((mp, nid))

    def _rust_path(self, fid: int, segs: list[str]) -> tuple[int, tuple[str, tuple[str, ...]], list[str]] | None:
        """Walk a ``::`` path from file ``fid``: (module file, (crate dir, module path), remaining segments)."""
        sid = self.src_of[fid]
        loc = self.rs_modpath.get(fid)
        if not segs:
            return None
        d, mp = loc if loc is not None else (None, None)
        i = 1
        head = segs[0]
        if head == "crate" and mp is not None:
            cur: tuple[str, ...] = ()
        elif head == "self" and mp is not None:
            cur = mp
        elif head == "super" and mp:
            cur = mp[:-1]
            while i < len(segs) and segs[i] == "super" and cur:
                cur = cur[:-1]
                i += 1
        elif mp is not None and (sid, d, mp + (head,)) in self.rs_mod:
            cur, i = mp, 0  # a child module named directly
        elif head in self.rs_crates.get(sid, {}):
            d, cur = self.rs_crates[sid][head], ()
        else:
            return None
        while i < len(segs) and (sid, d, cur + (segs[i],)) in self.rs_mod:
            cur += (segs[i],)
            i += 1
        modfile = self.rs_mod.get((sid, d, cur))
        if modfile is None:
            return None
        return modfile, (d, cur), segs[i:]  # type: ignore[return-value]

    def _rust_item(self, modfile: int, base: tuple[str, tuple[str, ...]], name: str, rtype: str) -> list[int]:
        """Definitions called ``name`` that module ``base`` exposes: its own, or - for the
        usual ``pub use self::inner::Thing`` facade - a single one from the modules below it."""
        key = (modfile, name, rtype)
        hit = self._rs_items.get(key)
        if hit is not None:
            return hit
        out = [i for i in self._in_files([modfile], name, rtype) if not self._in_type(i)]
        if not out:
            d, cur = base
            below = [f for mp, f in self.rs_crate_files.get((self.src_of[modfile], d), ()) if mp[: len(cur)] == cur and f != modfile]
            deep = [i for i in self._in_files(below, name, rtype) if self.parent.get(i) == self.file_of.get(i)]
            if len(deep) == 1:
                out = deep
        self._rs_items[key] = out
        return out

    def _rust_type(self, fid: int, cls: int | None, tname: str) -> int | None:
        """The in-repo type a type name written in file ``fid`` denotes, if any."""
        if tname == "Self":
            return cls
        if "::" in tname:  # `ignore::DirEntry`, `crate::flags::LowArgs`
            segs = tname.split("::")
            r = self._rust_qual(fid, cls, segs[:-1], segs[-1], E.USES_TYPE, {"path": True}, self.imports_of.get(fid))
            return r[0][0] if r and not isinstance(r[0][0], tuple) and self.kind[r[0][0]] in _TYPELIKE else None
        own = self._wanted(E.USES_TYPE, self.g_file.get(fid, {}).get(tname, []))
        if own:
            return own[0]
        imp = self.imports_of.get(fid)
        if not imp or tname in imp["ext"]:
            return None
        if tname in imp["bind"]:
            files, imported = imp["bind"][tname]
            c = self._in_files(files, imported, E.USES_TYPE)
            return c[0] if len(c) == 1 else None
        c = self._in_files(imp.get("globs", ()), tname, E.USES_TYPE)
        return c[0] if len(c) == 1 else None

    def _in_type(self, nid: int) -> bool:
        p = self.parent.get(nid, -1)
        return self.kind.get(p) in _TYPELIKE and p not in self.namespaces

    def _rust_ret_of(self, m: int, recv: int | None) -> tuple[int | None, bool, bool]:
        ret = self.rs_ret.get(m)
        if not ret:
            return None, False, False
        name, wrapped = ret
        owner = self.parent.get(m) if self._in_type(m) else None
        if name == "Self":
            t = recv if recv is not None and (owner is None or self.kind.get(owner) == K.INTERFACE) else owner
            return t, wrapped, False
        t = self._rust_type(self.file_of.get(m, -1), owner, name) if m in self.file_of else None
        return t, wrapped, t is None

    def _rust_callee(self, fid: int, cls: int | None, qual: str, name: str) -> int | None:
        imp = self.imports_of.get(fid)
        if qual:
            segs = qual.split(".")
            if segs == ["Self"]:
                return self._member(cls, name) if cls is not None else None
            r = self._rust_qual(fid, cls, segs, name, E.CALLS, {"path": True}, imp)
            if r is None:
                tc = self._rust_type(fid, cls, segs[0]) if len(segs) == 1 else None
                return self._member(tc, name) if tc is not None else None
            return r[0][0] if r and not isinstance(r[0][0], tuple) else None
        own = [i for i in self.g_file.get(fid, {}).get(name, ()) if self.kind[i] in (_CALLABLE | _TYPELIKE) and not self._in_type(i)]
        if len(own) == 1:
            return own[0]
        if imp and name in imp["bind"]:
            files, imported = imp["bind"][name]
            c = [i for i in self._in_files(files, imported, E.CALLS) if not self._in_type(i)]
            return c[0] if len(c) == 1 else None
        return None

    def _rust_eval(self, fid: int, cls: int | None, e: list, depth: int = 0) -> tuple[int | None, bool, bool]:
        """Type of a receiver expression: (type node, still wrapped in Result/Option, known to be external)."""
        if depth > 10 or not e:
            return None, False, False
        k = e[0]
        if k == "T":
            t = self._rust_type(fid, cls, e[1])
            return t, False, t is None
        if k == "self":
            return cls, False, False
        if k == "unwrap":
            t, _w, x = self._rust_eval(fid, cls, e[1], depth + 1)
            return t, False, x
        if k == "path":
            c = self._rust_callee(fid, cls, e[1], e[2])
            if c is None:
                return None, False, False
            if self.kind[c] in _TYPELIKE:
                return c, False, False
            return self._rust_ret_of(c, cls if e[1] == "Self" else None)
        t, wrapped, x = self._rust_eval(fid, cls, e[1], depth + 1)
        if t is None or wrapped:
            return None, False, x
        if k == "field":
            if e[2].isdigit():  # `self.0` of a tuple struct
                tys = self.rs_tuple.get(t, ())
                i = int(e[2])
                r = self._rust_type(self.file_of.get(t, fid), t, tys[i]) if i < len(tys) and tys[i] else None
                return r, False, r is None and i < len(tys) and bool(tys[i])
            return self._attr_class(t, e[2]), False, False
        if k == "call":
            m = self._member(t, e[2])
            return self._rust_ret_of(m, t) if m is not None else (None, False, False)
        return None, False, False

    def _rust_qual(self, fid: int, cls: int | None, segs: list[str], name: str, rtype: str, props: dict,
                   imp: dict | None) -> list[tuple[Any, float, bool]] | None:  # fmt: skip
        """Rust-specific binding of a qualified name; None means "no opinion, use the generic rules"."""
        if segs[0] == "$crate":
            segs = ["crate"] + segs[1:]
        head = segs[0]
        if not props.get("path"):  # a value: `x.method()`, `x.field.method()`, `a.b()?.method()`
            rx = props.get("rx")
            if not rx:
                return None
            t, wrapped, ext = self._rust_eval(fid, cls, rx)
            if t is None or wrapped:
                return [] if ext or wrapped else None  # typed, but not a type defined here: an external call
            m = self._member(t, name)
            return [(m, 0.8 if "call" in json.dumps(rx) or "path" in json.dumps(rx) else 0.85, False)] if m is not None else []
        if head == "Self":
            if len(segs) == 1 or cls is None:
                return None
            return []
        tnode: int | None = None
        rest = segs[1:]
        res = None
        if imp and head in imp["ns"] and head not in ("crate", "self", "super"):
            mf = next(iter(imp["ns"][head]))
            loc = self.rs_modpath.get(mf)
            if loc is not None and loc[1] is not None:
                res = self._rust_path(mf, ["self"] + rest) if rest else (mf, loc, [])
            else:
                res = (mf, ("", ()), rest) if not rest else None
        elif imp and head in imp["bind"]:
            files, imported = imp["bind"][head]
            c = self._in_files(files, imported, E.USES_TYPE)
            if len(c) != 1:
                return []
            tnode = c[0]
        elif imp and head in imp["ext"]:
            return None  # the generic rules record the external target
        else:
            res = self._rust_path(fid, segs)
            if res is None:
                if head[:1].isupper():
                    tnode = self._rust_type(fid, cls, head)
                    if tnode is None:
                        return []
                else:
                    return [] if head in ("crate", "self", "super") else None
        if tnode is None and res is not None:
            modfile, base, rest = res
            if not rest:
                ids = self._rust_item(modfile, base, name, rtype)
                ids = list(dict.fromkeys(ids))
                return [(ids[0], 0.9, False)] if len(ids) == 1 else []
            t = self._rust_item(modfile, base, rest[0], E.USES_TYPE)
            if len(t) != 1:
                return []
            tnode, rest = t[0], rest[1:]
        if tnode is None or rest:
            return []
        m = self._member(tnode, name)
        return [(m, 0.9, False)] if m is not None else []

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
                rt = self.rs_field_type.get(m)
                if rt and m in self.file_of:
                    r = self._rust_type(self.file_of[m], c, rt)
                    if r is not None:
                        return r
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
        if self.py_alias:
            for i in range(len(parts), 0, -1):
                real = self.py_alias.get(".".join(parts[:i]))
                if real is not None:
                    r = self._q(".".join([real] + parts[i:]), depth + 1)
                    if r is not None:
                        return r
                    break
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
                    # a member of an outside class's instance (`requests.Session().get`, `x: np.ndarray`) is that
                    # class's member; one of what an outside *function* returns (`json.loads(s).get`) is unknown -
                    # not a thing called `json.loads.get`
                    if not (tref.rsplit(".", 1)[-1][:1].isupper() or tref in _LOWER_CLASSES):
                        continue
                    if "::" not in tref and tref.split(".", 1)[0] not in self.py_roots and self._q(tref) is None:
                        return [(("ext", f"{tref}.{tail}"), conf * 0.8, False)]
                    continue
                m = self._member_chain(cid, tail.split("."), skip_self=(scheme == "s"))
                return [(m, conf, False)] if m is not None else []
            elif scheme == "a":
                # Attribute name on a receiver of unknown type. Binding it to "the only member with
                # that name" was right 14% of the time against a compiler index, so it is not done.
                return []
            elif scheme == "n":
                return self._name_only(self.py_top.get(value, ()), src, conf)
            elif scheme == "u":
                nid = self.uid2id.get(value)
                if nid is not None:
                    return [(nid, conf, False)]
        return []

    # -------------------------------------------------------- generic lookup
    # ------------------------------------------- typed receivers (C++, Java)
    def _outer(self, cid: int | None) -> list[int]:
        """A class and the classes it is nested in, innermost first."""
        out: list[int] = []
        while cid is not None and len(out) < 8:
            if self.kind.get(cid) in _TYPELIKE and cid not in self.namespaces:
                out.append(cid)
            cid = self.parent.get(cid)
        return out

    _LOOSE = frozenset({"?", "Object", "T", "auto"})
    _NUM = frozenset({"int", "long", "short", "byte", "double", "float", "Integer", "Long", "Short", "Byte",
                      "Double", "Float", "Number", "num", "size_t", "unsigned", "bool", "char"})  # fmt: skip
    _STR = frozenset({"String", "CharSequence", "Comparable", "Serializable", "char*", "string", "string_view"})

    def _arg_fit(self, m: int, ax: list, ctx: tuple) -> int | None:
        """How well the arguments of a call suit overload ``m``; None when one of them cannot be passed."""
        pt = self.pt.get(m)
        if not pt:
            return 0
        src, fid, cls = ctx
        mf, mp = self.file_of.get(m), self.parent.get(m)
        mcls = mp if self.kind.get(mp or -1) in _TYPELIKE else None
        score = 0
        for a, p in zip(ax, pt):
            if a is None or p in self._LOOSE:
                continue
            if a[0] == "L":
                lit = a[1]
                if lit == "null":
                    if p in self._NUM and p[:1].islower():
                        return None
                elif lit in ("String", "char*"):
                    if p in ("String", "char*", "string"):
                        score += 2
                    elif p not in self._STR:
                        return None
                elif lit in ("int", "double", "char", "num", "boolean", "bool"):
                    if p == lit or (lit == "boolean" and p == "Boolean"):
                        score += 2
                    elif p in self._NUM and lit not in ("boolean", "bool"):
                        score += 1
                    elif p not in ("Number", "Comparable", "Serializable"):
                        return None
                elif lit == "Class":
                    if p == "Class":
                        score += 2
                    elif p not in ("Type", "Serializable", "AnnotatedElement", "GenericDeclaration"):
                        return None
                continue
            P = self._named_type(mf, mcls, p) if mf is not None else None
            if a[0] == "T" and (A := self._named_type(fid, cls, a[1])) is None:
                if a[1] == p:
                    score += 2
                elif P is not None or (p in self._NUM and p[:1].islower()) or p == "[]":
                    return None  # a value of a library type is never one of our classes, a number or an array
                continue
            A = self._gx(src, fid, cls, a, 4)[0]
            if A is None:
                continue
            if P is None:
                if p in self._NUM or p in ("String", "char*", "[]"):
                    return None
                continue
            if P == A:
                score += 2
            elif P in self.mro(A):
                score += 1
            else:
                return None
        return score

    def _pick(self, cid: int, name: str, argc: int | None, ax: list | None = None, ctx: tuple | None = None) -> int | None:
        """Method ``name`` of class ``cid`` or a base, choosing among overloads by argument count
        and, where the arguments have a known type, by parameter type."""
        for c in self.mro(cid):
            lst = self.ovl.get((c, name))
            if not lst:
                continue
            if len(lst) == 1 or argc is None:
                return lst[0]
            fit = [m for m in lst if (np := self.np.get(m)) is None or (np[0] <= argc and (np[1] < 0 or argc <= np[1]))]
            if len(fit) > 1 and ax and ctx:
                scored = [(s, -i, m) for i, m in enumerate(fit) if (s := self._arg_fit(m, ax, ctx)) is not None]
                if scored:
                    return max(scored)[2]
            if fit:
                return fit[0]
            # no overload of this class takes that many arguments: one of a base class may
        return None

    def _named_type(self, fid: int, cls: int | None, name: str) -> int | None:
        """The indexed class a type name written in file ``fid`` (inside ``cls``) denotes, or None."""
        key = (fid, cls, name)
        if key in self._nt:
            return self._nt[key]
        self._nt[key] = None
        out = self._named_type0(fid, cls, name)
        self._nt[key] = out
        return out

    def _named_type0(self, fid: int, cls: int | None, name: str) -> int | None:
        fam = _family(self.lang.get(fid))
        if "." in name and fam == "jvm":  # `Outer.Inner`: the outer type, then its nested type
            head, *rest = name.split(".")
            c = self._named_type(fid, cls, head)
            for part in rest:
                if c is None:
                    break
                m = None
                for k in self.mro(c):
                    m = self.members.get(k, {}).get(part)
                    if m is not None and self.kind.get(m) in _TYPELIKE:
                        break
                    m = None
                c = m
            return c if c is not None else self._named_type(fid, cls, rest[-1])

        def types(ids: Iterable[int]) -> list[int]:
            return [i for i in dict.fromkeys(ids) if self.kind.get(i) in _TYPELIKE and i not in self.namespaces]

        for c in self._outer(cls):  # the class itself, a nested type, one inherited from a base
            if self.name.get(c) == name:
                return c
            for k in self.mro(c):
                m = self.members.get(k, {}).get(name)
                if m is not None and self.kind.get(m) in _TYPELIKE:
                    return m
        here = types(self.g_file.get(fid, {}).get(name, ()))
        if here:
            return ([i for i in here if self.parent.get(i) == fid] or here)[0]
        imp = self.imports_of.get(fid)
        if imp:
            if name in imp["bind"]:
                files, imported = imp["bind"][name]
                hit = types(self._in_files(files, imported, E.USES_TYPE))
                return hit[0] if hit else None
            if name in imp["ext"]:
                return None
        sid = self.src_of[fid]
        if fam == "jvm":
            pkg = self.pkg.get(fid)
            if pkg:
                hit = [i for i in types(self.by_qname.get(f"{pkg}.{name}", ())) if self.src_of.get(i) == sid]
                if hit:
                    return hit[0]
            near = types(self.g_dir.get((sid, posixpath.dirname(self.path[fid] or ""), fam), {}).get(name, ()))
            near = [i for i in near if self.kind.get(self.parent.get(i, -1)) == K.MODULE]
            if len(near) == 1:
                return near[0]
            if imp and imp["files"]:  # `import com.acme.shapes.*;`
                pool = [i for i in types(self._in_files(imp["files"], name, E.USES_TYPE))
                        if self.kind.get(self.parent.get(i, -1)) == K.MODULE]  # fmt: skip
                if len(pool) == 1:
                    return pool[0]
            return None  # java.lang, or a dependency: not ours
        pool = types(i for f in self._includes(fid) for i in self.g_file.get(f, {}).get(name, ()))
        if not pool:
            pool = types(i for i in self.g_name.get((fam, name), ()) if self.src_of.get(i) == sid)
        pool = [i for i in pool if self.kind.get(i) != K.TYPE] or pool  # a class over a typedef of the same name
        if len(pool) > 1:
            pool = self._closest(fid, pool)
        return pool[0] if len(pool) == 1 else None

    def _includes(self, fid: int) -> set[int]:
        """Files reachable from ``fid`` through its imports (C and C++ includes are transitive)."""
        got = self._incl.get(fid)
        if got is None:
            got = set()
            todo = [fid]
            while todo and len(got) < 4000:
                f = todo.pop()
                for g in (self.imports_of.get(f) or {}).get("files", ()):
                    if g not in got:
                        got.add(g)
                        todo.append(g)
            self._incl[fid] = got
        return got

    def _field_class(self, cid: int, attr: str) -> tuple[int | None, bool]:
        """(class of field ``attr`` of ``cid``, the field exists)."""
        for c in self.mro(cid):
            m = self.members.get(c, {}).get(attr)
            if m is not None and self.kind.get(m) in _VALUE:
                ty = self.f_ty.get(m)
                fid = self.file_of.get(m)
                return (self._named_type(fid, c, ty) if ty and fid is not None else None), True
        return None, False

    def _ret_class(self, m: int) -> int | None:
        ty = self.ret_ty.get(m)
        fid = self.file_of.get(m)
        if not ty or fid is None:
            return None
        par = self.parent.get(m)
        return self._named_type(fid, par if self.kind.get(par or -1) in _TYPELIKE else None, ty)

    def _gx(self, src: int, fid: int, cls: int | None, e: list | None, depth: int = 0) -> tuple[int | None, bool]:
        """Evaluate a receiver expression: (its class, or None; whether its type is known not to be ours)."""
        if not e or depth > 8:
            return None, False
        op = e[0]
        if op == "T":
            c = self._named_type(fid, cls, e[1])
            return c, c is None
        if op == "X":
            return None, True
        if op == "this":
            return cls, False
        if op == "id":
            for c in self._outer(cls):
                t, found = self._field_class(c, e[1])
                if found:
                    return t, t is None
            if _family(self.lang.get(fid)) == "c":  # a file-level variable
                for v in self.g_file.get(fid, {}).get(e[1], ()):
                    if self.kind.get(v) in _VALUE and self.parent.get(v) == fid:
                        ty = self.f_ty.get(v)
                        t = self._named_type(fid, cls, ty) if ty else None
                        return t, t is None
            c = self._named_type(fid, cls, e[1])  # a type: `Parser.parse()`
            return c, False
        if op == "field":
            base, ext = self._gx(src, fid, cls, e[1], depth + 1)
            if base is None:
                return None, ext
            t, found = self._field_class(base, e[2])
            return t, t is None
        if op == "lt":  # a lambda parameter of a lambda assigned to a declared functional type
            return self._fi_param_class(fid, cls, e[1], e[2] or [], e[3]), False
        if op == "lp":  # a lambda parameter: typed by the functional parameter of the method it is passed to
            m = self._call_target(src, fid, cls, e[1], depth + 1)
            if m is None:
                return None, False
            return self._lambda_param_class(m, e[2], e[3]), False
        if op == "call":
            argc = e[3] if len(e) > 3 else None
            if e[1] is None:
                m = None
                for c in self._outer(cls):
                    m = self._pick(c, e[2], argc)
                    if m is not None:
                        break
                if m is None:
                    r = self._generic0(src, E.CALLS, e[2], {"lang": self.lang.get(fid), "argc": argc, "_inner": True})
                    m = r[0][0] if r and not isinstance(r[0][0], tuple) else None
                    if m is not None and self.kind.get(m) in _TYPELIKE:
                        return m, False  # `Shape(3)`: a temporary
            else:
                base, ext = self._gx(src, fid, cls, e[1], depth + 1)
                if base is None:
                    return None, ext
                m = self._pick(base, e[2], argc)
            if m is None:
                return None, True
            t = self._ret_class(m)
            return t, t is None
        return None, False

    def _call_target(self, src: int, fid: int, cls: int | None, e: list | None, depth: int = 0) -> int | None:
        """The method a ["call", receiver, name, argc] expression calls, or None."""
        if not e or e[0] != "call" or depth > 8:
            return None
        argc = e[3] if len(e) > 3 else None
        if e[1] is None:
            for c in self._outer(cls):
                m = self._pick(c, e[2], argc)
                if m is not None:
                    return m
            return None
        base, _ = self._gx(src, fid, cls, e[1], depth + 1)
        return self._pick(base, e[2], argc) if base is not None else None

    _NO_OBJ_ARG = re.compile(r"^(Int|Long|Double|Boolean)(Function|Consumer|Predicate|UnaryOperator|BinaryOperator|Supplier)$")

    def _lambda_param_class(self, m: int, idx: int, i: int) -> int | None:
        """Class of parameter ``i`` of a lambda passed as argument ``idx`` of method ``m``."""
        fid = self.file_of.get(m)
        if fid is None or idx < 0:
            return None
        par = self.parent.get(m)
        owner = par if self.kind.get(par or -1) in _TYPELIKE else None
        pt = self.pt.get(m) or []
        pg = self.pg.get(m) or []
        fi = pt[idx] if idx < len(pt) else None
        args = pg[idx] if idx < len(pg) else []
        return self._fi_param_class(fid, owner, fi, args, i)

    def _fi_param_class(self, fid: int, owner: int | None, fi: str | None, args: list, i: int) -> int | None:
        """Class of parameter ``i`` of a lambda whose functional interface type is ``fi<args>``."""
        if args and fi and not self._NO_OBJ_ARG.match(fi):
            # Consumer<T>, Function<T, R>, BiConsumer<T, U>, Predicate<T>, ...: parameter i is type argument i
            ta = args[i] if i < len(args) else None
            return self._named_type(fid, owner, ta) if ta and ta != "?" else None
        if fi and fi not in ("?", "[]"):  # an interface of ours with a single method: its parameter i
            c = self._named_type(fid, owner, fi)
            if c is not None and self.kind.get(c) == K.INTERFACE:
                ms = [x for x in self.members.get(c, {}).values() if self.kind.get(x) == K.METHOD]
                if len(ms) == 1:
                    mpt = self.pt.get(ms[0]) or []
                    if i < len(mpt) and mpt[i] not in ("?", "[]"):
                        return self._named_type(self.file_of.get(ms[0], fid), c, mpt[i])
        return None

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
        if fam == "rust":
            self._rs_module_spec = False
            segs = [x for x in spec.split("::") if x]
            res = self._rust_path(fid, segs)
            if res is None:
                return [], None, 0.0
            modfile, base, rest = res
            if not rest:
                self._rs_module_spec = True
                return [modfile], None, 1.0
            ids = self._rust_item(modfile, base, rest[0], E.REFERENCES)
            files = list(dict.fromkeys(self.file_of[i] for i in ids if i in self.file_of))
            if files and len(files) <= 2:
                return files, None, 0.95
            return [modfile], None, 0.7  # a macro, a re-export of a dependency, or a name we do not model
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
        if fam == "rust":
            head = spec.split("::", 1)[0]
            # `crate::..` that did not resolve is still this crate; `use Kind::*` names a type
            return None if head in ("crate", "self", "super") or not head or head[:1].isupper() else head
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
        # a definition nested inside a function is invisible from another file
        out = [i for i in out if self.kind.get(self.parent.get(i, -1)) not in _CALLABLE]
        return self._wanted(rtype, out)

    def _one(self, ids: Iterable[int], conf: float) -> list[tuple[Any, float, bool]]:
        ids = list(dict.fromkeys(ids))
        if len(ids) == 1:
            return [(ids[0], conf, False)]
        if len(ids) > 1 and len({self.parent.get(i) for i in ids}) == 1:
            return [(ids[0], conf * 0.9, False)]  # overloads of one function: bind to the first
        return []  # several unrelated candidates: measured against compiler output, guessing is ~8% right

    def _fits(self, ids: list[int], argc: int | None) -> list[int]:
        """Candidates that accept ``argc`` arguments (all of them when none does, or it is unknown)."""
        if argc is None or len(ids) < 2:
            return ids
        fit = [m for m in ids if (np := self.np.get(m)) is None or (np[0] <= argc and (np[1] < 0 or argc <= np[1]))]
        return fit or ids

    def _c_free(self, src: int, fid: int, rtype: str, name: str, argc: int | None) -> list[tuple[Any, float, bool]]:
        """A bare name in C or C++: a function, a macro or a type - wherever the linker would find it."""
        sid = self.src_of[fid]
        pool = self._wanted(rtype, [i for i in self.g_name.get(("c", name), ()) if self.src_of.get(i) == sid])
        inc = self._includes(fid)
        pool = [i for i in pool if i not in self.namespaces
                and self.kind.get(self.parent.get(i, -1)) not in _CALLABLE          # defined inside a function
                and (i not in self.c_static or self.file_of.get(i) == fid           # file-local elsewhere -
                     or self.file_of.get(i) in inc)]                                # unless in an included header
        if rtype == E.CALLS:  # a method is reached through an object, never by its bare name
            pool = [i for i in pool if self.kind[i] != K.METHOD or self.parent.get(i) in self.namespaces]
        if not pool:
            return []
        pool = self._fits(pool, argc)
        fdir = posixpath.dirname(self.path[fid] or "")
        tiers = (([i for i in pool if self.file_of.get(i) == fid], 0.9),
                 ([i for i in pool if self.file_of.get(i) in inc], 0.9),
                 (pool if len({self.file_of.get(i) for i in pool}) == 1 else [],
                  0.85 if any(name in self.c_decls.get(f, ()) for f in inc) else 0.6),
                 ([i for i in pool if posixpath.dirname(self.path.get(i) or "") == fdir], 0.85))
        for group, conf in tiers:
            r = self._variants(group, conf)
            if r:
                return r
        if src not in self.in_tests:
            pool = [i for i in pool if i not in self.in_tests] or pool
        return self._variants(self._closest(fid, pool), 0.5)

    def _variants(self, ids: list[int], conf: float) -> list[tuple[Any, float, bool]]:
        """One definition, or the same function written once per ``#if`` branch (all of them: which
        one is compiled depends on a configuration this graph does not have)."""
        ids = list(dict.fromkeys(ids))
        if len(ids) <= 1:
            return [(ids[0], conf, False)] if ids else []
        first = ids[0]
        same = [i for i in ids if self.file_of.get(i) == self.file_of.get(first) and self.parent.get(i) == self.parent.get(first)
                and self.pt.get(i) == self.pt.get(first) and self.np.get(i) == self.np.get(first)]
        if len(same) == len(ids) and len(ids) <= 4:
            return [(i, round(conf * 0.9, 3), False) for i in ids]
        return self._one(ids, conf)

    def _generic(self, src: int, rtype: str, name: str, props: dict) -> list[tuple[Any, float, bool]]:
        if rtype != E.CALLS or props.get("qual") or _family(props.get("lang")) != "c":
            return self._generic0(src, rtype, name, props)
        seen = {name}
        for _ in range(3):  # `#define fits_open_file ffopen`: the call is to ffopen
            al = self.c_alias.get(name)
            if not al or len(al) != 1 or next(iter(al)) in seen \
                    or not self.g_name.get(("c", next(iter(al)))):  # (`#define f z_f` under an #ifdef nobody sets)
                break
            name = next(iter(al))
            seen.add(name)
        out = self._generic0(src, rtype, name, props)
        mx = self.c_mx.get(name)
        depth = props.get("_mx", 0)
        if mx and depth < 2 and (not out or out[0][0] in self.macro_nodes):
            # a function-like macro: what its body calls is called from here
            sub = {k: v for k, v in props.items() if k not in ("argc", "rx")}
            sub["_mx"] = depth + 1
            got = {t[0] for t in out} | {src}
            for callee in mx:
                for t, conf, part in self._generic(src, rtype, callee, sub):
                    if t not in got:
                        got.add(t)
                        out.append((t, round(conf * 0.9, 3), part))
        return out

    def _generic0(self, src: int, rtype: str, name: str, props: dict) -> list[tuple[Any, float, bool]]:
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
        one = self._one
        argc = props.get("argc")
        ax = props.get("ax")
        typed = lang in ("java", "cpp", "c")
        if typed and (cls is None or cls in self.namespaces):
            cls = None  # (a namespace is not a class; a method defined outside its class body belongs to the class)
            par = self.parent.get(src) if self.kind.get(src) in _CALLABLE else None
            if par is not None and self.kind.get(par) in _TYPELIKE and par not in self.namespaces:
                cls = par
        if typed and props.get("rx") and rtype == E.CALLS:
            t, ext = self._gx(src, fid, cls, props["rx"])
            if t is not None:
                m = self._pick(t, name, argc, ax, (src, fid, cls))
                return [(m, 0.9 if props["rx"][0] in ("T", "this", "id") else 0.85, False)] if m is not None else []
            if ext:
                return []  # the receiver's type is not one of ours: nothing here can be the callee
        if typed and props.get("new"):
            if imp and name in imp["ext"]:
                return [(("ext", imp["ext"][name]), 0.95, False)]
            t = self._named_type(fid, cls, name)
            return [(t, 0.9, False)] if t is not None else []
        if lang == "cpp" and qual and props.get("path") and rtype == E.CALLS:
            last = [s for s in qual.split(".") if s][-1]
            t = self._named_type(fid, cls, last)
            if t is not None:
                m = self._pick(t, name, argc, ax, (src, fid, cls))
                return [(m, 0.9, False)] if m is not None else []
            spaces = [i for i in self.g_name.get(("c", last), ()) if i in self.namespaces and self.src_of.get(i) == sid]
            cands = [m for n in spaces for m in self.ovl.get((n, name), ())]
            cands = [i for i in cands if i not in self.c_static or self.file_of.get(i) == fid
                     or self.file_of.get(i) in self._includes(fid)]
            if cands:
                cands = self._fits(cands, argc)
                return one(cands, 0.9) or one(self._closest(fid, cands), 0.7)
            for n in spaces:  # `geo::Shape(..)`
                m = self.members.get(n, {}).get(name)
                if m is not None and self.kind.get(m) in _TYPELIKE:
                    return [(m, 0.9, False)]
            return []  # std::, or a library that is not indexed

        if qual:
            segs = [s for s in qual.split(".") if s] or ["?"]
            head = segs[0]
            if fam == "rust" and (head != "?" or props.get("rx")):
                r = self._rust_qual(fid, cls, segs, name, rtype, props, imp)
                if r is not None:
                    return r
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
                if imp and head in imp["ext"] and rtype in (E.CALLS, E.INHERITS, E.IMPLEMENTS):
                    tail = ".".join(segs[1:] + [name])
                    return [(("ext", f"{imp['ext'][head]}.{tail}"), 0.95, False)]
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
                        return []  # an imported value whose type we cannot see: do not guess
                # qualifier names a type visible here: Type.method / Type::method
                tcands = self._wanted(E.USES_TYPE, self.g_file.get(fid, {}).get(head, [])) or \
                    self._wanted(E.USES_TYPE, self.g_dir.get((sid, fdir, fam), {}).get(head, []))  # fmt: skip
                for c in tcands[:2]:
                    m = self._member(c, name)
                    if m is not None:
                        return [(m, 0.85, False)]
                if cls is not None and len(segs) == 1 and head != "?" and not head[:1].isupper():  # Go `p.grow()`
                    m = self.members.get(cls, {}).get(name)
                    if m is not None and fam == "go":  # (rust always spells its receiver `self`)
                        return [(m, 0.7, False)]
                if cls is not None and len(segs) >= 1 and head != "?" and fam not in ("rust", "go"):  # field of own class: repo.get()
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
            if len(name) < 5 or name in _COMMON_CALLS or name in _BUILTIN_NAMES or (fam == "rust" and name in _RUST_STD_METHODS):
                return []
            if imp and imp["files"]:  # exactly one method with this distinctive name among the imports
                ms = [i for i in self._in_files(imp["files"], name, rtype) if self.kind[i] == K.METHOD]
                if len(ms) == 1:
                    return [(ms[0], 0.45, False)]
            # A method name that merely happens to be unique in the source is not evidence: measured
            # against compiler output this rule was right 9% of the time, so it no longer exists.
            return []
        if imp and name in imp["ext"]:
            return [(("ext", imp["ext"][name]), 0.95, False)] if rtype in (E.CALLS, E.INHERITS, E.IMPLEMENTS) else []
        if imp and name in imp["bind"]:
            files, imported = imp["bind"][name]
            r = one(self._in_files(files, imported if imported != "default" else name, rtype), 0.95)
            if r:
                return r
            if imported == "default" and len(files) == 1:  # default export
                f = next(iter(files))
                dn = self.default_export.get(f)
                if dn:
                    r = one(self._in_files([f], dn, rtype), 0.95)
                    return r
                tops = [i for ids in self.g_file.get(f, {}).values() for i in ids
                        if self.parent.get(i) == f and self.kind[i] in (_CALLABLE | _TYPELIKE)]
                tops = self._wanted(rtype, tops)
                if len(tops) == 1:
                    return [(tops[0], 0.7, False)]
        if fam == "rust":  # an item of this file that is not at its top level (`mod tests { fn helper() }`)
            near = [i for i in self._wanted(rtype, self.g_file.get(fid, {}).get(name, []))
                    if not self._in_type(i) and self.kind.get(self.parent.get(i, -1)) not in _CALLABLE]  # fmt: skip
            r = one(near, 0.85)
            if r:
                return r
        if typed and rtype == E.CALLS:  # implicit this: the class, its bases, the classes it is nested in
            for i, c in enumerate(self._outer(cls)):
                m = self._pick(c, name, argc, ax, (src, fid, cls))
                if m is not None:
                    return [(m, 0.9 if i == 0 else 0.85, False)]
            if lang == "java":
                return []  # Java has no free functions: a bare name is inherited, enclosing or statically imported
        elif cls is not None and not (fam in ("rust", "go") and rtype == E.CALLS):  # inherited member, implicit this
            m = self._member(cls, name)
            if m is not None and self.kind[m] in (_CALLABLE if rtype == E.CALLS else _CALLABLE | _VALUE | _TYPELIKE):
                return [(m, 0.8, False)]
        if fam == "c" and rtype == E.CALLS:
            return self._c_free(src, fid, rtype, name, argc)
        if fam in _PKG_SCOPED or fam == "c":
            r = one(self._wanted(rtype, self.g_dir.get((sid, fdir, fam), {}).get(name, [])), 0.85)
            if r:
                return r
        if imp and (imp.get("globs") if fam == "rust" else imp["files"]):  # rust: only a glob import exposes unnamed items
            pool = self._in_files(imp["globs"] if fam == "rust" else imp["files"], name, rtype)
            if fam == "rust":
                pool = [i for i in pool if not self._in_type(i)]
            r = one(pool, 0.75)
            if r:
                return r
        # last resort: a name defined exactly once in this source (never a language builtin,
        # and production code is not bound to something that only exists in tests)
        if name in _BUILTIN_NAMES:
            return []
        if fam == "rust":
            # A bare Rust name is visible only through this file's own items and its `use` lines; what is
            # left to explain is a glob import whose re-exports we could not follow, inside one crate.
            if not (imp and imp.get("globs")):
                return []
            crate = self.rs_modpath.get(fid, (None,))[0]
            cands = self._wanted(rtype, [i for i in self.g_name.get((fam, name), ()) if self.src_of.get(i) == sid
                                         and self.rs_modpath.get(self.file_of.get(i, -1), (None,))[0] == crate])  # fmt: skip
            cands = [i for i in cands if self.parent.get(i) == self.file_of.get(i)]
            if src not in self.in_tests:
                cands = [i for i in cands if i not in self.in_tests]
            return [(cands[0], 0.5, False)] if len(cands) == 1 else []
        cands = self._wanted(rtype, [i for i in self.g_name.get((fam, name), ()) if self.src_of.get(i) == sid])
        cands = [i for i in cands if self.kind.get(self.parent.get(i, -1)) not in _CALLABLE]
        cands = [i for i in cands if self.kind.get(self.parent.get(i, -1)) == K.MODULE] or cands
        if src not in self.in_tests:
            cands = [i for i in cands if i not in self.in_tests]
        if len(cands) == 1:
            return [(cands[0], 0.5, False)]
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
        with gc_paused():
            return self._run()

    def _run(self) -> dict[str, Any]:
        t0 = time.time()
        stats: Counter = Counter()
        with self.s.tx():
            self.db.execute("DELETE FROM edges WHERE origin='resolved'")
            self._load()
            self.oracle_hits = 0
            self._out: dict[tuple, list] = {}
            # every packed reference block is unpacked once and its rows sorted into phases (unpacking per phase
            # read most blocks two or three times: 4 s of a 7.7 s resolve on AOSP); order within a phase is unchanged
            phase_of = {t: i for i, ph in enumerate(_PHASES) for t in ph}
            buckets: list[list[tuple]] = [[] for _ in _PHASES]
            for ref in self.s.iter_refs(phase_of):
                buckets[phase_of[ref[2]]].append(ref)
            for bucket in buckets:
                for _aid, src_uid, rtype, name, cands, line, count, props in bucket:
                    src = self.uid2id.get(src_uid)
                    if src is None:
                        continue
                    stats["refs"] += 1
                    if rtype.startswith("AR_"):
                        ok = self._ar(src, rtype, cands, props, line)
                    elif rtype == E.IMPORTS:
                        ok = self._import(src, name, cands, props, line)
                    elif rtype == "MEMBER_OF":
                        ok = self._member_of(src, name, props)
                    else:
                        ok = self._ref(src, rtype, name, cands, props, line, count)
                    stats["resolved" if ok else "unresolved"] += 1
                    if not ok:
                        stats[f"unresolved:{rtype}"] += 1
                        if len(self.unresolved_sample) < self.sample_size:
                            self.unresolved_sample.append((src_uid, rtype, name, json.dumps(cands, separators=(",", ":")), line))
            self._overrides()
            self._declares()
            self._ar_fragments()
            self._oracle_relationships()
            stats["oracle_resolved"] = self.oracle_hits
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
        tab = self.imports_of.setdefault(src, {"files": set(), "bind": {}, "ns": {}, "ext": {}})
        if not files:
            pkg = self._ext_pkg(spec, fam)
            if pkg:
                self._put(src, ("pkg", pkg), E.IMPORTS, 1.0, line, 1)
                # names bound to an external package can never mean an in-repo definition
                mod = spec.rstrip("*").rstrip(".").replace("::", ".").replace("\\", ".").replace("/", ".") if fam != "js" else pkg
                for local, imported in (props.get("names") or {}).items():
                    tab["ext"][local] = f"{mod}.{imported}" if imported not in ("default", "*") else mod
                if props.get("ns"):
                    tab["ext"][props["ns"]] = mod
                return True
            return False
        fset = set(files)
        tab["files"] |= fset
        if fam == "rust":
            if not props.get("names"):
                tab.setdefault("globs", set()).update(fset)
            if getattr(self, "_rs_module_spec", False):  # `use crate::util;` binds a module, not an item
                for local in props.get("names") or {}:
                    tab["ns"][local] = fset
                for f in files:
                    if f != src:
                        self._put(src, f, E.IMPORTS, conf, line, 1)
                return True
        for local, imported in (props.get("names") or {}).items():
            prev = tab["bind"].get(local)
            if fam == "rust" and prev is not None and prev != (fset, imported):
                # two function-local `use a::X as S; use b::Y as S;` in one file: S names neither for sure
                tab["bind"][local] = (set(), imported)
            else:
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
        if self.kind[src] in _CALLABLE and src not in self.ovl[(cid, self.name[src])]:
            self.ovl[(cid, self.name[src])].append(src)
        self._put(cid, src, E.CONTAINS, 0.9, None, 1)
        return True

    def _oracle_node(self, sid: int | None, tpath: str, tline: int, name: str) -> int | None:
        best, best_span = None, 1 << 30
        near, near_d = None, 4
        for st, en, nid, nm in self.defs_at.get((sid, tpath), ()):
            if nm != name:
                continue
            if st <= tline <= en and en - st < best_span:
                best, best_span = nid, en - st
            elif abs(st - tline) < near_d:
                near, near_d = nid, abs(st - tline)
        if best is None and near is None:
            # an attribute first assigned on another line of the same class: match through the owner
            owned = [nid for _st, _en, nid, nm in self.defs_at.get((sid, tpath), ()) if nm == name
                     and (p := self.parent.get(nid)) is not None and p in self.span
                     and self.span[p][0] <= tline <= self.span[p][1]]
            if len(owned) == 1:
                return owned[0]
        return best if best is not None else near

    def _ref(self, src: int, rtype: str, name: str, cands: list, props: dict, line: int | None, count: int) -> bool:
        generic = any(c[0] == "g" for c in cands)
        targets: list[tuple[Any, float, bool]] = []
        cap = 1.0
        if self.oracle and line is not None:
            key_file = (self.src_of[src], self.path[src])
            hit = self.oracle.get((key_file[0], key_file[1], line, name))
            if hit is not None:
                self.oracle_hits += 1
                tpath, tline, tname, ext = hit
                if tpath is None:
                    # "external" may be this very project as installed in the indexer's environment
                    # (tests importing a src-layout package): prefer the in-repo definition
                    own = self._q(ext.split(".", 1)[1]) if ext and "." in ext else None
                    if own is not None and not own[1]:
                        targets = [(own[0], 1.0, False)]
                    else:
                        targets = [(("ext", ext), 1.0, False)] if ext else []
                else:
                    nid = self._oracle_node(key_file[0], tpath, tline, tname)
                    if nid is None:
                        return True  # the compiler binds it to something we do not model (parameter, property)
                    par = self.parent.get(nid)
                    if rtype == E.CALLS and self.kind[nid] == K.METHOD and par is not None and self.kind.get(par) in _TYPELIKE \
                            and name != self.name[nid] and (self.name[nid] in _CTOR_NAMES or self.name[nid] == self.name[par]):
                        nid = par  # `new Foo()` is bound to the constructor: record it as instantiating Foo
                    targets = [(nid, 1.0, False)]
                return self._emit(src, rtype, targets, props, line, count)
            if key_file in self.oracle_files:
                cap = 0.5  # the compiler could not bind this name: any heuristic answer is a guess
        if rtype == E.CALLS and name.startswith("Rte_") and props.get("lang") in ("c", "cpp"):
            self._rte_api(src, name, line, count)  # (and the call may still resolve to generated RTE code below)
        if generic:
            direct = next((c for c in cands if c[0] == "u"), None)
            if direct is not None and direct[1] in self.uid2id:
                targets = [(self.uid2id[direct[1]], direct[2], False)]
            else:
                targets = self._generic(src, rtype, name, props)
        else:
            targets = self._py(src, cands)
        if cap < 1.0:
            targets = [(d, min(c, cap), p) for d, c, p in targets]
        return self._emit(src, rtype, targets, props, line, count)

    def _emit(self, src: int, rtype: str, targets: list, props: dict, line: int | None, count: int) -> bool:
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
            if etype == E.INHERITS and k == K.INTERFACE and self.kind.get(src) == K.CLASS and self.lang.get(src) == "java":
                etype = E.IMPLEMENTS  # `new Runnable() { ... }`: an anonymous class implementing an interface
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
            elif etype == E.USES_TYPE and self.kind.get(src) == K.FIELD and self.lang.get(src) != "rust":
                self.field_type.setdefault(src, dst)  # (rust fields carry their dispatch type explicitly)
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

    # ------------------------------------------------------------- AUTOSAR
    def _ar_node(self, path: str | None, near: int | None = None) -> int | None:
        """Node at an AUTOSAR path (``/Components/Sensor/SpeedOut``). One model is often several files in one
        folder, and one repository often holds several models that reuse the same paths, so the definition
        nearest to the reference wins: the same file, then the same folder, then the closest folder."""
        if not path:
            return None
        ids = [i for i in self.by_qname.get(path.strip("/").replace("/", "."), ()) if self.lang.get(i) == "arxml"]
        if len(ids) <= 1 or near is None:
            return min(ids) if ids else None
        fid = self.file_of.get(near, near)
        here = [i for i in ids if self.file_of.get(i) == fid]
        if here:
            return min(here)
        d = posixpath.dirname(self.path.get(fid) or "")
        same = [i for i in ids if posixpath.dirname(self.path.get(i) or "") == d]
        if same:
            return min(same)
        return min(self._closest(fid, ids) or ids)

    def _ar(self, src: int, rtype: str, cands: list, props: dict, line: int | None) -> bool:
        path = cands[0][1] if cands else None
        if not path:
            return False
        if rtype == "AR_SYMBOL":  # the C function a runnable is implemented by
            fns = [i for i in self.g_name.get(("c", path.lstrip("/")), ())
                   if self.kind[i] == K.FUNCTION and i not in self.macro_nodes]  # fmt: skip
            fns = self._closest(self.file_of.get(src, src), fns)[:3]
            etype = props.get("as") or E.CALLS  # a runnable calls its symbol; a configured callback refers to it
            comp = src
            while etype == E.CALLS and comp is not None and self.kind.get(comp) != K.COMPONENT:
                comp = self.parent.get(comp)
            for fn in fns:
                self._put(src, fn, etype, 0.95 if len(fns) == 1 else 0.7, line, 1)
                if etype == E.CALLS and comp is not None and fn in self.file_of:
                    self.ar_swc_of_file[self.file_of[fn]].add(comp)
            return bool(fns)
        dst = self._ar_node(path, src)
        if rtype == "AR_REF":
            etype = props.get("as") or E.REFERENCES
            if dst is None:  # defined in a file that is not indexed: keep the reference, with its path
                if re.match(r"^[\w/]+$", path):
                    self.ar_dest.setdefault(path, props.get("dest") or "")
                    self._put(src, ("ar", path), etype, 1.0, line, 1)
                return True
            if dst != src:
                self._put(src, dst, etype, 1.0, line, 1)
            if etype in (E.PROVIDES, E.REQUIRES):
                self.ar_iface[src] = dst
            return True
        if dst is None:
            return False
        other = self._ar_node(props.get("to") if rtype == "AR_CONNECT" else props.get("runnable"), src)
        if other is None:
            return False
        if rtype == "AR_CONNECT":  # provider port -> requester port; or the two ends of a mapping
            self._put(dst, other, props.get("as") or E.CONNECTS, 1.0, line, 1)
        else:
            self._put(other, dst, E.IMPLEMENTS, 1.0, line, 1)  # runnable -> the operation it serves
        return True

    def _ar_parts(self, nid: int | None) -> list[int]:
        """An element and the other files' parts of it (AUTOSAR lets one element be split over files)."""
        return self.ar_frags.get(nid, [nid]) if nid is not None else []

    def _ar_fragments(self) -> None:
        done = set()
        for nid, parts in self.ar_frags.items():
            if parts[0] in done:
                continue
            done.add(parts[0])
            for other in parts[1:]:
                self._put(parts[0], other, E.SAME_AS, 1.0, None, 1)

    def _rte_api(self, src: int, name: str, line: int | None, count: int) -> bool:
        """``Rte_Read_<port>_<element>()`` in C: the function reads that element through that port."""
        m = _RTE_API.match(name)
        if not m or not self.ar_ports:
            return False
        api, rest = m.group(1), m.group(2)
        comps = self.ar_swc_of_file.get(self.file_of.get(src, -1), ())
        if comps:
            ports = [p for c in comps for part in self._ar_parts(c) for p in self.members.get(part, {}).values()
                     if self.kind.get(p) == K.PORT]  # fmt: skip
        else:
            ports = [p for ps in self.ar_ports.values() for p in ps]
        best: list[tuple[int, int, str]] = []
        probe = "_" + rest + "_"
        for p in ports:
            pn = self.name[p]
            at = probe.find("_" + pn + "_")
            if at >= 0:
                best.append((len(pn), p, probe[at + len(pn) + 2 : -1]))
        if not best:
            return False
        top = max(b[0] for b in best)
        best = [b for b in best if b[0] == top]
        if len({b[1] for b in best}) > 1:
            return False  # two ports fit and nothing says which component this file belongs to
        _n, port, elem = best[0]
        etype = E.CALLS if api in ("Call", "Result") else E.WRITES if api in _RTE_WRITES else E.READS
        conf = 0.9 if comps else 0.7
        self._put(src, port, E.REFERENCES, conf, line, count)
        iface = self.ar_iface.get(port)
        target = next((t for part in self._ar_parts(iface) if (t := self.members.get(part, {}).get(elem)) is not None),
                      None) if elem else None  # fmt: skip
        if target is not None:
            self._put(src, target, etype, conf, line, count)
        return True

    def _declares(self) -> None:
        """Header -> the function it declares, when that function is defined in another file."""
        for fid, names in self.c_decls.items():
            sid, path = self.src_of[fid], self.path[fid] or ""
            stem, fdir = path.rsplit(".", 1)[0], posixpath.dirname(path)
            for name in names:
                pool = [i for i in self.g_name.get(("c", name), ()) if self.src_of.get(i) == sid
                        and self.kind[i] == K.FUNCTION and i not in self.c_static and i not in self.macro_nodes
                        and self.file_of.get(i) != fid and self.kind.get(self.parent.get(i, -1)) not in _CALLABLE]  # fmt: skip
                if not pool:
                    continue
                twin = [i for i in pool if (self.path.get(i) or "").rsplit(".", 1)[0] == stem]
                near = [i for i in pool if posixpath.dirname(self.path.get(i) or "") == fdir]
                for group, conf in ((twin, 0.95), (near, 0.9), (pool, 0.8)):
                    r = self._one(group, conf)
                    if r:
                        self._put(fid, r[0][0], E.DECLARES, r[0][1], None, 1)
                        break

    def _oracle_relationships(self) -> None:
        """`implements` / `overrides` facts stated by the compiler index."""
        if not self.oracle:
            return
        for sid, sp, sl, sn, tp, tl, tn in self.db.execute(
                "SELECT source_id, spath, sline, sname, tpath, tline, tname FROM oracle_rel"):
            a, b = self._oracle_node(sid, sp, sl, sn), self._oracle_node(sid, tp, tl, tn)
            if a is None or b is None or a == b:
                continue
            ka, kb = self.kind[a], self.kind[b]
            if ka == K.METHOD and kb == K.METHOD:
                self._put(a, b, E.OVERRIDES, 1.0, None, 1)
            elif ka in _TYPELIKE and kb in _TYPELIKE and (a, b, E.INHERITS) not in self._out:
                self._put(a, b, E.IMPLEMENTS, 1.0, None, 1)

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
            if kind == "ar":  # an AUTOSAR path nothing indexed defines
                uid = f"ext:ar:{q}"
                recs.setdefault(uid, NodeRec(uid, K.EXTERNAL, q.rsplit("/", 1)[-1], q.strip("/").replace("/", "."),
                                             lang="arxml", shared=True,
                                             props={"ar_path": q, "ar": self.ar_dest.get(q, ""), "unresolved": True}))  # fmt: skip
            elif kind == "pkg":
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
        self.s.delete_texts_of(dead)
        d.execute("DELETE FROM nodes WHERE kind='external' AND artifact_id IS NULL "
                  "AND id NOT IN (SELECT dst FROM edges)")
        deadp = ("SELECT id FROM nodes WHERE kind='package' AND artifact_id IS NULL "
                 "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
        self.s.delete_texts_of(deadp)
        d.execute("DELETE FROM nodes WHERE kind='package' AND artifact_id IS NULL "
                  "AND id NOT IN (SELECT dst FROM edges) AND id NOT IN (SELECT src FROM edges)")
