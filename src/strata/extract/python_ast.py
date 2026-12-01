"""Deep Python extractor built on the standard ``ast`` module.

Unlike a pure syntax-tree tagger, this extractor does real (if lightweight)
semantic analysis before anything reaches the graph:

* a scope chain (module / class / function, closures, ``global``)
* an import table per scope, including relative and function-local imports
* local type inference from constructor calls, annotations, ``with`` targets
  and ``self.attr = ...`` assignments
* attribute-chain analysis (``self.db.session.execute()``)

Every reference is emitted as a :class:`RefRec` whose ordered ``candidates``
record *why* the extractor believes a name binds where it does:

``q:pkg.mod.name``     absolute qualified name (import / scope resolved)
``m:Type::a.b``        member ``a.b`` looked up on ``Type`` through its MRO
``s:Type::a``          member looked up on the bases of ``Type`` (``super()``)
``mod:pkg.mod``        module
``a:name`` / ``n:name`` name-only fallbacks (unknown receiver / unbound name)

The global resolver (:mod:`strata.resolve`) turns these into edges.
"""
from __future__ import annotations

import ast
import builtins
import json
import os
import warnings
from functools import lru_cache
from typing import Any

from ..model import E, Extraction, K, NodeRec, RefRec
from ..textutil import clip
from .base import NAME_LITERAL, FileCtx, looks_like_sql

BUILTINS = frozenset(dir(builtins))
#: attribute names that almost always belong to builtin containers / strings;
#: never used for name-only member matching.
COMMON_MEMBERS = frozenset(
    n
    for t in (list, dict, set, str, bytes, tuple, int, float, object, frozenset)
    for n in dir(t)
) | {"read", "write", "close", "seek", "flush", "readline", "readlines", "open", "get", "put",
     "run", "start", "stop", "name", "value", "data", "id", "type", "path", "send", "next", "info",
     "debug", "warning", "error", "exception", "critical", "log"}  # fmt: skip

