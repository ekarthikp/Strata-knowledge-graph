"""Prose extractors: Markdown, reStructuredText, plain text, HTML, PDF, DOCX,
Jupyter notebooks.

All formats are normalised into the same shape::

    document -CONTAINS-> section -CONTAINS-> section ... -CONTAINS-> chunk

Chunks are the retrievable passages. While chunking, every identifier-looking
token is recorded as a ``MENTIONS`` ref (with the *style* it appeared in: an
explicit Sphinx role, inline code, a code block, or plain prose) so the linker
can connect documentation to the code and data it talks about. Autodoc style
directives become ``DOCUMENTS`` refs; relative links become ``LINKS_TO`` refs.
"""
from __future__ import annotations

import json
import posixpath
import re
from html.parser import HTMLParser
from typing import Any

from ..model import E, Extraction, K
from ..textutil import chunk_blocks, clip, first_line, is_distinctive_identifier, slugify
from .base import FileCtx

_MD_CODE = re.compile(r"``?([^`\n]{2,120})``?")
_RST_ROLE = re.compile(r":(?:py:|c:|cpp:|js:)?(func|class|meth|mod|attr|exc|data|obj|const|type|ref|doc)\w*:`([^`]+)`")
_IDENT = re.compile(r"(?<![\w/@.-])[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::)[A-Za-z_][A-Za-z0-9_]*)*(?![\w/@-])")
_MD_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CALLISH = re.compile(r"\b([A-Za-z_][\w.]*[A-Za-z0-9_])\s*\(")
_NAME_OK = re.compile(r"^[A-Za-z_][\w]*(?:(?:\.|::|#)[A-Za-z_][\w]*)*$")
_FILE_EXT = re.compile(r"\.(md|rst|txt|py|js|ts|json|ya?ml|toml|html?|csv|xlsx?|pdf|png|jpe?g|svg|gif|com|org|io|net|sh|cfg|ini|sql)$", re.I)
_STYLE_CONF = {"role": 0.95, "code": 0.85, "plain": 0.6, "codeblock": 0.5}
_AUTODOC = re.compile(
    r"^(?:py:)?(?:auto)?(function|class|method|module|exception|data|attribute|decorator|classmethod|staticmethod|property)$"
)
MAX_MENTIONS = 40
CHUNK_CHARS = 1200


def _norm_mention(raw: str) -> str | None:
    s = raw.strip().strip("`*_\"' ")
    if "<" in s and s.endswith(">"):  # `Title <target>`
        s = s[s.rfind("<") + 1 : -1]
    s = s.lstrip("~!.")
    s = re.sub(r"\(.*\)$", "", s).strip()
    if not (3 <= len(s) <= 120) or not _NAME_OK.match(s):
        return None
    return s


