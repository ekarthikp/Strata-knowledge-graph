"""Multi-language extractor driven by tree-sitter *tags* queries.

One code path covers every language whose grammar ships a ``tags.scm``
(definitions and references with roles), so adding a language is one line in
``EXT_LANG``. On top of the raw tags this module adds what agents need:

* containment (methods inside classes, Go receivers, Rust ``impl`` blocks)
* signatures, leading doc comments and bodies
* import statements with their bindings, for import-aware resolution
* the *qualifier* of each call (``fmt`` in ``fmt.Println``) so the resolver can
  bind through imports, enclosing classes and packages rather than by bare name

Resolution here is heuristic compared with the Python extractor - every edge it
produces carries a confidence that says so.
"""
from __future__ import annotations

import bisect
import json
import re
import logging
from functools import lru_cache
from typing import Any

from ..model import E, Extraction, K, RefRec
from ..textutil import clip
from .base import FileCtx, looks_like_sql
from .typed import OWN_TAGS, _split_scope, call_args, autosar_mask, c_functions, c_type_name, java_generics, java_type_name, param_type_args, param_types, typed_calls, _params

EXT_LANG = {
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "tsx",
    ".java": "java", ".go": "go", ".rs": "rust", ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp",
    ".cs": "csharp", ".rb": "ruby", ".php": "php", ".kt": "kotlin", ".kts": "kotlin",
    ".swift": "swift", ".scala": "scala", ".sc": "scala", ".lua": "lua", ".sh": "bash", ".bash": "bash",
    ".dart": "dart", ".ex": "elixir", ".exs": "elixir", ".hs": "haskell", ".ml": "ocaml",
    ".zig": "zig", ".m": "objc", ".mm": "objc", ".jl": "julia", ".pl": "perl", ".pm": "perl",
    ".sol": "solidity", ".r": "r", ".groovy": "groovy", ".erl": "erlang", ".clj": "clojure",
    ".f90": "fortran", ".nim": "nim", ".cr": "crystal", ".elm": "elm", ".fs": "fsharp",
    ".proto": "proto", ".tf": "hcl", ".ps1": "powershell", ".graphql": "graphql", ".thrift": "thrift",
}  # fmt: skip

log = logging.getLogger(__name__)

FAMILY = {"javascript": "js", "typescript": "js", "tsx": "js", "c": "c", "cpp": "c", "objc": "c",
          "java": "jvm", "kotlin": "jvm", "scala": "jvm", "groovy": "jvm"}  # fmt: skip

_DEF_KIND = {
    "function": K.FUNCTION, "method": K.METHOD, "constructor": K.METHOD, "class": K.CLASS,
    "interface": K.INTERFACE, "module": K.TYPE, "type": K.TYPE, "enum": K.ENUM,
    "constant": K.CONSTANT, "variable": K.VARIABLE, "field": K.FIELD, "macro": K.FUNCTION,
    "label": None,
}  # fmt: skip
_DEF_PRIO = {t: i for i, t in enumerate(
    ["constructor", "method", "function", "interface", "enum", "class", "type", "module", "macro",
     "constant", "field", "variable"])}  # fmt: skip
_CONTAINERS = {K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD}
_TYPELIKE = {K.CLASS, K.INTERFACE, K.ENUM, K.TYPE}
_SELF_WORDS = {"this", "self", "super", "base", "Self", "@", "cls"}
_HERITAGE = re.compile(r"extend|super|base|herit|inherit|delegat|parent", re.I)
_QUAL = re.compile(r"([A-Za-z_$@][\w$]*(?:\s*(?:\?\.|\.|::|->)\s*[A-Za-z_$][\w$]*)*)\s*(?:\?\.|\.|::|->)\s*$")
_SQL_START = re.compile(r"\b(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TABLE|VIEW)|MERGE\s+INTO|WITH)\b", re.I)
_WRAPPERS = {"export_statement", "decorated_definition", "declaration", "template_declaration",
             "ambient_declaration", "lexical_declaration", "variable_declaration", "type_declaration"}
MAX_BODY = 8000
MAX_FILE_BYTES = 1_500_000


_TS_FALLBACK_TAGS = """
(function_declaration name: (identifier) @name) @definition.function
(lexical_declaration (variable_declarator name: (identifier) @name
  value: [(arrow_function) (function_expression)]) @definition.function)
(class_declaration name: (type_identifier) @name) @definition.class
(abstract_class_declaration name: (type_identifier) @name) @definition.class
(method_definition name: (property_identifier) @name) @definition.method
(interface_declaration name: (type_identifier) @name) @definition.interface
(type_alias_declaration name: (type_identifier) @name) @definition.type
(enum_declaration name: (identifier) @name) @definition.enum
(public_field_definition name: (property_identifier) @name) @definition.field
(call_expression function: (identifier) @name) @reference.call
(call_expression function: (member_expression property: (property_identifier) @name)) @reference.call
(new_expression constructor: (identifier) @name) @reference.class
(extends_clause value: (identifier) @name) @reference.class
(implements_clause (type_identifier) @name) @reference.implementation
(type_annotation (type_identifier) @name) @reference.type
"""


# Rust definitions and references. Grammar packs ship tag queries of very different coverage
# (older ones have no fields, constants or `Type::f()` calls), so Strata carries its own.
_RUST_TAGS = """
(block [(const_item name: (identifier) @ignore) (static_item name: (identifier) @ignore)])
(struct_item name: (type_identifier) @name) @definition.class
(union_item name: (type_identifier) @name) @definition.class
(enum_item name: (type_identifier) @name) @definition.enum
(enum_variant name: (identifier) @name) @definition.constant
(field_declaration name: (field_identifier) @name) @definition.field
(type_item name: (type_identifier) @name) @definition.type
(const_item name: (identifier) @name) @definition.constant
(static_item name: (identifier) @name) @definition.variable
(impl_item body: (declaration_list (function_item name: (identifier) @name) @definition.method))
(trait_item body: (declaration_list
  [(function_item name: (identifier) @name) (function_signature_item name: (identifier) @name)] @definition.method))
[(function_item name: (identifier) @name) (function_signature_item name: (identifier) @name)] @definition.function
(trait_item name: (type_identifier) @name) @definition.interface
(mod_item name: (identifier) @name) @definition.module
(macro_definition name: (identifier) @name) @definition.macro
(call_expression function: [(identifier) @name (field_expression field: (field_identifier) @name)
                            (scoped_identifier name: (identifier) @name)]) @reference.call
(macro_invocation macro: [(identifier) @name (scoped_identifier name: (identifier) @name)]) @reference.macro
(impl_item trait: [(type_identifier) @name (scoped_type_identifier name: (type_identifier) @name)
                   (generic_type type: (type_identifier) @name)]) @reference.implementation
(impl_item type: [(type_identifier) @name (scoped_type_identifier name: (type_identifier) @name)
                  (generic_type type: (type_identifier) @name)] !trait) @reference.implementation
"""


