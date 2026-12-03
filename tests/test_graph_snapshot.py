"""The saved graph snapshot (graph.db.csr) must give the same graph, and never a stale or broken one."""
from __future__ import annotations

import os

import numpy as np
from test_langs import build

from strata.api import Strata
from strata.graph import Graph

FILES = {"a.py": "def f():\n    return g()\n\ndef g():\n    return 1\n", "b.py": "from a import f\n\ndef h():\n    return f()\n"}


def arrays(g: Graph) -> list:
    return [g.ids, g.kind, *g.fwd, *g.rev, g.e_src, g.e_dst, g.e_type, g.e_conf, g.is_test, g.in_tests, g.kinds, g.etypes]


def same(a: Graph, b: Graph) -> bool:
    return all((x == y) if isinstance(x, list) else np.array_equal(x, y) for x, y in zip(arrays(a), arrays(b)))


def test_snapshot_round_trip_and_staleness(tmp_path, monkeypatch):
    kg = build(tmp_path, FILES)
    path = kg.store.path + ".csr"
    g1 = kg.graph                                   # built from SQLite, then saved
    assert os.path.exists(path) and not hasattr(g1, "_mm")
    g2 = Graph(kg.store)                            # a new process would load it
    assert hasattr(g2, "_mm") and same(g1, g2)
    assert kg.callers("a.g")["callers"] and kg.impact("a.g")["summary"]["direct"] >= 1
    # a change moves the version and the token: the old snapshot is not used, a new one is written
    (tmp_path / "p" / "c.py").write_text("from a import g\n\ndef k():\n    return g()\n")
    kg.index(str(tmp_path / "p"), name="p", history=False)
    g3 = Graph(kg.store)
    assert not hasattr(g3, "_mm") and g3.n > g1.n
    assert hasattr(Graph(kg.store), "_mm")
    # a graph rebuilt from scratch starts at version 1 again: the token tells it apart
    kg.close()
    for f in (kg.store.path,):
        os.remove(f)
    kg2 = Strata(str(tmp_path / "p.db"))
    kg2.index(str(tmp_path / "p"), name="p", history=False)
    g4 = Graph(kg2.store)
    assert not hasattr(g4, "_mm") and g4.n == g3.n
    # a broken file is ignored (and replaced)
    with open(path, "r+b") as f:
        f.seek(40)
        f.write(b"garbage" * 20)
    kg2.store.bump_version()
    kg2.store.meta_set("graph_token", "x")
    g5 = Graph(kg2.store)
    assert not hasattr(g5, "_mm") and same(g4, g5)
    open(path, "wb").write(b"STRATACSR\x01" + b"\xff" * 8)
    g6 = Graph(kg2.store)
    assert not hasattr(g6, "_mm") and same(g4, g6)
    # a folder that cannot be written to: the graph is built, nothing fails
    os.remove(path)
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("read-only")))
    g7 = Graph(kg2.store)
    assert same(g4, g7) and not os.path.exists(path)
    assert not [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]
    # switched off
    monkeypatch.undo()
    monkeypatch.setenv("STRATA_GRAPH_CACHE", "0")
    assert not hasattr(Graph(kg2.store), "_mm") and not os.path.exists(path)
