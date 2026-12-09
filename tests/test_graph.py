"""End-to-end tests over the multi-domain workspace built in conftest.py."""
from __future__ import annotations

import io
import json
import os
import time

import pytest

from strata.api import NotFound, Strata
from strata.query.cypher import CypherError


def edges(kg: Strata, etype: str) -> set[tuple[str, str]]:
    q = ("SELECT s.uid, d.uid FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst WHERE e.type=?")
    return {(a.replace("shop:", ""), b.replace("shop:", "")) for a, b in kg.store.db.execute(q, (etype,))}


def conf(kg: Strata, src: str, etype: str, dst: str) -> float | None:
    r = kg.store.db.execute(
        "SELECT e.confidence FROM edges e JOIN nodes s ON s.id=e.src JOIN nodes d ON d.id=e.dst "
        "WHERE s.uid=? AND e.type=? AND d.uid=?", (f"shop:{src}", etype, f"shop:{dst}")).fetchone()
    return r[0] if r else None


# ------------------------------------------------------------------ python
def test_python_call_through_attribute_type(kg):
    # self.db.execute(...) where self.db = db or connect(); db: Database | None
    assert ("src/shop/api.py::OrderService.get_order", "src/shop/db.py::Database.execute") in edges(kg, "CALLS")


def test_python_inherited_method_and_override(kg):
    calls = edges(kg, "CALLS")
    assert ("src/shop/api.py::OrderService.get_order", "src/shop/base.py::BaseService.log") in calls
    assert ("src/shop/api.py::OrderService.handle", "src/shop/base.py::BaseService.validate") in calls
    assert ("src/shop/api.py::OrderService.handle", "src/shop/base.py::BaseService.handle") in edges(kg, "OVERRIDES")
    assert ("src/shop/api.py::OrderService", "src/shop/base.py::BaseService") in edges(kg, "INHERITS")


def test_python_return_type_inference(kg):
    # svc = make_service(); svc.get_order(1)  -> resolved through the return annotation
    assert conf(kg, "tests/test_etl.py::test_get_order", "CALLS", "src/shop/api.py::OrderService.get_order") == 0.8


def test_python_reexport_and_constant_read(kg):
    assert ("src/shop/__init__.py", "src/shop/api.py") in edges(kg, "IMPORTS")
    assert ("src/shop/etl.py::build_daily_revenue", "src/shop/db.py::MAX_RETRIES") in edges(kg, "READS")


def test_externals_are_kept_separate(kg):
    n = kg.resolve("ext:pandas.read_csv")
    assert n.kind == "external"
    assert ("pyproject.toml", "ext:pandas") in edges(kg, "DEPENDS_ON")


# ----------------------------------------------------------- other languages
def test_typescript_import_aware_resolution(kg):
    calls = edges(kg, "CALLS")
    assert ("web/src/client.ts::OrderClient.render", "web/src/util.ts::formatAmount") in calls  # aliased import
    assert ("web/src/client.ts::OrderClient.fetchOrder", "web/src/http.ts::HttpClient.get") in calls  # this.http.get
    assert ("web/src/client.ts::OrderClient", "web/src/http.ts::HttpClient") in edges(kg, "INHERITS")


def test_go_packages_and_receivers(kg):
    calls = edges(kg, "CALLS")
    assert ("svc/main.go::main", "svc/store/store.go::New") in calls  # store.New() through the import
    # `s.Get(1)` on an untyped local with a short, common method name is deliberately NOT guessed
    assert ("svc/main.go::main", "svc/store/store.go::Store.Get") not in calls
    assert ("svc/store/store.go::Store.Get", "svc/store/store.go::Store.lookup") in calls
    assert ("svc/store/store.go::Store", "svc/store/store.go::Store.Get") in edges(kg, "CONTAINS")
    assert kg.node("svc/store/store.go::Store.Get")["doc"].startswith("Get returns")


# ------------------------------------------------------------- code <-> data
def test_embedded_sql_links_code_to_tables(kg):
    reads, writes = edges(kg, "READS"), edges(kg, "WRITES")
    assert ("src/shop/api.py::OrderService.get_order", "sql/schema.sql::orders") in reads
    assert ("src/shop/etl.py::build_daily_revenue", "sql/schema.sql::daily_revenue") in writes
    assert ("src/shop/etl.py::build_daily_revenue", "sql/schema.sql::customers") in reads
    # lineage recovered from the INSERT ... SELECT inside the Python string
    assert ("sql/schema.sql::daily_revenue", "sql/schema.sql::orders") in edges(kg, "DERIVES_FROM")