class DocBuilder:
    """Accumulates headings and blocks into the section/chunk tree."""

    def __init__(self, ctx: FileCtx, fmt: str, extractor: str):
        self.ctx = ctx
        self.ex = Extraction(extractor=extractor)
        self.root = self.ex.node(ctx.uid, K.DOCUMENT, ctx.name, None, ctx.relpath, 1, 1, fmt, {"format": fmt})
        self.stack: list[tuple[int, str, str, str]] = [(0, ctx.uid, "", "")]  # level, uid, slug path, breadcrumb
        self.blocks: list[tuple[str, int, bool]] = []
        self._uids: set[str] = {ctx.uid}
        self._chunk_n: dict[str, int] = {}
        self.title: str | None = None
        self.summary: str | None = None
        self.extra_mentions: list[tuple[str, str]] = []
        self.n_chunks = 0

    def _uid(self, base: str) -> str:
        uid, n = base, 2
        while uid in self._uids:
            uid = f"{base}-{n}"
            n += 1
        self._uids.add(uid)
        return uid

    @property
    def current(self) -> str:
        return self.stack[-1][1]

    def heading(self, level: int, title: str, line: int) -> None:
        title = re.sub(r"\s+", " ", title).strip().strip("#").strip()
        if not title:
            return
        self.flush(line - 1)
        if self.title is None:
            self.title = title
        while len(self.stack) > 1 and self.stack[-1][0] >= level:
            self.stack.pop()
        _, puid, pslug, pcrumb = self.stack[-1]
        slug = f"{pslug}/{slugify(title)}" if pslug else slugify(title)
        uid = self._uid(f"{self.ctx.uid}::§{slug}")
        crumb = f"{pcrumb} > {title}" if pcrumb else title
        self.ex.node(uid, K.SECTION, title[:160], crumb[:300], self.ctx.relpath, line, line, None, {"level": level})
        self.ex.edge(puid, uid, E.CONTAINS)
        self.stack.append((level, uid, uid.split("::§", 1)[1], crumb))

    def block(self, text: str, line: int, code: bool = False) -> None:
        if text.strip():
            self.blocks.append((text.rstrip(), line, code))

    def mention(self, name: str, style: str) -> None:
        self.extra_mentions.append((name, style))

    def flush(self, end_line: int | None = None) -> None:
        if not self.blocks and not self.extra_mentions:
            return
        _, suid, sslug, crumb = self.stack[-1]
        blocks, self.blocks = self.blocks, []
        extra, self.extra_mentions = self.extra_mentions, []
        if not blocks:
            for name, style in extra:
                self._emit_mention(suid, name, style, None)
            return
        # group consecutive blocks into chunks, remembering code-ness and lines
        groups: list[list[tuple[str, int, bool]]] = [[]]
        size = 0
        for b in blocks:
            if size + len(b[0]) > CHUNK_CHARS and groups[-1]:
                groups.append([])
                size = 0
            groups[-1].append(b)
            size += len(b[0]) + 2
        for g in groups:
            text = "\n\n".join(t for t, _, _ in g)
            pieces = [text] if len(text) <= CHUNK_CHARS * 3 else list(chunk_blocks(text.split("\n"), CHUNK_CHARS * 2))
            for piece in pieces:
                key = sslug or "_"
                n = self._chunk_n.get(key, 0) + 1
                self._chunk_n[key] = n
                uid = self._uid(f"{self.ctx.uid}::§{sslug}~{n}")
                start = g[0][1]
                end = g[-1][1] + g[-1][0].count("\n")
                props: dict[str, Any] = {}
                if crumb:
                    props["section"] = crumb[:200]
                if all(c for _, _, c in g):
                    props["code"] = True
                self.ex.node(uid, K.CHUNK, first_line(piece, 70) or "chunk", None, self.ctx.relpath, start, end, None,
                             props, body=piece)  # fmt: skip
                self.ex.edge(suid, uid, E.CONTAINS)
                self.n_chunks += 1
                if self.summary is None and not props.get("code"):
                    self.summary = clip(piece, 500)
                self._mentions(uid, piece, g, start)
        for name, style in extra:
            self._emit_mention(suid, name, style, None)

    def _emit_mention(self, src: str, name: str, style: str, line: int | None, type_: str = E.MENTIONS) -> None:
        self.ex.ref(src, type_, re.split(r"\.|::|#", name)[-1], [["d", name, _STYLE_CONF.get(style, 0.6)]], line,
                    props={"style": style})  # fmt: skip

    def _mentions(self, uid: str, text: str, group: list[tuple[str, int, bool]], line: int) -> None:
        found: dict[str, str] = {}

        def add(raw: str, style: str) -> None:
            s = _norm_mention(raw)
            if s is None or _FILE_EXT.search(s):
                return
            prev = found.get(s)
            if prev is None or _STYLE_CONF[style] > _STYLE_CONF[prev]:
                found[s] = style

        for m in _RST_ROLE.finditer(text):
            if m.group(1) not in ("ref", "doc"):
                add(m.group(2), "role")
        prose_parts = []
        for t, _, is_code in group:
            if is_code:
                for m in _CALLISH.finditer(t):
                    add(m.group(1), "codeblock")
                for m in _IDENT.finditer(t):
                    if "." in m.group(0) or "::" in m.group(0):
                        add(m.group(0), "codeblock")
            else:
                prose_parts.append(t)
        prose = "\n".join(prose_parts)
        for m in _MD_CODE.finditer(prose):
            add(m.group(1), "code")
        for m in _IDENT.finditer(_MD_CODE.sub(" ", prose)):
            tok = m.group(0)
            if is_distinctive_identifier(tok) and not tok.startswith(("http", "www")):
                add(tok, "plain")
        for i, (name, style) in enumerate(found.items()):
            if i >= MAX_MENTIONS:
                break
            self._emit_mention(uid, name, style, line)
        for m in _MD_LINK.finditer(prose):
            self.link(uid, m.group(1), line)

    def link(self, src: str, target: str, line: int | None) -> None:
        t = target.split("#", 1)[0].split("?", 1)[0].strip()
        if not t or re.match(r"^[a-z][a-z0-9+.-]*:", t):  # url / mailto
            return
        base = posixpath.dirname(self.ctx.relpath)
        path = posixpath.normpath(posixpath.join(base, t)) if not t.startswith("/") else t.lstrip("/")
        if path.startswith(".."):
            return
        self.ex.ref(src, E.LINKS_TO, path.rsplit("/", 1)[-1], [["p", path, 1.0]], line)

    def finish(self, n_lines: int) -> Extraction:
        self.flush(n_lines)
        self.root.end = n_lines
        self.root.qname = self.title or self.ctx.name
        self.root.doc = self.summary
        self.root.props["chunks"] = self.n_chunks
        if self.ctx.is_test_path:
            self.root.props["is_test"] = True
        return self.ex