_ENUM_BASES = {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"}
_WRAPPER_ANN = {"Optional", "Annotated", "ClassVar", "Final", "Type", "type", "Required", "NotRequired",
                "InitVar", "Mapped"}  # fmt: skip
MAX_BODY = 8000


@lru_cache(maxsize=65536)
def _has_init(d: str) -> bool:
    return os.path.exists(os.path.join(d, "__init__.py")) or os.path.exists(os.path.join(d, "__init__.pyi"))


def module_qname(root: str, relpath: str) -> tuple[str, bool]:
    """Dotted module name derived from the package layout on disk.

    The name starts at the outermost ancestor directory that is a regular
    package (has ``__init__.py``); directories below it without one are
    treated as namespace packages (PEP 420), so ``src/flask/sansio/app.py``
    is ``flask.sansio.app`` even though ``sansio/`` has no ``__init__.py``."""
    parts = relpath.split("/")
    stem = parts[-1].rsplit(".", 1)[0]
    is_pkg = stem == "__init__"
    dirs = parts[:-1]
    top = None
    if not ("://" in root) and _has_init(root):  # the indexed root is itself a package
        dirs = [os.path.basename(os.path.normpath(root))] + dirs
        top = 0
    else:
        for i in range(1, len(dirs) + 1):
            if _has_init(os.path.join(root, *dirs[:i])):
                top = i - 1
                break
    names = dirs[top:] if top is not None else []
    if not is_pkg:
        names = names + [stem]
    if not names:
        names = [os.path.basename(os.path.normpath(root)) or "__init__"]
    return ".".join(names), is_pkg


class _ClassInfo:
    __slots__ = ("qname", "uid", "attr_types", "fields", "members", "rec")

    def __init__(self, qname: str, uid: str, rec: NodeRec):
        self.qname, self.uid, self.rec = qname, uid, rec
        self.attr_types: dict[str, str] = {}
        self.fields: dict[str, tuple[int, str | None]] = {}  # self.x assignments
        self.members: set[str] = set()


class _Scope:
    __slots__ = ("kind", "uid", "qname", "local", "parent", "locals", "types", "imports", "defs",
                 "globals_", "cls", "self_name", "refs")  # fmt: skip

    def __init__(self, kind: str, uid: str, qname: str, local: str, parent: "_Scope | None"):
        self.kind, self.uid, self.qname, self.local, self.parent = kind, uid, qname, local, parent
        self.locals: set[str] = set()
        self.types: dict[str, str | None] = {}
        self.imports: dict[str, str] = {}
        self.defs: dict[str, str] = {}
        self.globals_: set[str] = set()
        self.cls: _ClassInfo | None = None
        self.self_name: str | None = None


class _PyModule:
    def __init__(self, ctx: FileCtx, text: str, tree: ast.Module):
        self.ctx = ctx
        self.text = text
        self.lines = text.split("\n")
        self.tree = tree
        self.ex = Extraction(extractor="python")
        self.modq, self.is_pkg = module_qname(ctx.root, ctx.relpath)
        self.pkg = self.modq if self.is_pkg else self.modq.rpartition(".")[0]
        self.uid = ctx.uid
        self.is_test_file = ctx.is_test_path
        self.stars: list[str] = []
        self._uids: set[str] = {self.uid}
        self._refs: dict[tuple, RefRec] = {}
        self.entry = False
        self.exports: list[str] | None = None

    # ------------------------------------------------------------- utilities
    def _child_uid(self, local: str) -> str:
        uid = f"{self.uid}::{local}"
        n = 2
        while uid in self._uids:
            uid = f"{self.uid}::{local}#{n}"
            n += 1
        self._uids.add(uid)
        return uid

    def _segment(self, start: int, end: int) -> str:
        return "\n".join(self.lines[start - 1 : end])

    def _ref(self, src: str, type_: str, name: str, cands: list[list[Any]], line: int | None,
             props: dict | None = None) -> None:  # fmt: skip
        key = (src, type_, json.dumps(cands), json.dumps(props, sort_keys=True) if props else None)
        r = self._refs.get(key)
        if r is None:
            self._refs[key] = RefRec(src, type_, name, cands, line, 1, props)
        else:
            r.count += 1

    def _abs_import(self, module: str | None, level: int) -> str:
        if level == 0:
            return module or ""
        base = self.pkg.split(".") if self.pkg else []
        up = level - 1
        if up:
            base = base[:-up] if up <= len(base) else []
        if module:
            base = base + module.split(".")
        return ".".join(base)

    # ---------------------------------------------------------- name binding
    def _lookup(self, name: str, scope: _Scope) -> tuple[str, str | None]:
        s: _Scope | None = scope
        first = True
        while s is not None:
            if s.kind == "class" and not first:
                s = s.parent
                continue
            if s.kind == "function" and name in s.globals_:
                while s.parent is not None:
                    s = s.parent
                first = False
                continue
            if name in s.imports:
                return ("q", s.imports[name])
            if name in s.defs:
                return ("q", s.defs[name])
            if name in s.locals:
                if s.kind == "module":
                    return ("q", f"{self.modq}.{name}")
                if s.kind == "class":
                    return ("q", f"{s.qname}.{name}")
                return ("local", s.types.get(name))
            first = False
            s = s.parent
        if name in BUILTINS:
            return ("builtin", None)
        return ("unknown", None)

    @staticmethod
    def _chain(node: ast.AST) -> tuple[ast.AST, list[str]]:
        attrs: list[str] = []
        while isinstance(node, ast.Attribute):
            attrs.append(node.attr)
            node = node.value
        attrs.reverse()
        return node, attrs

    def _candidates(self, expr: ast.AST, scope: _Scope) -> tuple[list[list[Any]], str] | None:
        """Binding candidates for a ``Name`` / attribute-chain expression."""
        base, attrs = self._chain(expr)
        tail = ".".join(attrs)
        if isinstance(base, ast.Name):
            nm = base.id
            fn = self._fn_scope(scope)
            if attrs and fn is not None and fn.self_name == nm and fn.cls is not None:
                return [["m", f"{fn.cls.qname}::{tail}", 0.95]], attrs[-1]
            kind, val = self._lookup(nm, scope)
            if kind == "q":
                assert val is not None
                return [["q", f"{val}.{tail}" if attrs else val, 1.0]], (attrs[-1] if attrs else nm)
            if kind == "local":
                if not attrs:
                    return None
                c: list[list[Any]] = []
                if val:
                    c.append(["m", f"{val}::{tail}", 0.8])
                if attrs[-1] not in COMMON_MEMBERS:
                    c.append(["a", attrs[-1], 0.3])
                return (c, attrs[-1]) if c else None
            if kind == "builtin":
                return None
            c = [["q", f"{st}.{nm}" + (f".{tail}" if attrs else ""), 0.85] for st in self.stars]
            if attrs:
                if attrs[-1] not in COMMON_MEMBERS:
                    c.append(["a", attrs[-1], 0.3])
            else:
                c.append(["n", nm, 0.4])
            return (c, attrs[-1] if attrs else nm) if c else None
        if not attrs:
            return None
        if isinstance(base, ast.Call):
            f = base.func
            fn = self._fn_scope(scope)
            if isinstance(f, ast.Name) and f.id == "super" and fn is not None and fn.cls is not None:
                return [["s", f"{fn.cls.qname}::{tail}", 0.95]], attrs[-1]
            inner = self._candidates(f, scope)
            c = []
            if inner and inner[0] and inner[0][0][0] == "q":
                c.append(["m", f"{inner[0][0][1]}::{tail}", 0.8])
            if attrs[-1] not in COMMON_MEMBERS:
                c.append(["a", attrs[-1], 0.3])
            return (c, attrs[-1]) if c else None
        if isinstance(base, (ast.Constant, ast.List, ast.Dict, ast.Set, ast.Tuple, ast.JoinedStr,
                             ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)):  # fmt: skip
            return None
        if attrs[-1] in COMMON_MEMBERS:
            return None
        return [["a", attrs[-1], 0.3]], attrs[-1]

    @staticmethod
    def _fn_scope(scope: _Scope) -> _Scope | None:
        s: _Scope | None = scope
        while s is not None and s.kind != "function":
            s = s.parent
        return s

    def _typeof(self, value: ast.AST | None, scope: _Scope) -> str | None:
        """Type reference for the value of an expression, or None.

        A type reference ``X`` means "class ``X``, or whatever callable ``X``
        returns" - the resolver finishes the job with global knowledge."""
        if value is None:
            return None
        if isinstance(value, ast.Await):
            return self._typeof(value.value, scope)
        if isinstance(value, ast.Call):
            c = self._candidates(value.func, scope)
            if c and c[0] and c[0][0][0] in ("q", "m"):  # "T::member" = whatever that member returns
                return c[0][0][1]
            return None
        if isinstance(value, ast.Attribute):
            c = self._candidates(value, scope)
            if c and c[0] and c[0][0][0] in ("q", "m"):
                return c[0][0][1]
            return None
        if isinstance(value, ast.Name):
            fn = self._fn_scope(scope)
            if fn is not None and fn.self_name == value.id and fn.cls is not None:
                return fn.cls.qname
            kind, val = self._lookup(value.id, scope)
            return val if kind == "local" else None
        if isinstance(value, ast.IfExp):
            return self._typeof(value.body, scope) or self._typeof(value.orelse, scope)
        if isinstance(value, ast.BoolOp):
            for v in value.values:
                t = self._typeof(v, scope)
                if t:
                    return t
        if isinstance(value, ast.NamedExpr):
            return self._typeof(value.value, scope)
        return None

    def _ann_type(self, ann: ast.AST | None, scope: _Scope) -> str | None:
        if ann is None:
            return None
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return None
        if isinstance(ann, ast.Subscript):
            _, attrs = self._chain(ann.value)
            head = attrs[-1] if attrs else (ann.value.id if isinstance(ann.value, ast.Name) else "")
            if head in _WRAPPER_ANN:
                inner = ann.slice
                if isinstance(inner, ast.Tuple) and inner.elts:
                    inner = inner.elts[0]
                return self._ann_type(inner, scope)
            if head == "Union":
                elts = ann.slice.elts if isinstance(ann.slice, ast.Tuple) else [ann.slice]
                for e in elts:
                    if not (isinstance(e, ast.Constant) and e.value is None):
                        t = self._ann_type(e, scope)
                        if t:
                            return t
            return None
        if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
            for side in (ann.left, ann.right):
                if not (isinstance(side, ast.Constant) and side.value is None):
                    t = self._ann_type(side, scope)
                    if t:
                        return t
            return None
        if isinstance(ann, (ast.Name, ast.Attribute)):
            c = self._candidates(ann, scope)
            if c and c[0] and c[0][0][0] == "q":
                return c[0][0][1]
        return None

    def _ann_refs(self, ann: ast.AST | None, scope: _Scope, src: str) -> None:
        """USES_TYPE refs for every name inside an annotation."""
        if ann is None:
            return
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            try:
                ann = ast.parse(ann.value, mode="eval").body
            except SyntaxError:
                return
        stack = [ann]
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.Name, ast.Attribute)):
                c = self._candidates(n, scope)
                if c and c[0] and c[0][0][0] == "q":
                    self._ref(src, E.USES_TYPE, c[1], [c[0][0]], getattr(n, "lineno", None))
                continue
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.isidentifier():
                kind, val = self._lookup(n.value, scope)
                if kind == "q" and val:
                    self._ref(src, E.USES_TYPE, n.value, [["q", val, 1.0]], getattr(n, "lineno", None))
                continue
            stack.extend(ast.iter_child_nodes(n))

    # --------------------------------------------------------------- prescan
    def _prescan(self, body: list[ast.stmt], scope: _Scope) -> None:
        """Collect names bound in ``body`` without entering nested scopes, so
        that forward references resolve."""
        stack: list[ast.AST] = list(body)
        while stack:
            n = stack.pop()
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope.defs.setdefault(n.name, f"{scope.qname}.{n.name}")
                continue
            if isinstance(n, ast.Lambda):
                a = n.args
                for arg in a.posonlyargs + a.args + a.kwonlyargs:
                    scope.locals.add(arg.arg)
                stack.append(n.body)
                continue
            if isinstance(n, ast.Import):
                for al in n.names:
                    scope.imports[al.asname or al.name.split(".")[0]] = al.name if al.asname else al.name.split(".")[0]
                continue
            if isinstance(n, ast.ImportFrom):
                mod = self._abs_import(n.module, n.level)
                for al in n.names:
                    if al.name == "*":
                        if scope.kind == "module" and mod:
                            self.stars.append(mod)
                    else:
                        scope.imports[al.asname or al.name] = f"{mod}.{al.name}" if mod else al.name
                continue
            if isinstance(n, (ast.Global, ast.Nonlocal)):
                if isinstance(n, ast.Global):
                    scope.globals_.update(n.names)
                continue
            if isinstance(n, ast.Name):
                if isinstance(n.ctx, (ast.Store, ast.Del)):
                    scope.locals.add(n.id)
                continue
            if isinstance(n, ast.ExceptHandler) and n.name:
                scope.locals.add(n.name)
            elif isinstance(n, ast.MatchAs) and n.name:
                scope.locals.add(n.name)
            elif isinstance(n, ast.MatchStar) and n.name:
                scope.locals.add(n.name)
            stack.extend(ast.iter_child_nodes(n))
        scope.locals -= scope.globals_

    # --------------------------------------------------------------- driver
    def run(self) -> Extraction:
        tree = self.tree
        mscope = _Scope("module", self.uid, self.modq, "", None)
        self._prescan(tree.body, mscope)
        mod = self.ex.node(
            self.uid, K.MODULE, self.ctx.name, self.modq, self.ctx.relpath, 1, len(self.lines), "python",
            doc=clip(ast.get_docstring(tree), 4000),
        )
        # module level variables become nodes
        for stmt in self._module_level(tree.body):
            self._module_var(stmt, mscope)
        for stmt in tree.body:
            self._visit(stmt, mscope)
        props: dict[str, Any] = {"loc": len(self.lines)}
        if mscope.imports:
            props["imports"] = mscope.imports
        if self.stars:
            props["stars"] = self.stars
        if self.is_pkg:
            props["is_package"] = True
        if self.is_test_file:
            props["is_test"] = True
        if self.entry:
            props["is_entrypoint"] = True
        if self.exports is not None:
            props["exports"] = self.exports[:200]
        mod.props = props
        # searchable outline of the file: what a reader would see in a repo map
        outline = [n.signature or n.name for n in self.ex.nodes
                   if n.kind in (K.CLASS, K.INTERFACE, K.ENUM, K.FUNCTION, K.METHOD, K.CONSTANT) and n is not mod]
        if outline:
            mod.body = clip("\n".join(outline), 6000)
        self.ex.refs.extend(self._refs.values())
        return self.ex

    def _module_level(self, body: list[ast.stmt]):
        for s in body:
            if isinstance(s, (ast.Assign, ast.AnnAssign)):
                yield s
            elif isinstance(s, ast.If):
                t = s.test
                if (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name) and t.left.id == "__name__"):
                    self.entry = True
                yield from self._module_level(s.body)
                yield from self._module_level(s.orelse)
            elif isinstance(s, ast.Try):
                yield from self._module_level(s.body)
                for h in s.handlers:
                    yield from self._module_level(h.body)

    def _module_var(self, stmt: ast.Assign | ast.AnnAssign, mscope: _Scope) -> None:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        value = stmt.value
        ann = stmt.annotation if isinstance(stmt, ast.AnnAssign) else None
        for t in targets:
            names = [t] if isinstance(t, ast.Name) else (
                [e for e in t.elts if isinstance(e, ast.Name)] if isinstance(t, (ast.Tuple, ast.List)) else [])  # fmt: skip
            for nm in names:
                name = nm.id
                if name == "__all__" and isinstance(value, (ast.List, ast.Tuple)):
                    self.exports = [e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                if f"{self.uid}::{name}" in self._uids:
                    continue
                uid = self._child_uid(name)
                kind = K.CONSTANT if name.isupper() and len(name) > 1 else K.VARIABLE
                props: dict[str, Any] = {}
                tq = self._ann_type(ann, mscope) or (self._typeof(value, mscope) if len(names) == 1 else None)
                if tq:
                    props["type_q"] = tq
                end = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                self.ex.node(uid, kind, name, f"{self.modq}.{name}", self.ctx.relpath, stmt.lineno, end,
                             "python", props, body=clip(self._segment(stmt.lineno, min(end, stmt.lineno + 12)), 600))  # fmt: skip
                self.ex.edge(self.uid, uid, E.CONTAINS)

    # --------------------------------------------------------------- visitor
    def _visit(self, node: ast.AST, scope: _Scope) -> None:
        m = getattr(self, "_v_" + type(node).__name__, None)
        if m is not None:
            m(node, scope)
        else:
            for ch in ast.iter_child_nodes(node):
                self._visit(ch, scope)

    def _visit_all(self, nodes, scope: _Scope) -> None:
        for n in nodes:
            if n is not None:
                self._visit(n, scope)

    def _v_Import(self, node: ast.Import, scope: _Scope) -> None:
        for al in node.names:
            parts = al.name.split(".")
            cands = [["mod", ".".join(parts[:i]), 1.0] for i in range(len(parts), 0, -1)]
            self._ref(self.uid, E.IMPORTS, parts[-1], cands, node.lineno)

    def _v_ImportFrom(self, node: ast.ImportFrom, scope: _Scope) -> None:
        mod = self._abs_import(node.module, node.level)
        for al in node.names:
            if al.name == "*":
                if mod:
                    self._ref(self.uid, E.IMPORTS, mod.rsplit(".", 1)[-1], [["mod", mod, 1.0]], node.lineno)
                continue
            full = f"{mod}.{al.name}" if mod else al.name
            cands = [["mod", full, 1.0]] + ([["mod", mod, 1.0]] if mod else [])
            self._ref(self.uid, E.IMPORTS, al.name, cands, node.lineno)
            if mod:  # the imported symbol itself is referenced by this module
                self._ref(self.uid, E.REFERENCES, al.name, [["q", full, 1.0]], node.lineno, {"via": "import"})

    def _v_Global(self, node, scope):  # handled in prescan
        pass

    _v_Nonlocal = _v_Global

    def _v_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef, scope: _Scope) -> None:
        is_method = scope.kind == "class"
        local = f"{scope.local}.{node.name}" if scope.local else node.name
        uid = self._child_uid(local)
        qname = f"{scope.qname}.{node.name}"
        deco_names: list[str] = []
        for d in node.decorator_list:
            target = d.func if isinstance(d, ast.Call) else d
            try:
                deco_names.append(ast.unparse(target))
            except Exception:  # pragma: no cover
                pass
            c = self._candidates(target, scope)
            if c:
                self._ref(uid, E.DECORATED_BY, c[1], c[0], d.lineno)
            if isinstance(d, ast.Call):
                self._visit_all(d.args, scope)
                self._visit_all([k.value for k in d.keywords], scope)
        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        end = node.end_lineno or node.lineno
        try:
            args_s = ast.unparse(node.args)
            ret_s = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        except Exception:  # pragma: no cover
            args_s, ret_s = "...", ""
        is_async = isinstance(node, ast.AsyncFunctionDef)
        sig = f"{'async ' if is_async else ''}def {node.name}({args_s}){ret_s}"
        props: dict[str, Any] = {}
        if is_async:
            props["async"] = True
        if deco_names:
            props["decorators"] = deco_names[:8]
        if node.name.startswith("_") and not node.name.startswith("__"):
            props["private"] = True
        if node.name.startswith("test") and self.is_test_file:
            props["is_test"] = True
        elif self.is_test_file:
            props["in_test_file"] = True
        static = any(d in ("staticmethod",) for d in deco_names)
        if any(d in ("property", "cached_property", "functools.cached_property") or d.endswith(".setter") for d in deco_names):
            props["property"] = True
        if any(d.endswith("abstractmethod") for d in deco_names):
            props["abstract"] = True
        fs = _Scope("function", uid, qname, local, scope)
        a = node.args
        allargs = a.posonlyargs + a.args + ([a.vararg] if a.vararg else []) + a.kwonlyargs + ([a.kwarg] if a.kwarg else [])
        for arg in allargs:
            fs.locals.add(arg.arg)
            t = self._ann_type(arg.annotation, scope)
            if t:
                fs.types[arg.arg] = t
            self._ann_refs(arg.annotation, scope, uid)
        self._ann_refs(node.returns, scope, uid)
        rq = self._ann_type(node.returns, scope)
        if rq:
            props["returns_q"] = rq
        if is_method and scope.cls is not None:
            fs.cls = scope.cls
            pos = a.posonlyargs + a.args
            if pos and not static:
                fs.self_name = pos[0].arg
                fs.types.pop(fs.self_name, None)
        self._visit_all(a.defaults, scope)
        self._visit_all(a.kw_defaults, scope)
        props["complexity"] = _complexity(node)
        self.ex.node(uid, K.METHOD if is_method else K.FUNCTION, node.name, qname, self.ctx.relpath, start, end,
                     "python", props, signature=sig, doc=clip(ast.get_docstring(node), 4000),
                     body=clip(self._segment(start, end), MAX_BODY))  # fmt: skip
        self.ex.edge(scope.uid, uid, E.CONTAINS)
        self._prescan(node.body, fs)
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):  # fmt: skip
            body = body[1:]
        for stmt in body:
            self._visit(stmt, fs)

    _v_AsyncFunctionDef = _v_FunctionDef

    def _v_ClassDef(self, node: ast.ClassDef, scope: _Scope) -> None:
        local = f"{scope.local}.{node.name}" if scope.local else node.name
        uid = self._child_uid(local)
        qname = f"{scope.qname}.{node.name}"
        kind = K.CLASS
        bases_s: list[str] = []
        for b in node.bases:
            target = b.value if isinstance(b, ast.Subscript) else b  # Generic[T] -> Generic
            try:
                bases_s.append(ast.unparse(b))
            except Exception:  # pragma: no cover
                pass
            c = self._candidates(target, scope)
            if c:
                self._ref(uid, E.INHERITS, c[1], c[0], b.lineno)
                if c[1] in _ENUM_BASES:
                    kind = K.ENUM
                elif c[1] == "Protocol":
                    kind = K.INTERFACE
            if isinstance(b, ast.Subscript):
                self._visit(b.slice, scope)
        for kw in node.keywords:
            self._visit(kw.value, scope)
        deco_names = []
        for d in node.decorator_list:
            target = d.func if isinstance(d, ast.Call) else d
            try:
                deco_names.append(ast.unparse(target))
            except Exception:  # pragma: no cover
                pass
            c = self._candidates(target, scope)
            if c:
                self._ref(uid, E.DECORATED_BY, c[1], c[0], d.lineno)
            if isinstance(d, ast.Call):
                self._visit_all(d.args, scope)
                self._visit_all([k.value for k in d.keywords], scope)
        start = min([node.lineno] + [d.lineno for d in node.decorator_list])
        end = node.end_lineno or node.lineno
        props: dict[str, Any] = {}
        if bases_s:
            props["bases"] = bases_s
        if deco_names:
            props["decorators"] = deco_names[:8]
        if node.name.startswith("Test") and self.is_test_file:
            props["is_test"] = True
        elif self.is_test_file:
            props["in_test_file"] = True
        sig = f"class {node.name}" + (f"({', '.join(bases_s)})" if bases_s else "")
        rec = self.ex.node(uid, kind, node.name, qname, self.ctx.relpath, start, end, "python", props,
                           signature=sig, doc=clip(ast.get_docstring(node), 4000))  # fmt: skip
        self.ex.edge(scope.uid, uid, E.CONTAINS)
        ci = _ClassInfo(qname, uid, rec)
        cs = _Scope("class", uid, qname, local, scope)
        cs.cls = ci
        self._prescan(node.body, cs)
        ci.members = set(cs.defs) | set(cs.locals)
        outline: list[str] = []
        # class-level attributes become fields
        for stmt in node.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                ann = stmt.annotation if isinstance(stmt, ast.AnnAssign) else None
                for t in targets:
                    if not isinstance(t, ast.Name):
                        continue
                    tq = self._ann_type(ann, cs) or self._typeof(stmt.value, cs)
                    if tq:
                        ci.attr_types.setdefault(t.id, tq)
                    self._ann_refs(ann, cs, uid)
                    fuid = self._child_uid(f"{local}.{t.id}")
                    fprops: dict[str, Any] = {"class_level": True}
                    if ann is not None:
                        try:
                            fprops["type"] = ast.unparse(ann)[:120]
                        except Exception:  # pragma: no cover
                            pass
                    e = getattr(stmt, "end_lineno", stmt.lineno) or stmt.lineno
                    seg = clip(self._segment(stmt.lineno, min(e, stmt.lineno + 6)).strip(), 400)
                    self.ex.node(fuid, K.FIELD, t.id, f"{qname}.{t.id}", self.ctx.relpath, stmt.lineno, e,
                                 "python", fprops, body=seg)  # fmt: skip
                    self.ex.edge(uid, fuid, E.CONTAINS)
                    outline.append("    " + (seg or t.id).split("\n")[0][:120])
        body = node.body
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                and isinstance(body[0].value.value, str):  # fmt: skip
            body = body[1:]
        n_before = len(self.ex.nodes)
        for stmt in body:
            self._visit(stmt, cs)
        # instance attributes discovered through `self.x = ...`
        for fname, (line, tq) in ci.fields.items():
            if fname in ci.members:
                continue
            fuid = self._child_uid(f"{local}.{fname}")
            fprops = {"type_q": tq} if tq else {}
            self.ex.node(fuid, K.FIELD, fname, f"{qname}.{fname}", self.ctx.relpath, line, line, "python", fprops)
            self.ex.edge(uid, fuid, E.CONTAINS)
            outline.append(f"    self.{fname}")
        for n in self.ex.nodes[n_before:]:
            if n.kind == K.METHOD and n.uid.rsplit("::", 1)[-1].rsplit(".", 1)[0] == local and n.signature:
                outline.append(f"    {n.signature}")
        if ci.attr_types:
            props["attr_types"] = ci.attr_types
        doc1 = (rec.doc or "").strip().split("\n")[0]
        rec.body = clip(sig + ":\n" + (f'    """{doc1}"""\n' if doc1 else "") + "\n".join(outline), MAX_BODY)

    def _v_Assign(self, node: ast.Assign, scope: _Scope) -> None:
        self._bind_targets(node.targets, node.value, None, scope, node.lineno)
        self._visit(node.value, scope)
        self._visit_all(node.targets, scope)

    def _v_AnnAssign(self, node: ast.AnnAssign, scope: _Scope) -> None:
        self._bind_targets([node.target], node.value, node.annotation, scope, node.lineno)
        fn = self._fn_scope(scope)
        self._ann_refs(node.annotation, scope, (fn or scope).uid)
        if node.value is not None:
            self._visit(node.value, scope)
        self._visit(node.target, scope)

    def _bind_targets(self, targets, value, ann, scope: _Scope, line: int) -> None:
        fn = self._fn_scope(scope)
        if fn is None:
            return
        tq = self._ann_type(ann, scope) or self._typeof(value, scope)
        for t in targets:
            if isinstance(t, ast.Name):
                if t.id in fn.locals:
                    fn.types[t.id] = tq
            elif (isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and fn.cls is not None
                  and t.value.id == fn.self_name):  # fmt: skip
                if t.attr not in fn.cls.fields:
                    fn.cls.fields[t.attr] = (line, tq)
                if tq:
                    fn.cls.attr_types.setdefault(t.attr, tq)

    def _v_With(self, node: ast.With | ast.AsyncWith, scope: _Scope) -> None:
        fn = self._fn_scope(scope)
        for item in node.items:
            if fn is not None and isinstance(item.optional_vars, ast.Name) and item.optional_vars.id in fn.locals:
                fn.types[item.optional_vars.id] = self._typeof(item.context_expr, scope)
            self._visit(item.context_expr, scope)
            if item.optional_vars is not None:
                self._visit(item.optional_vars, scope)
        self._visit_all(node.body, scope)

    _v_AsyncWith = _v_With

    def _v_Raise(self, node: ast.Raise, scope: _Scope) -> None:
        exc = node.exc
        if exc is not None:
            target = exc.func if isinstance(exc, ast.Call) else exc
            c = self._candidates(target, scope)
            if c:
                self._ref(self._owner(scope), E.RAISES, c[1], c[0], node.lineno)
        self._visit_all([node.exc, node.cause], scope)

    def _owner(self, scope: _Scope) -> str:
        # references in a class body belong to the class; otherwise the function / module
        return scope.uid

    def _v_Call(self, node: ast.Call, scope: _Scope) -> None:
        f = node.func
        c = self._candidates(f, scope)
        if c:
            # the line of the callee *name* (last attribute), not of the start of a multi-line chain
            self._ref(self._owner(scope), E.CALLS, c[1], c[0], getattr(f, "end_lineno", None) or node.lineno)
        base, attrs = self._chain(f)
        if not isinstance(base, ast.Name):
            self._visit(base, scope)
        callee = attrs[-1] if attrs else (base.id if isinstance(base, ast.Name) else "")
        for arg in node.args:
            self._literal_arg(arg, scope, callee)
            self._visit(arg, scope)
        for kw in node.keywords:
            self._literal_arg(kw.value, scope, callee)
            self._visit(kw.value, scope)

    def _literal_arg(self, arg: ast.AST, scope: _Scope, callee: str) -> None:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            s = arg.value.strip()
            if NAME_LITERAL.match(s) and not looks_like_sql(s):
                self._ref(self._owner(scope), "STR", s, [], arg.lineno, {"call": callee})

    def _v_Subscript(self, node: ast.Subscript, scope: _Scope) -> None:
        sl = node.slice
        if isinstance(sl, ast.Constant) and isinstance(sl.value, str) and NAME_LITERAL.match(sl.value):
            self._ref(self._owner(scope), "STR", sl.value, [], node.lineno, {"call": "[]"})
        self._visit(node.value, scope)
        self._visit(sl, scope)

    def _v_Constant(self, node: ast.Constant, scope: _Scope) -> None:
        if isinstance(node.value, str) and looks_like_sql(node.value):
            self._ref(self._owner(scope), "SQL", "sql", [], node.lineno, {"sql": node.value[:6000]})

    def _v_JoinedStr(self, node: ast.JoinedStr, scope: _Scope) -> None:
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            else:
                parts.append("__expr__")
                self._visit(v, scope)
        s = "".join(parts)
        if looks_like_sql(s):
            self._ref(self._owner(scope), "SQL", "sql", [], node.lineno, {"sql": s[:6000]})

    def _v_Attribute(self, node: ast.Attribute, scope: _Scope) -> None:
        base, attrs = self._chain(node)
        store = isinstance(node.ctx, (ast.Store, ast.Del))
        if isinstance(base, ast.Name):
            fn = self._fn_scope(scope)
            if fn is not None and fn.self_name == base.id and fn.cls is not None:
                # only the last hop is written; earlier hops are read
                if len(attrs) == 1:
                    self._ref(fn.uid, E.WRITES if store else E.READS, attrs[0],
                              [["m", f"{fn.cls.qname}::{attrs[0]}", 0.95]], node.lineno)  # fmt: skip
                else:
                    self._ref(fn.uid, E.READS, attrs[0], [["m", f"{fn.cls.qname}::{attrs[0]}", 0.95]], node.lineno)
                return
            kind, val = self._lookup(base.id, scope)
            if kind == "q" and val:
                self._ref(self._owner(scope), E.WRITES if store else E.REFERENCES, attrs[-1],
                          [["q", f"{val}.{'.'.join(attrs)}", 1.0]], getattr(node, "end_lineno", None) or node.lineno)  # fmt: skip
            elif kind == "local" and val:
                self._ref(self._owner(scope), E.WRITES if store else E.READS, attrs[0],
                          [["m", f"{val}::{attrs[0]}", 0.8]], node.lineno)  # fmt: skip
            return
        self._visit(base, scope)

    def _v_Name(self, node: ast.Name, scope: _Scope) -> None:
        if isinstance(node.ctx, ast.Load):
            kind, val = self._lookup(node.id, scope)
            if kind == "q" and val:
                self._ref(self._owner(scope), E.REFERENCES, node.id, [["q", val, 1.0]], node.lineno)
        else:
            fn = self._fn_scope(scope)
            if fn is not None and node.id in fn.globals_:
                self._ref(fn.uid, E.WRITES, node.id, [["q", f"{self.modq}.{node.id}", 1.0]], node.lineno)