def test_file_and_column_literals(kg):
    assert ("src/shop/etl.py::load_orders", "data/orders.csv") in edges(kg, "READS")
    assert ("src/shop/etl.py::load_orders", "data/orders.csv::orders.customer_id") in edges(kg, "USES_COLUMN")
    assert ("src/shop/etl.py::export_report", "lake/clicks/::clicks") in edges(kg, "WRITES")


# ----------------------------------------------------------------- data
def test_ddl_schema_fk_and_view_column_lineage(kg):
    assert ("sql/schema.sql::orders.customer_id", "sql/schema.sql::customers.id") in edges(kg, "FOREIGN_KEY")
    lin = edges(kg, "DERIVES_FROM")
    assert ("sql/schema.sql::customer_ltv", "sql/schema.sql::orders") in lin
    # through the CTE: lifetime_value = SUM(p.amt), p.amt = orders.amount
    assert ("sql/schema.sql::customer_ltv.lifetime_value", "sql/schema.sql::orders.amount") in lin
    col = kg.resolve("sql/schema.sql::orders.customer_id")
    assert col.props["not_null"] is True


def test_dbt_models(kg):
    lin = edges(kg, "DERIVES_FROM")
    assert ("sql/models/fct_revenue.sql::fct_revenue", "sql/models/stg_orders.sql::stg_orders") in lin
    assert ("sql/models/stg_orders.sql::stg_orders.order_id", "sql/schema.sql::orders.id") in lin


def test_csv_profile_and_joinability(kg):
    t = kg.resolve("data/orders.csv::orders")
    assert t.props["rows"] == 200 and t.props["n_columns"] == 4
    c = kg.resolve("data/orders.csv::orders.amount")
    assert c.props["type"] == "float"
    email = kg.resolve("data/customers.csv::customers.email")
    assert "examples" not in email.props and email.props["sensitive_name"]
    # orders.customer_id values are a subset of customers.id values
    assert conf(kg, "data/orders.csv::orders.customer_id", "JOINABLE", "data/customers.csv::customers.id") >= 0.9


def test_same_table_described_in_several_places(kg):
    same = edges(kg, "SAME_AS")
    assert ("data/orders.csv::orders", "sql/schema.sql::orders") in same or \
           ("sql/schema.sql::orders", "data/orders.csv::orders") in same


def test_excel_sheets_and_formula_lineage(kg):
    assert ("data/finance.xlsx::Revenue", "data/finance.xlsx::Costs") in edges(kg, "DERIVES_FROM")
    assert kg.resolve("data/finance.xlsx::Revenue.margin").props["type"] == "formula"


def test_sqlite_database(kg):
    assert ("data/app.db::orders.customer_id", "data/app.db::customers.id") in edges(kg, "FOREIGN_KEY")
    assert ("data/app.db::big_orders.amount", "data/app.db::orders.amount") in edges(kg, "DERIVES_FROM")
    assert kg.resolve("data/app.db::orders").props["rows"] == 2


def test_lake_tables(kg):
    delta = kg.resolve("lake/events/::events")
    assert delta.props["format"] == "delta" and delta.props["rows"] == 200 and delta.props["version"] == 1
    assert delta.props["partition_columns"] == ["event_date"]
    assert kg.resolve("lake/events/::events.payload").props["type"] == "map<string,string>"
    ice = kg.resolve("lake/inventory/::inventory")
    assert ice.props["format"] == "iceberg" and ice.props["rows"] == 5000
    assert kg.resolve("lake/inventory/::inventory.sku").props["pk"] is True
    pq = kg.resolve("lake/clicks/::clicks")
    assert pq.props["rows"] == 100 and pq.props["partition_columns"] == ["date"]
    # the table directory is one artifact, not one per data file
    n = kg.store.db.execute("SELECT count(*) FROM artifacts WHERE path LIKE 'lake/clicks/%'").fetchone()[0]
    assert n == 1


# ----------------------------------------------------------------- docs
def test_docs_link_to_code_and_data(kg):
    docs = edges(kg, "DOCUMENTS")
    assert ("docs/api.rst::§api-reference/services", "src/shop/api.py::OrderService") in docs
    assert ("docs/api.rst::§api-reference/etl", "src/shop/etl.py::build_daily_revenue") in docs
    m = edges(kg, "MENTIONS")
    assert ("docs/api.rst::§api-reference/services~1", "src/shop/api.py::OrderService.get_order") in m
    assert ("docs/architecture.md::§shop-architecture/revenue-pipeline~1", "sql/schema.sql::daily_revenue") in m
    assert ("docs/architecture.md::§shop-architecture/revenue-pipeline~1", "sql/schema.sql") in edges(kg, "LINKS_TO")
    # Sphinx role beats plain prose
    assert conf(kg, "docs/api.rst::§api-reference/services~1", "MENTIONS", "src/shop/etl.py::load_orders") > \
        conf(kg, "docs/notes.txt::§~1", "MENTIONS", "src/shop/etl.py::load_orders")


