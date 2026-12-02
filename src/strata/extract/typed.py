"""What the tags queries cannot say about C, C++ and Java.

Three things, all read from the syntax tree of one file:

* **function definitions in C and C++** - the name sits under any number of pointer and reference
  declarators and may be qualified (``Shape::area``, ``geo::Box<T>::take``), so they are found by
  walking the tree instead of by pattern. Each comes with its owning type, whether it is
  file-local (``static``, anonymous namespace), how many arguments it takes and what it returns.
* **prototypes and macros in C and C++** - which functions a header declares, which macros are
  another name for a function (``#define fits_open_file ffopen``) and which functions a macro's
  body calls.
* **the type of each call's receiver in C++ and Java** - locals, parameters and loop variables with
  their declared types, in scope order, so ``reader.next()`` is looked up in the reader's class and
  not by name alone.

A receiver is described by a small expression the resolver evaluates with whole-graph knowledge:

    ["T", name]            a value of the type called ``name``
    ["X"]                  a value whose type cannot be an indexed class (primitive, generic parameter)
    ["this"]               the enclosing object
    ["id", name]           a name that is not a local: a field of the enclosing class, or a type
    ["field", e, name]     field ``name`` of ``e``
    ["call", e, name, n]   what method ``name`` of ``e`` returns (``e`` None: an unqualified call)
"""
from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------- tags
# Grammar packs ship tag queries of different coverage from release to release (some drop every
# overload but the first, some have no calls for C), so Strata carries its own for these languages.

C_TAGS = """
(struct_specifier name: (type_identifier) @name body: (_)) @definition.class
(union_specifier name: (type_identifier) @name body: (_)) @definition.class
(enum_specifier name: (type_identifier) @name body: (_)) @definition.enum
(enumerator name: (identifier) @name) @definition.constant
(type_definition declarator: (type_identifier) @name) @definition.type
(type_definition declarator: (pointer_declarator declarator: (type_identifier) @name)) @definition.type
(type_definition declarator: (function_declarator declarator: (parenthesized_declarator
  (pointer_declarator declarator: (type_identifier) @name)))) @definition.type
(field_declaration declarator: [(field_identifier) @name
  (pointer_declarator declarator: (field_identifier) @name)
  (array_declarator declarator: (field_identifier) @name)]) @definition.field
(preproc_def name: (identifier) @name value: (_)) @definition.macro
(preproc_function_def name: (identifier) @name) @definition.macro
(translation_unit (declaration (storage_class_specifier) @_storage
  declarator: [(identifier) @ignore (init_declarator declarator: (identifier) @ignore)
               (array_declarator declarator: (identifier) @ignore)])
  (#eq? @_storage "extern"))
(translation_unit (declaration declarator: [
  (identifier) @name
  (pointer_declarator declarator: (identifier) @name)
  (array_declarator declarator: (identifier) @name)
  (init_declarator declarator: [(identifier) @name (pointer_declarator declarator: (identifier) @name)
                                (array_declarator declarator: (identifier) @name)])
  ]) @definition.variable)
(call_expression function: (identifier) @name) @reference.call
"""

CPP_TAGS = """
(class_specifier name: (type_identifier) @name body: (_)) @definition.class
(struct_specifier name: (type_identifier) @name body: (_)) @definition.class
(union_specifier name: (type_identifier) @name body: (_)) @definition.class
(enum_specifier name: (type_identifier) @name body: (_)) @definition.enum
(enumerator name: (identifier) @name) @definition.constant
(namespace_definition name: [(namespace_identifier) (nested_namespace_specifier)] @name) @definition.module
(type_definition declarator: (type_identifier) @name) @definition.type
(alias_declaration name: (type_identifier) @name) @definition.type
(preproc_def name: (identifier) @name value: (_)) @definition.macro
(preproc_function_def name: (identifier) @name) @definition.macro
(field_declaration declarator: (function_declarator declarator: (field_identifier) @name)
  default_value: (number_literal) @_zero (#eq? @_zero "0")) @definition.method
(field_declaration declarator: [(field_identifier) @name
  (pointer_declarator declarator: (field_identifier) @name)
  (reference_declarator (field_identifier) @name)
  (array_declarator declarator: (field_identifier) @name)]) @definition.field
([(translation_unit (declaration (storage_class_specifier) @_storage
     declarator: [(identifier) @ignore (init_declarator declarator: (identifier) @ignore)]))
  (declaration_list (declaration (storage_class_specifier) @_storage
     declarator: [(identifier) @ignore (init_declarator declarator: (identifier) @ignore)]))]
  (#eq? @_storage "extern"))
[(translation_unit (declaration declarator: [
    (identifier) @name (pointer_declarator declarator: (identifier) @name)
    (init_declarator declarator: [(identifier) @name (pointer_declarator declarator: (identifier) @name)])
  ]) @definition.variable)
 (declaration_list (declaration declarator: [
    (identifier) @name (pointer_declarator declarator: (identifier) @name)
    (init_declarator declarator: [(identifier) @name (pointer_declarator declarator: (identifier) @name)])
  ]) @definition.variable)]
(base_class_clause [(type_identifier) @name
  (qualified_identifier name: (type_identifier) @name)
  (template_type name: (type_identifier) @name)
  (qualified_identifier name: (template_type name: (type_identifier) @name))]) @reference.implementation
((call_expression function: [
    (identifier) @name
    (qualified_identifier name: [(identifier) @name
      (qualified_identifier name: (identifier) @name)
      (qualified_identifier name: (qualified_identifier name: (identifier) @name))
      (template_function name: (identifier) @name)])
    (field_expression field: (field_identifier) @name)
    (template_function name: (identifier) @name)
  ]) @reference.call
  (#not-any-of? @name "static_cast" "dynamic_cast" "const_cast" "reinterpret_cast"))
(new_expression type: [(type_identifier) @name (qualified_identifier name: (type_identifier) @name)
  (template_type name: (type_identifier) @name)]) @reference.class
"""

