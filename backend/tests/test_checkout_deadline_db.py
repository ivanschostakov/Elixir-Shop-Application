"""Elapsed server time, not worker attempts, owns the QR/manager decision."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.services.admin import jobs
from src.app.services.orders import automatic_checkout as auto, checkout_deadline as deadline, checkout_lifecycle, manager_delivery
from src.app.services.orders import manual_review, stock_reservations
from src.database import SessionLocal
from src.database.crud import get_order_by_id
from src.database.models import AdminAlert, IntegrationRun, Order
from src.integrations.amocrm.constants import AMGROUP_NEW_ORDER_STATUS_ID, CF, PIPELINE_ID, STATUS_IDS
from test_automatic_checkout_db import checkout, guest_email, registered_user, stub_amocrm, variant_factory, _due, _run
from test_orders_api import _get_order, sync_engine


def watch(oid):
    with Session(sync_engine) as db:
        return db.scalar(select(IntegrationRun).where(IntegrationRun.idempotency_key == f"app:sbp-deadline:{oid}"))


def cutoff(oid):
    return datetime.fromisoformat(_run(oid).input_json[deadline.CLOCK]["deadline_at"])


@pytest.fixture
def manager(monkeypatch):
    ack = AsyncMock()
    monkeypatch.setattr(manager_delivery, "_ack_existing", ack)
    monkeypatch.setattr(manager_delivery, "_read_existing", AsyncMock())
    async def verify(order):
        return bool(order.moysklad_customerorder_id)
    monkeypatch.setattr(manager_delivery, "_verify_order_only", verify)
    return ack


def test_clock_from_ingress_and_duplicate_stage_is_inert(client, checkout, monkeypatch):
    stage = auto.stage_checkout
    received = deadline.now() - timedelta(seconds=45)
    async def slow_quote(db, order, request, **kw):
        request.state.checkout_received_at = received
        return await stage(db, order, request, **kw)
    monkeypatch.setattr(auto, "stage_checkout", slow_quote)
    oid, _ = checkout.submit()
    assert _run(oid).input_json[deadline.CLOCK] == deadline.freeze(received)
    assert watch(oid).next_attempt_at == received + timedelta(seconds=150)
    async def repeat():
        async with SessionLocal() as db:
            order = await get_order_by_id(db, oid)
            assert await stage(db, order, SimpleNamespace(headers={}, client=None)) is None
            await db.commit()
    client.portal.call(repeat)
    assert _get_order(oid).checkout_snapshot[deadline.CLOCK] == deadline.freeze(received)
    assert watch(oid).next_attempt_at == cutoff(oid)


def test_manager_delivery_waits_for_amgroup_routing(client, monkeypatch):
    order = SimpleNamespace(amocrm_lead_id=123, moysklad_customerorder_id="test-order-id",
                            checkout_snapshot={"crm_order_owner": "amgroup"})
    lead = {"id": 123, "pipeline_id": PIPELINE_ID, "status_id": AMGROUP_NEW_ORDER_STATUS_ID,
            "custom_fields_values": [{"field_id": CF["ms_order_id"], "values": [{"value": "test-order-id"}]}]}
    crm = manager_delivery.crm.amocrm_client
    monkeypatch.setattr(crm, "get_lead", AsyncMock(return_value=lead))
    update = AsyncMock()
    monkeypatch.setattr(crm, "update_lead_order_fields", update)
    with pytest.raises(HTTPException) as exc:
        client.portal.call(manager_delivery._ack_existing, order, "selected_manager")
    assert exc.value.status_code == 503
    update.assert_not_awaited()

    lead["status_id"] = STATUS_IDS["main"]
    lead["_embedded"] = {"tags": [{"name": manager_delivery.TAGS["order_reconciliation"]}]}
    client.portal.call(manager_delivery._ack_existing, order, "order_reconciliation")
    update.assert_not_awaited()


@pytest.mark.parametrize("lead", [None, {"id": 123, "status_id": 142}])
def test_closed_crm_deal_finishes_handoff_without_contacting_moysklad(client, checkout, monkeypatch, lead):
    oid, _ = checkout.submit()
    verify = AsyncMock()
    read = AsyncMock(return_value=lead)
    monkeypatch.setattr(manager_delivery, "_verify_order_only", verify)
    monkeypatch.setattr(manager_delivery.crm.amocrm_client, "get_lead", read, raising=False)
    with Session(sync_engine) as db:
        order = db.get(Order, oid)
        order.amocrm_lead_id = 123
        order.payment_provider, order.payment_status, order.payment_invoice_id = "intellectmoney", "error", None
        job = IntegrationRun(provider="app", operation=manual_review.PAYMENT, target_type="order",
            target_id=str(oid), idempotency_key=f"test:closed-crm:{oid}", status="queued", max_attempts=24,
            next_attempt_at=datetime.now(timezone.utc))
        db.add(job)
        db.commit()
        rid = job.id
    for _ in range(2):
        client.portal.call(jobs.execute_integration_run, rid)
    read.assert_awaited_once_with(123)
    verify.assert_not_awaited()
    saved = _get_order(oid)
    assert not saved.is_paid and not saved.is_canceled and saved.payment_invoice_id is None
    assert not manager_delivery.accepted(saved)
    with Session(sync_engine) as db:
        job = db.get(IntegrationRun, rid)
        assert job.status == "error" and job.attempts == 1 and job.next_attempt_at is None
        assert "CRM deal no longer open" in job.error
        assert db.scalar(select(AdminAlert.id).where(AdminAlert.fingerprint == jobs._failure_fingerprint(job)))


@pytest.mark.parametrize("remote", [None, {"payedSum": 400}, {"shippedSum": 400}, 401])
def test_expired_remote_reservation_stops_or_defers_without_a_write(client, checkout, monkeypatch, remote):
    oid, _ = checkout.submit()
    order_ms_id = uuid4()
    read, write = AsyncMock(return_value=remote), AsyncMock()
    if remote == 401:
        request = httpx.Request("GET", "https://example.test/order")
        read.side_effect = httpx.HTTPStatusError("unauthorized", request=request,
                                              response=httpx.Response(401, request=request))
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client",
                        lambda: SimpleNamespace(get_customer_order=read, _update_entity=write))
    with Session(sync_engine) as db:
        order = db.get(Order, oid)
        order.payment_method, order.payment_status = "sbp", "error"
        order.moysklad_customerorder_id = order_ms_id
        hold = {**order.checkout_snapshot["stock_reservation"], "status": "exported",
                "expires_at": (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()}
        order.checkout_snapshot = {**order.checkout_snapshot, "stock_reservation": hold}
        db.commit()
    for _ in range(2):
        client.portal.call(stock_reservations.expire_local_reservations)
    read.assert_any_await(order_ms_id, expand=True)
    assert sum(call.args == (order_ms_id,) for call in read.await_args_list) == 1
    write.assert_not_awaited()
    saved = _get_order(oid)
    assert not saved.is_paid and not saved.is_canceled and saved.payment_status == "error"
    stock = saved.checkout_snapshot["stock_reservation"]
    assert stock["status"] == "exported"
    with Session(sync_engine) as db:
        alert = db.scalar(select(AdminAlert).where(AdminAlert.fingerprint == f"stock-reservation-review:{oid}"))
        if remote == 401:
            assert datetime.fromisoformat(stock["release_retry_at"]) > datetime.now(timezone.utc)
            assert alert is None
        else:
            assert stock.get("release_review_reason")
            assert alert.occurrence_count == 1 and alert.resolved_at is None


@pytest.mark.parametrize("primary_status", ["queued", "retrying", "running", "error"])
def test_watch_independent_of_queue_and_terminal_errors(client, checkout, manager, monkeypatch, primary_status):
    oid, headers = checkout.submit()
    rid, wid = _run(oid).id, watch(oid).id
    with Session(sync_engine) as db:
        primary = db.get(IntegrationRun, rid)
        primary.status = primary_status
        primary.next_attempt_at = cutoff(oid) + timedelta(hours=2)
        db.commit()
    boundary = cutoff(oid)
    monkeypatch.setattr(deadline, "now", lambda: boundary)
    _due(wid)
    assert wid in client.portal.call(jobs.due_checkout_watches, 200)
    manager.side_effect = HTTPException(409, "CRM read-back unavailable")
    client.portal.call(jobs.execute_integration_run, wid)
    assert watch(oid).status == "retrying" and _run(oid).input_json["deadline_manager"]
    poll = lambda: client.get("/api/v1/payments/status", params={"order_id": oid, "automatic_checkout": True},
                              headers=headers).json()
    pending = poll()
    assert pending["manager_review"] and pending["checkout_progress"] == "processing" and not pending.get("manager_handoff_reason")
    assert not pending.get("qr_url") and not pending.get("invoice_id")
    manager.side_effect = None
    _due(wid)
    client.portal.call(jobs.execute_integration_run, wid)
    assert watch(oid).status == _run(oid).status == "success"
    assert poll()["manager_handoff_reason"] == "order_reconciliation"
    assert _get_order(oid).status == auto.STATUS_LABELS_BY_CODE["waiting_response"][0]
    checkout.export.assert_not_awaited()
    checkout.invoice.assert_not_awaited()


def test_pinned_running_receipt_returns_without_bank_or_crm(client, checkout, monkeypatch):
    oid, headers = checkout.submit()
    end = cutoff(oid)
    clock = [end - timedelta(microseconds=1)]
    monkeypatch.setattr(deadline, "now", lambda: clock[0])
    with Session(sync_engine) as db:
        r, o = db.get(IntegrationRun, _run(oid).id), db.get(Order, oid)
        r.status = "running"
        r.input_json = {**r.input_json, "payment_submitted": True, "submitted_invoice_id": "bound"}
        o.payment_status, o.payment_provider, o.payment_invoice_id = "pending", "intellectmoney", "bound"
        db.commit()
    async def publish():
        async with SessionLocal() as db:
            await deadline.record_ready(db, await get_order_by_id(db, oid), {
                "invoice_id": "bound", "qr_url": "https://example.test/bound", "payment_status": "pending",
                "provider_debug": "not_for_storage"})
            await db.commit()
    client.portal.call(publish)
    clock[0] = end
    remote = AsyncMock(side_effect=AssertionError("unnecessary bank status roundtrip"))
    monkeypatch.setattr(auto.payments, "get_payment_status_for_order", remote)
    assert _run(oid).input_json["ready_qr"] == {"qr_url": "https://example.test/bound"}
    assert "ready_qr" not in _get_order(oid).checkout_snapshot
    def poll():
        return client.get("/api/v1/payments/status", params={"order_id": oid, "automatic_checkout": True},
                          headers=headers).json()
    result = poll()
    assert result["status_code"] == "invoice_sent" and result["checkout_progress"] != "processing"
    assert result["qr_url"] == "https://example.test/bound" and result["invoice_id"] == "bound"
    with Session(sync_engine) as db:
        db.get(Order, oid).payment_invoice_id = "different"
        db.commit()
    assert not poll().get("qr_url")
    remote.assert_not_awaited()


@pytest.mark.parametrize("where", ["after_claim", "after_invoice"])
def test_bank_write_not_started_after_expiry(client, checkout, manager, monkeypatch, where):
    oid, headers = checkout.submit()
    end = cutoff(oid)
    clock = [end - timedelta(seconds=1)]
    monkeypatch.setattr(deadline, "now", lambda: clock[0])
    if where == "after_claim":
        original = auto.payments._lock_provider_claim
        async def delayed_lock(*args, **kwargs):
            await original(*args, **kwargs)
            clock[0] = end
        monkeypatch.setattr(auto.payments, "_lock_provider_claim", delayed_lock)
    else:
        def bank(**_):
            clock[0] = end
            return {"InvoiceId": "late-but-bound"}
        checkout.invoice.side_effect = bank
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    _due(watch(oid).id)
    client.portal.call(jobs.execute_integration_run, watch(oid).id)
    assert watch(oid).status == "success", watch(oid).error
    assert (_get_order(oid).payment_provider, _get_order(oid).payment_method) == ("intellectmoney", "sbp")
    assert _get_order(oid).payment_invoice_id == ("late-but-bound" if where == "after_invoice" else None)
    assert checkout.invoice.await_count == int(where == "after_invoice")
    checkout.sbp.assert_not_awaited()
    result = client.get("/api/v1/payments/status", params={"order_id": oid, "automatic_checkout": True},
                        headers=headers).json()
    assert not result.get("qr_url") and result["manager_handoff_reason"] == "payment_reconciliation"


def test_manual_notice_does_not_record_created_or_ask_for_payment(client, checkout, manager, monkeypatch):
    oid, _ = checkout.submit()
    end = cutoff(oid)
    monkeypatch.setattr(deadline, "now", lambda: end)
    _due(watch(oid).id)
    client.portal.call(jobs.execute_integration_run, watch(oid).id)
    record = AsyncMock(side_effect=AssertionError("manual review is not an order-created event"))
    push = AsyncMock(return_value=True)
    monkeypatch.setattr("src.app.services.orders.checkout_readiness.record_created_when_ready", record)
    monkeypatch.setattr("src.app.services.push_notifications.send_push_to_user", push)
    async def notify():
        async with SessionLocal() as db:
            return await checkout_lifecycle.notify_result(db, oid, "waiting_response")
    assert client.portal.call(notify)["sent"]
    args = push.await_args.kwargs
    assert args["data"]["status_code"] == "waiting_response"
    assert args["body"] == checkout_lifecycle.MANAGER_MESSAGES["order_reconciliation"]
    record.assert_not_awaited()


@pytest.mark.parametrize("offset", [-60, -0.001, 0, 0.001])
def test_first_verified_receipt_strict_boundary_and_paid_priority(client, checkout, manager, monkeypatch, offset):
    oid, headers = checkout.submit()
    boundary = cutoff(oid)
    receipt_at = boundary + timedelta(seconds=offset)
    clock = [min(receipt_at, boundary) - timedelta(seconds=1)]
    monkeypatch.setattr(deadline, "now", lambda: clock[0])
    def gateway(**kw):
        clock[0] = receipt_at
        return {"Result": {"PaymentStep": "Created", "Form3DS": '{"SbpQrCodeUrl":"https://example.test/pay"}'}}
    checkout.sbp.side_effect = gateway
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    clock[0] = boundary + timedelta(seconds=1)
    _due(watch(oid).id)
    client.portal.call(jobs.execute_integration_run, watch(oid).id)
    assert watch(oid).status == "success", watch(oid).error
    assert _run(oid).status == "success", _run(oid).error
    get = lambda: client.get("/api/v1/payments/status", params={"order_id": oid, "automatic_checkout": True},
                             headers=headers).json()
    order, status = _get_order(oid), get()
    if offset < 0:
        assert deadline.ready(_run(oid).input_json, "test-invoice")
        assert status["qr_url"] and not manager.await_count
    else:
        assert status["manager_handoff_reason"] == "payment_reconciliation"
        assert not status.get("invoice_id") and not status.get("qr_url")
        assert (order.payment_method, order.payment_provider, order.payment_invoice_id) == ("sbp", "intellectmoney", "test-invoice")
        with Session(sync_engine) as db:
            saved = db.get(Order, oid)
            saved.is_paid, saved.payment_status = True, "paid"
            db.commit()
        assert get()["is_paid"]
    checkout.invoice.assert_awaited_once()
    checkout.sbp.assert_awaited_once()


def test_explicit_manager_skips_invoice_and_waits_for_ack(client, checkout, manager, monkeypatch):
    oid, headers = checkout.submit(method="later")
    assert watch(oid) is None
    assert _get_order(oid).checkout_snapshot["manager_order_handoff"] == {"version": 1, "state": "requested"}
    old_invoice_path = AsyncMock(side_effect=AssertionError("manager attempted invoice preparation"))
    monkeypatch.setattr(auto.payments, "verify_manager_handoff", old_invoice_path)
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "success", _run(oid).error
    data = client.get("/api/v1/payments/status", params={"order_id": oid}, headers=headers).json()
    assert data["manager_handoff_reason"] == "selected_manager" and not data.get("qr_url")
    checkout.export.assert_awaited_once()
    checkout.invoice.assert_not_awaited()
    old_invoice_path.assert_not_awaited()


@pytest.mark.parametrize("method", ["later", "sbp"])
def test_unacknowledged_delivery_alerts_once_then_resolves(client, checkout, manager, monkeypatch, method):
    oid, _ = checkout.submit(method=method)
    if method == "sbp":
        end = cutoff(oid)
        monkeypatch.setattr(deadline, "now", lambda: end)
    run = watch(oid) if method == "sbp" else _run(oid)
    fingerprint = f"integration:app:{run.operation}:order:{oid}"
    def alert():
        with Session(sync_engine) as db:
            return db.scalar(select(AdminAlert).where(AdminAlert.fingerprint == fingerprint))
    manager.side_effect = HTTPException(409, "CRM deal identity not confirmed")
    for attempt in range(1, 5):
        _due(run.id)
        client.portal.call(jobs.execute_integration_run, run.id)
        with Session(sync_engine) as db:
            row = db.get(IntegrationRun, run.id)
            assert row.status == "retrying" and row.counters_json["manager_delivery_failures"] == attempt
        if attempt < 3:
            assert alert() is None
        else:
            assert alert().occurrence_count == 1 and alert().resolved_at is None
    manager.side_effect = None
    _due(run.id)
    client.portal.call(jobs.execute_integration_run, run.id)
    assert alert().resolved_at is not None and alert().occurrence_count == 1
    assert _run(oid).status == "success"
    checkout.invoice.assert_not_awaited()


def test_unmarked_existing_intent_not_adopted(client, checkout, manager):
    oid, _ = checkout.submit()
    with Session(sync_engine) as db:
        r, o = db.get(IntegrationRun, _run(oid).id), db.get(Order, oid)
        r.input_json = {k: v for k, v in r.input_json.items() if k != deadline.CLOCK}
        o.checkout_snapshot = {k: v for k, v in o.checkout_snapshot.items() if k != deadline.CLOCK}
        db.delete(db.get(IntegrationRun, watch(oid).id))
        db.commit()
    async def retry():
        async with SessionLocal() as db:
            order = await get_order_by_id(db, oid)
            assert await auto.stage_checkout(db, order, SimpleNamespace(headers={}, client=None)) is None
            assert await deadline.route_due(db, oid) == {"skipped": "legacy_intent"}
            await db.commit()
    client.portal.call(retry)
    assert watch(oid) is None and deadline.CLOCK not in _get_order(oid).checkout_snapshot
    manager.assert_not_awaited()