@pytest.mark.parametrize("doc,target", [
    ("docs/runbook.pdf", "src/shop/etl.py::build_daily_revenue"),
    ("docs/spec.docx", "src/shop/api.py::make_service"),
    ("docs/guide.html", "sql/schema.sql::customer_ltv"),
    ("notebooks/analysis.ipynb", "sql/schema.sql::daily_revenue"),
])
def test_every_doc_format_is_linked(kg, doc, target):
    assert any(a.startswith(doc) and b == target for a, b in edges(kg, "MENTIONS"))


def test_pdf_sections(kg):
    names = [r[0] for r in kg.store.db.execute("SELECT name FROM nodes WHERE kind='section' AND path='docs/runbook.pdf'")]
    assert "1 Incident response" in names and "2 Data backfill" in names
    assert kg.resolve("docs/runbook.pdf").props["pages"] == 2


def test_notebook_code_is_analysed(kg):
    assert ("notebooks/analysis.ipynb::top_customers", "src/shop/etl.py::load_orders") in edges(kg, "CALLS")


# ---------------------------------------------------------- tests + history
def test_tests_edges(kg):
    t = edges(kg, "TESTS")
    assert ("tests/test_etl.py::test_build_daily_revenue", "src/shop/etl.py::build_daily_revenue") in t
    assert ("tests/test_etl.py::TestService.test_handle", "src/shop/api.py::OrderService.handle") in t


def test_git_history(kg):
    assert ("src/shop/api.py", "src/shop/etl.py") in edges(kg, "CO_CHANGES")
    r = kg.query('MATCH (a:author)-[:AUTHORED]->(c:commit)-[:MODIFIES]->(f {path:"src/shop/api.py"}) '
                 "RETURN a.name, count(c) AS n")
    assert r["rows"] == [["Ada", 4]]
    r = kg.query('MATCH (c:commit)-[:REFERENCES]->(i:issue) RETURN DISTINCT i.name ORDER BY i.name')
    assert ["#40"] in r["rows"] and ["SHOP-7"] in r["rows"]


# ---------------------------------------------------------------- queries
def test_multi_hop_across_domains(kg):
    # doc passage -> function it mentions -> table it writes -> upstream table -> its foreign key target
    r = kg.query(
        'MATCH (d:chunk)-[:MENTIONS]->(f:function)-[:WRITES]->(t:table)-[:DERIVES_FROM]->(src:table)'
        '-[:CONTAINS]->(c:column)-[:FOREIGN_KEY]->(pk:column) '
        'WHERE d.path = "docs/runbook.pdf" RETURN DISTINCT f.name, t.name, src.name, c.name, pk.qname')
    assert ["build_daily_revenue", "daily_revenue", "orders", "customer_id", "customers.id"] in r["rows"]


def test_variable_length_and_paths(kg):
    r = kg.query('MATCH (t:test)-[:CALLS*1..4]->(m {name:"execute"}) RETURN DISTINCT t.name ORDER BY t.name')
    assert [x[0] for x in r["rows"]] == ["test_build_daily_revenue", "test_get_order", "test_handle"]
    r = kg.query('MATCH p = (a {name:"test_handle"})-[:CALLS*1..4]->(b {name:"execute"}) RETURN p, length(p) ORDER BY length(p) LIMIT 1')
    assert r["rows"][0][1] == 3 and r["rows"][0][0].count("-[CALLS]->") == 3


def test_aggregation_order_and_filters(kg):
    r = kg.query('MATCH (f:callable)<-[c:CALLS]-(x) WHERE c.confidence >= 0.8 AND NOT f.path STARTS WITH "tests" '
                 'RETURN f.name AS name, count(DISTINCT x) AS callers ORDER BY callers DESC, name LIMIT 3')
    assert r["columns"] == ["name", "callers"] and r["rows"][0][1] >= r["rows"][1][1]
    r = kg.query('MATCH (c:column) WHERE c.name IN ["customer_id"] AND c.pk IS NULL RETURN count(*) AS n')
    assert r["rows"][0][0] >= 5
    r = kg.query('MATCH (n:class) WHERE n.name =~ "Order.*" RETURN collect(n.name) AS names')
    assert sorted(r["rows"][0][0]) == ["Order", "OrderClient", "OrderService"]


