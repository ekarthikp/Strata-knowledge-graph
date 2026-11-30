"""Builds a small but complete "shop" workspace that spans every domain Strata
understands - Python, TypeScript, Go, SQL / dbt, CSV, Excel, SQLite, Parquet,
Delta, Iceberg, Markdown, RST, HTML, PDF, DOCX, a notebook and git history -
and indexes it once per test session."""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import subprocess
import textwrap
from pathlib import Path

import pytest

from strata.api import Strata


def w(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def build_workspace(root: Path) -> Path:
    w(root, "pyproject.toml", """
        [project]
        name = "shop"
        version = "1.0"
        dependencies = ["pandas>=2", "sqlalchemy"]
    """)
    w(root, "src/shop/__init__.py", """
        from .api import OrderService
        from .etl import build_daily_revenue
    """)
    w(root, "src/shop/base.py", '''
        class BaseService:
            """Common behaviour for services."""

            def log(self, msg: str) -> None:
                print(msg)

            def validate(self, payload: dict) -> bool:
                return bool(payload)

            def handle(self, payload: dict):
                raise NotImplementedError
    ''')
    w(root, "src/shop/db.py", '''
        MAX_RETRIES = 3


        class Database:
            """Thin wrapper around a DB-API connection."""

            def __init__(self, url: str):
                self.url = url

            def execute(self, sql: str, *params):
                return []

            def close(self) -> None:
                pass


        def connect(url: str = "sqlite://") -> Database:
            return Database(url)
    ''')
    w(root, "src/shop/models.py", '''
        from dataclasses import dataclass


        @dataclass
        class Order:
            id: int
            customer_id: int
            amount: float


        @dataclass
        class Customer:
            id: int
            name: str
    ''')
    w(root, "src/shop/api.py", '''
        from .base import BaseService
        from .db import Database, connect
        from .models import Order


        class OrderService(BaseService):
            """Reads and validates orders."""

            def __init__(self, db: Database | None = None):
                self.db = db or connect()

            def get_order(self, order_id: int) -> Order | None:
                rows = self.db.execute("SELECT id, customer_id, amount FROM orders WHERE id = ?", order_id)
                self.log("fetched")
                return Order(*rows[0]) if rows else None

            def handle(self, payload: dict):
                if not self.validate(payload):
                    raise ValueError("bad payload")
                return self.get_order(payload["order_id"])


        def make_service() -> OrderService:
            return OrderService()
    ''')
    w(root, "src/shop/etl.py", '''
        import pandas as pd

        from .db import MAX_RETRIES, Database, connect


        def load_orders(path: str = "data/orders.csv"):
            """Load the raw orders extract."""
            df = pd.read_csv("data/orders.csv")
            return df[df["customer_id"] > 0]


        def build_daily_revenue(db: Database) -> None:
            """Rebuild the daily_revenue aggregate from orders."""
            for _ in range(MAX_RETRIES):
                db.execute("""
                    INSERT INTO daily_revenue (day, total)
                    SELECT DATE(o.created_at), SUM(o.amount)
                    FROM orders o JOIN customers c ON c.id = o.customer_id
                    GROUP BY 1
                """)


        def export_report(df) -> None:
            df.to_parquet("lake/clicks")


        def main() -> None:
            db = connect()
            build_daily_revenue(db)
            db.close()


        if __name__ == "__main__":
            main()
    ''')
    w(root, "tests/test_etl.py", '''
        from shop.api import OrderService, make_service
        from shop.etl import build_daily_revenue


        def test_build_daily_revenue():
            build_daily_revenue(None)


        def test_get_order():
            svc = make_service()
            assert svc.get_order(1) is None


        class TestService:
            def test_handle(self):
                assert OrderService().handle({"order_id": 1}) is None
    ''')
    w(root, "sql/schema.sql", """
        CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT,
            country TEXT
        );

        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            amount DECIMAL(10, 2),
            created_at TIMESTAMP
        );

        CREATE TABLE daily_revenue (day DATE, total DECIMAL(12, 2));

        CREATE VIEW customer_ltv AS
        WITH paid AS (SELECT o.customer_id, o.amount AS amt FROM orders o WHERE o.amount > 0)
        SELECT c.id AS customer_id, c.name, SUM(p.amt) AS lifetime_value
        FROM customers c JOIN paid p ON p.customer_id = c.id
        GROUP BY 1, 2;
    """)
    w(root, "sql/models/stg_orders.sql", """
        {{ config(materialized='view') }}
        select id as order_id, customer_id, amount from {{ source('raw', 'orders') }}
    """)
    w(root, "sql/models/fct_revenue.sql", """
        select s.customer_id, sum(s.amount) as revenue
        from {{ ref('stg_orders') }} s
        group by 1
    """)
    # ---- data files
    (root / "data").mkdir(parents=True, exist_ok=True)
    with open(root / "data/customers.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["id", "name", "email", "country"])
        for i in range(1, 61):
            wr.writerow([i, f"Customer {i}", f"c{i}@example.com", ["DE", "FR", "US"][i % 3]])
    with open(root / "data/orders.csv", "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["id", "customer_id", "amount", "created_at"])
        for i in range(1, 201):
            wr.writerow([i, (i % 60) + 1, round(10 + i * 1.5, 2), f"2024-01-{(i % 28) + 1:02d}"])
    with open(root / "data/events.jsonl", "w") as f:
        for i in range(40):
            f.write(json.dumps({"event_id": i, "customer_id": (i % 60) + 1, "meta": {"kind": "click", "ms": i * 3}}) + "\n")
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Costs"
    ws.append(["month", "cost"])
    for m in range(1, 7):
        ws.append([f"2024-{m:02d}", 100 * m])
    ws2 = wb.create_sheet("Revenue")
    ws2.append(["month", "revenue", "margin"])
    for m in range(1, 7):
        ws2.append([f"2024-{m:02d}", 250 * m, f"=B{m + 1}-Costs!B{m + 1}"])
    wb.save(root / "data/finance.xlsx")
    con = sqlite3.connect(root / "data/app.db")
    con.executescript("""
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), amount REAL);
        CREATE VIEW big_orders AS SELECT o.id, o.amount FROM orders o WHERE o.amount > 100;
        INSERT INTO customers VALUES (1, 'a'), (2, 'b');
        INSERT INTO orders VALUES (1, 1, 50.0), (2, 2, 500.0);
    """)
    con.commit()
    con.close()
    # ---- lake tables
    import pyarrow as pa
    import pyarrow.parquet as pq

    for day in ("2024-01-01", "2024-01-02"):
        d = root / f"lake/clicks/date={day}"
        d.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({"click_id": list(range(50)), "customer_id": [(i % 60) + 1 for i in range(50)],
                                 "url": [f"/p/{i}" for i in range(50)]}), d / "part-0.parquet")
    dl = root / "lake/events/_delta_log"
    dl.mkdir(parents=True, exist_ok=True)
    schema = {"type": "struct", "fields": [
        {"name": "event_id", "type": "long", "nullable": False, "metadata": {}},
        {"name": "customer_id", "type": "long", "nullable": True, "metadata": {"comment": "FK to customers"}},
        {"name": "payload", "type": {"type": "map", "keyType": "string", "valueType": "string"}, "nullable": True, "metadata": {}},
        {"name": "event_date", "type": "date", "nullable": True, "metadata": {}}]}
    with open(dl / "00000000000000000000.json", "w") as f:
        f.write(json.dumps({"commitInfo": {"operation": "WRITE", "timestamp": 1}}) + "\n")
        f.write(json.dumps({"protocol": {"minReaderVersion": 1, "minWriterVersion": 2}}) + "\n")
        f.write(json.dumps({"metaData": {"id": "x", "name": "events", "format": {"provider": "parquet"},
                                         "schemaString": json.dumps(schema), "partitionColumns": ["event_date"],
                                         "configuration": {}}}) + "\n")
        f.write(json.dumps({"add": {"path": "event_date=2024-01-01/part-0.parquet", "size": 1000,
                                    "stats": json.dumps({"numRecords": 120})}}) + "\n")
    with open(dl / "00000000000000000001.json", "w") as f:
        f.write(json.dumps({"commitInfo": {"operation": "MERGE", "timestamp": 2}}) + "\n")
        f.write(json.dumps({"add": {"path": "event_date=2024-01-02/part-0.parquet", "size": 2000,
                                    "stats": json.dumps({"numRecords": 80})}}) + "\n")
    (root / "lake/events/event_date=2024-01-01").mkdir(parents=True, exist_ok=True)
    (root / "lake/events/event_date=2024-01-01/part-0.parquet").write_bytes(b"PAR1")
    ice = root / "lake/inventory/metadata"
    ice.mkdir(parents=True, exist_ok=True)
    (ice / "v2.metadata.json").write_text(json.dumps({
        "format-version": 2, "table-uuid": "u", "location": "s3://bucket/inventory", "current-schema-id": 1,
        "schemas": [{"schema-id": 1, "type": "struct", "identifier-field-ids": [1], "fields": [
            {"id": 1, "name": "sku", "required": True, "type": "string"},
            {"id": 2, "name": "qty", "required": False, "type": "int"},
            {"id": 3, "name": "updated", "required": False, "type": "timestamptz"}]}],
        "default-spec-id": 0, "partition-specs": [{"spec-id": 0, "fields": [
            {"name": "updated_day", "transform": "day", "source-id": 3, "field-id": 1000}]}],
        "current-snapshot-id": 7, "snapshots": [{"snapshot-id": 7, "summary": {
            "operation": "append", "total-records": "5000", "total-data-files": "4"}}]}))
    # ---- docs
    w(root, "docs/architecture.md", """
        # Shop Architecture

        The service layer lives in `OrderService`, which reads the `orders` table.

        ## Revenue pipeline

        `build_daily_revenue` rebuilds `daily_revenue` every night. See the
        [schema](../sql/schema.sql) for table definitions and `orders.customer_id`
        for the join key.

        ```python
        from shop.etl import build_daily_revenue
        build_daily_revenue(db)
        ```

        ## Operations

        Retries are bounded by MAX_RETRIES.
    """)
    w(root, "docs/api.rst", """
        API Reference
        =============

        .. currentmodule:: shop.api

        Services
        --------

        .. autoclass:: OrderService
           :members:

        Use :func:`shop.etl.load_orders` to read the extract and
        :meth:`~shop.api.OrderService.get_order` to fetch one order.

        ETL
        ---

        .. autofunction:: shop.etl.build_daily_revenue
    """)
    w(root, "docs/guide.html", """
        <html><head><title>Shop Guide</title></head><body>
        <h1>Getting started</h1><p>Call <code>make_service</code> to obtain a service.</p>
        <h2>Data</h2><p>The <code>customer_ltv</code> view powers the dashboard.</p>
        </body></html>
    """)
    w(root, "docs/notes.txt", """
        Deployment notes

        The nightly job calls build_daily_revenue after load_orders finishes.
    """)
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(root / "docs/runbook.pdf"), pagesize=letter)
    c.setTitle("Shop Runbook")
    c.setFont("Helvetica", 12)
    y = 740
    for line in ["1 Incident response", "If revenue looks wrong, re-run build_daily_revenue manually.",
                 "Check the daily_revenue table and the customer_ltv view.", "", "1.1 Escalation",
                 "Page the owner of OrderService."]:
        c.drawString(72, y, line)
        y -= 18
    c.showPage()
    c.setFont("Helvetica", 12)
    c.drawString(72, 740, "2 Data backfill")
    c.drawString(72, 722, "Use load_orders to reload the extract before the backfill.")
    c.save()
    import docx

    d = docx.Document()
    d.add_heading("Shop Spec", level=1)
    d.add_paragraph("The make_service factory returns an OrderService.")
    d.add_heading("Storage", level=2)
    d.add_paragraph("Orders are stored in the orders table keyed by customer_id.")
    d.save(root / "docs/spec.docx")
    (root / "notebooks").mkdir(exist_ok=True)
    (root / "notebooks/analysis.ipynb").write_text(json.dumps({"cells": [
        {"cell_type": "markdown", "source": ["# Revenue analysis\n", "Explores `daily_revenue`."]},
        {"cell_type": "code", "source": ["%matplotlib inline\n", "from shop.etl import load_orders\n",
                                         "def top_customers(n):\n", "    return load_orders().head(n)\n"]}],
        "metadata": {}, "nbformat": 4, "nbformat_minor": 5}))
    # ---- other languages
    w(root, "web/src/util.ts", """
        /** Format an amount for display. */
        export function formatAmount(v: number): string { return v.toFixed(2); }
        export const API_URL = "/api";
    """)
    w(root, "web/src/http.ts", """
        export class HttpClient {
          get(path: string): Promise<any> { return fetch(path).then(r => r.json()); }
        }
    """)
    w(root, "web/src/client.ts", """
        import { formatAmount as fmt, API_URL } from './util';
        import { HttpClient } from './http';

        export class OrderClient extends HttpClient {
          private http: HttpClient;
          constructor() { super(); this.http = new HttpClient(); }
          async fetchOrder(id: number) {
            const o = await this.http.get(API_URL + '/orders/' + id);
            return this.render(o);
          }
          private render(o: any): string { return fmt(o.amount); }
        }
    """)
    w(root, "svc/store/store.go", """
        package store

        // Store keeps orders in memory.
        type Store struct{ items map[int]float64 }

        // Get returns one order amount.
        func (s *Store) Get(id int) float64 { return s.lookup(id) }

        func (s *Store) lookup(id int) float64 { return s.items[id] }

        func New() *Store { return &Store{items: map[int]float64{}} }
    """)
    w(root, "svc/main.go", """
        package main

        import (
        	"fmt"

        	"example.com/shop/svc/store"
        )

        func main() {
        	s := store.New()
        	fmt.Println(s.Get(1))
        }
    """)
    return root


def git_commit(root: Path, msg: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "ada@example.com",
           "GIT_COMMITTER_NAME": "Ada", "GIT_COMMITTER_EMAIL": "ada@example.com"}
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, env=env, capture_output=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", msg], check=True, env=env, capture_output=True)


@pytest.fixture(scope="session")
def workspace(tmp_path_factory) -> Path:
    root = build_workspace(tmp_path_factory.mktemp("shop"))
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True)
    git_commit(root, "Initial import")
    for i in range(3):  # make api.py and etl.py change together
        with open(root / "src/shop/api.py", "a") as f:
            f.write(f"\n# rev {i}\n")
        with open(root / "src/shop/etl.py", "a") as f:
            f.write(f"\n# rev {i}\n")
        git_commit(root, f"Tune order pipeline (#{40 + i}) SHOP-{7 + i}")
    return root


@pytest.fixture(scope="session")
def kg(workspace, tmp_path_factory) -> Strata:
    db = tmp_path_factory.mktemp("db") / "graph.db"
    g = Strata(str(db))
    reports = g.index(str(workspace), name="shop")
    assert reports[0]["errors"] == 0, reports
    return g
