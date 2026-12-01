"""Measurement, so retrieval changes are judged by numbers rather than taste.

``localization_eval`` is a commit-replay benchmark in the tradition of bug
localisation research (bug report -> files changed by the fix): every commit
in the indexed history is a query (its subject line) with a gold answer (the
source files it modified). The graph is asked to rank files; we report how
often the gold files are near the top.

Caveats, stated up front: the code is indexed at HEAD, so it already contains
each change (true of most retrospective localisation benchmarks); commit
subjects are terser than issue reports; and history-derived signals are
switched off during the run so the answer cannot leak through the commit that
defines it. Use it to compare configurations, not as an absolute score.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable

from .api import Strata

_NOISE = re.compile(r"^(merge|bump|release|version|changelog|update changelog|typo|fix typo|lint|format|"
                    r"pre-commit|wip|revert|start \d|update requirements|update dependencies|docs?:|ci:|chore)\b", re.I)  # fmt: skip
_WORD = re.compile(r"[A-Za-z_]{3,}")
_META_PATH = re.compile(r"(^|/)(setup|conf|noxfile|conftest|fabfile|tasks)\.py$|^(docs?|examples?|scripts|benchmarks?)/")


def commit_cases(kg: Strata, source: str | None = None, max_files: int = 4, min_words: int = 4,
                 limit: int = 400) -> list[tuple[str, set[str]]]:  # fmt: skip
    """(query, gold file paths) pairs from the indexed git history."""
    q = ("SELECT c.id, c.qname, s.name FROM nodes c JOIN sources s ON s.id=c.source_id WHERE c.kind='commit'"
         + (" AND s.name=?" if source else "") + " ORDER BY json_extract(c.props,'$.ts') DESC")
    cases = []
    for cid, subject, _src in kg.store.db.execute(q, (source,) if source else ()):
        subject = (subject or "").strip()
        if _NOISE.match(subject) or len(_WORD.findall(subject)) < min_words:
            continue
        rows = kg.store.db.execute(
            "SELECT n.path, n.props FROM edges e JOIN nodes n ON n.id=e.dst WHERE e.src=? AND e.type='MODIFIES' "
            "AND n.kind='module'", (cid,)).fetchall()  # fmt: skip
        # gold = library code only: build scripts, doc config and examples are not localisation targets
        gold = {p for p, props in rows if not (props and ('"is_test"' in props)) and not _META_PATH.search(p)}
        if not gold or len(gold) > max_files:
            continue
        cases.append((re.sub(r"\s*\(#\d+\)\s*$", "", subject), gold))
        if len(cases) >= limit:
            break
    return cases


def localization_eval(kg: Strata, source: str | None = None, modes: Iterable[str] = ("bm25", "hybrid", "graph"),
                      ks: Iterable[int] = (1, 5, 10), limit: int = 400, params: dict | None = None) -> dict[str, Any]:  # fmt: skip
    cases = commit_cases(kg, source, limit=limit)
    ks = list(ks)
    out: dict[str, Any] = {"cases": len(cases), "source": source or "all"}
    for mode in modes:
        hit = {k: 0 for k in ks}
        full = {k: 0 for k in ks}
        rr = 0.0
        t0 = time.time()
        for query, gold in cases:
            ranked = [r["path"] for r in kg.locate(query, limit=max(ks), mode=mode, use_history=False, _params=params)]
            first = next((i for i, p in enumerate(ranked) if p in gold), None)
            if first is not None:
                rr += 1.0 / (first + 1)
            for k in ks:
                top = set(ranked[:k])
                hit[k] += bool(top & gold)
                full[k] += gold <= top
        n = max(len(cases), 1)
        out[mode] = {**{f"hit@{k}": round(hit[k] / n, 3) for k in ks}, **{f"all@{k}": round(full[k] / n, 3) for k in ks},
                     "mrr": round(rr / n, 3), "ms_per_query": round((time.time() - t0) * 1000 / n, 1)}  # fmt: skip
    return out
