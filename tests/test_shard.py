"""Sharded indexing must build exactly the graph an unsharded run builds."""
from __future__ import annotations

import sqlite3

from conftest import build_workspace, w

from strata.api import Strata
from strata.shard import plan


def snapshot(path: str) -> dict:
    d = sqlite3.connect(path)
    uid = dict(d.execute("SELECT id, uid FROM nodes"))
    out = {
        "nodes": set(d.execute("SELECT uid, kind, name, qname, path, start_line, end_line, lang, props FROM nodes")),
        "edges": {(uid[s], uid[t], ty, round(c, 4), o, n) for s, t, ty, c, o, n in
                  d.execute("SELECT src, dst, type, confidence, origin, count FROM edges")},  # fmt: skip
        "texts": {(uid[i], b) for i, b in d.execute("SELECT node_id, data FROM texts")},
        "artifacts": set(d.execute("SELECT path, sha, size, extractor, error FROM artifacts")),
        "refs": d.execute("SELECT coalesce(sum(n), 0) FROM refpacks").fetchone()[0],
        "fts_totals": d.execute("SELECT block FROM fts_data WHERE id=1").fetchone()[0],
    }
    for q in ("order", "customer", "price"):
        out[f"fts:{q}"] = sorted((round(s, 9), uid[i]) for i, s in
                                 d.execute("SELECT rowid, bm25(fts) FROM fts WHERE fts MATCH ?", (q,)))  # fmt: skip
    d.close()
    return out


def index(db: str, root: str, shard: str) -> list[dict]:
    kg = Strata(db)
    reps = kg.index(root, name="shop", workers=2, options={"shard": shard, "shard_files": 4})
    kg.close()
    return reps


def test_plan_cuts_runs_at_folder_changes():
    paths = [f"a/{i}.py" for i in range(5)] + [f"b/{i}.py" for i in range(3)] + ["c/x.py", "c/y.py"]
    groups = plan(paths, 4)
    assert [p for g in groups for p in g] == paths          # consecutive, nothing lost or reordered
    assert all(len(g) <= 4 for g in groups)
    assert groups[-1] == ["c/x.py", "c/y.py"]                # cut where the folder changes, not mid-folder


def test_sharded_index_equals_unsharded(tmp_path):
    root = build_workspace(tmp_path / "ws")
    a, b = str(tmp_path / "a.db"), str(tmp_path / "b.db")
    index(a, str(root), "off")
    rep = index(b, str(root), "on")[0]
    assert rep["shards"] > 1
    assert snapshot(a) == snapshot(b)
    # an incremental run (one file edited, one removed, one added) stays identical too
    w(root, "src/shop/added.py", "from shop.models import Order\n\ndef total(o: Order):\n    return o\n")
    api = root / "src" / "shop" / "api.py"
    api.write_text(api.read_text() + "\n\ndef extra():\n    return 1\n")
    victim = next(p for p in sorted(root.rglob("*.md")))
    victim.unlink()
    index(a, str(root), "off")
    index(b, str(root), "on")
    assert snapshot(a) == snapshot(b)
    assert not list(tmp_path.glob("strata-shards-*"))       # staging databases are cleaned up
