from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.modules.admin.orders import list_order_reviews
from src.app.services.admin import jobs
from src.app.services.orders import checkout_deadline, manager_delivery, manual_review, payments, sbp_retries
from src.database import SessionLocal
from src.database.models import AdminAlert, IntegrationRun, Order, OrderBenefitApplication
from src.integrations.moysklad.identity import CounterpartyReviewRequired
from test_automatic_checkout_db import _due, _run, checkout, guest_email, registered_user, stub_amocrm, variant_factory
from test_orders_api import _get_order, sync_engine


def status(client, oid, headers):
    response = client.get("/api/v1/payments/status", headers=headers,
                          params={"order_id": oid, "automatic_checkout": True})
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("source", ["basket", "draft"])
def test_identity_review_keeps_order_without_reserving_or_charging(client, checkout, monkeypatch, source):
    candidates = [uuid4(), uuid4()]
    monkeypatch.setattr(manual_review, "unresolved_identity", AsyncMock(side_effect=CounterpartyReviewRequired(
        "телефону", [{"id": str(cid)} for cid in candidates])))
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    oid, headers = checkout.submit(source)
    order = _get_order(oid)
    assert order.checkout_snapshot[manual_review.IDENTITY]
    assert not order.checkout_snapshot.get("stock_reservation")
    assert not order.moysklad_customerorder_id and not order.payment_invoice_id
    with Session(sync_engine) as db:
        assert db.scalar(select(OrderBenefitApplication.id).where(OrderBenefitApplication.order_id == oid)) is None
    response = status(client, oid, headers)
    assert response["manager_handoff_reason"] == "order_reconciliation"
    assert response["amount_rubles"] is None and not response["can_retry"]
    denied = client.post("/api/v1/payments/create", headers=headers, json={"order_id": oid, "payment_method": "sbp"})
    assert denied.is_success and not denied.json()["invoice_id"]

    async def reviews():
        async with SessionLocal() as db:
            return await list_order_reviews(kind="identity", q=order.order_code, db=db, limit=10, offset=0)

    page = client.portal.call(reviews)
    assert page.total == 1 and page.items[0].order_id == oid
    assert set(page.items[0].counterparty_ids) == set(candidates)
    checkout.export.assert_not_awaited()
    checkout.invoice.assert_not_awaited()


def test_review_date_sort_applies_before_pagination(client, checkout):
    oid, _ = checkout.submit()
    order_code = _get_order(oid).order_code
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with Session(sync_engine) as db:
        alerts = [
            AdminAlert(
                severity=severity, source="app", code=manual_review.IDENTITY,
                title_ru="Review", title_en="Review", message="Test review",
                entity_type="order", entity_id=str(oid), fingerprint=f"test:review-sort:{uuid4()}",
                last_occurred_at=start + timedelta(days=day),
            )
            for severity, day in [("warning", 0), ("error", 1), ("warning", 2), ("error", 2)]
        ]
        db.add_all(alerts)
        db.flush()
        old_warning, middle_error, new_warning, new_error = [alert.id for alert in alerts]
        db.commit()

    async def reviews(sort, offset):
        async with SessionLocal() as db:
            return await list_order_reviews(kind="identity", q=order_code, db=db, limit=2, offset=offset, sort=sort)

    for sort, expected in [
        ("priority", [new_error, middle_error, new_warning, old_warning]),
        ("newest", [new_error, new_warning, middle_error, old_warning]),
        ("oldest", [old_warning, middle_error, new_warning, new_error]),
    ]:
        first = client.portal.call(reviews, sort, 0)
        second = client.portal.call(reviews, sort, 2)
        assert first.total == second.total == len(expected)
        assert [row.id for row in first.items + second.items] == expected


def test_long_moysklad_number_keeps_invoice_and_qr(client, checkout):
    oid, headers = checkout.submit()
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    with Session(sync_engine) as db:
        order = db.get(Order, oid)
        number = "MS/from-website/external-order-123456"
        order.moysklad_customerorder_number = number
        db.commit()
    result = status(client, oid, headers)
    assert result["order_number"] == number and result["order_code"] == _get_order(oid).order_code
    assert result["qr_url"] == "https://example.test/pay"


def test_sql_runs_checkout_when_redis_wake_is_lost(client, checkout):
    oid, headers = checkout.submit()
    run_id = _run(oid).id
    checkout.wake.assert_awaited_once_with(run_id)
    assert run_id in client.portal.call(jobs.due_checkouts_without_redis, 200)
    client.portal.call(jobs.execute_integration_run, run_id)
    client.portal.call(jobs.execute_integration_run, run_id)
    assert status(client, oid, headers)["qr_url"] == "https://example.test/pay"
    checkout.invoice.assert_awaited_once()


def test_unconfirmed_bank_status_reaches_manager_without_redis_or_crm(client, checkout, monkeypatch):
    oid, headers = checkout.submit()
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    with Session(sync_engine) as db:
        run_id = db.scalar(select(IntegrationRun.id).where(
            IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{oid}:reserve_deadline"))
    _due(run_id)
    monkeypatch.setattr(payments, "_verify_provider_purchase", AsyncMock(side_effect=HTTPException(503, "Bank offline")))
    monkeypatch.setattr(manager_delivery, "ensure_delivery", AsyncMock(side_effect=HTTPException(503, "CRM offline")))
    assert run_id in client.portal.call(jobs.due_checkout_watches, 200)
    client.portal.call(jobs.execute_integration_run, run_id)
    client.portal.call(jobs.execute_integration_run, run_id)
    result = status(client, oid, headers)
    assert result["manager_handoff_reason"] == "payment_reconciliation"
    assert result["invoice_id"] is None and result["qr_url"] is None and not result["can_retry"]
    order = _get_order(oid)
    assert order.payment_invoice_id == "test-invoice" and order.payment_provider == "intellectmoney"
    assert not order.is_canceled and not order.is_paid
    with Session(sync_engine) as db:
        assert len(db.scalars(select(AdminAlert).where(AdminAlert.fingerprint == f"sbp-retry-handoff:{oid}")).all()) == 1
        run = db.get(IntegrationRun, run_id)
        assert run.status == "retrying" and run.next_attempt_at > run.heartbeat_at
    checkout.invoice.assert_awaited_once()


def test_lost_bank_submission_is_visible_at_deadline_without_second_invoice(client, checkout, monkeypatch):
    checkout.invoice.side_effect = HTTPException(503, "Bank response lost")
    oid, headers = checkout.submit()
    run = _run(oid)
    client.portal.call(jobs.execute_integration_run, run.id)
    assert _run(oid).input_json["payment_submitted"]
    with Session(sync_engine) as db:
        watch = db.scalar(select(IntegrationRun).where(IntegrationRun.idempotency_key == f"app:sbp-deadline:{oid}"))
    _due(watch.id)
    real_now = checkout_deadline.now()
    monkeypatch.setattr(checkout_deadline, "now", lambda: real_now + timedelta(minutes=5))
    monkeypatch.setattr(manager_delivery, "ensure_delivery", AsyncMock(side_effect=HTTPException(503, "CRM offline")))
    client.portal.call(jobs.execute_integration_run, watch.id)
    assert status(client, oid, headers)["manager_handoff_reason"] == "payment_reconciliation"
    checkout.invoice.assert_awaited_once()
    checkout.sbp.assert_not_awaited()