# ------------------------------------------------------------------ markdown
def parse_markdown(b: DocBuilder, text: str, line_offset: int = 0) -> None:
    lines = text.split("\n")
    i = 0
    if lines and lines[0].strip() == "---":  # front matter
        for j in range(1, min(len(lines), 200)):
            if lines[j].strip() in ("---", "..."):
                for fl in lines[1:j]:
                    m = re.match(r"title:\s*[\"']?(.+?)[\"']?\s*$", fl)
                    if m and b.title is None:
                        b.title = m.group(1)
                i = j + 1
                break
    para: list[str] = []
    para_line = 0
    fence: str | None = None
    code: list[str] = []
    code_line = 0

    def flush_para() -> None:
        nonlocal para
        if para:
            b.block("\n".join(para), para_line + line_offset)
            para = []

    while i < len(lines):
        line = lines[i]
        ln = i + 1
        if fence is not None:
            if line.strip().startswith(fence) and line.strip().strip(fence[0]) == "":
                b.block("\n".join(code), code_line + line_offset, code=True)
                fence, code = None, []
            else:
                code.append(line)
            i += 1
            continue
        m = re.match(r"^\s{0,3}(```+|~~~+)", line)
        if m:
            flush_para()
            fence, code_line = m.group(1), ln
            i += 1
            continue
        m = re.match(r"^\s{0,3}(#{1,6})\s+(.*)$", line)
        if m:
            flush_para()
            b.heading(len(m.group(1)), re.sub(r"\s+#+\s*$", "", m.group(2)), ln + line_offset)
            i += 1
            continue
        if para and len(para) == 1 and re.match(r"^\s{0,3}(=+|-{3,})\s*$", line) and para[0].strip():
            title = para[0]
            para = []
            b.heading(1 if line.strip().startswith("=") else 2, title, ln - 1 + line_offset)
            i += 1
            continue
        if not line.strip():
            flush_para()
        else:
            if not para:
                para_line = ln
            para.append(line)
        i += 1
    if fence is not None and code:
        b.block("\n".join(code), code_line + line_offset, code=True)
    flush_para()


def extract_markdown(ctx: FileCtx) -> Extraction:
    text = ctx.read_text()
    b = DocBuilder(ctx, "markdown", "markdown")
    parse_markdown(b, text)
    return b.finish(text.count("\n") + 1)


# ----------------------------------------------------------------------- rst
_ADORN = re.compile(r"^([=\-`:'\"~^_*+#<>.])\1{2,}\s*$")
_DIRECTIVE = re.compile(r"^(\s*)\.\.\s+([\w:\-]+)::\s*(.*)$")