_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith,
             ast.IfExp, ast.comprehension, ast.Assert, ast.match_case)  # fmt: skip


def _complexity(fn: ast.AST) -> int:
    c = 1
    for n in ast.walk(fn):
        if isinstance(n, _BRANCHES):
            c += 1
        elif isinstance(n, ast.BoolOp):
            c += len(n.values) - 1
    return c


def extract_python_source(ctx: FileCtx, text: str) -> Extraction:
    try:
        with warnings.catch_warnings():  # invalid escapes in the analysed code are not our warnings
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError) as exc:
        ex = Extraction(extractor="python", error=f"{type(exc).__name__}: {exc}")
        modq, _ = module_qname(ctx.root, ctx.relpath)
        ex.node(ctx.uid, K.MODULE, ctx.name, modq, ctx.relpath, 1, text.count("\n") + 1, "python",
                {"parse_error": True}, body=clip(text, 2000))  # fmt: skip
        return ex
    try:
        return _PyModule(ctx, text, tree).run()
    except RecursionError as exc:  # pathological nesting
        ex = Extraction(extractor="python", error=f"RecursionError: {exc}")
        modq, _ = module_qname(ctx.root, ctx.relpath)
        ex.node(ctx.uid, K.MODULE, ctx.name, modq, ctx.relpath, 1, text.count("\n") + 1, "python")
        return ex


def extract(ctx: FileCtx) -> Extraction:
    return extract_python_source(ctx, ctx.read_text())
