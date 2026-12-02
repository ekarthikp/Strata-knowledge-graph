"""AUTOSAR XML (``.arxml``): software components, ports, interfaces, runnables, connectors,
ECU configuration - and the references that tie them to each other and to C code.

Every element with a ``SHORT-NAME`` is addressable by its path (``/Components/SpeedSensor/Run10ms``)
and becomes a node; every ``*-REF`` is a reference by path, resolved across all indexed ARXML
files because one package is routinely split over several. What a reference means decides the edge:

    port            PROVIDES / REQUIRES   interface
    prototype       INSTANTIATES          component type          (a composition's parts)
    prototype       USES_TYPE             data type
    event           CALLS                 runnable                (what triggers it)
    runnable        READS / WRITES        data element            (through a port)
    runnable        CALLS                 client-server operation
    runnable        IMPLEMENTS            operation               (operation-invoked event)
    port            CONNECTS              port                    (assembly and delegation connectors)
    runnable        CALLS                 C function              (its SYMBOL)
    data element    REFERENCES            system signal           (sender-receiver-to-signal mapping)
    anything else   REFERENCES            what it points at

Three things a model reader has to get right, each learned the hard way by the tools that load
ARXML into objects: an element may be *split* over several files (each part is a node, and the parts
are tied with SAME_AS); a reference may be *relative* to a reference base of its package; and a
reference may point outside the indexed files (it is kept, as an external node carrying the path).

The file is read as a stream (ECU extracts run to hundreds of megabytes), with line numbers.
"""
from __future__ import annotations

import re
from typing import Any
from xml.parsers import expat

from ..model import E, Extraction, K, RefRec
from ..textutil import clip
from .base import FileCtx

MAX_BYTES = 600_000_000
_COMPONENT = ("-SW-COMPONENT-TYPE",)
_KIND = {
    "P-PORT-PROTOTYPE": K.PORT, "R-PORT-PROTOTYPE": K.PORT, "PR-PORT-PROTOTYPE": K.PORT,
    "CLIENT-SERVER-OPERATION": K.METHOD, "RUNNABLE-ENTITY": K.FUNCTION,
    "VARIABLE-DATA-PROTOTYPE": K.FIELD, "PARAMETER-DATA-PROTOTYPE": K.FIELD, "ARGUMENT-DATA-PROTOTYPE": K.FIELD,
    "MODE-DECLARATION-GROUP-PROTOTYPE": K.FIELD, "TRIGGER": K.FIELD,
    "IMPLEMENTATION-DATA-TYPE": K.TYPE, "SW-BASE-TYPE": K.TYPE, "COMPU-METHOD": K.TYPE, "DATA-CONSTR": K.TYPE,
    "UNIT": K.TYPE, "MODE-DECLARATION-GROUP": K.TYPE, "ECUC-MODULE-CONFIGURATION-VALUES": K.COMPONENT,
}  # fmt: skip
# identifiable, but only a detail of the runnable or event they sit in: their references belong to it
_INLINE = frozenset({
    "VARIABLE-ACCESS", "SYNCHRONOUS-SERVER-CALL-POINT", "ASYNCHRONOUS-SERVER-CALL-POINT", "MODE-SWITCH-POINT",
    "MODE-ACCESS-POINT", "PARAMETER-ACCESS", "EXTERNAL-TRIGGERING-POINT", "INTERNAL-TRIGGERING-POINT",
    "WAIT-POINT", "ASYNCHRONOUS-SERVER-CALL-RESULT-POINT", "ROLE-BASED-DATA-ASSIGNMENT", "PORT-API-OPTION",
    "IMPLEMENTATION-DATA-TYPE-ELEMENT", "APPLICATION-RECORD-ELEMENT", "COMPU-SCALE",
})  # fmt: skip
_WRITE_CTX = frozenset({"DATA-SEND-POINTS", "DATA-WRITE-ACCESSS", "MODE-SWITCH-POINTS", "WRITTEN-LOCAL-VARIABLES",
                        "EXTERNAL-TRIGGERING-POINTS"})  # fmt: skip
_READ_CTX = frozenset({"DATA-RECEIVE-POINT-BY-ARGUMENTS", "DATA-RECEIVE-POINT-BY-VALUES", "DATA-READ-ACCESSS",
                       "PARAMETER-ACCESSS", "MODE-ACCESS-POINTS", "READ-LOCAL-VARIABLES"})  # fmt: skip
