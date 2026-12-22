"""Real order commits, worker sessions, advisory locks and recovery; external I/O is stubbed."""
import asyncio
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import httpx
from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from src.app.services.admin import jobs
from src.app.services.orders import automatic_checkout as auto, payment_attempt, payments
from src.database import SessionLocal
from src.database.models import IntegrationRun, Order, User, Variant
from src.integrations.moysklad.order_sync import service as ms_export
from src.integrations.moysklad.schemas import MoySkladCounterpartySyncResult
from test_checkout_routes_matrix import make_pre_deadline_sbp
from test_checkout_routes_matrix_providers import Accounting, install_providers
from test_guest_checkout_api import _build_guest_order_payload, guest_email, registered_user, stub_amocrm
from test_orders_api import (
    _build_pickup_payload, _create_ready_draft, _get_order, _update_order, sync_engine, variant_factory,
)
from test_settlement_checkout import CURRENCY, IID, OID, ORG, CID, documents, ref


def _run(order_id):
    with Session(sync_engine) as db:
        return db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == auto._key(order_id))).one()


def _due(run_id):
    with Session(sync_engine) as db:
        db.get(IntegrationRun, run_id).next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()


def test_manager_payment_worker_recovers_existing_handoff_and_archives_old_callback(client, checkout, monkeypatch):
    from src.app.modules.webhooks import router as webhooks
    from src.app.services.orders import crm, manager_payment_reconciliation as recovery
    from src.database.models import AdminAlert, AdminAuditLog
    from src.integrations.moysklad.idempotency import build_customerorder_external_code

    monkeypatch.setattr(recovery.config, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    order_id, headers = checkout.submit()
    order = _get_order(order_id)
    oid, iid, pid, buyer, org, currency = (uuid4() for _ in range(6))
    amount = int(order.grand_total * 100)
    crm_id = 215689
    _update_order(order_id, payment_method="sbp", payment_provider="intellectmoney", payment_status="error",
        payment_invoice_id="manager-test-bank", moysklad_customerorder_id=oid, amocrm_lead_id=crm_id,
        checkout_snapshot={**order.checkout_snapshot, "ms_checkout_version": 2,
            "moysklad_document_identity": {"counterparty_id": str(buyer), "organization_id": str(org)},
            "manager_delivery": {"state": "confirmed", "reason": "payment_reconciliation",
                                 "original_method": "sbp", "lead": str(crm_id), "ms_order": str(oid)},
        })

    status = client.get("/api/v1/payments/status", headers=headers, params={"order_id": order_id})
    assert status.status_code == 200, status.text
    assert status.json()["manager_handoff_confirmed"] and status.json()["manager_review"]
    assert not status.json()["ms_reservation_confirmed"]
    assert status.json()["amount_rubles"] is None and status.json()["invoice_id"] is None

    def ref_id(kind, doc_id):
        return {"meta": {"href": f"https://example.test/entity/{kind}/{doc_id}", "type": kind}}

    shared = {"applicable": True, "agent": ref_id("counterparty", buyer),
              "organization": ref_id("organization", org), "rate": {"currency": ref_id("currency", currency)},
              "sum": amount, "payedSum": amount}
    ms_order = {**shared, "id": str(oid), "invoicesOut": [ref_id("invoiceout", iid)],
                "externalCode": build_customerorder_external_code(order_id=order_id),
                "state": {"name": "Груз доставлен / Успех"}, "shippedSum": amount}
    ms_invoice = {**shared, "id": str(iid), "customerOrder": ref_id("customerorder", oid),
                  "payments": [ref_id("paymentin", pid)]}
    ms_payment = {**shared, "id": str(pid), "state": {"name": "Оплата"},
                  "moment": datetime.now(timezone.utc).isoformat(),
                  "operations": [{**ref_id("invoiceout", iid), "linkedSum": amount}]}
    ms = SimpleNamespace(get_customer_order=AsyncMock(return_value=ms_order),
        get_invoiceout=AsyncMock(return_value=ms_invoice), get_paymentin=AsyncMock(return_value=ms_payment),
        get_currency_identity=AsyncMock(return_value={"id": str(currency), "isoCode": "RUB", "code": "643"}))
    gateway = SimpleNamespace(shop_id="test-shop")
    monkeypatch.setattr(recovery, "get_moysklad_client", lambda: ms)
    monkeypatch.setattr(payments, "intellectmoney", gateway)
    monkeypatch.setattr(webhooks, "intellectmoney", gateway)
    monkeypatch.setattr(payments, "_verify_provider_purchase", AsyncMock(return_value={
        "State": "Created", "OrderId": order.order_code, "InvoiceRefundsData": [],
        "LeftToPayAmount": {"Currency": "RUB", "Amount": str(order.grand_total)},
    }))
    monkeypatch.setattr(jobs, "enqueue_integration_run", AsyncMock())
    sync_ms = AsyncMock()
    monkeypatch.setattr(crm, "sync_moysklad_customerorder_state", sync_ms)
    create_delivery = AsyncMock()
    monkeypatch.setattr(crm, "create_delivery_for_order", create_delivery)

    async def process():
        # No callback is required: repeated worker discovery produces one durable job.
        await jobs.recover_manager_payment_reconciliations()
        await jobs.recover_manager_payment_reconciliations()
        async with SessionLocal() as db:
            run_id = (await db.scalars(select(IntegrationRun.id).where(
                IntegrationRun.idempotency_key == f"{recovery.KEY_PREFIX}{order_id}",
            ))).one()
        ms_order["payedSum"] = 0
        await jobs.execute_integration_run(run_id)
        async with SessionLocal() as db:
            job = await db.get(IntegrationRun, run_id)
            assert job.status == "retrying" and job.next_attempt_at > datetime.now(timezone.utc)
            assert not (await db.get(Order, order_id)).is_paid
            job.next_attempt_at = datetime.now(timezone.utc)
            await db.commit()
        ms_order["payedSum"] = amount
        await jobs.execute_integration_run(run_id)
        await jobs.execute_integration_run(run_id)
        async with SessionLocal() as db:
            paid = await db.get(Order, order_id)
            assert paid.is_paid and paid.is_shipped and paid.payment_status == "paid"
            assert paid.payment_invoice_id is None and paid.moysklad_invoiceout_id == iid
            assert paid.checkout_snapshot[recovery.RECEIPT]["moysklad_payment_id"] == str(pid)
            assert (await db.get(IntegrationRun, run_id)).status == "success"
            prior_status = paid.status
            await crm.apply_amocrm_status_update(db, order=paid, status_id=crm.amocrm_client.STATUS_IDS["check_paid"])
            assert paid.status == prior_status
            sync_ms.assert_not_awaited()
            create_delivery.assert_not_awaited()
            result = await webhooks._apply_intellectmoney_event(db, {
                "OrderId": paid.order_code, "EshopId": gateway.shop_id,
                "PaymentId": "manager-test-bank", "PaymentStatus": "5",
            })
            assert result == {"ok": True, "retained": "needs_review"}
            assert (await db.get(Order, order_id, populate_existing=True)).payment_provider == "manager"
            assert (await db.scalars(select(AdminAuditLog.id).where(
                AdminAuditLog.action == "order.manager_payment.reconciled",
                AdminAuditLog.entity_id == str(order_id),
            ))).one()
            assert await db.scalar(select(AdminAlert.id).where(
                AdminAlert.entity_id == str(order_id), AdminAlert.code == "sbp_archived_status",
            ))
            assert not await db.scalar(select(IntegrationRun.id).where(
                IntegrationRun.target_id == str(order_id),
                IntegrationRun.operation.in_(("post_intellectmoney_payment", "payment_effects")),
            ))

    client.portal.call(process)


@pytest.fixture
def checkout(client, registered_user, guest_email, variant_factory, stub_amocrm, monkeypatch):
    headers = registered_user["headers"]
    wake = AsyncMock(side_effect=ConnectionError("test Redis unavailable"))
    monkeypatch.setattr(jobs, "enqueue_integration_run", wake)
    monkeypatch.setattr(payments, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr("src.app.services.orders.creation.draft.sync_order_to_moysklad_safe", AsyncMock())
    monkeypatch.setattr("src.integrations.moysklad.order_sync.states.MOY_SKLAD_ORDER_SYNC_ENABLED", False)
    monkeypatch.setattr(payment_attempt, "_local_deadlines", {})
    monkeypatch.setattr(payment_attempt, "get_cache_service", lambda: SimpleNamespace(client=None))
    async def export(db, *, order, user):
        order.moysklad_customerorder_id = uuid4()
        order.moysklad_customerorder_number = f"MS-{order.id}"
        order.moysklad_invoiceout_id = uuid4()
        hold = order.checkout_snapshot["stock_reservation"]
        order.checkout_snapshot = {**order.checkout_snapshot, "stock_reservation": {
            **hold, "status": "exported", "remote_quantities": {"test-sku": 2}}}
        await db.commit()
        return SimpleNamespace(skipped_reason=None)
    exporter = AsyncMock(side_effect=export)
    monkeypatch.setattr(auto, "sync_order_to_moysklad", exporter)
    verify = AsyncMock()
    monkeypatch.setattr(payments, "_verify_sbp_documents", verify)
    async def verify_manager(db, order, *, allow_pending):
        return order.moysklad_invoiceout_id
    monkeypatch.setattr(payments, "verify_manager_handoff", verify_manager)
    invoice = AsyncMock(return_value={"InvoiceId": "test-invoice"})
    state = {"Result": {"PaymentStep": "Created", "Form3DS": '{"SbpQrCodeUrl":"https://example.test/pay"}'}}
    sbp = AsyncMock(return_value=state)
    monkeypatch.setattr(payments.intellectmoney, "create_invoice", invoice)
    monkeypatch.setattr(payments.intellectmoney, "sbp_payment", sbp)
    monkeypatch.setattr(payments.intellectmoney, "get_bank_card_payment_state", AsyncMock(return_value=state))
    monkeypatch.setattr("src.app.services.orders._resolve_payment_qr_image", AsyncMock(return_value=None))
    monkeypatch.setattr(payments, "_resolve_payment_qr_image", AsyncMock(return_value=None))

    def submit(source="draft", method="sbp", automatic=True, *, retries=False):
        variant = variant_factory()["variant_id"]
        payload = {"payment_method": method, "automatic_checkout": automatic}
        if retries:
            payload["sbp_retry_supported"] = True
        if source == "guest":
            guest = _build_guest_order_payload(variant_id=variant, email=guest_email)
            response = client.post("/api/v1/guest/orders", json={**guest, **payload})
            if response.is_success:
                customer = response.json()
                return customer["order"]["id"], {"Authorization": f"Bearer {customer['access_token']}"}
        else:
            if source == "draft":
                payload["draft_id"] = _create_ready_draft(client, headers, variant)["id"]
            else:
                assert client.post("/api/v1/users/me/basket/items", headers=headers,
                                   json={"variant_id": variant, "quantity": 2}).is_success
                assert client.patch("/api/v1/users/me/basket/checkout", headers=headers, json={
                    "new_delivery_address": _build_pickup_payload(), "new_recipient": {
                        "name": "Test", "surname": "Buyer", "phone": "+79991234567", "email": "test@example.com"}}).is_success
            response = client.post("/api/v1/users/me/orders", json=payload, headers=headers)
            if response.is_success:
                return response.json()["id"], headers
        return response
    return SimpleNamespace(submit=submit, wake=wake, export=exporter, verify=verify, invoice=invoice, sbp=sbp)


def test_sbp_replacements_keep_one_order_and_require_a_closed_invoice(client, checkout, monkeypatch):
    from src.app.modules.webhooks import router as webhook_routes
    from src.app.services.orders import manager_delivery, sbp_retries

    shop = "test-shop"
    invoices = {}
    steps = {}
    monkeypatch.setattr(payments.intellectmoney, "shop_id", shop)

    def create(**args):
        invoice_id = str(3000000000 + len(invoices))
        expires = datetime.fromisoformat(args["expire_date"]).replace(tzinfo=sbp_retries.MOSCOW)
        amount = {"Amount": str(args["amount_rub"]), "Currency": "RUB"}
        invoices[invoice_id] = {"InvoiceId": invoice_id, "OrderId": args["order_id"], "State": "Created",
                                "TotalAmount": amount, "LeftToPayAmount": amount, "InvoiceRefundsData": [],
                                "ExpireDate": expires.isoformat()}
        steps[invoice_id] = "SendTo3DS"
        return {"Result": {"InvoiceId": invoice_id}}

    def state(*, invoice_id):
        step = steps[invoice_id]
        return {"Result": {"PaymentStep": step, "Form3DS": (
            '{"SbpQrCodeUrl":"https://example.test/pay/' + invoice_id + '"}' if step == "SendTo3DS" else "")}}

    checkout.invoice.side_effect = create
    checkout.sbp.side_effect = lambda invoice_id, **_: state(invoice_id=invoice_id)
    monkeypatch.setattr(payments.intellectmoney, "get_bank_card_payment_state", AsyncMock(side_effect=state))
    monkeypatch.setattr(payments.intellectmoney, "get_purchase_info", AsyncMock(side_effect=lambda invoice_id:
        {"Result": {"Invoice": invoices[invoice_id], "Eshop": {"EshopId": shop}}}))
    oid, headers = checkout.submit(retries=True)
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "success", _run(oid).error
    original = _get_order(oid)
    active = original.payment_invoice_id
    assert invoices[active]["OrderId"] == original.moysklad_customerorder_number

    def status():
        response = client.get("/api/v1/payments/status", headers=headers,
                              params={"order_id": oid, "automatic_checkout": True})
        assert response.is_success, response.text
        return response.json()

    def retry(invoice_id):
        response = client.post("/api/v1/payments/create", headers=headers,
                               json={"order_id": oid, "retry_sbp_invoice_id": invoice_id})
        assert response.is_success, response.text
        return response.json()

    assert status()["qr_url"].endswith(active)
    steps[active] = "Error"
    assert status()["sbp_retries_left"] == 5
    assert retry(active)["sbp_retry_after"]
    checkout.invoice.assert_awaited_once()
    for attempt in range(1, 6):
        steps[active] = "Error"
        invoices[active]["State"] = "Canceled"
        replacement = retry(active)
        assert replacement["invoice_id"] != active
        assert invoices[replacement["invoice_id"]]["OrderId"] == f"{original.moysklad_customerorder_number}-SBP-{attempt}"
        assert replacement["qr_url"].endswith(replacement["invoice_id"])
        assert replacement["sbp_retries_left"] == 5 - attempt
        assert retry(active)["invoice_id"] == replacement["invoice_id"]
        assert checkout.invoice.await_count == attempt + 1
        if attempt == 1:
            payload = {"PaymentId": active, "OrderId": invoices[active]["OrderId"], "PaymentStatus": "4",
                       "EshopId": shop, "RecipientAmount": "0", "RecipientCurrency": "RUB"}

            async def delayed_cancellation():
                async with SessionLocal() as db:
                    return await webhook_routes._apply_intellectmoney_event(db, payload)

            assert client.portal.call(delayed_cancellation)["skipped"] == "closed_sbp_attempt"
            assert status()["qr_url"].endswith(replacement["invoice_id"])
            initial_run = _run(oid)
            deadline = datetime.fromisoformat(initial_run.input_json[auto.checkout_deadline.CLOCK]["deadline_at"])
            with monkeypatch.context() as mock:
                mock.setattr(auto.checkout_deadline, "now", lambda: deadline + timedelta(seconds=1))
                assert not auto.checkout_deadline.manager_due(initial_run.input_json, _get_order(oid))
        active = replacement["invoice_id"]

    steps[active] = "Error"
    pending = status()
    assert pending["manager_review"] and not pending["can_retry"] and not pending["qr_url"]
    _update_order(oid, amocrm_lead_id=1234)
    ack = AsyncMock()
    monkeypatch.setattr(manager_delivery, "_ack_existing", ack)
    monkeypatch.setattr(manager_delivery, "_read_existing", AsyncMock())
    monkeypatch.setattr(manager_delivery, "_verify_order_only", AsyncMock(return_value=True))
    with Session(sync_engine) as db:
        job_id = db.scalar(select(IntegrationRun.id).where(
            IntegrationRun.idempotency_key == f"app:sbp-retry-handoff:{oid}:payment_failed"))
    assert job_id
    client.portal.call(jobs.execute_integration_run, job_id)
    assert status()["manager_handoff_reason"] == "payment_reconciliation"
    ack.assert_awaited_once()
    saved = _get_order(oid)
    assert saved.moysklad_customerorder_id == original.moysklad_customerorder_id
    assert saved.grand_total == original.grand_total and not saved.is_canceled
    assert saved.checkout_snapshot["stock_reservation"] == original.checkout_snapshot["stock_reservation"]
    assert len(saved.checkout_snapshot[sbp_retries.KEY]["history"]) == 5


@pytest.mark.parametrize("source,method", [("guest", "sbp"), ("draft", "sbp"), ("basket", "later")])
def test_order_commit_recovers_without_any_second_request(client, checkout, source, method, monkeypatch):
    oid, headers = checkout.submit(source, method)
    run = _run(oid)
    assert run.status == "queued" and run.input_json["prepare_order"]
    history_url = f"/api/v1/users/me/orders/{oid}"
    first = client.get(history_url, headers=headers).json()
    assert first["status_code"] == "processing" and first["status"] == "Оформляется"
    assert datetime.fromisoformat(first["checkout_snapshot"]["stock_reservation"]["expires_at"]) == run.started_at + timedelta(hours=1)
    checkout.export.assert_not_awaited()
    checkout.invoice.assert_not_awaited()
    checkout.wake.assert_awaited_once_with(run.id)

    if method == "later":
        # Exercise recovery through the real export plus live stock, currency and CRM reads.
        assert first["checkout_snapshot"]["manager_order_handoff"] == {"version": 1, "state": "requested"}
        accounting = Accounting(referral=False, spend=Decimal(0), robot_ready=False)
        remote = install_providers(monkeypatch, accounting)
        monkeypatch.setattr(remote.ms, "resolve_or_sync_counterparty", AsyncMock(return_value=
            MoySkladCounterpartySyncResult(accounting.buyer, "recovery-buyer")))
        with Session(sync_engine) as db:
            for item in first["checkout_snapshot"]["checkout_data"]["items"]:
                db.get(Variant, item["featureId"]).system_id = uuid4()
            db.commit()
        checkout.export.side_effect = ms_export.sync_order_to_moysklad

    # No app request after order creation. Recover the missing Redis delivery from SQL.
    recovered = AsyncMock()
    monkeypatch.setattr(jobs, "enqueue_integration_run", recovered)
    client.portal.call(jobs.recover_due_database_runs)
    recovered.assert_any_await(run.id)
    async def workers():
        await asyncio.gather(jobs.execute_integration_run(run.id), jobs.execute_integration_run(run.id))
    client.portal.call(workers)
    assert _run(oid).status == "success", _run(oid).error
    assert _run(oid).attempts == 1
    assert client.get(history_url, headers=headers).json()["status_code"] not in {"processing", "checkout_failed"}
    with Session(sync_engine) as db:
        notices = db.scalars(select(IntegrationRun).where(IntegrationRun.idempotency_key == f"app:checkout-notice:{run.id}:created")).all()
        assert len(notices) == 1
    checkout.export.assert_awaited_once()
    if method == "sbp":
        saved = _get_order(oid)
        assert saved.payment_invoice_id == saved.checkout_snapshot["sbp_ready_invoice_id"] == "test-invoice"
        checkout.invoice.assert_awaited_once()
        checkout.sbp.assert_awaited_once()
        assert checkout.invoice.await_args.kwargs["result_url"] == "https://example.test/api/v1/webhooks/intellectmoney"
    else:
        assert _get_order(oid).payment_provider == "manager"
        checkout.invoice.assert_not_awaited()
    legacy = client.post("/api/v1/payments/create", json={"order_id": oid}, headers=headers)
    assert legacy.is_success, legacy.text
    if method == "sbp":
        assert legacy.json()["qr_url"] == "https://example.test/pay"
        checkout.invoice.assert_awaited_once()
    else:
        assert legacy.json()["ms_reservation_confirmed"] and legacy.json()["amount_rubles"] > 0
        assert legacy.json()["manager_handoff_reason"] == "selected_manager"
        assert accounting.writes == {("POST", "/entity/customerorder"): 1}
        assert accounting.reads[f"/entity/customerorder/{accounting.oid}", "stock"] >= 1
        assert accounting.reads[f"/entity/currency/{accounting.currency}", None] >= 1
        remote.get_lead.assert_any_await(_get_order(oid).amocrm_lead_id)
        remote.invoice.assert_not_awaited()
        remote.sbp.assert_not_awaited()
        client.portal.call(remote.ms.aclose)


@pytest.mark.parametrize("source", ["draft", "basket", "guest"])
def test_stage_failure_rolls_back_entire_order(checkout, source, monkeypatch):
    stage = auto.stage_checkout
    ids = []
    async def fail_after_insert(db, order, *args, **kwargs):
        ids.append((order.id, order.user_id, await stage(db, order, *args, **kwargs)))
        raise HTTPException(503, "injected before commit")
    monkeypatch.setattr(auto, "stage_checkout", fail_after_insert)
    assert checkout.submit(source).status_code == 503
    oid, uid, rid = ids[0]
    with Session(sync_engine) as db:
        assert db.get(Order, oid) is None and db.get(IntegrationRun, rid) is None
        if source == "guest":
            assert db.get(User, uid) is None
    checkout.wake.assert_not_awaited()


@pytest.mark.parametrize("change", ["paid", "canceled", "shipped", "method", "invoice", "ambiguous", "none"])
def test_delayed_worker_rechecks_intent(client, checkout, change):
    oid, headers = checkout.submit()
    rid = _run(oid).id
    checkout.verify.side_effect = payments.settlement_pending(seconds=78)
    client.portal.call(jobs.execute_integration_run, rid)
    run = _run(oid)
    assert run.status == "retrying" and run.next_attempt_at > datetime.now(timezone.utc) + timedelta(seconds=70)
    client.portal.call(jobs.execute_integration_run, rid)
    assert _run(oid).attempts == 1
    for url in ("status", "create"):
        req = client.get if url == "status" else client.post
        key = "params" if url == "status" else "json"
        response = req(f"/api/v1/payments/{url}", headers=headers, **{key: {"order_id": oid}})
        assert response.status_code == 409 and response.json()["detail"]["code"] == "settlement_pending"
        result = req(f"/api/v1/payments/{url}", headers=headers, **{key: {"order_id": oid, "automatic_checkout": True}})
        assert result.is_success and result.json()["checkout_progress"] == "processing"
        assert result.json()["amount_rubles"] is None
    checkout.verify.side_effect = None
    payment_attempt._local_deadlines.clear()
    patches = {"paid": {"is_paid": True}, "canceled": {"is_canceled": True}, "shipped": {"is_shipped": True},
               "method": {"payment_method": "later"}, "invoice": {"payment_invoice_id": "different"},
               "ambiguous": {"payment_provider": "intellectmoney", "payment_status": "created"}, "none": {}}
    _update_order(oid, **patches[change])
    _due(rid)
    client.portal.call(jobs.execute_integration_run, rid)
    assert _run(oid).status == ("error" if change in {"ambiguous", "method", "invoice"} else "success")
    if change == "none":
        checkout.invoice.assert_awaited_once()
    else:
        checkout.invoice.assert_not_awaited()
    checkout.export.assert_awaited_once()


def test_lost_invoice_reply_and_replay_require_review(client, checkout):
    oid, headers = checkout.submit()
    run = _run(oid)
    checkout.invoice.side_effect = TimeoutError("invoice may exist")
    client.portal.call(jobs.execute_integration_run, run.id)
    assert _run(oid).status == "error" and _get_order(oid).payment_provider == "intellectmoney"
    async def replay():
        async with SessionLocal() as db:
            with pytest.raises(HTTPException, match="reconciliation"):
                await auto.complete_checkout(db, oid, run.input_json)
    client.portal.call(replay)
    assert _run(oid).input_json["payment_submitted"]
    # Even resetting the order-side fields and replaying the original job
    # cannot authorize a second outgoing invoice.
    _update_order(oid, payment_provider=None, payment_status="draft")
    with Session(sync_engine) as db:
        db.get(IntegrationRun, run.id).status = "queued"
        db.commit()
    client.portal.call(jobs.execute_integration_run, run.id)
    assert _run(oid).status == "error"
    for automatic in (False, True):
        r = client.post("/api/v1/payments/create", headers=headers, json={"order_id": oid, "automatic_checkout": automatic})
        if automatic:
            assert r.json()["checkout_progress"] == "needs_review" and not r.json()["can_retry"]
        else:
            assert r.status_code == 409 and r.json()["detail"]["code"] == "checkout_needs_review"
    checkout.invoice.assert_awaited_once()
    checkout.sbp.assert_not_awaited()


def test_concurrent_exporters_can_claim_only_one_ms_invoice_post(client, checkout):
    from src.integrations.moysklad.order_sync.service import _claim_invoice_post
    oid, _ = checkout.submit()
    row = _get_order(oid)
    _update_order(oid, moysklad_customerorder_id=uuid4(), checkout_snapshot={
        **row.checkout_snapshot, "stock_reservation": {"status": "exported", "remote_quantities": {"sku": 1}}})

    async def attempt():
        async with SessionLocal() as db:
            order = await db.get(Order, oid, with_for_update=True)
            try:
                await _claim_invoice_post(db, order)
                return "post"
            except HTTPException as exc:
                assert "reconciliation" in exc.detail
                return "lookup_only"
    async def race():
        return await asyncio.gather(attempt(), attempt())
    assert sorted(client.portal.call(race)) == ["lookup_only", "post"]
    assert _get_order(oid).checkout_snapshot["ms_invoice_post_status"] == "submitted"


@pytest.mark.parametrize("patch", [
    {"is_canceled": True}, {"payment_method": "later"}, {"payment_invoice_id": "newer"},
    {"grand_total": 999}, {"payment_provider": "intellectmoney", "payment_status": "created"},
])
def test_change_during_slow_verification_prevents_provider_submission(client, checkout, patch):
    oid, _ = checkout.submit()
    async def verify(*_args):
        async with SessionLocal() as other:
            await other.execute(text("SET LOCAL lock_timeout = '2s'"))
            await other.execute(update(Order).where(Order.id == oid).values(**patch))
            await other.commit()
    checkout.verify.side_effect = verify
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "error"
    fresh = _get_order(oid)
    assert all(getattr(fresh, key) == value for key, value in patch.items())
    checkout.invoice.assert_not_awaited()


def test_ambiguous_sbp_with_known_invoice_can_recover_qr_without_resubmission(client, checkout):
    oid, headers = checkout.submit()
    checkout.sbp.side_effect = TimeoutError("SBP accepted but response lost")
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "retrying"
    assert _get_order(oid).payment_invoice_id == "test-invoice"
    _due(_run(oid).id)
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "success"
    legacy = client.post("/api/v1/payments/create", json={"order_id": oid}, headers=headers)
    assert legacy.is_success and legacy.json()["qr_url"] == "https://example.test/pay"
    checkout.invoice.assert_awaited_once()
    checkout.sbp.assert_awaited_once()


def test_automatic_manager_ack_waits_for_handoff_on_both_interfaces(client, checkout):
    oid, headers = checkout.submit(method="later")
    run = _run(oid)
    with Session(sync_engine) as db:
        row = db.get(Order, oid)
        row.moysklad_customerorder_id = uuid4()
        row.checkout_snapshot = {**row.checkout_snapshot, "stock_reservation": {
            "status": "exported", "remote_quantities": {"test-sku": 2}},
            "settlement_payment": {"version": 1, "counterparty_id": str(uuid4()), "mode": "automatic",
                "status": "awaiting_invoice", "maximum_balance_rubles": "0", "gross_rubles": str(row.grand_total)}}
        job = db.get(IntegrationRun, run.id)
        job.input_json = {**job.input_json, "terms": auto._approved_terms(row)}
        job.status = "running"
        db.commit()
    for automatic in (True, False):
        res = client.post("/api/v1/payments/create", json={"order_id": oid, "automatic_checkout": automatic}, headers=headers)
        if automatic:
            assert res.is_success and res.json()["checkout_progress"] == "processing"
            continue
        assert res.status_code == 409 and res.json()["detail"]["code"] == "settlement_pending"
    checkout.export.assert_not_awaited()
    checkout.invoice.assert_not_awaited()


@pytest.mark.parametrize("reprice_order", [True, False])
def test_quoted_manager_waits_then_fails_without_completion_or_amount(client, checkout, monkeypatch, reprice_order):
    from src.app.services.orders import settlement_payment
    oid, headers = checkout.submit(method="later")
    rid = _run(oid).id
    remote, invoice = documents("2484.10", "3449.30", 0)
    remote.update(invoicesOut=[], payedSum=0, positions={"rows": [{
        "quantity": 1, "reserve": 1, "stock": {"quantity": 4, "reserve": 1},
        "assortment": {"meta": {"type": "product", "href": "sku"}}}]})
    ms = SimpleNamespace(get_customer_order=AsyncMock(return_value=remote), get_invoiceout=AsyncMock(return_value=invoice),
        get_currency_identity=AsyncMock(return_value={"id": str(CURRENCY), "isoCode": "RUB", "code": "643"}))
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: ms)
    monkeypatch.setattr(settlement_payment, "get_moysklad_client", lambda: ms)
    monkeypatch.setattr(payments, "verify_manager_handoff", settlement_payment.verify_manager_handoff)
    with Session(sync_engine) as db:
        order = db.get(Order, oid)
        db.get(User, order.user_id).moysklad_counterparty_id = CID
        order.grand_total, order.amocrm_lead_id = Decimal("2474.10"), 123
        order.moysklad_customerorder_id = OID
        identity = {"counterparty_id": str(CID), "organization_id": str(ORG)}
        legacy_snapshot = {k: v for k, v in order.checkout_snapshot.items() if k != "manager_order_handoff"}
        order.checkout_snapshot = {**legacy_snapshot, "stock_reservation": {"status": "exported",
            "remote_quantities": {"sku": 1}}, "moysklad_document_identity": identity, "settlement_payment": {
            **identity, "version": 1, "mode": "automatic", "status": "awaiting_invoice", "quoted_cash_rubles": "2474.10",
            "gross_rubles": "2484.10", "maximum_balance_rubles": "10"}}
        job = db.get(IntegrationRun, rid)
        job.input_json = {**job.input_json, "terms": auto._approved_terms(order)}
        db.commit()
    def verify_progress(expected, state):
        client.portal.call(jobs.execute_integration_run, rid)
        assert _run(oid).status == expected, _run(oid).error
        params = {"order_id": oid, "automatic_checkout": True, "accept_pending_amount": True}
        response = client.get("/api/v1/payments/status", params=params, headers=headers).json()
        assert response["checkout_progress"] == state and response["amount_rubles"] is None
        assert response["status"] == state and not response["is_paid"]
        saved = _get_order(oid)
        assert not saved.is_paid and saved.grand_total == Decimal("2474.10")
        assert "manager_handoff" not in saved.checkout_snapshot and saved.payment_provider is None
        with Session(sync_engine) as db:
            assert db.scalar(select(IntegrationRun.id).where(
                IntegrationRun.idempotency_key == f"app:checkout-notice:{rid}:created")) is None

    verify_progress("retrying", "processing")
    remote["invoicesOut"] = [ref(IID)]
    if reprice_order:
        remote["sum"] = 344930
    payment_attempt._local_deadlines.clear()
    _due(rid)
    verify_progress("error", "needs_review")
    checkout.invoice.assert_not_awaited()
    checkout.sbp.assert_not_awaited()


@pytest.mark.parametrize("crm_case", ["lost_reply", "wrong_link", "crm_closed"])
def test_robot_delay_handoff_is_recoverable_without_a_second_collection(client, checkout, monkeypatch, crm_case):
    from src.app.services.orders import robot_handoff as handoff, invoice_preparation
    from src.integrations.amocrm.constants import CF, CHECKOUT_PAYMENT_ENUMS, STATUS_IDS
    oid, headers = checkout.submit(method="sbp")
    make_pre_deadline_sbp(oid)
    rid = _run(oid).id
    with Session(sync_engine) as db:
        row = db.get(Order, oid)
        row.moysklad_customerorder_id, row.amocrm_lead_id = OID, 123
        row.checkout_snapshot = {**row.checkout_snapshot, "stock_reservation": {
            "status": "exported", "remote_quantities": {"sku": 1}}, "settlement_payment": {
            "version": 1, "counterparty_id": str(CID), "organization_id": str(ORG), "mode": "automatic",
            "status": "awaiting_invoice", "maximum_balance_rubles": "10",
            "gross_rubles": str(row.grand_total + 10), "quoted_cash_rubles": str(row.grand_total)}}
        job = db.get(IntegrationRun, rid)
        job.input_json = {**job.input_json, "terms": auto._approved_terms(row)}
        db.commit()
    checkout.verify.side_effect = auto.RobotInvoicePending()
    live = AsyncMock(return_value=None)
    monkeypatch.setattr(handoff, "verify_manager_handoff", live)
    lead = {"id": 123, "status_id": STATUS_IDS["won" if crm_case == "crm_closed" else "main"],
            "_embedded": {"tags": []}, "custom_fields_values": [
                {"field_id": CF["ms_order_id"], "values": [{"value": str(uuid4() if crm_case == "wrong_link" else OID)}]}]}
    async def write(lead_id, fields, *, add_tag):
        assert lead_id == 123 and set(fields) == {CF["payment"], CF["checkout_payment_method"]}
        lead["_embedded"]["tags"].append({"name": add_tag})
        lead["custom_fields_values"].append({"field_id": CF["checkout_payment_method"],
                                           "values": [{"enum_id": CHECKOUT_PAYMENT_ENUMS["later"]}]})
        raise TimeoutError("CRM applied the patch but the reply was lost")
    patch = AsyncMock(side_effect=write)
    monkeypatch.setattr(handoff.crm, "amocrm_client", SimpleNamespace(get_lead=AsyncMock(return_value=lead),
                                                                   update_lead_order_fields=patch))
    client.portal.call(jobs.execute_integration_run, rid)
    assert _run(oid).status == "retrying" and not handoff.ticket(_get_order(oid))
    live.assert_not_awaited()
    monkeypatch.setattr(handoff, "GRACE", timedelta(0))
    payment_attempt._local_deadlines.clear()
    _due(rid)
    client.portal.call(jobs.execute_integration_run, rid)
    assert handoff.ticket(_get_order(oid))["state"] == "sending"
    if crm_case == "lost_reply":
        assert _run(oid).status == "retrying"
        _due(rid)
        client.portal.call(jobs.execute_integration_run, rid)
        assert _run(oid).status == "success", _run(oid).error
        patch.assert_awaited_once()
        params = {"order_id": oid, "automatic_checkout": True}
        status = client.get("/api/v1/payments/status", params=params, headers=headers).json()
        assert status["manager_review"] and status["payment_method"] == "later" and status["amount_rubles"] is None
        assert not status["is_paid"] and not status["can_retry"] and not status["invoice_id"]
        replay = client.post("/api/v1/payments/create", json={**params, "payment_method": "sbp"}, headers=headers)
        assert replay.is_success and replay.json() == status
        async def late_robot():
            async with SessionLocal() as db:
                return await invoice_preparation.prepare_robot_invoice(db, await db.get(Order, oid))
        assert client.portal.call(late_robot)["skipped"] == "manager_owns_collection"
        followup = client.get(f"/api/v1/users/me/orders/{oid}", headers=headers).json()
        assert followup["status_code"] == "created" and followup["payment_provider"] == "manager"
    else:
        patch.assert_not_awaited()
        assert _run(oid).status == "error" and not handoff.confirmed_handoff(_get_order(oid))
    assert _get_order(oid).moysklad_customerorder_id == OID and not _get_order(oid).is_paid
    checkout.export.assert_not_awaited()
    checkout.invoice.assert_not_awaited()
    checkout.sbp.assert_not_awaited()


def test_one_hour_deadline_preserves_concrete_safe_reason_and_one_notice(client, checkout, monkeypatch):
    oid, headers = checkout.submit(method="later")
    rid = _run(oid).id
    request = httpx.Request("GET", "https://api.moysklad.ru/api/remap/1.2/entity/country?token=private-example")
    checkout.export.side_effect = httpx.HTTPStatusError(f"429 {request.url}", request=request,
        response=httpx.Response(429, headers={"Retry-After": "7200"}))
    with Session(sync_engine) as db:
        run = db.get(IntegrationRun, rid)
        run.attempts, run.max_attempts = 14, 14
        run.started_at = datetime.now(timezone.utc) - timedelta(minutes=52)
        db.commit()
    client.portal.call(jobs.execute_integration_run, rid)
    run = _run(oid)
    assert run.attempts == 15 and run.status == "retrying"
    assert run.next_attempt_at == run.started_at + timedelta(hours=1)
    url = f"/api/v1/users/me/orders/{oid}"
    data = client.get(url, headers=headers).json()
    assert data["status_code"] == "processing"
    issue = data["checkout_issue"]
    assert issue["retrying"] and issue["code"] == "MS_429" and "страну" in issue["message"]
    def filtered(code):
        return {item["id"] for item in client.get("/api/v1/users/me/orders", headers=headers,
                                                 params={"status_code": code}).json()}
    assert oid in filtered("processing") and oid not in filtered("created")
    assert "private-example" not in str(data) and "https://" not in issue["message"]
    with Session(sync_engine) as db:
        run = db.get(IntegrationRun, rid)
        run.started_at -= timedelta(minutes=10)
        run.next_attempt_at = run.started_at + timedelta(hours=1)
        db.commit()
    client.portal.call(jobs.execute_integration_run, rid)
    client.portal.call(jobs.execute_integration_run, rid)
    assert checkout.export.await_count == 1
    data = client.get(url, headers=headers).json()
    assert data["status_code"] == "checkout_failed" and not data["checkout_issue"]["retrying"]
    assert data["checkout_issue"]["code"] == "MS_429"
    assert oid in filtered("checkout_failed") and oid not in filtered("processing")
    with Session(sync_engine) as db:
        notice = db.scalars(select(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"app:checkout-notice:{rid}:checkout_failed")).one()
        notice_id = notice.id
    push = AsyncMock(return_value=True)
    monkeypatch.setattr("src.app.services.push_notifications.send_push_to_user", push)
    client.portal.call(jobs.execute_integration_run, notice_id)
    client.portal.call(jobs.execute_integration_run, notice_id)
    push.assert_awaited_once()
    assert push.await_args.kwargs["data"]["order_id"] == oid


def test_missing_qr_retries_existing_invoice_without_another_sbp_submission(client, checkout, monkeypatch):
    oid, headers = checkout.submit()
    rid = _run(oid).id
    empty = {"Result": {"PaymentStep": "Created"}}
    checkout.sbp.return_value = empty
    get_state = AsyncMock(return_value=empty)
    monkeypatch.setattr(payments.intellectmoney, "get_bank_card_payment_state", get_state)
    client.portal.call(jobs.execute_integration_run, rid)
    assert _run(oid).status == "retrying"
    assert _get_order(oid).payment_invoice_id == "test-invoice"
    get_state.return_value = {"Result":{"PaymentStep":"Created", "Form3DS":'{"SbpQrCodeUrl":"https://example.test/qr"}'}}
    assert _get_order(oid).checkout_snapshot.get("sbp_ready_invoice_id") is None
    _due(rid)
    client.portal.call(jobs.execute_integration_run, rid)
    assert _run(oid).status == "success", _run(oid).error
    checkout.invoice.assert_awaited_once()
    checkout.sbp.assert_awaited_once()
    assert _get_order(oid).checkout_snapshot["sbp_ready_invoice_id"] == "test-invoice"


def test_no_push_uses_only_the_verified_buyer_email(client, checkout, monkeypatch):
    oid, _ = checkout.submit(method="later")
    from src.app.services.orders.checkout_lifecycle import notify_result
    monkeypatch.setattr("src.app.services.push_notifications.send_push_to_user", AsyncMock(return_value=False))
    mail = AsyncMock()
    monkeypatch.setattr("src.app.services.email_verification.send_checkout_result_email", mail)
    async def notify():
        async with SessionLocal() as db:
            return await notify_result(db, oid, "created")
    result = client.portal.call(notify)
    assert result["channel"] == "email"
    mail.assert_awaited_once()
    assert _get_order(oid).order_code in mail.await_args.kwargs["subject"]
    guest, _ = checkout.submit(source="guest")
    oid = guest
    assert client.portal.call(notify)["reason"] == "no_verified_channel"
    mail.assert_awaited_once()


def test_legacy_post_stages_missing_export_but_get_does_not(client, checkout):
    oid, headers = checkout.submit(automatic=False)
    client.get("/api/v1/payments/status", params={"order_id": oid}, headers=headers)
    with Session(sync_engine) as db:
        assert db.scalar(select(IntegrationRun.id).where(IntegrationRun.idempotency_key == auto._key(oid))) is None
    for _ in range(2):
        r = client.post("/api/v1/payments/create", json={"order_id": oid}, headers=headers)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "settlement_pending"
    client.portal.call(jobs.execute_integration_run, _run(oid).id)
    assert _run(oid).status == "success", _run(oid).error
    checkout.invoice.assert_awaited_once()
    checkout.export.assert_awaited_once()
