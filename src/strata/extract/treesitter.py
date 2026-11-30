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
from functools import lru_cache
from typing import Any

from ..model import E, Extraction, K, RefRec
from ..textutil import clip
from .base import FileCtx, looks_like_sql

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


@lru_cache(maxsize=None)
def _load(lang: str):
    import tree_sitter as ts
    import tree_sitter_language_pack as pack

    language = pack.get_language(lang)
    parser = pack.get_parser(lang)
    q = pack.get_tags_query(lang)
    if lang in ("typescript", "tsx") and (not q or "function_declaration" not in q):
        q = _TS_FALLBACK_TAGS  # older grammar packs ship only the TS-specific additions
    query = None
    if q:
        try:
            query = ts.Query(language, q)
        except Exception:
            query = ts.Query(language, _TS_FALLBACK_TAGS) if lang in ("typescript", "tsx") else None
    return parser, query, ts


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


def _rust_imports(text: str):
    for m in re.finditer(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);", text, re.M):
        expr = " ".join(m.group(1).split())
        bm = re.match(r"(.*)::\s*\{(.*)\}$", expr)
        items = [(bm.group(1).strip(), x.strip()) for x in bm.group(2).split(",") if x.strip()] if bm else [(None, expr)]
        for prefix, item in items:
            if "{" in item:
                continue
            am = re.match(r"(.+?)\s+as\s+(\w+)$", item)
            path, alias = (am.group(1), am.group(2)) if am else (item, None)
            path = path.replace(" ", "")
            full = f"{prefix}::{path}" if prefix else path
            last = full.rsplit("::", 1)[-1]
            if last in ("*", "self"):
                yield full.rsplit("::", 1)[0], {}, None, m.start()
            else:
                yield full, {alias or last: last}, None, m.start()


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


def extract(ctx: FileCtx) -> Extraction:
    lang = EXT_LANG.get(ctx.ext, "")
    fam = FAMILY.get(lang, lang)
    ex = Extraction(extractor=f"treesitter:{lang}")
    data = ctx.read_bytes()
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
        parser, query, ts = _load(lang)
    except Exception as exc:  # grammar unavailable (e.g. offline first use)
        ex.error = f"grammar unavailable: {exc}"
        fnode.body = clip(data.decode("utf-8", "replace"), 4000)
        return ex
    if query is None:
        return ex
    tree = parser.parse(data)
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
        name = data[nn.start_byte : nn.end_byte].decode("utf-8", "replace")
        if not name or len(name) > 200:
            continue
        kind = _DEF_KIND.get(tag)
        if kind is None:
            continue
        one_line = node.start_point.row == node.end_point.row
        if tag == "module":
            if one_line or lang in ("go", "java", "kotlin"):
                fprops.setdefault("package", name)
                continue
        while stack and stack[-1]["end"] <= span[0]:
            stack.pop()
        parent = next((d for d in reversed(stack) if d["kind"] in _CONTAINERS and d["end"] >= span[1]), None)
        encl = stack[-1] if stack and stack[-1]["end"] >= span[1] else None
        owner_name = None
        if parent is None and kind in (K.METHOD, K.FUNCTION):
            owner_name = _owner_type(node, data, lang)
            if owner_name:
                kind = K.METHOD
        if parent is not None and parent["kind"] in _TYPELIKE and kind == K.FUNCTION:
            kind = K.METHOD
        if parent is not None and parent["kind"] in (K.FUNCTION, K.METHOD) and kind in (K.VARIABLE, K.CONSTANT, K.FIELD):
            continue  # locals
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
             "parent": parent, "encl": encl, "name": name, "members": []}  # fmt: skip
        if parent is not None:
            ex.edge(parent["uid"], uid, E.CONTAINS)
            parent["members"].append(d)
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

    starts = [d["start"] for d in defs]
    top_by_name: dict[str, dict] = {}
    for d in defs:
        if d["parent"] is None:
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
        if (nn.start_byte, nn.end_byte) in def_name_spans or (nn.start_byte, nn.end_byte) in ignored:
            continue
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
        if tag == "call" or tag in ("send", "macro"):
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
        if rtype == E.CALLS:
            pre = data[max(node.start_byte, nn.start_byte - 160) : nn.start_byte].decode("utf-8", "replace")
            qm = _QUAL.search(pre)
            if qm:
                qual = re.sub(r"\s*(?:\?\.|::|->)\s*|\s*\.\s*", ".", qm.group(1))
            elif re.search(r"(?:\?\.|\.|::|->)\s*$", pre):
                qual = "?"  # called on an expression (`a.b().c()`): receiver unknown, never unqualified
        cands: list[list[Any]] = []
        cls = enclosing_class(enc)
        if qual is None or qual in _SELF_WORDS:
            hit = None
            if cls is not None:
                hit = next((m for m in cls["members"] if m["name"] == name), None)
            if hit is None and qual is None:
                hit = top_by_name.get(name)
            is_macro_call = "macro" in node.type
            if hit is not None and is_macro_call and not hit["rec"].props.get("macro"):
                hit = None
            if hit is not None and not (rtype != E.CALLS and hit is enc):
                cands.append(["u", hit["uid"], 0.95 if qual else 0.9])
        props = {"lang": lang}
        if rtype == E.CALLS and "macro" in node.type:
            props["macro_call"] = True
        if qual:
            props["qual"] = qual
        if cls is not None:
            props["cls"] = cls["uid"]
        cands.append(["g", name, 0.0])
        add_ref(src, rtype, name, cands, line, props)

    # ---- imports
    text = data.decode("utf-8", "replace")
    imp = _IMPORTERS.get(fam)
    if imp is not None:
        for spec, names, ns, pos in imp(text):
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
    ascii_only = len(text) == len(data)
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