def test_query_errors_are_helpful(kg):
    with pytest.raises(CypherError, match="unknown label"):
        kg.query("MATCH (n:klass) RETURN n")
    with pytest.raises(CypherError, match="not supported"):
        kg.query("MATCH (n) DELETE n")
    with pytest.raises(CypherError, match="unknown relationship type"):
        kg.query("MATCH (a)-[:NOPE]->(b) RETURN a")


def test_query_budget_truncates_instead_of_hanging(kg):
    from strata.query.cypher import Cypher

    res = Cypher(kg.store, kg.graph).run("MATCH p = (a)-[*1..6]-(b) RETURN count(*) AS n", max_steps=5000)
    assert res["truncated"] is True


# ------------------------------------------------------------------- api
def test_search_finds_by_name_and_by_meaning(kg):
    assert kg.search("OrderService.get_order")[0]["qname"] == "shop.api.OrderService.get_order"
    top = [h["name"] for h in kg.search("rebuild the nightly revenue aggregate", limit=5)]
    assert "build_daily_revenue" in top
    assert all(h["kind"] == "table" for h in kg.search("orders", kinds=["table"]))


def test_paths_between_domains(kg):
    res = kg.paths("docs/runbook.pdf", "sql/schema.sql::orders.amount")
    assert res["paths"] and res["paths"][0]["length"] <= 6


def test_impact_of_a_table(kg):
    imp = kg.impact("sql/schema.sql::orders", depth=3, min_conf=0.5)
    direct = {d["name"] for d in imp["direct_dependents"]}
    assert {"get_order", "build_daily_revenue", "customer_ltv", "daily_revenue"} <= direct
    assert "test_build_daily_revenue" in {t["name"] for t in imp["tests_to_run"]}
    assert any(d["uid"].startswith("shop:docs/architecture.md") for d in imp["docs_to_review"])


def test_impact_follows_dynamic_dispatch(kg):
    imp = kg.impact("shop.db.Database.execute", depth=4)
    names = {d["name"] for d in imp["direct_dependents"] + imp["transitive_dependents"]}
    assert {"get_order", "build_daily_revenue", "handle", "main"} <= names
    assert all("because" in d for d in imp["transitive_dependents"])


def test_context_respects_budget(kg):
    ctx = kg.context("fix the daily revenue rebuild", budget_tokens=700)
    assert ctx["tokens"] <= 800
    assert "build_daily_revenue" in ctx["text"] and "INSERT INTO daily_revenue" in ctx["text"]


def test_node_and_resolution(kg):
    n = kg.node("OrderService.handle")
    assert n["loc"].startswith("src/shop/api.py:") and "def handle" in n["code"]
    assert "CALLS out" in n["relations"]
    with pytest.raises(NotFound):
        kg.node("definitely_not_a_thing_zzz")


def test_overview(kg):
    o = kg.overview()
    assert o["languages"]["python"] >= 6 and "go" in o["languages"] and "typescript" in o["languages"]
    assert "src/shop/etl.py" in o["entry_points"]


# ------------------------------------------------------------ incremental
def test_incremental_reindex(workspace, tmp_path):
    kg = Strata(str(tmp_path / "g.db"))
    first = kg.index(str(workspace), name="shop", history=False)[0]
    assert first["indexed"] > 20
    again = kg.index(str(workspace), name="shop", history=False)[0]
    assert again["indexed"] == 0 and again["finalize"] == {"skipped": "no changes"}
    extra = workspace / "src/shop/extra.py"
    extra.write_text("from .api import make_service\n\ndef run_extra():\n    return make_service()\n")
    try:
        third = kg.index(str(workspace), name="shop", history=False)[0]
        assert third["indexed"] == 1
        assert kg.query('MATCH (f {name:"run_extra"})-[:CALLS]->(g) RETURN g.name')["rows"] == [["make_service"]]
    finally:
        extra.unlink()
    fourth = kg.index(str(workspace), name="shop", history=False)[0]
    assert fourth["removed"] == 1
    assert kg.query('MATCH (f {name:"run_extra"}) RETURN count(*) AS n')["rows"] == [[0]]
    kg.close()