@lru_cache(maxsize=None)
def _load(lang: str):
    import tree_sitter as ts
    import tree_sitter_language_pack as pack

    language = pack.get_language(lang)
    parser = pack.get_parser(lang)
    tags = getattr(pack, "get_tags_query", None)  # (absent from old packs: Strata's own queries still work)
    try:
        q = tags(lang) if tags else None
    except Exception:
        q = None
    if lang in ("typescript", "tsx") and (not q or "function_declaration" not in q):
        q = _TS_FALLBACK_TAGS  # older grammar packs ship only the TS-specific additions
    query = None
    degraded = None
    own = _RUST_TAGS if lang == "rust" else OWN_TAGS.get(lang)
    if own:
        try:
            return parser, ts.Query(language, own), ts, None
        except Exception as exc:  # a grammar too old for this query: fall back to whatever the pack ships, loudly
            degraded = (f"the installed {lang} grammar rejects Strata's query ({str(exc)[:120]}); "
                        f"indexed with the grammar pack's own, weaker query. Upgrade tree-sitter-language-pack.")
            log.warning("strata: %s", degraded)
    if q:
        try:
            query = ts.Query(language, q)
        except Exception as exc:
            query = ts.Query(language, _TS_FALLBACK_TAGS) if lang in ("typescript", "tsx") else None
            degraded = degraded or f"the {lang} grammar pack's tags query does not compile ({str(exc)[:120]})"
    if query is None:
        degraded = degraded or f"no tags query for {lang}: only file nodes are indexed"
    return parser, query, ts, degraded


@lru_cache(maxsize=None)
def _language(lang: str):
    import tree_sitter_language_pack as pack

    return pack.get_language(lang)


# --------------------------------------------------------------------- imports
def _js_imports(text: str):
    for m in re.finditer(r"""^\s*(?:import|export)\s+(?:type\s+)?([^'";]*?)\s*from\s*['"]([^'"]+)['"]""", text, re.M):
        clause, spec = m.group(1), m.group(2)
        names: dict[str, str] = {}
        ns = None
        cm = re.search(r"\{([^}]*)\}", clause, re.S)
        if cm:
            for part in cm.group(1).split(","):
                part = part.strip()
                if part.startswith("type "):
                    part = part[5:].strip()
                if not part:
                    continue
                a = re.split(r"\s+as\s+", part)
                names[a[-1].strip()] = a[0].strip()
        head = re.sub(r"\{[^}]*\}", "", clause, flags=re.S)
        nm = re.search(r"\*\s+as\s+([\w$]+)", head)
        if nm:
            ns = nm.group(1)
        else:
            dm = re.match(r"\s*([\w$]+)", head)
            if dm and dm.group(1) not in ("type",):
                names[dm.group(1)] = "default"
        yield spec, names, ns, m.start()
    for m in re.finditer(r"""^\s*import\s+['"]([^'"]+)['"]""", text, re.M):
        yield m.group(1), {}, None, m.start()
    for m in re.finditer(r"""(?:const|let|var)\s+(\{[^}]*\}|[\w$]+)\s*=\s*require\(\s*['"]([^'"]+)['"]\s*\)""", text):
        lhs, spec = m.group(1), m.group(2)
        names, ns = {}, None
        if lhs.startswith("{"):
            for part in lhs.strip("{}").split(","):
                a = [x.strip() for x in part.split(":")]
                if a[0]:
                    names[a[-1]] = a[0]
        else:
            ns = lhs
            names[lhs] = "default"
        yield spec, names, ns, m.start()


def _go_imports(text: str):
    for blk in re.finditer(r"^import\s*(\(([^)]*)\)|[^\n]+)", text, re.M | re.S):
        body = blk.group(2) if blk.group(2) is not None else blk.group(1)
        for m in re.finditer(r'(?:([\w.]+)\s+)?"([^"]+)"', body):
            alias, spec = m.group(1), m.group(2)
            ns = alias if alias and alias not in ("_", ".") else spec.rsplit("/", 1)[-1]
            yield spec, {}, ns, blk.start()


def _jvm_imports(text: str):
    for m in re.finditer(r"^\s*import\s+(?:static\s+)?([\w.]+?)(\.\*|\._)?(?:\s+as\s+(\w+))?\s*;?\s*$", text, re.M):
        spec, wild, alias = m.group(1), m.group(2), m.group(3)
        if wild:
            yield spec + ".*", {}, None, m.start()
        else:
            last = spec.rsplit(".", 1)[-1]
            yield spec, {alias or last: last}, None, m.start()
    for m in re.finditer(r"^\s*import\s+([\w.]+)\.\{([^}]*)\}", text, re.M):  # scala selectors
        for part in m.group(2).split(","):
            a = [x.strip() for x in re.split(r"=>|\s+as\s+", part)]
            if a[0] and a[0] != "_":
                yield f"{m.group(1)}.{a[0]}", {a[-1]: a[0]}, None, m.start()


_RUST_USE_OK = re.compile(r"[\w:{}*,\s]+(?:\s+as\s+\w+)?\Z")


def _rust_use_tree(expr: str, prefix: str = ""):
    """Flatten ``a::{b, c::{D as E, self}, f::*}`` into (path, alias) pairs."""
    expr = expr.strip()
    depth, start, parts = 0, 0, []
    i = expr.find("{")
    if i < 0:
        am = re.match(r"(.+?)\s+as\s+(\w+)$", expr)
        path, alias = (am.group(1), am.group(2)) if am else (expr, None)
        path = path.replace(" ", "")
        if path:
            yield (f"{prefix}::{path}" if prefix else path), alias
        return
    head = expr[:i].replace(" ", "").rstrip(":")
    j = expr.rfind("}")
    if j < i:
        return
    inner = expr[i + 1 : j]
    for k, ch in enumerate(inner):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:k])
            start = k + 1
    parts.append(inner[start:])
    base = "::".join(x for x in (prefix, head) if x)
    for part in parts:
        if part.strip():
            yield from _rust_use_tree(part, base)