_TYPE_REFS = frozenset({"IMPLEMENTATION-DATA-TYPE-REF", "BASE-TYPE-REF", "COMPU-METHOD-REF", "DATA-CONSTR-REF",
                        "UNIT-REF", "SW-DATA-DEF-PROPS-REF", "APPLICATION-DATA-TYPE-REF"})  # fmt: skip


def kind_of(tag: str) -> str:
    if tag in _KIND:
        return _KIND[tag]
    if tag.endswith(_COMPONENT):
        return K.COMPONENT
    if tag.endswith("-INTERFACE"):
        return K.INTERFACE
    if tag.endswith("-DATA-TYPE"):
        return K.TYPE
    return K.ELEMENT


# Elements without a name of their own that exist to tie two things together.
_PAIRS = {
    "DATA-TYPE-MAP": ("APPLICATION-DATA-TYPE-REF", "IMPLEMENTATION-DATA-TYPE-REF", E.USES_TYPE),
    "MODE-REQUEST-TYPE-MAP": ("MODE-GROUP-REF", "IMPLEMENTATION-DATA-TYPE-REF", E.USES_TYPE),
    "SENDER-RECEIVER-TO-SIGNAL-MAPPING": ("TARGET-DATA-PROTOTYPE-REF", "SYSTEM-SIGNAL-REF", E.REFERENCES),
    "SENDER-RECEIVER-TO-SIGNAL-GROUP-MAPPING": ("TARGET-DATA-PROTOTYPE-REF", "SIGNAL-GROUP-REF", E.REFERENCES),
    "CLIENT-SERVER-TO-SIGNAL-MAPPING": ("TARGET-OPERATION-REF", "CALL-SIGNAL-REF", E.REFERENCES),
    "TRIGGER-TO-SIGNAL-MAPPING": ("TARGET-TRIGGER-REF", "SYSTEM-SIGNAL-REF", E.REFERENCES),
    "SWC-TO-IMPL-MAPPING": ("CONTEXT-COMPONENT-REF", "COMPONENT-IMPLEMENTATION-REF", E.REFERENCES),
}  # fmt: skip


# ECU configuration values: no SHORT-NAME, named by the parameter definition they set (AUTOSAR 4 and 3 spellings)
def _is_ecuc_value(tag: str) -> bool:
    return tag.endswith(("-PARAM-VALUE", "-PARAMETER-VALUE")) or tag in (
        "ECUC-REFERENCE-VALUE", "ECUC-INSTANCE-REFERENCE-VALUE", "REFERENCE-VALUE", "INSTANCE-REFERENCE-VALUE")


# Wrapper levels that add nothing to a property's name: `SW-DATA-DEF-PROPS-VARIANTS/SW-DATA-DEF-PROPS-CONDITIONAL`
_NOISE = re.compile(r"-(VARIANTS|CONDITIONAL)$")
MAX_BODY = 2_000_000
MAX_FLAT = 200


class _Frame:
    __slots__ = ("tag", "line", "name", "path", "rec", "uid", "inline", "refs", "vals", "lines", "flat", "dest",
                 "text", "base", "bases", "ecuc")  # fmt: skip

    def __init__(self, tag: str, line: int, dest: str | None, base: str | None = None) -> None:
        self.tag, self.line, self.dest, self.base = tag, line, dest, base
        self.name = self.path = self.rec = self.uid = None
        self.inline = False
        self.ecuc = _is_ecuc_value(tag)
        self.refs: dict[str, str] = {}
        self.vals: dict[str, str] = {}
        self.lines: list[str] = []          # every property of an addressable element, in document order
        self.flat: dict[str, Any] = {}      # the same, keyed by leaf name, for queries
        self.text: list[str] | None = []
        self.bases: dict[str, str] | None = None  # reference bases declared by a package: label -> path