# ------------------------------------------------------------- connectors
def test_remote_filesystem_via_fsspec(tmp_path):
    import fsspec

    fs = fsspec.filesystem("memory")
    fs.pipe("/lakehouse/sales/region=eu/part-0.csv", b"x")  # ignored: not a known lake layout
    fs.pipe("/lakehouse/raw/users.csv", b"user_id,plan\n1,free\n2,pro\n3,pro\n")
    import pyarrow as pa
    import pyarrow.parquet as pq

    buf = io.BytesIO()
    pq.write_table(pa.table({"user_id": [1, 2, 3], "spend": [1.0, 2.5, 3.0]}), buf)
    fs.pipe("/lakehouse/facts/dt=2024-01-01/part-0.parquet", buf.getvalue())
    kg = Strata(str(tmp_path / "g.db"))
    rep = kg.index("memory://lakehouse", name="lake")[0]
    assert rep["lake_tables"] == 1 and rep["errors"] == 0
    assert kg.resolve("lake:facts/::facts").props["partition_columns"] == ["dt"]
    assert kg.resolve("lake:raw/users.csv::users.plan").props["distinct"] == 2
    kg.close()


def test_database_via_sqlalchemy(workspace, tmp_path):
    kg = Strata(str(tmp_path / "g.db"))
    rep = kg.index(f"sqlite:///{workspace / 'data/app.db'}", name="appdb")[0]
    assert rep["tables"] == 3
    r = kg.query("MATCH (c:column)-[:FOREIGN_KEY]->(p:column) RETURN c.qname, p.qname")
    assert r["rows"] == [["orders.customer_id", "customers.id"]]
    assert kg.query("MATCH (v:table {name:'big_orders'})-[:DERIVES_FROM]->(t) RETURN t.name")["rows"] == [["orders"]]
    kg.close()


def test_credentials_never_stored():
    from strata.extract.data import mask_url

    assert mask_url("postgresql://bob:s3cret@db.internal:5432/app") == "postgresql://bob:***@db.internal:5432/app"


# ------------------------------------------------------------ mcp + export
def test_mcp_server_protocol(kg):
    from strata.mcp_server import Server

    srv = Server.__new__(Server)
    Server.__init__(srv, kg.store.path)
    init = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
    assert init["result"]["protocolVersion"] == "2025-03-26" and "tools" in init["result"]["capabilities"]
    assert srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    tools = srv.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
    assert {"kg_search", "kg_context", "kg_impact", "kg_query", "kg_paths"} <= {t["name"] for t in tools}
    assert all(t["inputSchema"]["type"] == "object" for t in tools)
    call = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "kg_neighbors", "arguments": {"ref": "shop.db.Database.execute", "types": ["CALLS"]}}})
    body = json.loads(call["result"]["content"][0]["text"])
    assert call["result"]["isError"] is False and body["groups"]["CALLS in"]["total"] >= 2
    bad = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "kg_node", "arguments": {}}})
    assert bad["result"]["isError"] is True
    assert srv.handle({"jsonrpc": "2.0", "id": 5, "method": "nope"})["error"]["code"] == -32601
    out = io.StringIO()
    srv.serve(io.StringIO('{"jsonrpc":"2.0","id":9,"method":"ping"}\nnot json\n'), out)
    lines = [json.loads(x) for x in out.getvalue().strip().split("\n")]
    assert lines[0] == {"jsonrpc": "2.0", "id": 9, "result": {}} and lines[1]["error"]["code"] == -32700


def test_exports(kg, tmp_path):
    from strata import export

    r = export.export_jsonl(kg.store, str(tmp_path / "g.jsonl"))
    st = kg.stats()
    assert r["nodes"] == st["nodes"] and r["edges"] == st["edges"]
    export.export_neo4j_csv(kg.store, str(tmp_path / "neo"))
    assert (tmp_path / "neo/nodes.csv").read_text().startswith("uid:ID,")
    export.export_graphml(kg.store, str(tmp_path / "g.graphml"))
    import xml.etree.ElementTree as ET

    ET.parse(tmp_path / "g.graphml")


def test_every_edge_has_valid_confidence_and_origin(kg):
    bad = kg.store.db.execute(
        "SELECT count(*) FROM edges WHERE confidence <= 0 OR confidence > 1 "
        "OR origin NOT IN ('extracted','resolved','inferred','history')").fetchone()[0]
    assert bad == 0
    dangling = kg.store.db.execute(
        "SELECT count(*) FROM edges WHERE src NOT IN (SELECT id FROM nodes) OR dst NOT IN (SELECT id FROM nodes)").fetchone()[0]
    assert dangling == 0


# --------------------------------------------------- research-driven additions
def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb(num: int, value) -> bytes:
    if isinstance(value, int):
        return _pb_varint(num << 3) + _pb_varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _pb_varint(num << 3 | 2) + _pb_varint(len(data)) + data


