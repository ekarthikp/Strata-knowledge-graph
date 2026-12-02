"""Extractor registry: decides which extractor handles a path and runs it
safely (an extractor crash degrades one file to a plain node, never the run)."""
from __future__ import annotations

import re
import traceback

from ..model import Extraction, K
from .base import FileCtx

_DOC = {".md": "markdown", ".markdown": "markdown", ".mdx": "markdown", ".rst": "rst", ".txt": "text",
        ".text": "text", ".html": "html", ".htm": "html", ".pdf": "pdf", ".docx": "docx", ".ipynb": "notebook",
        ".adoc": "text", ".org": "text", ".tex": "text"}  # fmt: skip
_DATA = {".csv": "csv", ".tsv": "csv", ".tab": "csv", ".xlsx": "excel", ".xlsm": "excel", ".parquet": "parquet",
         ".pq": "parquet", ".json": "json", ".jsonl": "json", ".ndjson": "json", ".db": "sqlite",
         ".sqlite": "sqlite", ".sqlite3": "sqlite", ".sql": "sql", ".orc": "arrow", ".feather": "arrow",
         ".arrow": "arrow"}  # fmt: skip
_CONFIG_EXT = {".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".xml", ".gradle", ".cmake",
               ".dockerfile", ".env.example", ".editorconfig", ".mk", ".bazel", ".bzl", ".nix", ".hcl"}  # fmt: skip
_CONFIG_NAMES = {"dockerfile", "makefile", "jenkinsfile", "procfile", "cmakelists.txt", "build", "workspace",
                 "gemfile", "rakefile", "vagrantfile", "justfile", ".gitlab-ci.yml", "tiltfile"}  # fmt: skip
_TEXT_NAMES = {"readme", "changelog", "changes", "contributing", "license", "notice", "authors", "todo", "history",
               "news", "install", "copying"}  # fmt: skip
_MANIFESTS = {"pyproject.toml", "cargo.toml", "go.mod"}
_REQ = re.compile(r"^requirements[\w.\-]*\.txt$", re.I)


def pick(relpath: str) -> str | None:
    """Extractor key for a path, or None to skip the file."""
    from .treesitter import EXT_LANG

    name = relpath.rsplit("/", 1)[-1]
    low = name.lower()
    if low in _MANIFESTS or _REQ.match(low):
        return "manifest"
    if low.endswith(".csv.gz") or low.endswith(".tsv.gz"):
        return "csv"
    ext = low[low.rfind(".") :] if "." in low else ""
    if ext in (".py", ".pyi"):
        return "python"
    if ext == ".arxml":
        return "arxml"
    if ext in _DATA:
        return _DATA[ext]
    if ext in _DOC:
        return _DOC[ext]
    if ext in EXT_LANG:
        return "treesitter"
    if ext in _CONFIG_EXT or low in _CONFIG_NAMES:
        return "config"
    if not ext and low in _TEXT_NAMES:
        return "text"
    return None


def run(key: str, ctx: FileCtx) -> Extraction:
    try:
        if key == "python":
            from . import python_ast

            ex = python_ast.extract(ctx)
            if ex.error and ex.error.split(":", 1)[0] in ("SyntaxError", "TabError", "IndentationError"):
                # Python 2, or mixed tabs: tree-sitter still reads its definitions and calls
                from . import treesitter

                why = ex.error
                ex = treesitter.extract(ctx, lang="python")
                if ex.nodes:
                    ex.nodes[0].props["fallback"] = f"tree-sitter; ast failed with {why[:160]}"
            return ex
        if key == "treesitter":
            from . import treesitter

            return treesitter.extract(ctx)
        if key in ("markdown", "rst", "text", "html", "pdf", "docx", "notebook"):
            from . import docs

            return getattr(docs, f"extract_{key}")(ctx)
        if key in ("csv", "excel", "parquet", "json", "sqlite", "manifest", "config"):
            from . import data

            return getattr(data, f"extract_{key}")(ctx)
        if key == "arxml":
            from . import arxml

            return arxml.extract(ctx)
        if key == "sql":
            from . import sql

            return sql.extract(ctx)
        if key == "arrow":
            from . import lake

            return lake.extract_arrow_file(ctx)
        raise ValueError(f"unknown extractor {key!r}")
    except Exception as exc:  # never let one file break the run
        ex = Extraction(extractor=key, error=f"{type(exc).__name__}: {exc} | {traceback.format_exc(limit=3)[-400:]}")
        ex.node(ctx.uid, K.FILE, ctx.name, ctx.relpath, ctx.relpath, None, None, None, {"extract_error": True})
        return ex