def _rust_imports(text: str):
    for m in re.finditer(r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", text, re.M):
        expr = " ".join(m.group(1).split())
        if len(expr) > 2000 or not _RUST_USE_OK.match(expr):
            continue  # prose inside a string or comment that happens to start with "use"
        for full, alias in _rust_use_tree(expr):
            full = full.lstrip(":")
            last = full.rsplit("::", 1)[-1]
            if last == "*":
                yield full[:-3], {}, None, m.start()
            elif last == "self" and "::" in full:
                mod = full[: -len("::self")]
                yield mod, {alias or mod.rsplit("::", 1)[-1]: mod.rsplit("::", 1)[-1]}, None, m.start()
            elif full:
                yield full, {alias or last: last}, None, m.start()
    # `mod parser;` brings the child module into scope under its own name
    for m in re.finditer(r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?mod\s+(\w+)\s*;", text, re.M):
        yield f"self::{m.group(1)}", {m.group(1): m.group(1)}, None, m.start()


_RUST_DEREF = {"Box", "Rc", "Arc", "Ref", "RefMut", "Cow", "Pin", "MutexGuard", "RwLockReadGuard",
               "RwLockWriteGuard", "ManuallyDrop"}  # fmt: skip


def _rust_type_name(node, data: bytes, bounds: dict[str, str] | None = None) -> str | None:
    """The nominal type a method call on a value of this type is dispatched to
    (through references and smart pointers), or None when that is not a named type."""
    for _ in range(6):
        if node is None:
            return None
        t = node.type
        if t == "type_identifier":
            name = data[node.start_byte : node.end_byte].decode("utf-8", "replace")
            return (bounds or {}).get(name, name)
        if t in ("reference_type", "pointer_type"):
            node = node.child_by_field_name("type")
        elif t == "scoped_type_identifier":
            full = re.sub(r"\s+", "", data[node.start_byte : node.end_byte].decode("utf-8", "replace"))
            return full if re.fullmatch(r"[\w:]+", full) else None
        elif t == "generic_type":
            base = node.child_by_field_name("type")
            bname = (_rust_type_name(base, data) or "").rsplit("::", 1)[-1]
            if bname in _RUST_DEREF:
                args = node.child_by_field_name("type_arguments")
                node = next((c for c in (args.named_children if args is not None else []) if c.type != "lifetime"), None)
            else:
                return bname
        elif t in ("dynamic_type", "abstract_type", "bounded_type"):
            node = next((c for c in node.named_children if c.type != "lifetime"), None)
        else:
            return None
    return None


_RUST_UNWRAP = {"unwrap", "expect", "unwrap_or_default", "unwrap_or", "unwrap_or_else", "unwrap_unchecked"}
_RUST_SAME = {"clone", "borrow", "borrow_mut", "as_ref", "as_mut", "to_owned", "by_ref", "as_deref", "as_deref_mut"}


def _rust_ret(node, data: bytes, bounds: dict[str, str]) -> tuple[str, bool] | None:
    """Return type of a function as (type name, wrapped in Result/Option)."""
    t = node.child_by_field_name("return_type")
    wrapped = False
    if t is not None and t.type == "generic_type" and \
            (_rust_type_name(t.child_by_field_name("type"), data) or "").rsplit("::", 1)[-1] in ("Result", "Option"):
        args = t.child_by_field_name("type_arguments")
        t = next((c for c in (args.named_children if args is not None else []) if c.type != "lifetime"), None)
        wrapped = True
    name = _rust_type_name(t, data, bounds) if t is not None else None
    return (name, wrapped) if name else None


def _rust_expr(node, data: bytes, table: dict, depth: int = 0) -> list | None:
    """A small type expression for a value: what the resolver needs to know to find the
    type a method call on it dispatches to. ``["T", name]`` a named type, ``["self"]``,
    ``["field", e, f]``, ``["call", e, method]`` (its return type), ``["path", qual, fn]``
    (return type of a path call), ``["unwrap", e]`` (the payload of a Result / Option)."""
    if node is None or depth > 8:
        return None
    t = node.type
    txt = lambda n: data[n.start_byte : n.end_byte].decode("utf-8", "replace")  # noqa: E731
    if t == "identifier":
        return table.get(txt(node))
    if t == "self":
        return ["self"]
    if t in ("reference_expression", "parenthesized_expression", "await_expression"):
        inner = next((c for c in node.named_children if c.type != "mutable_specifier"), None)
        return _rust_expr(inner, data, table, depth + 1)
    if t == "try_expression":
        e = _rust_expr(node.named_children[0] if node.named_children else None, data, table, depth + 1)
        return ["unwrap", e] if e else None
    if t == "field_expression":
        f = node.child_by_field_name("field")
        e = _rust_expr(node.child_by_field_name("value"), data, table, depth + 1)
        return ["field", e, txt(f)] if e and f is not None and f.type in ("field_identifier", "integer_literal") else None
    if t == "struct_expression":
        name = _rust_type_name(node.child_by_field_name("name"), data)
        return ["T", name] if name else None
    if t == "call_expression":
        fn = node.child_by_field_name("function")
        if fn is not None and fn.type == "generic_function":
            fn = fn.child_by_field_name("function")
        if fn is None:
            return None
        if fn.type == "field_expression":
            f = fn.child_by_field_name("field")
            e = _rust_expr(fn.child_by_field_name("value"), data, table, depth + 1)
            if not e or f is None:
                return None
            m = txt(f)
            return ["unwrap", e] if m in _RUST_UNWRAP else e if m in _RUST_SAME else ["call", e, m]
        if fn.type == "identifier":
            return ["path", "", txt(fn)]
        if fn.type == "scoped_identifier":
            nm, path = fn.child_by_field_name("name"), fn.child_by_field_name("path")
            if nm is None or path is None:
                return None
            q = re.sub(r"<.*>", "", txt(path))
            if not re.fullmatch(r"[\w:]+", q):
                return None
            return ["path", q.replace("::", "."), txt(nm)]
    return None


def _rust_extra(root, data: bytes, seen: set[tuple[int, int]]):
    """What the tags query does not give: every type mention, struct literals, turbofish
    calls, and per-function tables of local / parameter types for receiver inference."""
    extra: list[tuple[str, Any, Any]] = []
    locals_by_span: dict[tuple[int, int], dict[str, list | None]] = {}
    returns: dict[tuple[int, int], tuple[str, bool]] = {}
    generics: set[str] = set()
    fn_stack: list[tuple[int, dict, dict]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        t = node.type
        while fn_stack and fn_stack[-1][0] <= node.start_byte:
            fn_stack.pop()
        if t in ("function_item", "function_signature_item"):
            bounds: dict[str, str] = {}
            tp = node.child_by_field_name("type_parameters")
            if tp is not None:
                for c in tp.named_children:
                    if c.type == "constrained_type_parameter":
                        left, bd = c.child_by_field_name("left"), c.child_by_field_name("bounds")
                        first = next((x for x in (bd.named_children if bd is not None else []) if x.type != "lifetime"), None)
                        bn = _rust_type_name(first, data)
                        if left is not None and bn:
                            bounds[data[left.start_byte : left.end_byte].decode("utf-8", "replace")] = bn
            table: dict[str, list | None] = {}
            locals_by_span[(node.start_byte, node.end_byte)] = table
            ret = _rust_ret(node, data, bounds)
            if ret:
                returns[(node.start_byte, node.end_byte)] = ret
            fn_stack.append((node.end_byte, table, bounds))
        elif t == "type_parameters":
            for c in node.named_children:
                tid = c if c.type == "type_identifier" else c.child_by_field_name("left") or c.child_by_field_name("name")
                if tid is not None and tid.type == "type_identifier":
                    generics.add(data[tid.start_byte : tid.end_byte].decode("utf-8", "replace"))
        elif t in ("parameter", "let_declaration") and fn_stack:
            pat = node.child_by_field_name("pattern")
            if pat is not None and pat.type == "identifier":
                _end, table, bounds = fn_stack[-1]
                name = data[pat.start_byte : pat.end_byte].decode("utf-8", "replace")
                tn = _rust_type_name(node.child_by_field_name("type"), data, bounds)
                ty: list | None = ["T", tn] if tn else None
                if ty is None and t == "let_declaration" and node.child_by_field_name("type") is None:
                    ty = _rust_expr(node.child_by_field_name("value"), data, table)
                if name in table and table[name] != ty:
                    table[name] = None  # rebound to something else: do not guess which one a use means
                else:
                    table[name] = ty
        elif t == "type_identifier":
            span = (node.start_byte, node.end_byte)
            par = node.parent
            if span not in seen and par is not None:
                seen.add(span)
                if par.type == "scoped_type_identifier" and par.child_by_field_name("name") == node:
                    outer = par.parent
                    if outer is not None and outer.type == "struct_expression":
                        extra.append(("call", node, outer))
                    else:
                        extra.append(("type", node, par))
                elif par.type == "struct_expression":
                    extra.append(("call", node, par))
                else:
                    extra.append(("type", node, node))
        elif t == "token_tree":
            # macro arguments are unparsed tokens: `assert_eq!(parse(x), y)`, `vec![a.b()]`. An identifier
            # directly followed by a parenthesised group is a call; its qualifier is read from the text.
            kids = node.children
            for i in range(len(kids) - 1):
                k, nx = kids[i], kids[i + 1]
                if k.type == "identifier" and nx.type == "token_tree" and data[nx.start_byte : nx.start_byte + 1] == b"(" \
                        and nx.start_byte == k.end_byte and (i == 0 or kids[i - 1].type not in ("fn", "!", "$")) \
                        and (k.start_byte, k.end_byte) not in seen:  # fmt: skip
                    seen.add((k.start_byte, k.end_byte))
                    extra.append(("call", k, node))
        elif t == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None and fn.type == "generic_function":  # `parse::<u8>()`, `x.collect::<Vec<_>>()`
                inner = fn.child_by_field_name("function")
                nm = None
                if inner is not None:
                    nm = inner if inner.type == "identifier" else (inner.child_by_field_name("field")
                                                                   or inner.child_by_field_name("name"))  # fmt: skip
                if nm is not None and (nm.start_byte, nm.end_byte) not in seen:
                    seen.add((nm.start_byte, nm.end_byte))
                    extra.append(("call", nm, node))
        stack.extend(reversed(node.children))
    return extra, locals_by_span, generics, returns


def _c_imports(text: str):
    for m in re.finditer(r'^\s*#\s*(?:include|import)\s*"([^"]+)"', text, re.M):
        yield m.group(1), {}, None, m.start()


def _ruby_imports(text: str):
    for m in re.finditer(r"""^\s*require(_relative)?\s+['"]([^'"]+)['"]""", text, re.M):
        yield ("./" + m.group(2) if m.group(1) else m.group(2)), {}, None, m.start()


def _php_imports(text: str):
    for m in re.finditer(r"^\s*use\s+(?:function\s+|const\s+)?([\w\\]+)(?:\s+as\s+(\w+))?\s*;", text, re.M):
        spec = m.group(1).lstrip("\\")
        last = spec.rsplit("\\", 1)[-1]
        yield spec, {m.group(2) or last: last}, None, m.start()
    for m in re.finditer(r"""\b(?:require|include)(?:_once)?\s*\(?\s*(?:__DIR__\s*\.\s*)?['"]([^'"]+)['"]""", text):
        yield "./" + m.group(1).lstrip("/"), {}, None, m.start()


def _csharp_imports(text: str):
    for m in re.finditer(r"^\s*(?:global\s+)?using\s+(?:static\s+)?(?:(\w+)\s*=\s*)?([\w.]+)\s*;", text, re.M):
        yield m.group(2) + ".*", {}, m.group(1), m.start()


def _lua_imports(text: str):
    for m in re.finditer(r"""(?:local\s+([\w]+)\s*=\s*)?require\s*\(?\s*['"]([^'"]+)['"]""", text):
        yield m.group(2), {}, m.group(1), m.start()


def _dart_imports(text: str):
    for m in re.finditer(r"""^\s*import\s+['"]([^'"]+)['"](?:\s+as\s+(\w+))?""", text, re.M):
        spec = m.group(1)
        if spec.startswith("dart:"):
            continue
        yield (spec if spec.startswith((".", "package:")) else "./" + spec), {}, m.group(2), m.start()


_IMPORTERS = {
    "js": _js_imports, "go": _go_imports, "jvm": _jvm_imports, "rust": _rust_imports, "c": _c_imports,
    "ruby": _ruby_imports, "php": _php_imports, "csharp": _csharp_imports, "lua": _lua_imports,
    "dart": _dart_imports,
}  # fmt: skip


# ------------------------------------------------------------------ extraction
def _signature(node, data: bytes) -> str:
    body = node.child_by_field_name("body")
    end = body.start_byte if body is not None and body.start_byte > node.start_byte else None
    raw = data[node.start_byte : end if end else node.end_byte]
    s = raw.decode("utf-8", "replace")
    if end is None:
        s = s.split("\n", 1)[0]
    s = re.sub(r"\s+", " ", s).strip().rstrip("{:=").strip()
    return s[:300]


def _doc_comment(node, data: bytes) -> str | None:
    cur = node
    for _ in range(3):
        par = cur.parent
        if par is not None and par.parent is not None and (par.start_byte == cur.start_byte or par.type in _WRAPPERS):
            cur = par
        else:
            break
    parts: list[str] = []
    prev = cur.prev_sibling
    row = cur.start_point.row
    while prev is not None and "comment" in prev.type and prev.end_point.row >= row - 1:
        parts.append(data[prev.start_byte : prev.end_byte].decode("utf-8", "replace"))
        row = prev.start_point.row
        prev = prev.prev_sibling
        if len(parts) > 40:
            break
    if not parts:
        return None
    text = "\n".join(reversed(parts))
    text = re.sub(r"^\s*(?:///?|//!|#+|\*+/?|/\*+!?|--+|;+)\s?", "", text, flags=re.M)
    text = text.replace("*/", "").strip()
    return clip(text, 3000) or None


def _owner_type(node, data: bytes, lang: str) -> str | None:
    """Type that owns a method defined outside a class body (Go, Rust)."""
    if lang == "go" and node.type == "method_declaration":
        recv = node.child_by_field_name("receiver")
        if recv is not None:
            m = re.search(r"\*?\s*([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\s*\)$", data[recv.start_byte : recv.end_byte].decode("utf-8", "replace"))
            return m.group(1) if m else None
    if lang == "rust":
        p = node.parent
        while p is not None:
            if p.type == "impl_item":
                t = p.child_by_field_name("type")
                if t is not None:
                    m = re.match(r"[A-Za-z_]\w*", data[t.start_byte : t.end_byte].decode("utf-8", "replace").rsplit("::", 1)[-1])
                    return m.group(0) if m else None
                return None
            if p.type in ("trait_item", "mod_item", "source_file"):
                return None
            p = p.parent
    return None


_CPP_HINT = re.compile(rb"^[ \t]*(?:class|namespace|template)\b[^;\n]*$|^[ \t]*(?:public|private|protected)[ \t]*:"
                       rb"|\bstd::|^[ \t]*#[ \t]*include[ \t]*<[a-z_]+>|^[ \t]*using[ \t]+namespace\b", re.M)
_OBJC_HINT = re.compile(rb"^[ \t]*@(?:interface|protocol|implementation)\b|^[ \t]*#[ \t]*import\b", re.M)


def header_language(data: bytes) -> str:
    """A ``.h`` file is C unless it reads as C++ or Objective-C."""
    head = data[:200_000]
    if _OBJC_HINT.search(head):
        return "objc"
    return "cpp" if _CPP_HINT.search(head) else "c"


def _takes(d: dict, call) -> bool:
    """Whether definition ``d`` accepts as many arguments as ``call`` passes."""
    np = d["rec"].props.get("np")
    args = call.child_by_field_name("arguments")
    if not np or args is None:
        return True
    n = len(call_args(args))
    return np[0] <= n and (np[1] < 0 or n <= np[1])


class _AnonSpan:
    """The class body of `new T() { ... }`, standing in for a definition node."""

    type = "class_body"

    def __init__(self, body) -> None:
        self.start_byte, self.end_byte = body.start_byte, body.end_byte
        self.start_point, self.end_point = body.start_point, body.end_point
        self.parent, self.prev_sibling, self.children = body.parent, None, []

    def child_by_field_name(self, name: str):
        return None


_JAVA_NAMED = ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration")


def _java_anonymous(root, data: bytes):
    """(span, definition, supertype name node, body) for each anonymous class, named Outer$N like javac:
    numbered per enclosing class in source order, nested ones under their own anonymous class (Outer$1$1)."""
    out = []
    counters: dict[int, int] = {}
    names: dict[int, str] = {}  # enclosing class (by start byte) -> binary name

    def binary_name(n) -> str | None:
        parts, p = [], n
        while p is not None:
            if p.type in _JAVA_NAMED:
                nm = p.child_by_field_name("name")
                label = data[nm.start_byte : nm.end_byte].decode("utf-8", "replace") if nm is not None else "?"
                up = p.parent
                if up is not None and up.type not in ("class_body", "program", "interface_body", "enum_body",
                                                      "enum_body_declarations", "annotation_type_body"):
                    label = "1" + label  # a local class: javac calls it Outer$1Name
                parts.append(label)
            elif p.type == "class_body" and p.parent is not None and p.parent.type in ("object_creation_expression", "enum_constant"):
                if p.start_byte in names:
                    parts.append(names[p.start_byte])
                    break
            p = p.parent
        return "$".join(reversed(parts)) if parts else None

    stack = [root]
    while stack:
        n = stack.pop()
        if n.type == "enum_constant" and n.child_by_field_name("body") is not None:
            # `FOO { ... }` in an enum: an anonymous subclass of the enum, numbered with the other anonymous classes
            body = n.child_by_field_name("body")
            p = n.parent
            while p is not None and p.type != "enum_declaration":
                p = p.parent
            outer = binary_name(p) if p is not None else None
            if outer:
                counters[p.start_byte] = counters.get(p.start_byte, 0) + 1
                name = f"{outer}${counters[p.start_byte]}"
                names[body.start_byte] = name
                sup = p.child_by_field_name("name")
                brace = body.children[0] if body.children else body
                cd = {"node": _AnonSpan(body), "name_node": brace, "name": name, "owner": None, "tag": "class",
                      "props": {"anonymous": True, "new_at": n.start_point.row + 1}}
                out.append(((body.start_byte, body.end_byte), cd, sup, body))
        if n.type == "object_creation_expression":
            body = next((c for c in n.named_children if c.type == "class_body"), None)
            t = n.child_by_field_name("type")
            if body is not None and t is not None:
                p = n.parent
                while p is not None and p.type not in _JAVA_NAMED and not (
                        p.type == "class_body" and p.parent is not None and p.parent.type in ("object_creation_expression", "enum_constant")):
                    p = p.parent
                if p is not None:
                    key = p.start_byte
                    outer = names.get(key) if p.type == "class_body" else binary_name(p)
                    if outer:
                        counters[key] = counters.get(key, 0) + 1
                        name = f"{outer}${counters[key]}"
                        names[body.start_byte] = name
                        sup = t
                        while sup.type in ("generic_type", "scoped_type_identifier", "annotated_type") and sup.named_children:
                            sup = next((c for c in reversed(sup.named_children) if c.type == "type_identifier"), sup.named_children[0])
                            if sup.type == "type_identifier":
                                break
                        span = (body.start_byte, body.end_byte)
                        brace = body.children[0] if body.children else body
                        cd = {"node": _AnonSpan(body), "name_node": brace, "name": name, "owner": None, "tag": "class",
                              "props": {"anonymous": True, "new_at": n.start_point.row + 1}}
                        out.append((span, cd, sup, body))
        stack.extend(reversed(n.children))
    return out


def extract(ctx: FileCtx, lang: str | None = None) -> Extraction:
    lang = lang or EXT_LANG.get(ctx.ext, "")
    data = ctx.read_bytes()
    if ctx.ext == ".h":
        lang = header_language(data)
    fam = FAMILY.get(lang, lang)
    ex = Extraction(extractor=f"treesitter:{lang}")
    nlines = data.count(b"\n") + 1
    modpath = ctx.relpath.rsplit(".", 1)[0].replace("/", ".")
    fprops: dict[str, Any] = {"loc": nlines}
    if ctx.is_test_path:
        fprops["is_test"] = True
    fnode = ex.node(ctx.uid, K.MODULE, ctx.name, modpath, ctx.relpath, 1, nlines, lang, fprops)
    if len(data) > MAX_FILE_BYTES or (nlines < 5 and len(data) > 20_000):
        fprops["skipped"] = "too large or minified"
        return ex
    try:
        parser, query, ts, degraded = _load(lang)
    except Exception as exc:  # grammar unavailable (e.g. offline first use)
        ex.error = f"grammar unavailable: {exc}"
        ex.degraded = f"no {lang} grammar could be loaded ({str(exc)[:120]}): only the file node is indexed"
        fprops["degraded"] = ex.degraded
        fnode.body = clip(data.decode("utf-8", "replace"), 4000)
        return ex
    if degraded:
        ex.degraded = degraded
        fprops["degraded"] = degraded
    if query is None:
        return ex
    # (AUTOSAR sources are parsed with their compiler-abstraction macros spelled out; all text
    # shown to the user still comes from the file as written)
    tree = parser.parse(autosar_mask(data) if lang in ("c", "cpp") else data)
    ignored: set[tuple[int, int]] = set()
    raw_defs: dict[tuple[int, int], tuple[int, str, Any, Any]] = {}
    raw_refs: list[tuple[str, Any, Any]] = []
    for _, caps in ts.QueryCursor(query).matches(tree.root_node):
        for n in caps.get("ignore", ()):
            ignored.add((n.start_byte, n.end_byte))
        names = caps.get("name")
        if not names:
            continue
        nn = names[0]
        for key, nodes in caps.items():
            if key.startswith("definition."):
                tag = key[11:]
                if tag not in _DEF_PRIO:
                    continue
                span = (nodes[0].start_byte, nodes[0].end_byte)
                cur = raw_defs.get(span)
                if cur is None or _DEF_PRIO[tag] < cur[0]:
                    raw_defs[span] = (_DEF_PRIO[tag], tag, nn, nodes[0])
            elif key.startswith("reference."):
                raw_refs.append((key[10:], nn, nodes[0]))

    rs_locals: dict[tuple[int, int], dict[str, list | None]] = {}
    rs_generics: set[str] = set()
    rs_returns: dict[tuple[int, int], tuple[str, bool]] = {}
    if lang == "rust":
        seen = {(nn.start_byte, nn.end_byte) for _t, nn, _n in raw_refs}
        seen |= {(v[2].start_byte, v[2].end_byte) for v in raw_defs.values()}
        extra, rs_locals, rs_generics, rs_returns = _rust_extra(tree.root_node, data, seen)
        raw_refs.extend(extra)

    c_fn_names: set[str] = set()  # C/C++: `static Processor f;` declares a function through a typedef
    overrides: dict[tuple[int, int], dict] = {}  # C/C++ function definitions found by walking the tree
    macros: dict[str, dict] = {}
    rx_by_call: dict[tuple[int, int], list] = {}
    ax_by_call: dict[tuple[int, int], list] = {}
    generics: set[str] = set()
    if lang in ("c", "cpp"):
        try:
            cdefs, cprops, generics = c_functions(tree.root_node, data, lang, ts, _language(lang))
        except Exception:
            cdefs, cprops = [], {}
        macros = cprops.pop("macros", {})
        fprops.update(cprops)
        for cd in cdefs:
            span = (cd["node"].start_byte, cd["node"].end_byte)
            raw_defs[span] = (_DEF_PRIO[cd["tag"]], cd["tag"], cd["name_node"], cd["node"])
            overrides[span] = cd
            if cd["tag"] == "function":
                c_fn_names.add(cd["name"])
    if lang in ("cpp", "java"):
        try:
            if lang == "java":
                generics = java_generics(tree.root_node, data, ts, _language(lang))
            rx_by_call, ax_by_call = typed_calls(tree.root_node, data, lang, generics)
        except Exception:
            rx_by_call, ax_by_call = {}, {}

    if lang == "java":  # anonymous classes: `new TypeAdapterFactory() { ... }` is a class, named as javac names it
        for span, cd, sup_name, body in _java_anonymous(tree.root_node, data):
            raw_defs[span] = (_DEF_PRIO["class"], "class", cd["name_node"], cd["node"])
            overrides[span] = cd
            raw_refs.append(("anon_super", sup_name, body))

    uids = {ctx.uid}

    def mk_uid(local: str) -> str:
        uid = f"{ctx.uid}::{local}"
        k = 2
        while uid in uids:
            uid = f"{ctx.uid}::{local}#{k}"
            k += 1
        uids.add(uid)
        return uid

    # ---- definitions, in document order with a containment stack
    defs = []  # dicts sorted by start byte
    stack: list[dict] = []
    def_name_spans: set[tuple[int, int]] = set()
    by_local: dict[str, dict] = {}
    refs: dict[tuple, RefRec] = {}

    def add_ref(src: str, type_: str, name: str, cands: list, line: int, props: dict | None = None) -> None:
        key = (src, type_, name, json.dumps(props, sort_keys=True) if props else None, json.dumps(cands))
        r = refs.get(key)
        if r is None:
            refs[key] = RefRec(src, type_, name, cands, line, 1, props)
        else:
            r.count += 1

    for span, (_, tag, nn, node) in sorted(raw_defs.items(), key=lambda kv: (kv[0][0], -kv[0][1])):
        if (nn.start_byte, nn.end_byte) in ignored:
            continue
        ov = overrides.get(span)
        name = ov["name"] if ov else data[nn.start_byte : nn.end_byte].decode("utf-8", "replace")
        if not name or len(name) > 200:
            continue
        kind = _DEF_KIND.get(tag)
        if kind is None:
            continue
        if tag == "macro" and node.type == "preproc_def":
            kind = K.CONSTANT  # `#define MAX 10` and `#define fits_open ffopen`: a name for a value
        one_line = node.start_point.row == node.end_point.row
        if tag == "module":
            if one_line or lang in ("go", "java", "kotlin"):
                fprops.setdefault("package", name)
                continue
        while stack and stack[-1]["end"] <= span[0]:
            stack.pop()
        parent = next((d for d in reversed(stack) if d["kind"] in _CONTAINERS and d["end"] >= span[1]), None)
        encl = stack[-1] if stack and stack[-1]["end"] >= span[1] else None
        if lang == "c" and kind == K.FUNCTION and tag != "macro" and parent is not None \
                and parent["kind"] in (K.FUNCTION, K.METHOD):
            parent = None  # C has no nested functions: the "outer" one is a definition the parser ran past
        owner_name = None
        in_ns = parent is not None and bool(parent["rec"].props.get("namespace"))
        if (parent is None or in_ns) and kind in (K.METHOD, K.FUNCTION):
            owner_name = ov["owner"] if ov else _owner_type(node, data, lang)
            if owner_name:
                kind = K.METHOD
                if in_ns:  # `mod tests { impl Foo { fn f() } }`: the method belongs to Foo, not to the module
                    own = by_local.get(f"{parent['local']}.{owner_name}") or by_local.get(owner_name)
                    if own is not None and own["kind"] in _TYPELIKE and not own["rec"].props.get("namespace"):
                        parent, owner_name = own, None
        if parent is not None and parent["kind"] in _TYPELIKE and kind == K.FUNCTION \
                and not parent["rec"].props.get("namespace"):  # a function in `mod x { }` / `namespace x { }` stays one
            kind = K.METHOD
        if parent is not None and parent["kind"] in (K.FUNCTION, K.METHOD) and kind in (K.VARIABLE, K.CONSTANT, K.FIELD):
            continue  # locals
        if kind == K.VARIABLE and parent is None and name in c_fn_names:
            continue  # a prototype written through a function typedef, not a variable
        if parent is not None:
            local = f"{parent['local']}.{name}"
        elif owner_name:
            local = f"{owner_name}.{name}"
        else:
            local = name
        uid = mk_uid(local)
        start, end = node.start_point.row + 1, node.end_point.row + 1
        props: dict[str, Any] = {}
        if tag == "module":
            props["namespace"] = True
        if tag == "macro":
            props["macro"] = True
        if tag == "constructor":
            props["constructor"] = True
        if ov:
            props.update(ov["props"])
        if tag == "macro" and name in macros:
            props.update(macros[name])
        if lang == "java" and kind == K.METHOD:
            lo, hi = _params(node.child_by_field_name("parameters"))
            props["np"] = [lo, hi]
            if hi != 0:
                props["pt"] = param_types(node.child_by_field_name("parameters"), data, lang, generics)
                if lang == "java":
                    pg = param_type_args(node.child_by_field_name("parameters"), data, generics)
                    if pg:
                        props["pg"] = pg
            ret = java_type_name(node.child_by_field_name("type"), data, generics)
            if ret:
                props["ret"] = ret
        if lang in ("java", "cpp", "c") and kind in (K.FIELD, K.CONSTANT, K.VARIABLE) and tag != "macro":
            tnode = node.child_by_field_name("type")
            ty = (java_type_name if lang == "java" else c_type_name)(tnode, data, generics) if tnode is not None else None
            if ty and not (lang == "java" and tnode.type == "array_type"):
                props["ty"] = ty
        if lang == "rust" and kind in (K.FUNCTION, K.METHOD):
            ret = rs_returns.get((node.start_byte, node.end_byte))
            if ret and ret[0] not in rs_generics:
                props["rs_ret"] = list(ret)
        if lang == "rust" and kind == K.CLASS:
            body = node.child_by_field_name("body")
            if body is not None and body.type == "ordered_field_declaration_list":
                tys = [_rust_type_name(c, data) for c in body.named_children
                       if c.type not in ("visibility_modifier", "attribute_item", "line_comment", "block_comment")]  # fmt: skip
                if any(tys):
                    props["rs_tuple"] = [t if t and t not in rs_generics else None for t in tys]
        if lang == "rust" and kind == K.FIELD:
            ftype = _rust_type_name(node.child_by_field_name("type"), data)
            if ftype and ftype not in rs_generics:
                props["rs_type"] = ftype
        if kind in (K.FUNCTION, K.METHOD):
            low = name.lower()
            if (ctx.is_test_path and (low.startswith("test") or low.endswith("test"))) or \
                    (lang in ("go", "rust") and low.startswith("test")):  # fmt: skip
                props["is_test"] = True
            elif ctx.is_test_path:
                props["in_test_file"] = True
        text = data[node.start_byte : node.end_byte].decode("utf-8", "replace")
        if kind in (K.FUNCTION, K.METHOD):
            sig, body = _signature(node, data), clip(text, MAX_BODY)
        elif kind in _TYPELIKE:
            sig, body = _signature(node, data), None  # outline filled in below
        else:
            sig, body = None, clip(text, 400)
        pkg = fprops.get("package")
        qname = f"{pkg}.{local}" if pkg and lang in ("java", "kotlin", "scala", "csharp", "php") else f"{modpath}.{local}"
        rec = ex.node(uid, kind, name, qname, ctx.relpath, start, end, lang, props, signature=sig,
                      doc=_doc_comment(node, data) if kind not in (K.FIELD, K.VARIABLE) else None, body=body)  # fmt: skip
        d = {"uid": uid, "kind": kind, "local": local, "start": span[0], "end": span[1], "rec": rec,
             "parent": parent, "encl": encl, "name": name, "members": [], "span": (node.start_byte, node.end_byte)}  # fmt: skip
        if parent is not None:
            ex.edge(parent["uid"], uid, E.CONTAINS)
            parent["members"].append(d)
            if owner_name:  # inside an inline module, owning type declared in another file
                add_ref(uid, "MEMBER_OF", owner_name, [["g", owner_name, 0.9]], start, {"lang": lang})
                d["owner"] = owner_name
        elif owner_name and owner_name in by_local and by_local[owner_name]["kind"] in _TYPELIKE:
            ex.edge(by_local[owner_name]["uid"], uid, E.CONTAINS)
            by_local[owner_name]["members"].append(d)
            d["parent"] = by_local[owner_name]
        else:
            ex.edge(ctx.uid, uid, E.CONTAINS)
            if owner_name:  # owning type lives in another file of the package
                add_ref(uid, "MEMBER_OF", owner_name, [["g", owner_name, 0.9]], start, {"lang": lang})
                d["owner"] = owner_name
        defs.append(d)
        by_local.setdefault(local, d)
        def_name_spans.add((nn.start_byte, nn.end_byte))
        stack.append(d)

    for d in defs:  # class outlines
        if d["kind"] in _TYPELIKE and d["rec"].body is None:
            lines = [d["rec"].signature or d["name"]]
            for mem in d["members"][:80]:
                lines.append("    " + (mem["rec"].signature or mem["name"]))
            d["rec"].body = clip("\n".join(lines), MAX_BODY)

    outline = [d["rec"].signature or d["name"] for d in defs if d["kind"] in (_TYPELIKE | {K.FUNCTION, K.METHOD})]
    if outline:
        fnode.body = clip("\n".join(outline), 6000)
    starts = [d["start"] for d in defs]
    top_by_name: dict[str, dict] = {}
    top_defs = [d for d in defs if d["parent"] is None]
    for d in top_defs:
        top_by_name.setdefault(d["name"], d)

    def enclosing(byte: int) -> dict | None:
        i = bisect.bisect_right(starts, byte) - 1
        d = defs[i] if i >= 0 else None
        while d is not None and d["end"] < byte:
            d = d["encl"]
        return d

    def enclosing_class(d: dict | None) -> dict | None:
        while d is not None and d["kind"] not in _TYPELIKE:
            d = d["parent"]
        return d

    # ---- references
    for tag, nn, node in raw_refs:
        if ((nn.start_byte, nn.end_byte) in def_name_spans and tag != "anon_super") or (nn.start_byte, nn.end_byte) in ignored:
            continue  # (an enum constant's body names its enum, whose name is also a definition)
        if tag in ("module", "import"):
            continue  # imports are handled with bindings below
        name = data[nn.start_byte : nn.end_byte].decode("utf-8", "replace")
        if not name or len(name) > 120:
            continue
        line = nn.start_point.row + 1
        enc = enclosing(node.start_byte)
        if tag == "implementation" and node.type == "impl_item":  # rust: impl Trait for Type
            t = node.child_by_field_name("type")
            tr = node.child_by_field_name("trait")
            if tr is None or t is None:
                continue
            tname = re.match(r"\w+", data[t.start_byte : t.end_byte].decode("utf-8", "replace").rsplit("::", 1)[-1])
            owner = by_local.get(tname.group(0)) if tname else None
            if owner is None:
                continue
            enc = owner
        if tag == "anon_super":
            rtype = E.INHERITS  # (the resolver turns it into IMPLEMENTS when the supertype is an interface)
        elif tag == "call" or tag in ("send", "macro"):
            rtype = E.CALLS
        elif tag == "class":
            rtype = E.INHERITS if _HERITAGE.search(node.type) or (node.parent is not None and _HERITAGE.search(node.parent.type)) else E.CALLS
        elif tag == "implementation":
            rtype = E.IMPLEMENTS
        elif tag == "interface":
            rtype = E.INHERITS
        elif tag == "type":
            rtype = E.USES_TYPE
        else:
            rtype = E.REFERENCES
        src = enc["uid"] if enc is not None else ctx.uid
        qual = None
        is_path = False  # rust: `a::b::name` (a path) as opposed to `value.name`
        if lang == "rust" and rtype != E.CALLS and name in rs_generics:
            continue  # a generic parameter, not a type
        if rtype == E.CALLS or lang == "rust":
            pre = data[max(node.start_byte, nn.start_byte - 160) : nn.start_byte].decode("utf-8", "replace")
            qm = _QUAL.search(pre)
            if qm:
                qual = re.sub(r"\s*(?:\?\.|::|->)\s*|\s*\.\s*", ".", qm.group(1))
                is_path = lang in ("rust", "cpp") and pre.rstrip().endswith("::")
            elif re.search(r"(?:\?\.|\.|::|->)\s*$", pre):
                qual = "?"  # called on an expression (`a.b().c()`): receiver unknown, never unqualified
        heritage = rtype in (E.INHERITS, E.IMPLEMENTS)
        if heritage and nn.parent is not None and nn.parent.type in ("scoped_type_identifier", "scoped_identifier"):
            # `implements IBinder.DeathRecipient`: keep the outer type, or a nested class of the same simple name
            # (`class DeathRecipient implements IBinder.DeathRecipient`) is taken for its own supertype
            scope = data[nn.parent.start_byte : nn.start_byte].decode("utf-8", "replace").rstrip(". \t\n")
            if scope:
                qual = re.sub(r"\s+", "", scope)
        if lang == "cpp" and rtype == E.CALLS and node.type == "call_expression":
            fnode_ = node.child_by_field_name("function")
            if fnode_ is not None and fnode_.type == "qualified_identifier":
                # `pod_allocator<T>::deallocate(..)`, `detail::math::hypot2(..)`: the scope, template arguments dropped
                scope = _split_scope(data[fnode_.start_byte : fnode_.end_byte].decode("utf-8", "replace"))[:-1]
                qual, is_path = (".".join(scope) or "?"), True
        cands: list[list[Any]] = []
        cls = enclosing_class(enc)
        if lang == "rust":
            own = (qual == "self" and not is_path) or qual == "Self"  # `self::f()` and `super::f()` are module paths
        else:
            own = qual in _SELF_WORDS
        if qual is None or own:
            hit = None
            # in Rust and Go a bare `f()` is never a method of the enclosing type
            if cls is not None and (own or lang not in ("rust", "go")) and not heritage:
                hit = next((m for m in cls["members"] if m["name"] == name), None)
            if hit is None and qual is None:
                hit = top_by_name.get(name)
                if hit is not None and lang in ("rust", "go") and hit["kind"] == K.METHOD and rtype == E.CALLS:
                    hit = None
            is_macro_call = "macro" in node.type
            if hit is not None and is_macro_call and not hit["rec"].props.get("macro"):
                hit = None
            if hit is not None and lang in ("c", "cpp", "java"):
                sibs = cls["members"] if (cls is not None and hit["parent"] is cls) else top_defs
                if hit["rec"].props.get("macro"):
                    hit = None  # a macro stands for other code: the resolver follows it
                elif lang != "c" and (sum(1 for m in sibs if m["name"] == name) > 1 or not _takes(hit, node)):
                    hit = None  # overloads, here or defined out of line: the resolver picks by argument count
                elif lang == "cpp" and hit["kind"] == K.METHOD and hit["parent"] is None \
                        and (enc is None or enc.get("owner") != hit.get("owner")):
                    hit = None  # `Shape::area` defined out of line is not what a bare `area()` elsewhere means
            if hit is not None and not (rtype != E.CALLS and hit is enc):
                cands.append(["u", hit["uid"], 0.95 if qual else 0.9])
        props = {"lang": lang}
        if rtype == E.CALLS and "macro" in node.type:
            props["macro_call"] = True
        if qual:
            props["qual"] = qual
        if is_path:
            props["path"] = True
        elif lang == "rust" and rtype == E.CALLS and node.type == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "generic_function":
                callee = callee.child_by_field_name("function")
            if callee is not None and callee.type == "field_expression":  # a method call: type its receiver
                fn = enc
                while fn is not None and fn["span"] not in rs_locals:
                    fn = fn["encl"]
                rx = _rust_expr(callee.child_by_field_name("value"), data, rs_locals[fn["span"]] if fn is not None else {})
                if rx and rx != ["self"]:
                    props["rx"] = rx
        elif lang == "rust" and rtype == E.CALLS and node.type == "token_tree" and qual and qual != "?":
            segs = qual.split(".")  # inside a macro: `x.f()`, `x.field.f()`, `self.field.f()` read from the text
            fn = enc
            while fn is not None and fn["span"] not in rs_locals:
                fn = fn["encl"]
            rx = ["self"] if segs[0] == "self" else (rs_locals[fn["span"]].get(segs[0]) if fn is not None else None)
            for seg in segs[1:]:
                rx = ["field", rx, seg] if rx else None
            if rx and rx != ["self"]:
                props["rx"] = rx
        if tag == "class" and rtype == E.CALLS and lang in ("java", "cpp"):
            props["new"] = True  # `new Shape(..)`: the name is a type
        if rtype == E.CALLS and lang in ("java", "cpp", "c"):
            args = node.child_by_field_name("arguments")
            if args is not None:
                props["argc"] = len(call_args(args))
            rx = rx_by_call.get((node.start_byte, node.end_byte))
            if rx is not None:
                props["rx"] = rx
            ax = ax_by_call.get((node.start_byte, node.end_byte))
            if ax is not None:
                props["ax"] = ax
        if cls is not None:
            props["cls"] = cls["uid"]
        cands.append(["g", name, 0.0])
        add_ref(src, rtype, name, cands, line, props)

    # ---- imports
    text = data.decode("utf-8", "replace")
    ascii_only = len(text) == len(data)
    if fam == "js":
        dm = re.search(r"^export\s+default\s+(?:async\s+)?(?:function\*?\s+|class\s+)?([A-Za-z_$][\w$]*)\s*[;({\n]", text, re.M)
        if dm and dm.group(1) not in ("function", "class", "async", "new"):
            fprops["default_export"] = dm.group(1)
    imp = _IMPORTERS.get(fam)
    if imp is not None:
        inline_mods = [(d["start"], d["end"]) for d in defs if d["rec"].props.get("namespace")] if lang == "rust" else []
        for spec, names, ns, pos in imp(text):
            if inline_mods and spec.split("::", 1)[0] in ("super", "self"):
                # inside `mod tests { use super::*; }` the path starts one level below the file's module
                bpos = pos if ascii_only else len(text[:pos].encode("utf-8"))
                depth = sum(1 for a, b in inline_mods if a <= bpos < b)
                segs = spec.split("::")
                n = next((i for i, x in enumerate(segs) if x != "super"), len(segs))
                if depth and n:
                    segs = (["self"] if n <= depth else ["super"] * (n - depth)) + segs[n:]
                    spec = "::".join(segs)
            props = {"lang": lang}
            if names:
                props["names"] = names
            if ns:
                props["ns"] = ns
            add_ref(ctx.uid, E.IMPORTS, re.split(r"[/.:\\]+", spec.rstrip("/.*"))[-1] or spec,
                    [["spec", spec, 1.0]], text.count("\n", 0, pos) + 1, props)  # fmt: skip

    # ---- embedded SQL: string literals that *start* with a SQL statement.
    # Linear scan (keyword hits, bounded look-behind) - a backtracking regex over
    # whole files is quadratic on large vendored sources.
    hits = 0
    consumed = -1
    line_starts: list[int] | None = None
    for m in _SQL_START.finditer(text):
        p = m.start()
        if p < consumed:
            continue
        q = p - 1
        while q >= 0 and p - q <= 40 and text[q] in " \t\r\n(":
            q -= 1
        if q < 0 or text[q] not in "\"'`":
            continue
        quote = text[q]
        delim = quote * 3 if text[max(0, q - 2) : q + 1] == quote * 3 else quote
        end = text.find(delim, p, p + 6000)
        if end < 0:
            continue
        lit = text[p:end]
        consumed = end
        if not looks_like_sql(lit):
            continue
        if line_starts is None:
            line_starts = [0] + [mm.end() for mm in re.finditer("\n", text)]
        enc = enclosing(p if ascii_only else len(text[:p].encode("utf-8")))
        add_ref(enc["uid"] if enc else ctx.uid, "SQL", "sql", [], bisect.bisect_right(line_starts, p),
                {"sql": lit[:6000]})  # fmt: skip
        hits += 1
        if hits >= 200:
            break
    ex.refs.extend(refs.values())
    return ex