def _occ(line: int, c0: int, c1: int, symbol: str, definition: bool = False) -> bytes:
    rng = b"".join(_pb_varint(x) for x in (line, c0, c1))
    return _pb(2, _pb(1, rng) + _pb(2, symbol) + (_pb(3, 1) if definition else b""))


def test_scip_index_overrides_heuristics(tmp_path):
    """A compiler index decides what a reference points at; Strata keeps the edge typing."""
    from strata import scip

    repo = tmp_path / "repo"
    w = lambda rel, text: ((repo / rel).parent.mkdir(parents=True, exist_ok=True), (repo / rel).write_text(text))
    w("src/a.ts", "export function save(x: number) { return x; }\nexport function load() { return 1; }\n")
    w("src/b.ts", "export function save(x: string) { return x; }\n")
    # `store.save(1)`: receiver is untyped, two functions are called save -> heuristics must not guess
    w("src/main.ts", "import { readFile } from 'node:fs';\ndeclare const store: any;\n"
                     "export function run() {\n  store.save(1);\n  readFile('x');\n}\n")
    sym_b = "scip-typescript npm demo 1.0.0 src/`b.ts`/save()."
    sym_fs = "scip-typescript npm @types/node 20.0.0 `fs.d.ts`/`\"node:fs\"`/readFile()."
    doc_b = _pb(1, "src/b.ts") + _occ(0, 16, 20, sym_b, definition=True)
    doc_main = _pb(1, "src/main.ts") + _occ(3, 8, 12, sym_b) + _occ(4, 2, 10, sym_fs)
    (repo / "index.scip").write_bytes(_pb(2, doc_b) + _pb(2, doc_main))

    kg = Strata(str(tmp_path / "g.db"))
    rep = kg.index(str(repo), name="demo", history=False)[0]  # index.scip is detected automatically
    assert rep["scip"]["references"] == 2 and rep["finalize"]["resolve"]["oracle_resolved"] == 2
    rows = kg.query('MATCH (f {name:"run"})-[r:CALLS]->(g) RETURN g.uid, r.confidence ORDER BY g.uid')["rows"]
    assert rows == [["demo:src/b.ts::save", 1.0], ["ext:@types/node.node:fs.readFile", 1.0]]
    assert scip.parse_symbol(sym_fs) == ("@types/node", "20.0.0", ["fs.d.ts", '"node:fs"', "readFile"])
    # without the index the ambiguous call is left unbound rather than guessed
    kg2 = Strata(str(tmp_path / "g2.db"))
    (repo / "index.scip").unlink()
    kg2.index(str(repo), name="demo", history=False)
    rows = kg2.query('MATCH (f {name:"run"})-[:CALLS]->(g) RETURN g.uid')["rows"]
    assert rows == [["ext:node:fs.readFile"]]  # external through the import binding, nothing invented for save()
    kg.close()
    kg2.close()


def test_external_import_binding_is_never_bound_in_repo(tmp_path):
    repo = tmp_path / "r"
    (repo / "src").mkdir(parents=True)
    (repo / "src/local.ts").write_text("export function once(x: any) { return x; }\n")
    (repo / "src/use.ts").write_text("import { once } from 'node:events';\nimport './local';\n"
                                     "export function go(e: any) { return once(e); }\n")
    kg = Strata(str(tmp_path / "g.db"))
    kg.index(str(repo), name="r", history=False)
    assert kg.query('MATCH (f {name:"go"})-[:CALLS]->(g) RETURN g.uid')["rows"] == [["ext:node:events.once"]]
    kg.close()


def test_locate_ranks_files_for_a_task(kg):
    res = kg.locate("rebuild the daily revenue aggregate from orders")
    assert res[0]["path"] == "src/shop/etl.py" and res[0]["symbols"][0]["name"] == "build_daily_revenue"
    assert all("tests/" not in r["path"] for r in res)
    # the identifier named in the task wins even when the rest of the text points elsewhere
    assert kg.locate("orders table is wrong after make_service changed")[0]["path"] == "src/shop/api.py"


def test_localization_benchmark_runs_on_history(kg):
    from strata.evals import commit_cases, localization_eval

    cases = commit_cases(kg, min_words=3)
    assert cases and all(gold <= {"src/shop/api.py", "src/shop/etl.py"} for _q, gold in cases)
    res = localization_eval(kg, modes=("bm25", "graph"), limit=10)
    assert res["cases"] == len(cases) and 0.0 <= res["graph"]["hit@10"] <= 1.0 and "mrr" in res["bm25"]


