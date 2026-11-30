"""Git connector: clone / update any git remote and mine its history.

Works with every host that speaks git (GitHub, GitLab, Bitbucket, Azure
DevOps, Gitea, self-hosted, plain SSH) because it shells out to the user's own
``git`` - credentials, SSH keys and proxies behave exactly as they do in a
terminal.

History becomes a temporal layer on the graph::

    author -AUTHORED-> commit -MODIFIES-> file
    commit -REFERENCES-> issue          (#123, JIRA-456 in the subject)
    file   -CO_CHANGES-  file           (changed together more often than chance)

``CO_CHANGES`` exposes coupling that no static analysis can see (a handler and
its template, a model and its migration).
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .model import E, Extraction, K

_URL = re.compile(r"^(https?://|git@|ssh://|git://|file://)")
_ISSUE = re.compile(r"(?<![\w/])#(\d{1,7})\b|\b([A-Z][A-Z0-9]{1,9}-\d{1,7})\b")
MAX_FILES_FOR_COUPLING = 30


def is_git_url(uri: str) -> bool:
    return bool(_URL.match(uri)) and not uri.startswith(("http://localhost", "file:///dev")) or uri.endswith(".git")


def repo_name(uri: str) -> str:
    name = uri.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return re.sub(r"\.git$", "", name) or "repo"


def _git(root: str | None, *args: str, timeout: int = 600) -> str:
    cmd = ["git"] + (["-C", root] if root else []) + list(args)
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {r.stderr.decode('utf-8', 'replace')[:400]}")
    return r.stdout.decode("utf-8", "replace")


def clone_or_update(url: str, cache_dir: str, ref: str | None = None, depth: int | None = None) -> str:
    """Clone ``url`` into the cache (or fast-forward an existing clone)."""
    slug = f"{repo_name(url)}-{hashlib.sha1(url.encode()).hexdigest()[:10]}"
    dest = str(Path(cache_dir) / slug)
    if os.path.isdir(os.path.join(dest, ".git")):
        try:
            _git(dest, "fetch", "--tags", "--prune", "origin")
            target = ref or _git(dest, "rev-parse", "--abbrev-ref", "origin/HEAD").strip()
            _git(dest, "checkout", "-q", "--detach", target if not ref else ref)
            if not ref:
                _git(dest, "reset", "-q", "--hard", target)
        except RuntimeError:
            pass  # offline: keep working with what is cached
        return dest
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    args = ["clone", "-q"]
    if depth:
        args += ["--depth", str(depth)]
    if ref:
        args += ["--branch", ref]
    _git(None, *args, url, dest, timeout=3600)
    return dest


def is_repo(root: str) -> bool:
    return os.path.exists(os.path.join(root, ".git"))


def ls_files(root: str) -> list[str] | None:
    """Tracked + untracked-but-not-ignored files, or None if not a repo."""
    if not is_repo(root):
        return None
    try:
        out = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None
    return [p for p in out.split("\0") if p]


def head(root: str) -> str | None:
    try:
        return _git(root, "rev-parse", "HEAD").strip()
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None


def history(root: str, source: str, known_paths: set[str], max_commits: int = 2000) -> Extraction:
    ex = Extraction(extractor="git-history")
    try:
        out = _git(root, "log", "--no-merges", f"-n{max_commits}", "--no-renames", "--date=unix",
                   "--pretty=format:%x1e%H%x1f%an%x1f%ae%x1f%at%x1f%s", "--numstat")  # fmt: skip
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        ex.error = str(exc)
        return ex
    authors: dict[str, str] = {}
    issues: set[str] = set()
    file_commits: Counter = Counter()
    cooc: Counter = Counter()
    n_commits = 0
    for rec in out.split("\x1e"):
        if not rec.strip():
            continue
        head_line, _, rest = rec.partition("\n")
        f = head_line.split("\x1f")
        if len(f) < 5:
            continue
        sha, an, ae, at, subj = f[0], f[1], f[2].lower(), f[3], f[4]
        files: list[tuple[str, int]] = []
        ins = dels = 0
        for line in rest.split("\n"):
            p = line.split("\t")
            if len(p) != 3:
                continue
            a = int(p[0]) if p[0].isdigit() else 0
            d = int(p[1]) if p[1].isdigit() else 0
            ins += a
            dels += d
            files.append((p[2], a + d))
        try:
            ts = int(at)
        except ValueError:
            ts = 0
        cuid = f"{source}@{sha[:12]}"
        ex.node(cuid, K.COMMIT, sha[:10], subj[:200], None, None, None, None,
                {"sha": sha, "ts": ts, "date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d"),
                 "files": len(files), "insertions": ins, "deletions": dels},
                doc=subj[:500])  # fmt: skip
        n_commits += 1
        auid = f"author:{ae or an}"
        if auid not in authors:
            authors[auid] = an
            ex.node(auid, K.AUTHOR, an or ae, ae or an, shared=True)
        ex.edge(auid, cuid, E.AUTHORED, 1.0, "history")
        for m in _ISSUE.finditer(subj):
            key = f"#{m.group(1)}" if m.group(1) else m.group(2)
            iuid = f"issue:{source}{key}" if m.group(1) else f"issue:{key}"
            if iuid not in issues:
                issues.add(iuid)
                ex.node(iuid, K.ISSUE, key, key, shared=True)
            ex.edge(cuid, iuid, E.REFERENCES, 1.0, "history")
        present = [(p, n) for p, n in files if p in known_paths]
        for p, n in present:
            ex.edge(cuid, f"{source}:{p}", E.MODIFIES, 1.0, "history", None, max(1, n))
            file_commits[p] += 1
        if 2 <= len(present) <= MAX_FILES_FOR_COUPLING:
            ps = sorted(p for p, _ in present)
            for i in range(len(ps)):
                for j in range(i + 1, len(ps)):
                    cooc[(ps[i], ps[j])] += 1
    # logical coupling: cosine-style support, top partners per file
    per_file: dict[str, list[tuple[float, int, str]]] = defaultdict(list)
    for (a, b), c in cooc.items():
        if c < 2:
            continue
        conf = c / math.sqrt(file_commits[a] * file_commits[b])
        if conf >= 0.25:
            per_file[a].append((conf, c, b))
            per_file[b].append((conf, c, a))
    seen: set[tuple[str, str]] = set()
    for a, lst in per_file.items():
        for conf, c, b in sorted(lst, reverse=True)[:12]:
            key = (a, b) if a < b else (b, a)
            if key in seen:
                continue
            seen.add(key)
            ex.edge(f"{source}:{key[0]}", f"{source}:{key[1]}", E.CO_CHANGES, round(min(conf, 1.0), 3), "history",
                    None, c)  # fmt: skip
    return ex
