from sqlalchemy import create_engine, select, text

from src.database.models import Order
from src.database.models.orders.history import (
    STATUS_LABELS_BY_CODE,
    build_history_bucket_clause,
    build_status_code_clause,
    get_order_history_bucket,
    get_order_status_code,
)


def test_canceled_order_leaves_waiting_filter_but_refund_declined_stays_distinct():
    waiting = STATUS_LABELS_BY_CODE["waiting_response"][0]
    refund = STATUS_LABELS_BY_CODE["refund_declined"][0]
    cases = [
        (1, waiting, True, "canceled", "completed"),
        (2, waiting, False, "waiting_response", "active"),
        (3, refund, True, "refund_declined", "completed"),
    ]
    engine = create_engine("sqlite://")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, is_canceled BOOLEAN, is_active BOOLEAN, is_paid BOOLEAN)")
        for oid, label, canceled, expected_status, expected_bucket in cases:
            order = Order(id=oid, status=label, is_canceled=canceled, is_active=True, is_paid=False)
            assert get_order_status_code(order) == expected_status
            assert get_order_history_bucket(order) == expected_bucket
            db.execute(text("INSERT INTO orders VALUES (:id, :status, :canceled, true, false)"),
                {"id": oid, "status": label, "canceled": canceled})

        for code, ids in {"canceled": [1], "waiting_response": [2], "refund_declined": [3], "completed": []}.items():
            assert db.scalars(select(Order.id).where(build_status_code_clause(Order, code))).all() == ids
        for bucket, ids in {"active": [2], "completed": [1, 3]}.items():
            assert db.scalars(select(Order.id).where(build_history_bucket_clause(Order, bucket))).all() == ids
    engine.dispose()