JAVA_TAGS = """
(package_declaration [(scoped_identifier) (identifier)] @name) @definition.module
(class_declaration name: (identifier) @name) @definition.class
(record_declaration name: (identifier) @name) @definition.class
(interface_declaration name: (identifier) @name) @definition.interface
(annotation_type_declaration name: (identifier) @name) @definition.interface
(annotation_type_element_declaration name: (identifier) @name) @definition.method
(enum_declaration name: (identifier) @name) @definition.enum
(enum_constant name: (identifier) @name) @definition.constant
(method_declaration name: (identifier) @name) @definition.method
(constructor_declaration name: (identifier) @name) @definition.constructor
(compact_constructor_declaration name: (identifier) @name) @definition.constructor
(constant_declaration declarator: (variable_declarator name: (identifier) @name)) @definition.constant
(field_declaration declarator: (variable_declarator name: (identifier) @name)) @definition.field
(superclass [(type_identifier) @name (generic_type (type_identifier) @name)
  (scoped_type_identifier (type_identifier) @name .)
  (generic_type (scoped_type_identifier (type_identifier) @name .))]) @reference.class
(super_interfaces (type_list [(type_identifier) @name (generic_type (type_identifier) @name)
  (scoped_type_identifier (type_identifier) @name .)
  (generic_type (scoped_type_identifier (type_identifier) @name .))])) @reference.implementation
(extends_interfaces (type_list [(type_identifier) @name (generic_type (type_identifier) @name)
  (scoped_type_identifier (type_identifier) @name .)
  (generic_type (scoped_type_identifier (type_identifier) @name .))])) @reference.implementation
(object_creation_expression type: [(type_identifier) @name (generic_type (type_identifier) @name)
  (scoped_type_identifier (type_identifier) @name .)
  (generic_type (scoped_type_identifier (type_identifier) @name .))]) @reference.class
(method_invocation name: (identifier) @name) @reference.call
"""

OWN_TAGS = {"c": C_TAGS, "cpp": CPP_TAGS, "java": JAVA_TAGS}

_C_KEYWORDS = frozenset("""if else for while do switch case return sizeof defined typeof alignof offsetof
static_cast dynamic_cast const_cast reinterpret_cast __attribute__ __declspec __builtin_expect assert""".split())
_SMART = frozenset({"unique_ptr", "shared_ptr", "weak_ptr", "optional", "reference_wrapper", "scoped_refptr",
                    "intrusive_ptr", "auto_ptr", "Optional"})  # fmt: skip
_WRAP_DECL = ("pointer_declarator", "reference_declarator", "parenthesized_declarator", "attributed_declarator")
_CALL_ID = re.compile(r"\b([A-Za-z_]\w*)\s*\(")


_COMMENTS = frozenset({"comment", "line_comment", "block_comment"})


def call_args(args) -> list:
    """The arguments of an argument list, without the comments tree-sitter keeps among them (`f(x /* why */)`)."""
    return [c for c in args.named_children if c.type not in _COMMENTS] if args is not None else []