def test_architecture_components(kg):
    arch = kg.architecture()
    by_file = {f: c["label"] for c in arch["components"] for f in c["main_files"]}
    # the python package, the TypeScript client and the Go service are separate components
    assert by_file["src/shop/api.py"] == by_file["src/shop/base.py"]  # tied by inheritance and calls
    assert by_file["web/src/client.ts"] == by_file["web/src/http.ts"]
    assert by_file["web/src/client.ts"] != by_file["src/shop/api.py"]
    assert all(0.0 <= c["cohesion"] <= 1.0 and c["keywords"] for c in arch["components"])


def test_louvain_recovers_planted_communities():
    from strata.components import louvain

    edges = {}
    for base in (0, 5):  # two 5-cliques joined by one weak edge
        for i in range(base, base + 5):
            for j in range(i + 1, base + 5):
                edges[(i, j)] = 1.0
    edges[(4, 5)] = 0.1
    com = louvain(10, edges)
    assert len(set(com[:5])) == 1 and len(set(com[5:])) == 1 and com[0] != com[9]


def test_joinability_uses_containment_not_jaccard():
    from strata.link import Linker

    small = {"sketch": list(range(0, 20)), "sketch_n": 20}        # 20 ids ...
    big = {"sketch": list(range(0, 48)), "sketch_n": 60}          # ... all present among 60
    assert Linker._overlap(small, big) > 0.9                      # Jaccard would be 0.33
    disjoint = {"sketch": list(range(1000, 1020)), "sketch_n": 20}
    assert Linker._overlap(small, disjoint) == 0.0