def extract_rst(ctx: FileCtx) -> Extraction:
    text = ctx.read_text()
    lines = text.split("\n")
    b = DocBuilder(ctx, "rst", "rst")
    levels: dict[str, int] = {}
    curmod: str | None = None
    para: list[str] = []
    para_line = 0
    i, n = 0, len(lines)

    def flush_para() -> None:
        nonlocal para
        if para:
            b.block("\n".join(para), para_line)
            para = []

    def level_of(key: str) -> int:
        if key not in levels:
            levels[key] = len(levels) + 1
        return levels[key]

    def indented_body(start: int, indent: int) -> tuple[list[str], int]:
        body: list[str] = []
        j = start
        while j < n:
            l = lines[j]
            if l.strip() and (len(l) - len(l.lstrip())) <= indent:
                break
            body.append(l)
            j += 1
        while body and not body[-1].strip():
            body.pop()
        return body, j

    while i < n:
        line = lines[i]
        # overlined title
        if _ADORN.match(line) and i + 2 < n and lines[i + 1].strip() and _ADORN.match(lines[i + 2]) \
                and lines[i + 2].strip()[0] == line.strip()[0] and not para:  # fmt: skip
            b.heading(level_of("o" + line.strip()[0]), lines[i + 1], i + 2)
            i += 3
            continue
        # underlined title
        if line.strip() and i + 1 < n and _ADORN.match(lines[i + 1]) and not para \
                and len(lines[i + 1].rstrip()) >= min(len(line.rstrip()), 3) and not _ADORN.match(line) \
                and not line.startswith((" ", "\t", "..")):  # fmt: skip
            b.heading(level_of(lines[i + 1].strip()[0]), line, i + 1)
            i += 2
            continue
        m = _DIRECTIVE.match(line)
        if m:
            flush_para()
            indent, name, arg = len(m.group(1)), m.group(2).lower(), m.group(3).strip()
            body, j = indented_body(i + 1, indent)
            content = [l for l in body if not l.strip().startswith(":")]
            ctext = "\n".join(l[indent + 3 :] if len(l) > indent + 3 else l.strip() for l in content).strip("\n")
            am = _AUTODOC.match(name)
            if name in ("code-block", "code", "sourcecode", "literalinclude", "highlight", "parsed-literal", "doctest", "testcode"):
                if ctext:
                    b.block(ctext, i + 1, code=True)
                if name == "literalinclude" and arg:
                    b.link(b.current, arg, i + 1)
            elif name in ("currentmodule", "module", "py:module", "py:currentmodule", "automodule"):
                curmod = arg or curmod
                if name == "automodule" and arg:
                    b.ex.ref(b.current, E.DOCUMENTS, arg.rsplit(".", 1)[-1], [["d", arg, 1.0]], i + 1,
                             props={"style": "role"})  # fmt: skip
            elif am and arg:
                target = re.sub(r"\(.*$", "", arg).strip()
                if _NAME_OK.match(target):
                    cands = ([["d", f"{curmod}.{target}", 1.0]] if curmod and not target.startswith(curmod) else []) \
                        + [["d", target, 0.95]]  # fmt: skip
                    b.ex.ref(b.current, E.DOCUMENTS, target.rsplit(".", 1)[-1], cands, i + 1, props={"style": "role"})
                if ctext:
                    b.block(f"{target}\n{ctext}", i + 1)
            elif name == "toctree":
                for l in content:
                    t = l.strip()
                    if t and not t.startswith(":"):
                        t = t[t.rfind("<") + 1 :].rstrip(">") if "<" in t else t
                        for ext in ("", ".rst", ".md", ".txt"):
                            b.link(b.current, t + ext, i + 1)
            elif name == "include" and arg:
                b.link(b.current, arg, i + 1)
            elif name in ("image", "figure", "raw", "contents", "index", "role", "default-role", "meta", "only"):
                pass
            else:  # admonitions and unknown directives: keep the text
                txt = (arg + "\n" + ctext).strip() if arg else ctext
                if txt:
                    b.block(txt, i + 1)
            i = j
            continue
        if line.startswith("..") and (len(line.rstrip()) == 2 or line[2] in " \t"):  # comment / target
            flush_para()
            if line.startswith((".. _", ".. [", ".. |")):
                i += 1
            else:
                _, j = indented_body(i + 1, 0)
                i = max(j, i + 1)
            continue
        if line.rstrip().endswith("::") and i + 1 < n:  # literal block
            if not para:
                para_line = i + 1
            para.append(line.rstrip()[:-1] if line.strip() != "::" else "")
            flush_para()
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n and lines[j].startswith((" ", "\t")):
                body, j2 = indented_body(j, len(line) - len(line.lstrip()))
                b.block("\n".join(l.strip("\n") for l in body), j + 1, code=True)
                i = j2
                continue
        if not line.strip():
            flush_para()
        else:
            if not para:
                para_line = i + 1
            para.append(line)
        i += 1
    flush_para()
    return b.finish(n)