def extract(ctx: FileCtx) -> Extraction:
    ex = Extraction(extractor="arxml")
    size = 0
    try:
        import os

        size = os.path.getsize(ctx.abspath) if not ctx.is_remote else 0
    except OSError:
        pass
    fprops: dict[str, Any] = {}
    fnode = ex.node(ctx.uid, K.MODULE, ctx.name, ctx.relpath.rsplit(".", 1)[0].replace("/", "."), ctx.relpath,
                    1, None, "arxml", fprops)  # fmt: skip
    if size > MAX_BYTES:
        fprops["skipped"] = "too large"
        return ex
    stack: list[_Frame] = []
    uids = {ctx.uid}
    refs: dict[tuple, RefRec] = {}
    counts: dict[str, int] = {}
    top: list[str] = []
    parser = expat.ParserCreate()
    parser.buffer_text = True

    def owner() -> _Frame | None:
        for f in reversed(stack):
            if f.rec is not None:
                return f
        return None

    def add_ref(src: str, type_: str, path: str, line: int, props: dict | None = None) -> None:
        name = path.rstrip("/").rsplit("/", 1)[-1]
        p = {"lang": "arxml", **(props or {})}
        key = (src, type_, path, tuple(sorted((k, str(v)) for k, v in p.items())))
        r = refs.get(key)
        if r is None:
            refs[key] = RefRec(src, type_, name, [["ar", path, 1.0]], line, 1, p)
        else:
            r.count += 1

    def relpath(own: _Frame, leaf: _Frame) -> str:
        """Name of a property relative to its element: the tags in between, inline elements with their name."""
        parts = []
        for x in stack[stack.index(own) + 1 :] + [leaf]:
            if _NOISE.search(x.tag):
                continue
            parts.append(f"{x.tag}[{x.name}]" if x.inline and x.name else x.tag)
        return "/".join(parts).lower()

    def record(own: _Frame, leaf: _Frame, value: str) -> None:
        own.lines.append(f"{relpath(own, leaf)}: {value}")
        key = leaf.tag.lower().replace("-", "_")
        if key in own.flat:
            cur = own.flat[key]
            if isinstance(cur, list):
                if len(cur) < 50:
                    cur.append(value[:300])
            else:
                own.flat[key] = [cur, value[:300]]
        elif len(own.flat) < MAX_FLAT:
            own.flat[key] = value[:300]

    def make_param(f: _Frame, defpath: str, deftype: str = "") -> None:
        """An ECU configuration value becomes a node once its definition (and so its name) is known."""
        up = owner()
        name = defpath.rstrip("/").rsplit("/", 1)[-1] or "?"
        f.name = name
        f.path = (up.path if up is not None and up.path else "") + "/" + name
        uid = f"{ctx.uid}::{f.path}"
        k = 2
        while uid in uids:
            uid = f"{ctx.uid}::{f.path}#{k}"
            k += 1
        uids.add(uid)
        f.uid = uid
        f.rec = ex.node(uid, K.FIELD, name, f.path.strip("/").replace("/", "."), ctx.relpath, f.line, f.line, "arxml",
                        {"ar": f.tag, "ar_path": f.path, "def": defpath, "ecuc": True,
                         **({"def_type": deftype} if deftype else {})}, signature=name)  # fmt: skip
        ex.edge(up.uid if up is not None else ctx.uid, uid, E.CONTAINS)
        counts[f.tag] = counts.get(f.tag, 0) + 1

    def start(tag: str, attrs: dict) -> None:
        tag = tag.rsplit(":", 1)[-1]
        if stack:
            stack[-1].text = None  # it has children: only leaves carry a value
        stack.append(_Frame(tag, parser.CurrentLineNumber, attrs.get("DEST"), attrs.get("BASE")))

    def absolute(f: _Frame, text: str) -> str | None:
        """A reference as an absolute path: relative ones start at a reference base of an enclosing package."""
        if text.startswith("/"):
            return text
        for p in reversed(stack):
            if p.bases:
                root = p.bases.get(f.base or "")
                if root is not None:
                    return root.rstrip("/") + "/" + text
        if not f.base:  # no base named and none in force: some generators leave out the leading slash
            return "/" + text
        return None

    def chars(data: str) -> None:
        f = stack[-1] if stack else None
        if f is not None and f.text is not None and (f.text or not data.isspace()):
            f.text.append(data)

    def named(f: _Frame, name: str) -> None:
        """``f`` (the top of the stack) has just been given its SHORT-NAME: it is addressable from here on."""
        f.name = name
        parent = next((p for p in reversed(stack[:-1]) if p.path is not None), None)
        f.path = (parent.path if parent else "") + "/" + name
        if f.tag in _INLINE:
            f.inline = True
            return
        kind = kind_of(f.tag)
        uid = f"{ctx.uid}::{f.path}"
        k = 2
        while uid in uids:
            uid = f"{ctx.uid}::{f.path}#{k}"
            k += 1
        uids.add(uid)
        f.uid = uid
        f.rec = ex.node(uid, kind, name, f.path.strip("/").replace("/", "."), ctx.relpath, f.line, f.line, "arxml",
                        {"ar": f.tag, "ar_path": f.path}, signature=f"{f.tag} {f.path}")  # fmt: skip
        up = next((p for p in reversed(stack[:-1]) if p.rec is not None), None)
        ex.edge(up.uid if up else ctx.uid, uid, E.CONTAINS)
        counts[f.tag] = counts.get(f.tag, 0) + 1
        if up is None and len(top) < 40:
            top.append(name)

    def end(tag: str) -> None:
        tag = tag.rsplit(":", 1)[-1]
        f = stack.pop()
        text = "".join(f.text).strip() if f.text else ""
        line = f.line
        if tag == "SHORT-NAME":
            if stack and stack[-1].name is None and text:
                named(stack[-1], text)
            return
        own = owner()
        if tag == "REFERENCE-BASE":  # <SHORT-LABEL>, <IS-DEFAULT>, <PACKAGE-REF>: where relative references start
            pkg = next((p for p in reversed(stack) if p.tag == "AR-PACKAGE"), None)
            root = pkg.path if pkg is not None and f.vals.get("BASE-IS-THIS-PACKAGE", "").lower() in ("true", "1") \
                else f.vals.get("PACKAGE-REF")
            if pkg is not None and root:
                pkg.bases = pkg.bases or {}
                pkg.bases[f.vals.get("SHORT-LABEL", "")] = root
                if f.vals.get("IS-DEFAULT", "").lower() in ("true", "1"):
                    pkg.bases[""] = root
            return
        if tag.endswith(("-REF", "-TREF")) and text:
            if stack and stack[-1].tag == "REFERENCE-BASE":
                stack[-1].vals["PACKAGE-REF"] = text
                return
            text = absolute(f, text) or ""
            if own is None or not text:
                return
            for p in reversed(stack):  # a mapping element collects the two ends it ties together
                if p is own:
                    break
                if p.tag in _PAIRS:
                    p.refs.setdefault(tag, text)
                    break
            if tag == "DEFINITION-REF":  # what kind of configuration container or parameter this is
                holder = stack[-1] if stack else None
                if holder is not None and holder.ecuc and holder.rec is None:
                    make_param(holder, text, f.dest or "")
                elif holder is not None and holder.rec is not None and holder is own:
                    own.rec.props["def"] = text.rsplit("/", 1)[-1]
                    own.rec.props["def_path"] = text
                elif holder is not None:
                    holder.vals["DEFINITION-REF"] = text.rsplit("/", 1)[-1]
                return
            own.refs.setdefault(tag, text)
            record(own, f, text + (f"  ({f.dest})" if f.dest else ""))
            if own.ecuc:  # a reference value: what it points at is the parameter's value
                own.rec.props["value"] = text
                own.rec.signature = f"{own.name} -> {text}"
            between = {x.tag for x in stack[stack.index(own) + 1 :]}
            if tag == "PROVIDED-INTERFACE-TREF":
                types = [E.PROVIDES]
            elif tag == "REQUIRED-INTERFACE-TREF":
                types = [E.REQUIRES]
            elif tag == "PROVIDED-REQUIRED-INTERFACE-TREF":
                types = [E.PROVIDES, E.REQUIRES]
            elif tag == "TYPE-TREF":
                types = [E.INSTANTIATES if own.tag == "SW-COMPONENT-PROTOTYPE" else E.USES_TYPE]
            elif tag in _TYPE_REFS:
                types = [E.USES_TYPE]
            elif tag == "START-ON-EVENT-REF":
                types = [E.CALLS]
            elif own.tag == "RUNNABLE-ENTITY" and tag in ("TARGET-REQUIRED-OPERATION-REF", "TARGET-PROVIDED-OPERATION-REF") \
                    and "SERVER-CALL-POINTS" in between:
                types = [E.CALLS]
            elif own.tag == "RUNNABLE-ENTITY" and between & _WRITE_CTX and "PORT-PROTOTYPE-REF" not in tag \
                    and not tag.startswith("CONTEXT-"):
                types = [E.WRITES]
            elif own.tag == "RUNNABLE-ENTITY" and between & _READ_CTX and "PORT-PROTOTYPE-REF" not in tag \
                    and not tag.startswith("CONTEXT-"):
                types = [E.READS]
            else:
                types = [E.REFERENCES]
            via = own.name if own.ecuc else tag
            for t in types:
                add_ref(own.uid, "AR_REF", text, line, {"as": t, "dest": f.dest or "", "via": via})
            return
        if f.text is not None and text and stack:  # a leaf: one property of the element around it
            holder = stack[-1]
            if tag in ("L-1", "L-2", "L-4", "L-5", "L-10"):  # <DESC><L-2>..</L-2></DESC>, <LONG-NAME><L-4>..
                if own is not None and len(stack) >= 2 and stack[-2] is own:
                    own.vals.setdefault("DESC" if holder.tag == "DESC" else holder.tag, text)
            else:
                holder.vals.setdefault(tag, text[:300])
            if own is not None:
                record(own, f, text)
                if own.ecuc and tag == "VALUE" and holder is own:
                    own.rec.props["value"] = text
                    own.rec.signature = f"{own.name} = {text}"
                    if own.rec.props.get("def_type") == "ECUC-FUNCTION-NAME-DEF" and re.fullmatch(r"[A-Za-z_]\w*", text):
                        add_ref(own.uid, "AR_SYMBOL", "/" + text, line, {"as": E.REFERENCES})  # a callback in C
        if tag in _PAIRS and own is not None:
            a_tag, b_tag, etype = _PAIRS[tag]
            a, b = f.refs.get(a_tag), f.refs.get(b_tag)
            if a and b:
                add_ref(own.uid, "AR_CONNECT", a, line, {"to": b, "as": etype})
            return
        if f.rec is None:
            if f.inline and stack:  # hand what an inline element collected to the element it details
                up = owner()
                if up is not None:
                    for k, v in f.refs.items():
                        up.refs.setdefault(k, v)
            return
        # ---- an addressable element is complete
        rec = f.rec
        rec.end = parser.CurrentLineNumber
        if f.ecuc:  # a parameter value: one line in its container's list, and a node of its own
            rec.body = clip("\n".join([rec.signature or f.name or ""] + f.lines), MAX_BODY)
            up = owner()
            if up is not None:
                up.lines.append(rec.signature or f.name or "?")
                key = f.name or "?"
                val = rec.props.get("value")
                if val is not None:
                    if key in up.flat and up.flat[key] != val:
                        cur = up.flat[key]
                        up.flat[key] = (cur if isinstance(cur, list) else [cur]) + [val]
                    elif len(up.flat) < MAX_FLAT:
                        up.flat[key] = val
            return
        for key, val in f.flat.items():  # every leaf property, queryable as e.period, e.category, e.ComBitSize
            if key not in rec.props:
                rec.props[key] = val
        doc = f.vals.get("DESC") or f.vals.get("LONG-NAME")
        if doc:
            rec.doc = clip(doc, 2000)
        lines = [f"{f.tag} {f.path}"]
        if rec.props.get("def"):
            lines.append(f"definition: {rec.props.get('def_path') or rec.props['def']}")
        lines += f.lines
        rec.body = clip("\n".join(lines), MAX_BODY)
        if f.tag == "RUNNABLE-ENTITY":
            sym = f.vals.get("SYMBOL") or f.name
            rec.props["symbol"] = sym
            add_ref(f.uid, "AR_SYMBOL", "/" + sym, f.line, {})
        elif f.tag == "ASSEMBLY-SW-CONNECTOR":
            a, b = f.refs.get("TARGET-P-PORT-REF"), f.refs.get("TARGET-R-PORT-REF")
            if a and b:
                add_ref(f.uid, "AR_CONNECT", a, f.line, {"to": b})
        elif f.tag == "DELEGATION-SW-CONNECTOR":
            outer = f.refs.get("OUTER-PORT-REF")
            if outer and f.refs.get("TARGET-P-PORT-REF"):
                add_ref(f.uid, "AR_CONNECT", f.refs["TARGET-P-PORT-REF"], f.line, {"to": outer})
            elif outer and f.refs.get("TARGET-R-PORT-REF"):
                add_ref(f.uid, "AR_CONNECT", outer, f.line, {"to": f.refs["TARGET-R-PORT-REF"]})
        elif f.tag == "OPERATION-INVOKED-EVENT":
            run, op = f.refs.get("START-ON-EVENT-REF"), f.refs.get("TARGET-PROVIDED-OPERATION-REF")
            if run and op:
                add_ref(f.uid, "AR_IMPL", op, f.line, {"runnable": run})

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    try:
        with ctx.open() as fh:
            parser.ParseFile(fh)
    except expat.ExpatError as exc:
        ex.error = f"ARXML is not well-formed: {exc}"
    fnode.end = parser.CurrentLineNumber
    if counts:
        fprops["ar_counts"] = dict(sorted(counts.items(), key=lambda kv: -kv[1])[:25])
        summary = ", ".join(f"{n} {t}" for t, n in list(fprops["ar_counts"].items())[:12])
        fnode.body = clip(f"AUTOSAR: {summary}\npackages: {', '.join(top)}", 4000)
    ex.refs.extend(refs.values())
    return ex
