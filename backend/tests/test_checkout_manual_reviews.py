from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.modules.admin.orders import list_order_reviews
from src.app.services.admin import jobs
from src.app.services.benefits import app_welcome
from src.app.services.orders import checkout_deadline, manager_delivery, manual_review, payments, sbp_retries
from src.database import SessionLocal
from src.database.models import AdminAlert, IntegrationRun, LoyaltyBonusCredit, Order, OrderBenefitApplication
from src.integrations.moysklad.identity import CounterpartyReviewRequired
from test_automatic_checkout_db import _due, _run, checkout, guest_email, registered_user, stub_amocrm, variant_factory
from test_orders_api import _get_order, sync_engine


def status(client, oid, headers):
    response = client.get("/api/v1/payments/status", headers=headers,
                          params={"order_id": oid, "automatic_checkout": True})
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("source", ["basket", "draft"])
@pytest.mark.parametrize("mobile_welcome", [False, True])
def test_identity_review_keeps_order_without_reserving_or_charging(
    client, checkout, registered_user, monkeypatch, source, mobile_welcome
):
    candidates = [uuid4(), uuid4()]
    monkeypatch.setattr(manual_review, "unresolved_identity", AsyncMock(side_effect=CounterpartyReviewRequired(
        "телефону", [{"id": str(cid)} for cid in candidates])))
    monkeypatch.setattr("config.MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    if mobile_welcome:
        monkeypatch.setitem(registered_user["headers"], "X-App-Platform", "ios")
        now = datetime.now(timezone.utc)
        uid = registered_user["user_id"]
        with Session(sync_engine) as db:
            db.add(LoyaltyBonusCredit(
                user_id=uid, idempotency_key=f"welcome:user:{uid}", source_kind=app_welcome.KIND,
                points=app_welcome.FACE_VALUE, status="local", earned_at=now, available_at=now,
                expires_at=now + timedelta(days=5),
            ))
            db.commit()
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
    assert page.items[0].title_ru == "Найдено несколько карточек по телефону"
    assert str(candidates[0]) not in page.items[0].message
    assert ("При оформлении действовала приветственная скидка" in page.items[0].message) == mobile_welcome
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


@pytest.mark.parametrize("scenario", [
    "open", "open_legacy", "open_replaced_before_expiry", "open_without_qr", "expired_unconfirmed",
    "partial", "mismatch", "unavailable",
    "closed_retry", "closed_manager", "closed_balance_needs_review",
])
def test_sbp_review_watch_distinguishes_pending_from_unsafe_payment(client, checkout, monkeypatch, scenario):
    oid, headers = checkout.submit()
    initial_run = _run(oid)
    client.portal.call(jobs.execute_integration_run, initial_run.id)
    order = _get_order(oid)
    invoice_id = order.payment_invoice_id
    assert invoice_id
    expiry = datetime.now(timezone.utc) + timedelta(minutes=8)
    if scenario == "expired_unconfirmed":
        expiry = datetime.now(timezone.utc) - timedelta(seconds=1)
    amount = {"Currency": "RUB", "Amount": str(order.grand_total)}
    reference = sbp_retries.provider_reference(order)
    purchase = {"InvoiceId": invoice_id, "OrderId": reference, "InvoiceRefundsData": [],
                "State": "Canceled" if scenario.startswith("closed") else "Created",
                "TotalAmount": amount, "LeftToPayAmount": amount, "ExpireDate": expiry.isoformat()}
    if scenario == "partial":
        purchase["LeftToPayAmount"] = {**amount, "Amount": str(order.grand_total - 1)}
    elif scenario == "mismatch":
        purchase["TotalAmount"] = {**amount, "Amount": str(order.grand_total + 1)}
    shop = "test-shop"
    monkeypatch.setattr(payments.intellectmoney, "shop_id", shop)
    info = AsyncMock(return_value={"Result": {"Invoice": purchase, "Eshop": {"EshopId": shop}}})
    if scenario == "unavailable":
        info.side_effect = TimeoutError
    monkeypatch.setattr(payments.intellectmoney, "get_purchase_info", info)
    ack = AsyncMock()
    monkeypatch.setattr(manager_delivery, "_ack_existing", ack)
    monkeypatch.setattr(manager_delivery, "_read_existing", AsyncMock())
    monkeypatch.setattr(manager_delivery, "_verify_order_only", AsyncMock(return_value=True))

    with Session(sync_engine) as db:
        saved = db.get(Order, oid)
        saved.amocrm_lead_id = 1234
        if scenario == "open_legacy":
            saved.checkout_snapshot = {key: value for key, value in saved.checkout_snapshot.items()
                                       if key != checkout_deadline.CLOCK}
            saved.checkout_snapshot = {**saved.checkout_snapshot, "sbp_ready_invoice_id": invoice_id}
        if scenario == "open_without_qr":
            run = db.get(IntegrationRun, initial_run.id)
            run.input_json = {key: value for key, value in run.input_json.items() if key != "qr_ready_at"}
        if scenario == "closed_retry":
            sbp_retries._update(saved, attempt=0, history=[], reference=reference, expiry=expiry.isoformat())
        if scenario == "closed_balance_needs_review":
            saved.checkout_snapshot = {**saved.checkout_snapshot, "settlement_payment": {
                "version": 1, "status": "released", "counterparty_id": str(uuid4()),
            }}
        run_id = db.scalar(select(IntegrationRun.id).where(
            IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{oid}:reserve_deadline"))
        db.commit()
    if scenario == "closed_manager":
        async def mark_unconfirmed():
            async with SessionLocal() as db:
                await sbp_retries.record_manager_review(db, await db.get(Order, oid))
                await db.commit()

        client.portal.call(mark_unconfirmed)
    _due(run_id)
    client.portal.call(jobs.execute_integration_run, run_id)
    client.portal.call(jobs.execute_integration_run, run_id)
    with Session(sync_engine) as db:
        job = db.get(IntegrationRun, run_id)
        assert job.status == "success", job.error
        alert = db.scalar(select(AdminAlert).where(
            AdminAlert.fingerprint == f"sbp-retry-handoff:{oid}", AdminAlert.resolved_at.is_(None)))
        assert not db.get(Order, oid).is_paid
        if scenario in {"open", "open_legacy", "open_replaced_before_expiry"}:
            assert job.counters_json == {"waiting_for_payment": True}
            watch = db.scalar(select(IntegrationRun).where(
                IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{oid}:bank_expiry:{invoice_id}"))
            assert watch.input_json["expiring_invoice"] == invoice_id
            assert watch.next_attempt_at == expiry + sbp_retries.CLOSE_CONFIRM_WINDOW
            watch_id = watch.id

    current = status(client, oid, headers)
    if scenario in {"open", "open_legacy", "open_replaced_before_expiry"}:
        assert not alert and current["invoice_id"] == invoice_id and current["qr_url"]
        ack.assert_not_awaited()
        if scenario == "open_replaced_before_expiry":
            with Session(sync_engine) as db:
                db.get(Order, oid).payment_invoice_id = "different-sbp-invoice"
                db.commit()
            info.reset_mock()
            _due(watch_id)
            client.portal.call(jobs.execute_integration_run, watch_id)
            with Session(sync_engine) as db:
                assert db.get(IntegrationRun, watch_id).counters_json == {"skipped": "invoice_replaced"}
            info.assert_not_awaited()
    elif scenario == "closed_retry":
        assert not alert and current["invoice_id"] == invoice_id and current["can_retry"]
        ack.assert_not_awaited()
    elif scenario in {"closed_manager", "closed_balance_needs_review"}:
        reason = "selected_manager" if scenario == "closed_manager" else "order_reconciliation"
        assert not alert and current["manager_handoff_reason"] == reason and not current["invoice_id"]
        if scenario == "closed_balance_needs_review":
            assert current["amount_rubles"] is None
        saved = _get_order(oid)
        assert sbp_retries.archived_event(saved, invoice_id, reference)
        assert manager_delivery.receipt(saved)["original_method"] == "sbp"
        assert saved.moysklad_customerorder_id == order.moysklad_customerorder_id
        assert saved.grand_total == order.grand_total
        replay = client.post("/api/v1/payments/create", headers=headers, json={
            "order_id": oid, "payment_method": "sbp", "automatic_checkout": True,
        })
        assert replay.is_success and replay.json()["manager_handoff_confirmed"] and not replay.json()["invoice_id"]
        assert ack.await_args.args[1] == reason
        ack.assert_awaited_once()
    else:
        assert alert and current["manager_handoff_reason"] == "payment_reconciliation" and not current["qr_url"]
        titles = {
            "partial": "Клиент оплатил только часть заказа",
            "mismatch": "Сумма счёта СБП отличается от суммы заказа",
            "unavailable": "IntellectMoney не подтвердил, прошла ли оплата",
            "open_without_qr": "Счёт открыт, но QR не удалось подтвердить",
            "expired_unconfirmed": "Срок оплаты прошёл, но банк не подтвердил закрытие счёта",
        }
        assert alert.title_ru == titles[scenario]
        if scenario == "partial":
            assert "Поступило 1,00 ₽" in alert.message
        assert _get_order(oid).payment_invoice_id == invoice_id
        assert ack.await_args.args[1] == "payment_reconciliation"
        ack.assert_awaited_once()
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