# ---------------------------------------------------------------- plain text
_RST_SNIFF = re.compile(r"^(?:\.\. [\w:\-]+::|[=\-~^\"]{4,}\s*$)", re.M)


def extract_text(ctx: FileCtx) -> Extraction:
    text = ctx.read_text()
    if len(_RST_SNIFF.findall(text[:20000])) >= 2 or ":ref:`" in text[:20000]:
        return extract_rst(ctx)  # many projects (Django, CPython) write reST in .txt files
    b = DocBuilder(ctx, "text", "text")
    line = 1
    for para in re.split(r"\n\s*\n", text):
        if para.strip():
            b.block(para.strip("\n"), line)
        line += para.count("\n") + 2
    return b.finish(text.count("\n") + 1)


# ---------------------------------------------------------------------- html
class _Html(HTMLParser):
    _BLOCK = {"p", "div", "li", "pre", "tr", "table", "section", "article", "blockquote", "dd", "dt", "ul", "ol", "br"}
    _SKIP = {"script", "style", "nav", "noscript", "svg", "head", "footer", "form"}

    def __init__(self, b: DocBuilder):
        super().__init__(convert_charrefs=True)
        self.b = b
        self.buf: list[str] = []
        self.skip = 0
        self.heading: int | None = None
        self.in_pre = False
        self.in_title = False

    def _flush(self) -> None:
        text = "".join(self.buf)
        self.buf = []
        text = text.strip("\n") if self.in_pre else re.sub(r"[ \t\r\f\v]*\n\s*|\s{2,}", " ", text).strip()
        if text:
            self.b.block(text, self.getpos()[0], code=self.in_pre)

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self.skip += 1
        elif tag == "title":
            self.in_title = True
        elif re.fullmatch(r"h[1-6]", tag):
            self._flush()
            self.heading = int(tag[1])
        elif tag in self._BLOCK:
            self._flush()
            if tag == "pre":
                self.in_pre = True
        elif tag in ("code", "tt", "kbd") and not self.in_pre:
            self.buf.append("`")
        elif tag == "a" and not self.skip:
            href = dict(attrs).get("href")
            if href:
                self.b.link(self.b.current, href, self.getpos()[0])

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "title":
            self.in_title = False
        elif re.fullmatch(r"h[1-6]", tag) and self.heading is not None:
            title = "".join(self.buf).replace("`", "")
            self.buf = []
            self.b.heading(self.heading, title, self.getpos()[0])
            self.heading = None
        elif tag in self._BLOCK:
            self._flush()
            if tag == "pre":
                self.in_pre = False
        elif tag in ("code", "tt", "kbd") and not self.in_pre:
            self.buf.append("`")

    def handle_data(self, data):
        if self.in_title:
            if self.b.title is None and data.strip():
                self.b.title = data.strip()[:200]
        elif not self.skip:
            self.buf.append(data)


def extract_html(ctx: FileCtx) -> Extraction:
    text = ctx.read_text()
    b = DocBuilder(ctx, "html", "html")
    p = _Html(b)
    try:
        p.feed(text)
        p.close()
        p._flush()
    except Exception as exc:  # malformed markup
        b.ex.error = f"html: {exc}"
    return b.finish(text.count("\n") + 1)


# ----------------------------------------------------------------------- pdf
_NUM_HEADING = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z][^\n]{2,90})$")