def test_python_import_spelled_from_the_repository_root(tmp_path):
    """`src/` without `__init__.py`: `from src.util import f` must bind to src/util.py, not to an external."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "util.py").write_text("def helper():\n    return 1\n")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "__init__.py").write_text("")
    (tmp_path / "api" / "route.py").write_text(
        "from src.util import helper\nfrom src import util\n\ndef a():\n    return helper()\n\ndef b():\n    return util.helper()\n")
    from strata.api import Strata

    kg = Strata(str(tmp_path / "g.db"))
    kg.index(str(tmp_path), name="r", history=False)
    rows = kg.store.db.execute(
        "SELECT a.name, b.uid FROM edges e JOIN nodes a ON a.id=e.src JOIN nodes b ON b.id=e.dst WHERE e.type='CALLS'").fetchall()
    assert {(n, u.split(":", 1)[1]) for n, u in rows} == {("a", "src/util.py::helper"), ("b", "src/util.py::helper")}
    kg.close()


def _mini(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "util.py").write_text(
        "def helper(x):\n    return x\n\n\ndef other():\n    return helper(1)\n")
    (tmp_path / "src" / "twin.py").write_text("def helper(x):\n    return -x\n\n\ndef local():\n    return helper(2)\n")
    (tmp_path / "src" / "db.py").write_text(
        'def migrate(cur):\n    cur.execute("ALTER TABLE orders ADD COLUMN note TEXT")\n\n\n'
        'def read(cur):\n    return cur.execute("SELECT id FROM orders WHERE id = 1")\n\n\n'
        'def dynamic(cur, t="orders"):\n    """Touches orders by a name built at run time."""\n    cur.execute("TRUNC" + "ATE " + t)\n')
    (tmp_path / "app.py").write_text(
        "from src.util import helper\nimport src.util as u\n\n\ndef a():\n    return helper(1)\n\n\n"
        "def b():\n    f = getattr(u, 'helper')\n    return f(2)\n\n\ndef c():\n    '''helper(3) in a docstring is not a call.'''\n"
        "    return [helper(i) for i in range(2)]\n")
    (tmp_path / "NOTES.md").write_text("Call helper(1) before anything else.\n")
    from strata.api import Strata

    kg = Strata(str(tmp_path / "g.db"))
    kg.index(str(tmp_path), name="r", history=False)
    return kg


def test_callers_one_line_each_with_a_text_check(tmp_path):
    from strata import structure

    kg = _mini(tmp_path)
    for ref in ("src.util.helper", "src/util.py:helper", "util.helper"):  # the spellings an agent tries
        d = kg.callers(ref)
        assert d["target"].path == "src/util.py"
        assert {(c["path"], c["symbol"]) for c in d["callers"]} == {("src/util.py", "other"), ("app.py", "a"), ("app.py", "c")}
    chk = d["check"]
    assert chk["unbound"] == [] and chk["elsewhere"] == {"twin.helper": 1}  # twin.py's own helper is not ours
    assert chk["counts"].get("doc") == 1 and chk["counts"].get("docstring") == 1 and chk["counts"].get("import") == 1
    assert [m["symbol"] for m in chk["mentions"]] == []  # getattr(u, 'helper') is a string, counted not listed
    text = structure.render_callers(d)
    assert "app.py:6  a" in text and "app.py:16  c" in text
    assert "3 calls `helper(` - every one inside the direct callers above" in text
    assert "1 call to a different definition with the same name: twin.helper" in text
    assert "nothing is left to look up" in text and len(text) < 900
    two = kg.callers("src/util.py:other", depth=2)
    assert two["callers"] == []
    kg.close()


def test_refs_where_and_table_users(tmp_path):
    from strata import structure

    kg = _mini(tmp_path)
    r = kg.refs("helper")
    by = {(o["path"], o["line"]): o for o in r["occurrences"]}
    assert by[("app.py", 6)]["symbol"] == "a" and by[("app.py", 6)]["bound_to"] == "util.helper"
    assert by[("src/twin.py", 6)]["bound_to"] == "twin.helper"
    assert by[("app.py", 1)]["what"] == "import" and by[("NOTES.md", 1)]["what"] == "doc"
    assert kg.where("app.py:11", "src/db.py:2")[0]["symbol"] == "b"
    t = kg.table_users("orders")
    assert {(u["symbol"], u["access"]) for u in t["users"]} == {("migrate", "write"), ("read", "read")}  # ALTER is a write
    assert [u["symbol"] for u in t["check"]["unlinked"]] == ["dynamic"]  # built at run time: listed, not linked
    assert "dynamic" in structure.render_table_users(t)
    kg.close()


def test_cli_answers_a_miss_on_stdout(tmp_path, capsys):
    from strata.cli import main

    kg = _mini(tmp_path)
    kg.close()
    assert main(["--db", str(tmp_path / "g.db"), "callers", "helpr"]) == 1
    assert "not found" in capsys.readouterr().out
    assert main(["--db", str(tmp_path / "g.db"), "neighbors", "src/util.py:helper", "--dir", "in", "-t", "CALLS"]) == 0
    out = capsys.readouterr().out
    assert "CALLS in (3)" in out and "app.py:6  a" in out and "{" not in out


def test_cli_takes_db_after_the_command_as_mcp_config_prints_it(tmp_path, capsys):
    from strata.cli import _parser, main

    kg = _mini(tmp_path)
    kg.close()
    db = str(tmp_path / "g.db")
    # the command `mcp-config` tells people to run must parse
    assert main(["--db", db, "mcp-config"]) == 0
    printed = capsys.readouterr()
    args = json.loads(printed.out)["mcpServers"]["strata"]["args"]
    assert args[:2] == ["serve", "--db"]
    assert _parser().parse_args(args).db == os.path.abspath(db)
    assert "strata serve --db" in printed.err
    # after the command, before the command, and the later one wins when both are given
    assert main(["callers", "src/util.py:helper", "--db", db]) == 0
    capsys.readouterr()
    assert _parser().parse_args(["--db", "a.db", "status"]).db == "a.db"
    assert _parser().parse_args(["--db", "a.db", "status", "--db", "b.db"]).db == "b.db"


def test_map_page_names_where_to_start_and_what_to_do(tmp_path):
    from strata.viz import render_map

    kg = _mini(tmp_path)
    (tmp_path / "README.md").write_text("# Mini\n\nA tiny project.\n")
    (tmp_path / "main.py").write_text("from src.util import other\nfrom src import db\n\n\ndef main():\n    return other()\n")
    kg.index(str(tmp_path), name="r", history=False)
    data = kg.code_map()
    titles = [s["title"] for s in data["steps"]]
    assert titles[0].startswith("Read what the project says") and data["steps"][0]["what"] == "README.md"
    assert any(s["what"] == "main.py" for s in data["steps"])  # the entry point
    assert any("orders" in s["what"] for s in data["steps"])  # the data it keeps
    ids = {a["id"] for a in data["areas"]}
    assert {"src", "(top level)"} <= ids
    top, src = (next(a for a in data["areas"] if a["id"] == i) for i in ("(top level)", "src"))
    assert top["layer"] < src["layer"]  # code that uses src sits above it
    assert any(l["from"] == "(top level)" and l["to"] == "src" for l in data["links"])
    html = render_map(data)
    assert html.startswith("<!DOCTYPE html>") and "</html>" in html and "__DATA__" not in html
    assert json.loads(html.split('type="application/json">', 1)[1].split("</script>", 1)[0])["name"] == "r"
    kg.close()
