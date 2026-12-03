"""Text helpers: identifier splitting, chunking, token estimates, FTS queries."""
from __future__ import annotations

import gc
import re
from contextlib import contextmanager
from functools import lru_cache
from typing import Iterable, Iterator

_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_IDENT_FULL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::)[A-Za-z_][A-Za-z0-9_]*)*$")

STOPWORDS = frozenset(
    """a an and are as at be been but by can could did do does for from had has have how i if in into is it
    its me my of on or our should so than that the their them then there these they this to us was we were
    what when where which who why will with would you your about any all get gets using use used need""".split()
)


@lru_cache(maxsize=262144)
def split_ident(name: str) -> tuple[str, ...]:
    """``parseHTTPHeader_v2`` -> ``('parse', 'http', 'header', 'v', '2')``."""
    out: list[str] = []
    for part in re.split(r"[^A-Za-z0-9]+", name):
        if part:
            out.extend(m.group(0).lower() for m in _CAMEL.finditer(part))
    return tuple(out)


def ident_tokens(*names: str | None) -> str:
    """Space-joined, de-duplicated sub-tokens for the FTS ``tokens`` column."""
    seen: dict[str, None] = {}
    for n in names:
        if not n:
            continue
        for t in split_ident(n):
            if len(t) > 1:
                seen.setdefault(t)
    return " ".join(seen)


_COMPOUND = re.compile(r"\b(?:[a-z]+[A-Z][A-Za-z0-9]*|[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*)\b")


def camel_subtokens(text: str, limit: int = 400) -> str:
    """Sub-tokens of camelCase identifiers in ``text`` (snake_case is already
    split by the FTS tokenizer)."""
    seen: dict[str, None] = {}
    for m in _COMPOUND.finditer(text):
        for t in split_ident(m.group(0)):
            if len(t) > 2:
                seen.setdefault(t)
        if len(seen) >= limit:
            break
    return " ".join(seen)


def est_tokens(text: str | None) -> int:
    """Cheap token estimate (~3.6 chars per token holds well for code + prose)."""
    return 0 if not text else max(1, int(len(text) / 3.6))


def looks_like_identifier(q: str) -> bool:
    return bool(_IDENT_FULL.match(q.strip()))


def is_distinctive_identifier(tok: str) -> bool:
    """True for tokens unlikely to be ordinary prose words."""
    if len(tok) < 4:
        return False
    if "_" in tok.strip("_") or "." in tok or "::" in tok:
        return True
    return bool(re.search(r"[a-z][A-Z]|[A-Z]{2,}[a-z]", tok))


def fts_query(q: str, require_all: bool = False, max_terms: int = 24) -> str | None:
    """Build a safe FTS5 MATCH expression from free text or identifiers."""
    toks: dict[str, None] = {}
    for w in _WORD.findall(q):
        parts = split_ident(w)
        if len(parts) > 1:
            for p in parts:
                if len(p) > 1 and p not in STOPWORDS:
                    toks.setdefault(p)
        else:
            lw = w.lower().strip("_")
            if len(lw) > 1 and lw not in STOPWORDS:
                toks.setdefault(lw)
    for num in re.findall(r"\b\d{2,}\b", q):
        toks.setdefault(num)
    if not toks:
        return None
    joiner = " AND " if require_all else " OR "
    return joiner.join(f'"{t}"' for t in list(toks)[:max_terms])


def slugify(text: str, maxlen: int = 48) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", text.strip().lower()).strip("-")
    return (s[:maxlen].rstrip("-")) or "x"


def clip(text: str | None, n: int) -> str | None:
    if text is None or len(text) <= n:
        return text
    return text[:n] + f"\n... [truncated {len(text) - n} chars]"


def chunk_blocks(blocks: Iterable[str], max_chars: int = 1200) -> Iterator[str]:
    """Greedily pack paragraph-like blocks into chunks of about ``max_chars``."""
    buf: list[str] = []
    size = 0
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        while len(b) > max_chars * 2:  # hard-split pathological blocks
            cut = b.rfind(" ", 0, max_chars * 2)
            cut = cut if cut > max_chars else max_chars * 2
            if buf:
                yield "\n\n".join(buf)
                buf, size = [], 0
            yield b[:cut]
            b = b[cut:].strip()
        if size + len(b) > max_chars and buf:
            yield "\n\n".join(buf)
            buf, size = [], 0
        buf.append(b)
        size += len(b) + 2
    if buf:
        yield "\n\n".join(buf)


def first_line(text: str | None, n: int = 80) -> str:
    if not text:
        return ""
    line = text.strip().split("\n", 1)[0].strip()
    return line if len(line) <= n else line[: n - 1] + "…"


@contextmanager
def gc_paused():
    """Pause Python's cycle collector around a pass that builds millions of small lists it keeps.

    Each collection rescans everything kept so far, which cost 2.5 s of a 9.6 s resolve on AOSP. Memory is
    still freed by reference counting; cycles are collected once the pass ends."""
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()
