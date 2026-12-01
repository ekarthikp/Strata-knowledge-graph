"""Extractor plumbing shared by all file-level extractors."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from ..model import file_uid

_TEST_PATH = re.compile(
    r"(^|/)(tests?|testing|__tests__|spec|specs)(/|$)|(^|/)(test_[^/]*|[^/]*_test|[^/]*\.test|[^/]*\.spec|conftest)\.[A-Za-z]+$"
)


@dataclass
class FileCtx:
    """Everything an extractor may know about the file it is looking at."""

    source: str  # source name (uid prefix)
    root: str  # absolute root directory of the source
    relpath: str  # posix path relative to root
    options: dict[str, Any] = field(default_factory=dict)
    _bytes: bytes | None = None

    @property
    def is_remote(self) -> bool:
        return "://" in self.root

    @property
    def abspath(self) -> str:
        if self.is_remote:
            return self.root.rstrip("/") + "/" + self.relpath
        return os.path.join(self.root, self.relpath)

    @property
    def uid(self) -> str:
        return file_uid(self.source, self.relpath)

    @property
    def name(self) -> str:
        return self.relpath.rstrip("/").rsplit("/", 1)[-1]

    @property
    def ext(self) -> str:
        n = self.name
        return n[n.rfind(".") :].lower() if "." in n else ""

    def open(self, relpath: str | None = None):
        """Binary file handle for this file (or a sibling path under the root)."""
        path = self.abspath if relpath is None else (
            self.root.rstrip("/") + "/" + relpath if self.is_remote else os.path.join(self.root, relpath))
        if self.is_remote:
            import fsspec

            return fsspec.open(path, "rb").open()
        return open(path, "rb")

    def read_bytes(self, limit: int | None = None) -> bytes:
        if limit is not None:
            with self.open() as f:
                return f.read(limit)
        if self._bytes is None:
            with self.open() as f:
                self._bytes = f.read()
        return self._bytes

    def read_text(self, limit: int | None = None) -> str:
        b = self.read_bytes(limit)
        if b.startswith(b"\xef\xbb\xbf"):
            b = b[3:]
        try:
            return b.decode("utf-8")
        except UnicodeDecodeError:
            return b.decode("utf-8", errors="replace") if limit else b.decode("latin-1", errors="replace")

    def local_path(self) -> str:
        """A real filesystem path (remote files are spooled to a temp file)."""
        if not self.is_remote:
            return self.abspath
        import tempfile

        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=self.ext)
        tmp.write(self.read_bytes())
        tmp.close()
        return tmp.name

    @property
    def is_test_path(self) -> bool:
        return bool(_TEST_PATH.search(self.relpath))


SQL_HINT = re.compile(
    r"\b(select\s.+?\sfrom\s|insert\s+into\s|update\s+\S+\s+set\s|delete\s+from\s|merge\s+into\s|"
    r"create\s+(or\s+replace\s+)?(temp(orary)?\s+)?(table|view)\s|alter\s+table\s|drop\s+table\s|"
    r"truncate\s+(table\s+)?\w|create\s+(unique\s+)?index\s)",
    re.I | re.S,
)
NAME_LITERAL = re.compile(r"^[A-Za-z_][\w./\\:\-]{2,119}$")


def looks_like_sql(s: str) -> bool:
    return len(s) >= 15 and bool(SQL_HINT.search(s[:4000]))