def extract_pdf(ctx: FileCtx) -> Extraction:
    b = DocBuilder(ctx, "pdf", "pdf")
    try:
        from pypdf import PdfReader
    except ImportError:
        b.ex.error = "pypdf not installed (pip install pypdf)"
        return b.finish(1)
    try:
        reader = PdfReader(ctx.local_path())
        n_pages = len(reader.pages)
    except Exception as exc:
        b.ex.error = f"pdf: {type(exc).__name__}: {exc}"
        return b.finish(1)
    max_pages = int(ctx.options.get("max_pdf_pages", 2000))
    outline: dict[int, list[tuple[int, str]]] = {}
    try:
        def walk(items, depth):
            for it in items:
                if isinstance(it, list):
                    walk(it, depth + 1)
                else:
                    try:
                        pg = reader.get_destination_page_number(it)
                        outline.setdefault(pg, []).append((depth, str(it.title)))
                    except Exception:
                        pass
        walk(reader.outline, 1)
    except Exception:
        outline = {}
    meta_title = None
    try:
        meta_title = (reader.metadata.title or "").strip() if reader.metadata else None
    except Exception:
        pass
    if meta_title:
        b.title = meta_title[:200]
    chars = 0
    for pno in range(min(n_pages, max_pages)):
        try:
            text = reader.pages[pno].extract_text() or ""
        except Exception:
            text = ""
        chars += len(text)
        for depth, title in outline.get(pno, ()):
            b.heading(depth, title, pno + 1)
        paras = re.split(r"\n\s*\n", text) if "\n\n" in text else [text]
        for para in paras:
            lines = [l for l in para.split("\n") if l.strip()]
            buf: list[str] = []
            for l in lines:
                m = _NUM_HEADING.match(l) if not outline else None
                if m and len(l) < 100 and not l.rstrip().endswith((".", ",", ";")):
                    if buf:
                        b.block("\n".join(buf), pno + 1)
                        buf = []
                    b.heading(m.group(1).count(".") + 1, l.strip(), pno + 1)
                else:
                    buf.append(l)
            if buf:
                b.block("\n".join(buf), pno + 1)
        b.flush(pno + 1)  # keep chunks page-aligned so `start_line` is the page number
    b.root.props["pages"] = n_pages
    if n_pages and chars < 20 * min(n_pages, max_pages):
        b.root.props["no_text_layer"] = True  # scanned PDF: needs OCR, which Strata does not do
    return b.finish(n_pages)


# ---------------------------------------------------------------------- docx
def extract_docx(ctx: FileCtx) -> Extraction:
    b = DocBuilder(ctx, "docx", "docx")
    try:
        import docx  # python-docx
    except ImportError:
        b.ex.error = "python-docx not installed (pip install python-docx)"
        return b.finish(1)
    try:
        d = docx.Document(ctx.local_path())
    except Exception as exc:
        b.ex.error = f"docx: {type(exc).__name__}: {exc}"
        return b.finish(1)
    n = 0
    for p in d.paragraphs:
        n += 1
        style = (p.style.name if p.style is not None else "") or ""
        text = p.text.strip()
        if not text:
            continue
        m = re.match(r"Heading (\d)", style)
        if m:
            b.heading(int(m.group(1)), text, n)
        elif style == "Title":
            b.heading(1, text, n)
        else:
            b.block(text, n)
    for t in d.tables:
        n += 1
        rows = [" | ".join(c.text.strip() for c in r.cells) for r in t.rows[:200]]
        b.block("\n".join(rows), n)
    return b.finish(max(n, 1))


# ------------------------------------------------------------------ notebook
def extract_notebook(ctx: FileCtx) -> Extraction:
    from .python_ast import extract_python_source

    b = DocBuilder(ctx, "notebook", "notebook")
    try:
        nb = json.loads(ctx.read_text())
        cells = nb.get("cells", [])
    except Exception as exc:
        b.ex.error = f"notebook: {exc}"
        return b.finish(1)
    code_parts: list[str] = []
    for idx, cell in enumerate(cells, 1):
        src = cell.get("source", "")
        src = "".join(src) if isinstance(src, list) else str(src)
        if not src.strip():
            continue
        if cell.get("cell_type") == "markdown":
            parse_markdown(b, src, line_offset=0)
        elif cell.get("cell_type") == "code":
            b.block(src, idx, code=True)
            code_parts.append("\n".join("pass" if l.lstrip().startswith(("%", "!", "?")) else l
                                        for l in src.split("\n")))  # fmt: skip
    ex = b.finish(max(len(cells), 1))
    if code_parts:
        py = extract_python_source(ctx, "\n\n".join(code_parts))
        if not py.error:
            ex.nodes.extend(n for n in py.nodes if n.uid != ctx.uid)
            ex.edges.extend(py.edges)
            ex.refs.extend(py.refs)
    return ex
