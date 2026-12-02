"""Ontology and record types shared by every layer of Strata.

The graph is a typed property graph. Every node has exactly one *kind*, every
edge exactly one *type*, and every edge carries a ``confidence`` in [0, 1] and
an ``origin`` that says how it came to exist:

* ``extracted`` - stated literally in the source (containment, DDL foreign keys)
* ``resolved``  - a reference bound to a definition by scope / import analysis
* ``inferred``  - a heuristic link (doc mention, joinable columns, test target)
* ``history``   - mined from version control

Agents can therefore always tell a fact from a guess.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class K:
    """Node kinds."""

    REPO = "repo"
    DIR = "dir"
    FILE = "file"  # anything without a richer role (config, assets)
    MODULE = "module"  # a source-code file
    DOCUMENT = "document"  # a prose file (md, rst, pdf, docx, html, txt)
    DATASOURCE = "datasource"  # a data container (csv, workbook, database, lake table root)
    CLASS = "class"
    INTERFACE = "interface"
    ENUM = "enum"
    TYPE = "type"
    FUNCTION = "function"
    METHOD = "method"
    VARIABLE = "variable"
    CONSTANT = "constant"
    FIELD = "field"
    EXTERNAL = "external"  # symbol that lives outside the indexed sources
    PACKAGE = "package"  # third-party / stdlib package
    SECTION = "section"
    CHUNK = "chunk"
    TABLE = "table"
    COLUMN = "column"
    COMMIT = "commit"
    AUTHOR = "author"
    ISSUE = "issue"
    COMPONENT = "component"  # an AUTOSAR software component type, or a module's configuration
    PORT = "port"  # a port of a component
    ELEMENT = "element"  # any other named element of a model file (its exact type is in props["ar"])


class E:
    """Edge types."""

    CONTAINS = "CONTAINS"
    IMPORTS = "IMPORTS"
    CALLS = "CALLS"
    INHERITS = "INHERITS"
    IMPLEMENTS = "IMPLEMENTS"
    INSTANTIATES = "INSTANTIATES"
    USES_TYPE = "USES_TYPE"
    DECORATED_BY = "DECORATED_BY"
    RAISES = "RAISES"
    READS = "READS"
    WRITES = "WRITES"
    REFERENCES = "REFERENCES"
    OVERRIDES = "OVERRIDES"
    TESTS = "TESTS"
    MENTIONS = "MENTIONS"
    DOCUMENTS = "DOCUMENTS"
    LINKS_TO = "LINKS_TO"
    FOREIGN_KEY = "FOREIGN_KEY"
    JOINABLE = "JOINABLE"
    DERIVES_FROM = "DERIVES_FROM"
    USES_COLUMN = "USES_COLUMN"
    SAME_AS = "SAME_AS"
    AUTHORED = "AUTHORED"
    MODIFIES = "MODIFIES"
    CO_CHANGES = "CO_CHANGES"
    DEPENDS_ON = "DEPENDS_ON"
    DECLARES = "DECLARES"  # a header declares a function defined in another file
    CONNECTS = "CONNECTS"  # a connector wires a port to a port (AUTOSAR)
    PROVIDES = "PROVIDES"  # a component offers an interface through a port
    REQUIRES = "REQUIRES"  # a component needs an interface through a port


ALL_KINDS = [v for k, v in vars(K).items() if k.isupper()]
ALL_EDGE_TYPES = [v for k, v in vars(E).items() if k.isupper()]

SYMBOL_KINDS = frozenset(
    {K.CLASS, K.INTERFACE, K.ENUM, K.TYPE, K.FUNCTION, K.METHOD, K.VARIABLE, K.CONSTANT, K.FIELD,
     K.COMPONENT, K.PORT, K.ELEMENT}
)
CALLABLE_KINDS = frozenset({K.FUNCTION, K.METHOD})
TYPE_KINDS = frozenset({K.CLASS, K.INTERFACE, K.ENUM, K.TYPE})
FILE_KINDS = frozenset({K.FILE, K.MODULE, K.DOCUMENT, K.DATASOURCE})

#: Labels usable in queries that expand to several kinds.
LABEL_GROUPS: dict[str, frozenset[str]] = {
    "symbol": SYMBOL_KINDS,
    "callable": CALLABLE_KINDS,
    "typelike": TYPE_KINDS,
    "anyfile": FILE_KINDS,
    "code": SYMBOL_KINDS | {K.MODULE},
    "doc": frozenset({K.DOCUMENT, K.SECTION, K.CHUNK}),
    "data": frozenset({K.DATASOURCE, K.TABLE, K.COLUMN}),
    "history": frozenset({K.COMMIT, K.AUTHOR, K.ISSUE}),
}

#: Edges that express "dst is needed by src". Reversing them answers
#: "what is affected if dst changes".
DEPENDENCY_EDGES = (
    E.CALLS,
    E.INSTANTIATES,
    E.INHERITS,
    E.IMPLEMENTS,
    E.OVERRIDES,
    E.REFERENCES,
    E.READS,
    E.WRITES,
    E.USES_TYPE,
    E.DECORATED_BY,
    E.RAISES,
    E.IMPORTS,
    E.TESTS,
    E.DERIVES_FROM,
    E.USES_COLUMN,
    E.FOREIGN_KEY,
    E.MENTIONS,
    E.DOCUMENTS,
    E.DECLARES,
    E.CONNECTS,
    E.PROVIDES,
    E.REQUIRES,
)

ORIGINS = ("extracted", "resolved", "inferred", "history")


@dataclass(slots=True)
class NodeRec:
    """A node as emitted by an extractor (identified by ``uid``, not row id)."""

    uid: str
    kind: str
    name: str
    qname: str | None = None
    path: str | None = None
    start: int | None = None
    end: int | None = None
    lang: str | None = None
    props: dict[str, Any] = field(default_factory=dict)
    signature: str | None = None
    doc: str | None = None
    body: str | None = None
    shared: bool = False  # shared nodes (externals, authors) outlive the artifact


@dataclass(slots=True)
class EdgeRec:
    src: str
    dst: str
    type: str
    confidence: float = 1.0
    origin: str = "extracted"
    line: int | None = None
    count: int = 1
    props: dict[str, Any] | None = None


@dataclass(slots=True)
class RefRec:
    """An unresolved reference: "``src`` refers to something called ``name``".

    ``candidates`` is an ordered list of ``[scheme, value, confidence]`` hints
    produced with whatever local knowledge the extractor had (scopes, imports,
    inferred receiver types). The global resolver turns refs into edges once
    every artifact has been parsed.
    """

    src: str
    type: str
    name: str
    candidates: list[list[Any]] = field(default_factory=list)
    line: int | None = None
    count: int = 1
    props: dict[str, Any] | None = None


@dataclass(slots=True)
class Extraction:
    nodes: list[NodeRec] = field(default_factory=list)
    edges: list[EdgeRec] = field(default_factory=list)
    refs: list[RefRec] = field(default_factory=list)
    extractor: str = ""
    error: str | None = None
    degraded: str | None = None  # indexed with a weaker fallback (e.g. a grammar too old for Strata's queries)

    def node(self, *a: Any, **kw: Any) -> NodeRec:
        n = NodeRec(*a, **kw)
        self.nodes.append(n)
        return n

    def edge(self, *a: Any, **kw: Any) -> EdgeRec:
        e = EdgeRec(*a, **kw)
        self.edges.append(e)
        return e

    def ref(self, *a: Any, **kw: Any) -> RefRec:
        r = RefRec(*a, **kw)
        self.refs.append(r)
        return r


@dataclass(slots=True)
class Node:
    """A stored node."""

    id: int
    uid: str
    kind: str
    name: str
    qname: str | None
    source_id: int | None
    artifact_id: int | None
    path: str | None
    start_line: int | None
    end_line: int | None
    lang: str | None
    props: dict[str, Any]

    def brief(self) -> dict[str, Any]:
        d: dict[str, Any] = {"uid": self.uid, "kind": self.kind, "name": self.name}
        if self.qname and self.qname != self.name:
            d["qname"] = self.qname
        if self.path:
            loc = self.path
            if self.start_line:
                loc += f":{self.start_line}"
                if self.end_line and self.end_line != self.start_line:
                    loc += f"-{self.end_line}"
            d["loc"] = loc
        return d

    def get(self, key: str) -> Any:
        if key in _NODE_COLUMNS:
            return getattr(self, key)
        if key == "loc":
            return self.brief().get("loc")
        return self.props.get(key)


_NODE_COLUMNS = frozenset(
    {"id", "uid", "kind", "name", "qname", "path", "start_line", "end_line", "lang", "source_id"}
)


def file_uid(source: str, relpath: str) -> str:
    return f"{source}:{relpath}"


def child_uid(parent_file_uid: str, local: str) -> str:
    return f"{parent_file_uid}::{local}"
