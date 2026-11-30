"""Export the graph for other tools: JSON Lines, Neo4j bulk-import CSV, GraphML.

The graph is not a walled garden - if you want it in Neo4j, Memgraph, Kuzu,
NetworkX or a notebook, export it and load it there.
"""
from __future__ import annotations

import csv
import json
import os
from xml.sax.saxutils import escape, quoteattr

from .store import Store

_NODE_Q = "SELECT id, uid, kind, name, qname, path, start_line, end_line, lang, props FROM nodes ORDER BY id"
_EDGE_Q = ("SELECT s.uid, d.uid, e.type, e.confidence, e.origin, e.line, e.count FROM edges e "
           "JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst")  # fmt: skip


def export_jsonl(store: Store, path: str) -> dict:
    n = m = 0
    with open(path, "w", encoding="utf-8") as f:
        for r in store.db.execute(_NODE_Q):
            rec = {"t": "node", "uid": r[1], "kind": r[2], "name": r[3], "qname": r[4], "path": r[5], "start": r[6],
                   "end": r[7], "lang": r[8], "props": json.loads(r[9]) if r[9] else {}}  # fmt: skip
            f.write(json.dumps({k: v for k, v in rec.items() if v not in (None, {})}, ensure_ascii=False) + "\n")
            n += 1
        for r in store.db.execute(_EDGE_Q):
            f.write(json.dumps({"t": "edge", "src": r[0], "dst": r[1], "type": r[2], "confidence": r[3],
                                "origin": r[4], "line": r[5], "count": r[6]}, ensure_ascii=False) + "\n")  # fmt: skip
            m += 1
    return {"file": path, "nodes": n, "edges": m}


def export_neo4j_csv(store: Store, out_dir: str) -> dict:
    """Files for ``neo4j-admin database import full --nodes=nodes.csv --relationships=edges.csv``."""
    os.makedirs(out_dir, exist_ok=True)
    n = m = 0
    with open(os.path.join(out_dir, "nodes.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["uid:ID", "name", "qname", "path", "start_line:int", "end_line:int", "lang", "props", ":LABEL"])
        for r in store.db.execute(_NODE_Q):
            w.writerow([r[1], r[3], r[4] or "", r[5] or "", r[6] if r[6] is not None else "",
                        r[7] if r[7] is not None else "", r[8] or "", r[9] or "", r[2].capitalize()])  # fmt: skip
            n += 1
    with open(os.path.join(out_dir, "edges.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([":START_ID", ":END_ID", ":TYPE", "confidence:float", "origin", "line:int", "count:int"])
        for r in store.db.execute(_EDGE_Q):
            w.writerow([r[0], r[1], r[2], r[3], r[4], r[5] if r[5] is not None else "", r[6]])
            m += 1
    return {"dir": out_dir, "nodes": n, "edges": m}


def export_graphml(store: Store, path: str) -> dict:
    n = m = 0
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n<graphml xmlns="http://graphml.graphdrawing.org/xmlns">\n')
        for key, dom, typ in (("kind", "node", "string"), ("name", "node", "string"), ("qname", "node", "string"),
                              ("path", "node", "string"), ("type", "edge", "string"), ("confidence", "edge", "double"),
                              ("origin", "edge", "string")):  # fmt: skip
            f.write(f'<key id="{key}" for="{dom}" attr.name="{key}" attr.type="{typ}"/>\n')
        f.write('<graph edgedefault="directed">\n')
        for r in store.db.execute(_NODE_Q):
            f.write(f"<node id={quoteattr(r[1])}>")
            for key, val in (("kind", r[2]), ("name", r[3]), ("qname", r[4]), ("path", r[5])):
                if val:
                    f.write(f'<data key="{key}">{escape(str(val))}</data>')
            f.write("</node>\n")
            n += 1
        for r in store.db.execute(_EDGE_Q):
            f.write(f"<edge source={quoteattr(r[0])} target={quoteattr(r[1])}><data key=\"type\">{r[2]}</data>"
                    f'<data key="confidence">{r[3]}</data><data key="origin">{r[4]}</data></edge>\n')  # fmt: skip
            m += 1
        f.write("</graph>\n</graphml>\n")
    return {"file": path, "nodes": n, "edges": m}
