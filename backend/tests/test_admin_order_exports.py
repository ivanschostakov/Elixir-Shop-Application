import asyncio
from contextlib import asynccontextmanager
import csv
from types import SimpleNamespace
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from sqlalchemy import create_engine

from src.app.services.admin import exports
from src.database.models import Order, User


@pytest.mark.parametrize(("format", "filter_status", "selected_ids", "expected"), [
    ("csv", "failed", [], ["refunded", "canceled", "error"]),
    ("xlsx", "failed", [], ["refunded", "canceled", "error"]),
    ("csv", "paid", [], ["paid"]),
    ("xlsx", "failed", [1, 4], ["error"]),
])
def test_order_export_uses_the_table_payment_filter(tmp_path, monkeypatch, format, filter_status, selected_ids, expected):
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO users VALUES (1)")
        db.exec_driver_sql("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, created_at TEXT, payment_status TEXT)")
        db.exec_driver_sql(
            "INSERT INTO orders VALUES (?, 1, '2026-12-02', ?)",
            list(enumerate(["error", "canceled", "refunded", "paid", "pending"], start=1)),
        )

        async def execute(query):
            records = db.execute(query.with_only_columns(Order.id, Order.payment_status)).all()
            rows = [(Order(id=id_, payment_status=payment_status), User(name="Test", surname="Customer"))
                    for id_, payment_status in records]
            return SimpleNamespace(all=lambda: rows)

        @asynccontextmanager
        async def session():
            yield SimpleNamespace(execute=execute)

        monkeypatch.setattr(exports, "SessionLocal", session)
        monkeypatch.setattr(exports, "EXPORT_ROOT", tmp_path)
        result = asyncio.run(exports.generate_admin_export({
            "resource": "orders", "format": format, "columns": ["payment_status"], "locale": "en",
            "filters": {"payment_status": filter_status}, "selected_ids": selected_ids,
            "idempotency_key": "test-order-export",
        }, run_id=1))
    engine.dispose()

    path = tmp_path / result["file_name"]
    if format == "csv":
        with path.open(encoding="utf-8-sig", newline="") as export:
            statuses = [row["Payment status"] for row in csv.DictReader(export)]
    else:
        with ZipFile(path) as workbook:
            sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
        statuses = [cell.text for cell in sheet.findall(".//{*}t")][1:]
    assert result["rows"] == len(expected)
    assert statuses == expected