def _txt(node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _inner_decl(node):
    """Declarator under any pointer/reference wrappers."""
    while node is not None and node.type in _WRAP_DECL:
        nxt = node.child_by_field_name("declarator")
        if nxt is None:
            named = [c for c in node.named_children if "declarator" in c.type or c.type in
                     ("identifier", "field_identifier", "qualified_identifier", "destructor_name",
                      "operator_name", "template_function", "type_identifier")]  # fmt: skip
            nxt = named[-1] if named else None
        node = nxt
    return node


def _split_scope(text: str) -> list[str]:
    """``geo::Box<T>::take`` -> ["geo", "Box", "take"] (template arguments dropped)."""
    out, cur, depth = [], [], 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "<" and "operator" not in "".join(cur):
            depth += 1
        elif ch == ">" and depth:
            depth -= 1
        elif depth == 0 and text.startswith("::", i):
            out.append("".join(cur).strip())
            cur = []
            i += 2
            continue
        elif depth == 0:
            cur.append(ch)
        i += 1
    out.append("".join(cur).strip())
    return [s for s in out if s]


def c_type_name(node, data: bytes, generics: frozenset | set = frozenset()) -> str | None:
    """Simple name of the class a C or C++ type denotes; None for primitives, ``auto`` and generics."""
    if node is None:
        return None
    t = node.type
    if t == "type_identifier":
        name = _txt(node, data)
        return None if name in generics else name
    if t in ("qualified_identifier", "scoped_type_identifier"):
        return c_type_name(node.child_by_field_name("name"), data, generics)
    if t == "template_type":
        nm = node.child_by_field_name("name")
        name = _txt(nm, data) if nm is not None else None
        if name in _SMART:
            args = node.child_by_field_name("arguments")
            first = args.named_children[0] if args is not None and args.named_children else None
            if first is not None and first.type == "type_descriptor":
                return c_type_name(first.child_by_field_name("type"), data, generics)
            return None
        return None if name in generics else name
    if t in ("struct_specifier", "class_specifier", "union_specifier", "enum_specifier"):
        return c_type_name(node.child_by_field_name("name"), data, generics)
    if t == "type_descriptor":
        return c_type_name(node.child_by_field_name("type"), data, generics)
    return None


def java_type_name(node, data: bytes, generics: frozenset | set = frozenset(), scoped: bool = False) -> str | None:
    """Simple name of a Java type; with ``scoped``, `Outer.Inner` stays dotted (`new TestDisplayContent.Builder()`
    is not any other class called Builder)."""
    if node is None:
        return None
    t = node.type
    if t == "type_identifier":
        name = _txt(node, data)
        return None if name in generics or name == "var" else name
    if t == "generic_type":
        return java_type_name(node.named_children[0], data, generics, scoped) if node.named_children else None
    if t == "scoped_type_identifier":
        ids = [c for c in node.named_children if c.type == "type_identifier"]
        if not ids:
            return None
        if scoped:
            parts = [_txt(c, data) for c in ids]
            # keep the outer class (`Outer.Inner`), drop a package prefix (`com.acme.Outer.Inner`)
            parts = [x for x in parts if x[:1].isupper()] or parts[-1:]
            return ".".join(parts[-2:])
        return _txt(ids[-1], data)
    if t == "annotated_type":
        return java_type_name(node.named_children[-1], data, generics, scoped) if node.named_children else None
    return None


def _params(plist) -> tuple[int, int]:
    """(fewest, most) arguments a parameter list accepts; most = -1 when variadic."""
    if plist is None:
        return 0, 0
    lo = hi = 0
    for p in plist.named_children:
        t = p.type
        if t in ("parameter_declaration", "formal_parameter", "receiver_parameter"):
            if t == "receiver_parameter":
                continue
            if t == "parameter_declaration" and len(p.named_children) == 1 and p.named_children[0].type == "primitive_type" \
                    and p.named_children[0].end_byte - p.named_children[0].start_byte == 4 and p.child_by_field_name("declarator") is None:
                continue  # f(void)
            lo += 1
            hi += 1
        elif t == "optional_parameter_declaration":
            hi += 1
        elif t in ("variadic_parameter_declaration", "spread_parameter", "variadic_parameter"):
            return lo, -1
    if any(c.type == "..." for c in plist.children):
        return lo, -1
    return lo, hi


# AUTOSAR compiler abstraction (Compiler.h): `FUNC(void, SWC_CODE) Swc_Run(void)` is not C a parser can
# read. Each macro is replaced by what it stands for, padded with spaces to the same length, so every
# byte offset and line number in the tree still points at the original text.
_AR_HINT = re.compile(rb"\b(?:FUNC|FUNC_P2VAR|FUNC_P2CONST|P2VAR|P2CONST|CONSTP2VAR|CONSTP2CONST)\s*\(\s*[\w ]+,\s*\w+")
_AR_ARG = rb"\s*([\w \t*]+?)\s*"
_AR_RULES = [
    (re.compile(rb"\b(?:P2VAR|CONSTP2VAR)\s*\(" + _AR_ARG + rb",[^(),]*,[^(),]*\)"), rb"%s*"),
    (re.compile(rb"\b(?:P2CONST|CONSTP2CONST)\s*\(" + _AR_ARG + rb",[^(),]*,[^(),]*\)"), rb"const %s*"),
    (re.compile(rb"\bFUNC_P2VAR\s*\(" + _AR_ARG + rb",[^(),]*,[^(),]*\)"), rb"%s*"),
    (re.compile(rb"\bFUNC_P2CONST\s*\(" + _AR_ARG + rb",[^(),]*,[^(),]*\)"), rb"const %s*"),
    (re.compile(rb"\bFUNC\s*\(" + _AR_ARG + rb",[^(),]*\)"), rb"%s"),
    (re.compile(rb"\bVAR\s*\(" + _AR_ARG + rb",\s*\w+\s*\)"), rb"%s"),
    (re.compile(rb"\bCONST\s*\(" + _AR_ARG + rb",\s*\w+\s*\)"), rb"const %s"),
    (re.compile(rb"\b(LOCAL_INLINE)\b"), rb"static"),
    (re.compile(rb"\b(STATIC)\b"), rb"static"),
    (re.compile(rb"\b(INLINE)\b"), rb"inline"),
]


def autosar_mask(data: bytes) -> bytes:
    """``data`` with AUTOSAR compiler-abstraction macros spelled out, byte for byte the same length."""
    if not _AR_HINT.search(data):
        return data

    def sub(rule: bytes):
        def rep(m: re.Match) -> bytes:
            out = rule if b"%s" not in rule else rule % m.group(1)
            n = m.end() - m.start()
            if len(out) > n or b"\n" in m.group(0):
                return m.group(0)
            return out + b" " * (n - len(out))
        return rep

    for rx, rule in _AR_RULES:
        data = rx.sub(sub(rule), data)
    return data


class _Span:
    """Stands in for a syntax node when a definition had to be pieced together from two nodes."""

    type = "function_definition"

    def __init__(self, head, body) -> None:
        self.start_byte, self.end_byte = head.start_byte, body.end_byte
        self.start_point, self.end_point = head.start_point, body.end_point
        self.parent, self.prev_sibling = head.parent, head.prev_sibling
        self.children = head.children
        self._body = body

    def child_by_field_name(self, name: str):
        return self._body if name == "body" else None


def c_functions(root, data: bytes, lang: str, ts, language) -> tuple[list[dict], dict[str, Any], set[str]]:
    """Function definitions, file-level facts and generic parameter names of a C or C++ file.

    Returns (defs, fprops, generics); each def is {node, name_node, name, owner, tag, props}.
    """
    q = _query(lang, ts, language)
    caps = ts.QueryCursor(q).captures(root)
    generics = {_txt(n, data) for n in caps.get("tp", ())}
    defs: list[dict] = []
    for fd in caps.get("fn", ()):
        d = _inner_decl(fd.child_by_field_name("declarator"))
        if d is None or d.type != "function_declarator":
            continue
        nm = d.child_by_field_name("declarator")
        if nm is None or nm.type not in ("identifier", "field_identifier", "qualified_identifier", "destructor_name",
                                         "operator_name", "template_function"):  # fmt: skip
            continue
        segs = _split_scope(_txt(nm, data))
        if not segs or len(segs[-1]) > 120:
            continue
        name, owner = segs[-1], (segs[-2] if len(segs) > 1 else None)
        if nm.type == "template_function":
            name = name.split("<", 1)[0].strip()
        in_class = None
        internal = False
        p = fd.parent
        hops = 0
        while p is not None and hops < 40:
            if p.type == "field_declaration_list" and in_class is None:
                cn = p.parent.child_by_field_name("name") if p.parent is not None else None
                in_class = _txt(cn, data) if cn is not None else ""
            elif p.type == "namespace_definition" and p.child_by_field_name("name") is None:
                internal = True  # anonymous namespace: visible in this file only
            elif p.type in ("compound_statement", "function_definition"):
                in_class = in_class or ""  # a local class: its methods stay where they are
            p = p.parent
            hops += 1
        props: dict[str, Any] = {}
        if in_class is not None:
            owner = None
            tag = "constructor" if in_class and name == in_class else "method"
        elif owner:
            tag = "constructor" if name == owner else "method"
        else:
            tag = "function"
        if internal or any(c.type == "storage_class_specifier" and _txt(c, data) == "static" for c in fd.children):
            if in_class is None and not owner:
                props["static"] = True
        lo, hi = _params(d.child_by_field_name("parameters"))
        props["np"] = [lo, hi]
        if lang == "cpp" and hi != 0:
            props["pt"] = param_types(d.child_by_field_name("parameters"), data, lang, generics)
        ret = c_type_name(fd.child_by_field_name("type"), data, generics)
        if ret:
            props["ret"] = ret
        defs.append({"node": fd, "name_node": nm, "name": name, "owner": owner, "tag": tag, "props": props})
    # Old-style definitions (`int f(a, b) int a; char *b; { .. }`) that the grammar could not put
    # together: the declarator is followed, after its parameter declarations, by a body.
    taken = {d["node"].start_byte for d in defs}
    for nm in caps.get("kr", ()):
        plist = nm.next_named_sibling
        if plist is None or not plist.named_children or not all(
                c.type == "identifier" or (c.type == "parameter_declaration" and len(c.named_children) == 1
                                           and c.named_children[0].type == "type_identifier")
                for c in plist.named_children):  # fmt: skip
            continue  # (a, b, c): names only, their types follow
        head = nm.parent
        while head.parent is not None and head.parent.type in (
                "pointer_declarator", "parenthesized_declarator", "init_declarator", "declaration", "ERROR"):
            head = head.parent
        if head.parent is None or head.parent.type == "function_definition" or head.type == "function_declarator":
            continue
        body, hops = head.next_named_sibling, 0
        while body is not None and hops < 60 and body.type in ("declaration", "comment", "expression_statement", "ERROR"):
            body, hops = body.next_named_sibling, hops + 1
        if body is None or body.type != "compound_statement" or head.start_byte in taken:
            continue
        taken.add(head.start_byte)
        props = {"np": [0, -1]}
        if any(c.type == "storage_class_specifier" and _txt(c, data) == "static" for c in head.children):
            props["static"] = True
        defs.append({"node": _Span(head, body), "name_node": nm, "name": _txt(nm, data), "owner": None,
                     "tag": "function", "props": props})  # fmt: skip
    decls: set[str] = set()
    for n in caps.get("proto", ()):
        p = n.parent
        hops, local = 0, False
        while p is not None and hops < 12:
            if p.type in ("compound_statement", "field_declaration_list", "function_definition"):
                local = True
                break
            p = p.parent
            hops += 1
        if not local:
            decls.add(_txt(n, data))
    fprops: dict[str, Any] = {}
    if decls:
        fprops["decls"] = sorted(decls)[:4000]
    macros: dict[str, dict] = {}
    for m in caps.get("macro", ()):
        nm = m.child_by_field_name("name")
        val = m.child_by_field_name("value")
        if nm is None or val is None:
            continue
        body = re.sub(r"\\\r?\n", " ", _txt(val, data))
        body = re.sub(r"/\*.*?\*/|//[^\n]*", " ", body, flags=re.S).strip()
        info: dict[str, Any] = {}
        if m.type == "preproc_def":
            if re.fullmatch(r"[A-Za-z_]\w*", body):
                info["alias"] = body
            elif not re.fullmatch(r"[\w\s.+\-*/()<>|&~^,xXuUlLfF\"']*", body) or "(" in body:
                pass
            else:
                continue
        params = set()
        pl = m.child_by_field_name("parameters")
        if pl is not None:
            params = {_txt(c, data) for c in pl.named_children}
        if "alias" not in info:
            body = re.sub(r'"(?:\\.|[^"\\])*"', '""', body)
            called = [c for c in dict.fromkeys(_CALL_ID.findall(body))
                      if c not in params and c not in _C_KEYWORDS and c != _txt(nm, data)]  # fmt: skip
            if called:
                info["mx"] = called[:12]
        if info:
            macros[_txt(nm, data)] = info
    if macros:
        fprops["macros"] = macros
    return defs, fprops, generics


_QUERIES: dict[str, Any] = {}


def _query(lang: str, ts, language):
    q = _QUERIES.get(lang)
    if q is None:
        src = """
        (function_definition) @fn
        (declaration declarator: [(function_declarator declarator: (identifier) @proto)
          (pointer_declarator declarator: (function_declarator declarator: (identifier) @proto))
          (pointer_declarator declarator: (pointer_declarator declarator: (function_declarator declarator: (identifier) @proto)))])
        (preproc_def) @macro
        (preproc_function_def) @macro
        """
        if lang == "c":
            src += "(function_declarator . (identifier) @kr . (parameter_list))\n"
        if lang == "cpp":
            src += "(type_parameter_declaration (type_identifier) @tp)\n" \
                   "(optional_type_parameter_declaration name: (type_identifier) @tp)\n"
        q = _QUERIES[lang] = ts.Query(language, src)
    return q


# ------------------------------------------------------------ receiver types
class _Scopes:
    def __init__(self) -> None:
        self.stack: list[dict[str, list | None]] = [{}]

    def push(self) -> None:
        self.stack.append({})

    def pop(self) -> None:
        self.stack.pop()

    def bind(self, name: str, expr: list | None) -> None:
        self.stack[-1][name] = expr if expr is not None else ["X"]

    def get(self, name: str) -> list | None:
        for s in reversed(self.stack):
            if name in s:
                return s[name]
        return None


_CPP_SCOPES = frozenset({"function_definition", "lambda_expression", "compound_statement", "for_statement",
                         "for_range_loop", "catch_clause", "if_statement", "while_statement", "switch_statement"})  # fmt: skip
_JAVA_SCOPES = frozenset({"method_declaration", "constructor_declaration", "compact_constructor_declaration",
                          "lambda_expression", "block", "for_statement", "enhanced_for_statement", "catch_clause",
                          "try_with_resources_statement", "switch_rule", "switch_block_statement_group",
                          "static_initializer"})  # fmt: skip


_JAVA_LIT = {"string_literal": "String", "text_block": "String", "decimal_integer_literal": "int",
             "hex_integer_literal": "int", "octal_integer_literal": "int", "binary_integer_literal": "int",
             "decimal_floating_point_literal": "double", "hex_floating_point_literal": "double",
             "true": "boolean", "false": "boolean", "character_literal": "char", "null_literal": "null",
             "class_literal": "Class", "lambda_expression": "fn", "method_reference": "fn"}  # fmt: skip
_CPP_LIT = {"string_literal": "char*", "raw_string_literal": "char*", "number_literal": "num", "true": "bool",
            "false": "bool", "char_literal": "char", "null": "null", "nullptr": "null",
            "lambda_expression": "fn"}  # fmt: skip


def param_types(plist, data: bytes, lang: str, generics: set[str] | frozenset = frozenset()) -> list[str]:
    """Simple type name of each parameter ("?" where any argument could fit), for choosing overloads."""
    out: list[str] = []
    if plist is None:
        return out
    for p in plist.named_children:
        if p.type not in ("formal_parameter", "parameter_declaration", "optional_parameter_declaration", "spread_parameter"):
            continue
        ty = p.child_by_field_name("type")
        if p.type == "spread_parameter" or ty is None:
            out.append("?")
            continue
        if lang == "java":
            if ty.type == "array_type" or p.child_by_field_name("dimensions") is not None:
                out.append("[]")
            elif ty.type in ("integral_type", "floating_point_type", "boolean_type"):
                out.append(_txt(ty, data))
            else:
                out.append(java_type_name(ty, data, generics) or "?")
        else:
            if ty.type in ("primitive_type", "sized_type_specifier"):
                d = p.child_by_field_name("declarator")
                out.append("char*" if d is not None and d.type == "pointer_declarator" and "char" in _txt(ty, data) else "num")
            else:
                out.append(c_type_name(ty, data, generics) or "?")
    return out[:8]


def param_type_args(plist, data: bytes, generics: set[str] | frozenset = frozenset()) -> list[list[str]] | None:
    """Java: the type arguments of each parameter's type (`Consumer<Foo>` -> ["Foo"]), so a lambda passed there
    knows the type of its own parameters. None when no parameter is generic."""
    out: list[list[str]] = []
    if plist is None:
        return None
    for p in plist.named_children:
        if p.type not in ("formal_parameter", "spread_parameter"):
            continue
        ty = p.child_by_field_name("type")
        while ty is not None and ty.type == "annotated_type" and ty.named_children:
            ty = ty.named_children[-1]
        args: list[str] = []
        if ty is not None and ty.type == "generic_type":
            ta = next((c for c in ty.named_children if c.type == "type_arguments"), None)
            for a in (ta.named_children if ta is not None else []):
                if a.type == "wildcard":  # `? super Foo`, `? extends Foo`
                    a = a.named_children[-1] if a.named_children else None
                args.append(java_type_name(a, data, generics) or "?")
        out.append(args)
    return out[:8] if any(out) else None


_MOCK_PASS = frozenset({"verify", "when"})
_MOCK_DO = frozenset({"doReturn", "doNothing", "doAnswer", "doThrow", "doCallRealMethod"})


def _type_args(ty, data: bytes, generics) -> tuple[str | None, list[str]]:
    """(simple name, type arguments) of a declared Java type: `Consumer<WindowState>` -> ("Consumer", ["WindowState"])."""
    while ty is not None and ty.type == "annotated_type" and ty.named_children:
        ty = ty.named_children[-1]
    name = java_type_name(ty, data, generics)
    args: list[str] = []
    if ty is not None and ty.type == "generic_type":
        ta = next((c for c in ty.named_children if c.type == "type_arguments"), None)
        for a in (ta.named_children if ta is not None else []):
            if a.type == "wildcard":
                a = a.named_children[-1] if a.named_children else None
            args.append(java_type_name(a, data, generics) or "?")
    return name, args


def typed_calls(root, data: bytes, lang: str, generics: set[str]) -> tuple[dict, dict]:
    """(receiver expression, argument expressions) of every call in a C++ or Java file, by call span."""
    out: dict[tuple[int, int], list] = {}
    args_out: dict[tuple[int, int], list] = {}
    sc = _Scopes()
    java = lang == "java"
    scopes = _JAVA_SCOPES if java else _CPP_SCOPES
    tname = java_type_name if java else c_type_name

    def T(node) -> list | None:
        n = tname(node, data, generics, True) if java else tname(node, data, generics)
        return ["T", n] if n else None

    def nargs(args) -> int:
        return len(call_args(args))

    def expr(n, depth: int = 0) -> list | None:
        if n is None or depth > 8:
            return None
        t = n.type
        if t == "identifier":
            name = _txt(n, data)
            hit = sc.get(name)
            return hit if hit is not None else ["id", name]
        if t == "this":
            return ["this"]
        if t in ("parenthesized_expression", "pointer_expression", "reference_expression", "unary_expression",
                 "await_expression"):  # fmt: skip
            inner = n.child_by_field_name("argument") or (n.named_children[-1] if n.named_children else None)
            return expr(inner, depth + 1)
        if t in ("field_access", "field_expression"):
            obj = n.child_by_field_name("object") or n.child_by_field_name("argument")
            f = n.child_by_field_name("field")
            if obj is None or f is None:
                return None
            if obj.type == "super":
                return None
            base = expr(obj, depth + 1)
            return ["field", base, _txt(f, data)] if base else None
        if t == "method_invocation":
            obj = n.child_by_field_name("object")
            nm = n.child_by_field_name("name")
            if nm is None or (obj is not None and obj.type == "super"):
                return None
            mname = _txt(nm, data)
            if java and mname in _MOCK_PASS:
                # Mockito: `verify(x).m()`, `doReturn(v).when(x).m()`, `inOrder.verify(x).m()` call m on x itself
                head = obj
                while head is not None and head.type == "method_invocation" and head.child_by_field_name("object") is not None:
                    head = head.child_by_field_name("object")
                hn = head.child_by_field_name("name") if head is not None and head.type == "method_invocation" else None
                if mname == "verify" or (hn is not None and _txt(hn, data) in _MOCK_DO):
                    first = call_args(n.child_by_field_name("arguments"))
                    if first:
                        return expr(first[0], depth + 1)
            if java and obj is None and mname in ("mock", "spy"):  # `mock(Foo.class)`, `spy(foo)`
                first = call_args(n.child_by_field_name("arguments"))
                if first and first[0].type == "class_literal" and first[0].named_children:
                    return T(first[0].named_children[0])
                if first and mname == "spy":
                    return expr(first[0], depth + 1)
            base = expr(obj, depth + 1) if obj is not None else None
            if obj is not None and base is None:
                return None
            return ["call", base, _txt(nm, data), nargs(n.child_by_field_name("arguments"))]
        if t == "call_expression":
            fn = n.child_by_field_name("function")
            argc = nargs(n.child_by_field_name("arguments"))
            if fn is None:
                return None
            if fn.type == "field_expression":
                base = expr(fn.child_by_field_name("argument"), depth + 1)
                f = fn.child_by_field_name("field")
                return ["call", base, _txt(f, data), argc] if base and f is not None else None
            if fn.type == "identifier":
                return ["call", None, _txt(fn, data), argc]
            if fn.type == "template_function":
                nm = fn.child_by_field_name("name")
                name = _txt(nm, data) if nm is not None else ""
                if name in ("static_cast", "dynamic_cast", "const_cast", "reinterpret_cast", "make_unique", "make_shared"):
                    args = fn.child_by_field_name("arguments")
                    first = args.named_children[0] if args is not None and args.named_children else None
                    return T(first)
                return ["call", None, name, argc] if name else None
            if fn.type == "qualified_identifier":
                nm = fn.child_by_field_name("name")
                if nm is not None and nm.type == "template_function":
                    inner = nm.child_by_field_name("name")
                    if inner is not None and _txt(inner, data) in ("make_unique", "make_shared"):
                        args = nm.child_by_field_name("arguments")
                        first = args.named_children[0] if args is not None and args.named_children else None
                        return T(first)
            return None
        if t in ("object_creation_expression", "new_expression"):
            return T(n.child_by_field_name("type"))
        if t == "cast_expression":
            return T(n.child_by_field_name("type"))
        if t in ("ternary_expression", "conditional_expression"):
            return expr(n.child_by_field_name("consequence"), depth + 1) or expr(n.child_by_field_name("alternative"), depth + 1)
        if t == "assignment_expression":
            return expr(n.child_by_field_name("right"), depth + 1)
        return None

    def declared(type_node, value=None) -> list | None:
        """Type of a declaration: its written type, else what its initialiser says (`var`, `auto`)."""
        e = T(type_node)
        if e is not None:
            return e
        if type_node is not None and (type_node.type == "placeholder_type_specifier" or _txt(type_node, data) == "var") \
                and value is not None:
            return expr(value)
        return None  # primitive, generic parameter, array: nothing an indexed class could answer

    def bind_decl(n) -> None:
        t = n.type
        if java:
            if t in ("formal_parameter", "catch_formal_parameter", "spread_parameter", "resource", "enhanced_for_statement"):
                ty = n.child_by_field_name("type")
                if t == "catch_formal_parameter":
                    ct = next((c for c in n.named_children if c.type == "catch_type"), None)
                    ty = ct.named_children[0] if ct is not None and len(ct.named_children) == 1 else None
                if t == "spread_parameter":
                    vd = next((c for c in n.named_children if c.type == "variable_declarator"), None)
                    nm = vd.child_by_field_name("name") if vd is not None else None
                    if nm is not None:
                        sc.bind(_txt(nm, data), None)  # T... is an array
                    return
                nm = n.child_by_field_name("name")
                if nm is not None and nm.type == "identifier":
                    dims = n.child_by_field_name("dimensions")
                    val = n.child_by_field_name("value") if t == "resource" else None
                    is_arr = dims is not None or (ty is not None and ty.type == "array_type")
                    sc.bind(_txt(nm, data), None if is_arr or t == "enhanced_for_statement" and ty is None
                            else declared(ty, val))  # fmt: skip
            elif t == "local_variable_declaration":
                ty = n.child_by_field_name("type")
                for d in n.named_children:
                    if d.type == "variable_declarator":
                        nm = d.child_by_field_name("name")
                        if nm is not None and nm.type == "identifier":
                            arr = d.child_by_field_name("dimensions") is not None or (ty is not None and ty.type == "array_type")
                            sc.bind(_txt(nm, data), None if arr else declared(ty, d.child_by_field_name("value")))
            elif t in ("instanceof_expression", "type_pattern", "record_pattern_component"):
                nm = n.child_by_field_name("name")
                ty = n.child_by_field_name("right") if t == "instanceof_expression" else None
                if t != "instanceof_expression":
                    kids = n.named_children
                    ty = kids[0] if len(kids) >= 2 else None
                    nm = kids[-1] if len(kids) >= 2 and kids[-1].type == "identifier" else None
                if nm is not None and nm.type == "identifier":
                    sc.bind(_txt(nm, data), T(ty))
            elif t == "lambda_expression":
                ps = n.child_by_field_name("parameters")
                names = []
                if ps is not None:
                    if ps.type == "identifier":
                        names = [ps]
                    elif ps.type == "inferred_parameters":
                        names = [c for c in ps.named_children if c.type == "identifier"]
                # `robot.applyOnActivity(a -> a.rotate())`: `a` has the type the called method's parameter gives it
                call, idx = None, -1
                al = n.parent
                if al is not None and al.type == "argument_list" and al.parent is not None and al.parent.type == "method_invocation":
                    idx = next((i for i, c in enumerate(call_args(al)) if (c.start_byte, c.end_byte) == (n.start_byte, n.end_byte)), -1)
                    call = expr(al.parent) if idx >= 0 else None
                decl_t = None  # `ToBooleanFunction<WindowState> f = w -> w.isVisible();` (a field or a local)
                if call is None and al is not None and al.type == "variable_declarator" and al.parent is not None \
                        and al.parent.type in ("field_declaration", "local_variable_declaration", "constant_declaration"):
                    fi, targs = _type_args(al.parent.child_by_field_name("type"), data, generics)
                    if fi:
                        decl_t = (fi, targs)
                for i, nm in enumerate(names):
                    if call is not None:
                        sc.bind(_txt(nm, data), ["lp", call, idx, i])
                    elif decl_t is not None:
                        sc.bind(_txt(nm, data), ["lt", decl_t[0], decl_t[1], i])
                    else:
                        sc.bind(_txt(nm, data), None)
        else:
            if t in ("parameter_declaration", "optional_parameter_declaration"):
                p, hops = n.parent, 0  # a prototype's parameter names are not in scope anywhere
                while p is not None and hops < 8 and p.type not in (
                        "function_definition", "lambda_expression", "catch_clause", "declaration",
                        "field_declaration", "type_definition", "template_declaration", "alias_declaration"):  # fmt: skip
                    p, hops = p.parent, hops + 1
                if p is None or p.type not in ("function_definition", "lambda_expression", "catch_clause"):
                    return
                d = _inner_decl(n.child_by_field_name("declarator"))
                if d is not None and d.type == "identifier":
                    sc.bind(_txt(d, data), T(n.child_by_field_name("type")))
            elif t == "declaration":
                ty = n.child_by_field_name("type")
                for i, c in enumerate(n.children):
                    if n.field_name_for_child(i) != "declarator":
                        continue
                    val = None
                    if c.type == "init_declarator":
                        val = c.child_by_field_name("value")
                        c = c.child_by_field_name("declarator")
                    arr = False
                    while c is not None and c.type == "array_declarator":
                        c, arr = c.child_by_field_name("declarator"), True
                    d = _inner_decl(c)
                    if d is not None and d.type == "identifier":
                        sc.bind(_txt(d, data), None if arr else declared(ty, val))
            elif t == "for_range_loop":
                d = _inner_decl(n.child_by_field_name("declarator"))
                if d is not None and d.type == "identifier":
                    sc.bind(_txt(d, data), T(n.child_by_field_name("type")))

    lits = _JAVA_LIT if java else _CPP_LIT

    def arg_types(args) -> list | None:
        """What is known about each argument - enough to tell `f(String)` from `f(Reader)`."""
        al = call_args(args)
        if not al:
            return None
        res: list = []
        for a in al[:8]:  # (parameter types are kept for the first 8 parameters: enough to tell overloads apart)
            lit = lits.get(a.type)
            e = ["L", lit] if lit else expr(a)
            if e is not None and e[0] == "id" and not java:
                e = None  # in C++ a bare name is as likely a constant or an enumerator
            res.append(e)
        return res if any(r is not None for r in res) else None

    binders = ({"formal_parameter", "catch_formal_parameter", "spread_parameter", "resource", "enhanced_for_statement",
                "local_variable_declaration", "instanceof_expression", "type_pattern", "lambda_expression"}
               if java else {"parameter_declaration", "optional_parameter_declaration", "declaration", "for_range_loop"})  # fmt: skip
    call_t = "method_invocation" if java else "call_expression"

    # iterative pre-order walk with scope exit markers (deep expression chains overflow recursion)
    stack: list[Any] = [root]
    while stack:
        n = stack.pop()
        if n is None:
            sc.pop()
            continue
        t = n.type
        if t in scopes:
            sc.push()
            stack.append(None)
        if t in binders:
            bind_decl(n)
        if t == call_t:
            if java:
                obj = n.child_by_field_name("object")
                e = None
                if obj is not None and obj.type != "super":
                    e = expr(obj) or ["X"]  # a literal, an array element, a lambda: nothing to look up by name
            else:
                fn = n.child_by_field_name("function")
                e = expr(fn.child_by_field_name("argument")) if fn is not None and fn.type == "field_expression" else None
            if e is not None:
                out[(n.start_byte, n.end_byte)] = e
            ax = arg_types(n.child_by_field_name("arguments"))
            if ax:
                args_out[(n.start_byte, n.end_byte)] = ax
        kids = n.children
        for i in range(len(kids) - 1, -1, -1):
            if kids[i].is_named:
                stack.append(kids[i])
    return out, args_out


def java_generics(root, data: bytes, ts, language) -> set[str]:
    q = _QUERIES.get("java:tp")
    if q is None:
        q = _QUERIES["java:tp"] = ts.Query(language, "(type_parameter (type_identifier) @tp)")
    return {_txt(n, data) for n in ts.QueryCursor(q).captures(root).get("tp", ())}
