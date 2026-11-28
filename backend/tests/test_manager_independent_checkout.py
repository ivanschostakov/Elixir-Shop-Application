"""A shared-channel manager order is delivered to CRM, not collected by the app."""
from decimal import Decimal
from uuid import uuid4

import pytest
import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.services.admin import jobs
from src.database.models import IntegrationRun, Order, OrderBenefitApplication
from src.integrations.amocrm.constants import CF, CHECKOUT_PAYMENT_ENUMS
from test_checkout_routes_matrix import (
    SPEND, URL, application_ids, assert_once, job, local_only, replay, run_now, submit,
)
from test_orders_api import _get_order, registered_user, stub_amocrm, sync_engine, variant_factory


def assert_no_collection(c):
    for call in (c.remote.invoice, c.remote.sbp, c.remote.purchase_info, c.remote.bank_state):
        call.assert_not_awaited()
    assert c.accounting.writes == {("POST", "/entity/customerorder"): 1}
    assert not job(c.oid).input_json.get("payment_submitted")
    with Session(sync_engine) as db:
        application = db.scalars(select(OrderBenefitApplication).where(
            OrderBenefitApplication.order_id == c.oid,
            OrderBenefitApplication.source_kind == "moysklad_settlement")).one()
        assert not application.external_reference
        if c.spend:
            assert application.status != "applied"
        assert not Decimal(str((application.calculation_snapshot or {}).get("exact_balance_rubles") or 0))


def assert_delivered(status):
    assert status["status"] == "success" and status["checkout_progress"] is None
    assert status["manager_handoff_reason"] == "selected_manager" and status["amount_rubles"] is None
    assert status["ms_reservation_confirmed"] and not status["awaiting_settlement"] and not status["manager_review"]
    assert (status["payment_method"], status["payment_status"], status["is_paid"]) == ("later", "pending", False)
    assert not any(status[key] for key in ("can_retry", "invoice_id", "qr_url", "qr_image"))


def assert_amo_acceptance(c, lead_id):
    events = c.remote.crm_events
    tagged = [(i, tag) for i, (kind, key, tag) in enumerate(events) if kind == "tag" and key == lead_id]
    assert len(tagged) == 1
    index, tag = tagged[0]
    assert any(kind == "read" and key == lead_id for kind, key, _ in events[:index])
    assert any(kind == "read" and key == lead_id and tag in tags for kind, key, tags in events[index + 1:])


@pytest.mark.parametrize("referral", [False, True], ids=["cumulative", "referral"])
@pytest.mark.parametrize("welcome", [False, True], ids=["no-welcome", "welcome"])
@pytest.mark.parametrize("spend", [Decimal("0"), SPEND], ids=["zero", "positive"])
def test_shared_manager_confirmed_before_invoice(client, submit, referral, welcome, spend):
    c = submit(referral, spend, welcome, "later", shared=True, delayed=True)
    initial = _get_order(c.oid)
    assert initial.checkout_snapshot["manager_order_handoff"] == {"version": 1, "state": "requested"}
    original_apps = application_ids(c)

    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    finished = job(c.oid)
    assert finished.status == "success", (finished.status, finished.error)
    assert c.accounting.invoice is None
    order = assert_once(c)
    receipt = order.checkout_snapshot["manager_delivery"]
    assert (receipt["version"], receipt["state"], receipt["reason"], receipt["verified"]) == (
        1, "confirmed", "selected_manager", True)
    assert (receipt["lead"], receipt["ms_order"]) == (str(order.amocrm_lead_id), str(c.accounting.oid))
    c.remote.get_lead.assert_any_await(order.amocrm_lead_id)
    assert_amo_acceptance(c, order.amocrm_lead_id)
    assert c.accounting.reads[f"/entity/customerorder/{c.accounting.oid}", "stock"] >= 1
    assert c.accounting.reads[f"/entity/currency/{c.accounting.currency}", None] >= 1
    fields = c.remote.lead["fields"]
    assert fields[CF["ms_order_id"]] == str(c.accounting.oid)
    assert fields[CF["checkout_payment_method"]].enum_id == CHECKOUT_PAYMENT_ENUMS["later"]
    crm_writes = c.remote.patch_fields.await_count, c.remote.note.await_count

    for late in (False, True):
        if late:
            c.accounting.publish_robot_invoice()
            # Older deployments can already have queued a preparation job at export.
            with Session(sync_engine) as db:
                preparation = db.scalar(select(IntegrationRun).where(
                    IntegrationRun.idempotency_key == f"ms:prepare-robot-invoice:{c.oid}"))
            if preparation:
                run_now(client, preparation)
                result = job(c.oid, "ms:prepare-robot-invoice:")
                assert result.status == "success", result.error
        assert _get_order(c.oid).moysklad_invoiceout_id is None, f"Invoice bound after manager delivery (late={late})"
        assert_no_collection(c)
        status = replay(client, c, check_payment=assert_delivered)
        assert_delivered(status)
        detail = client.get(f"{URL}/{c.oid}", headers=c.headers)
        assert detail.is_success, detail.text
        assert detail.json()["checkout_snapshot"]["manager_delivery"] == receipt
        order = assert_once(c)
        assert order.payment_provider == "manager" and order.payment_invoice_id is None
        assert order.moysklad_invoiceout_id is None
        assert application_ids(c) == original_apps
        assert (c.remote.patch_fields.await_count, c.remote.note.await_count) == crm_writes
        assert_no_collection(c)


@pytest.mark.parametrize("missing", ["stock", "reserve", "amount"])
def test_shared_manager_only_offers_reconciliation_for_invalid_order(client, submit, missing):
    c = submit(True, SPEND, True, "later", shared=True, delayed=True)
    if missing == "stock":
        # The order POST still echoes the requested reserve; live availability does not cover it.
        c.accounting.available_stock = 0
    elif missing == "reserve":
        c.accounting.stock_read_overrides["positions"] = {"rows": [], "meta": {"size": 3}}
    else:
        c.accounting.stock_read_overrides["sum"] = int(c.gross * 100) - 1
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    status = replay(client, c)
    assert status["manager_handoff_reason"] == "order_reconciliation" and status["amount_rubles"] is None
    assert status["manager_review"] and not status["ms_reservation_confirmed"]
    assert not status["is_paid"] and not status["invoice_id"] and not status["qr_url"]
    assert_amo_acceptance(c, _get_order(c.oid).amocrm_lead_id)
    assert_no_collection(c)


def test_manager_recovers_applied_tag_after_lost_reply(client, submit):
    c = submit(True, SPEND, True, "later", shared=True, delayed=True)
    patch_fields = c.remote.patch_fields.side_effect

    async def lose_tag_reply(*args, **kwargs):
        result = await patch_fields(*args, **kwargs)
        if kwargs.get("add_tag"):
            raise httpx.ReadTimeout("CRM accepted the tag but its response was lost")
        return result

    c.remote.patch_fields.side_effect = lose_tag_reply
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    waiting = job(c.oid)
    assert waiting.status == "retrying", waiting.error
    order = _get_order(c.oid)
    assert order.checkout_snapshot["manager_delivery"]["state"] == "sending"
    assert_no_collection(c)
    run_now(client, waiting)
    finished = job(c.oid)
    assert finished.status == "success", finished.error
    assert_delivered(replay(client, c, check_payment=assert_delivered))
    assert_amo_acceptance(c, order.amocrm_lead_id)
    assert_once(c)
    assert_no_collection(c)


@pytest.mark.parametrize("unavailable", [
    "wrong_lead_id", "wrong_crm_link", "tag_not_acknowledged", "closed_crm_lead", "paid_ms_order",
])
def test_shared_manager_does_not_report_normal_delivery_without_acceptance(client, submit, unavailable):
    c = submit(True, SPEND, True, "later", shared=True, delayed=True)
    if unavailable == "paid_ms_order":
        c.accounting.stock_read_overrides["payedSum"] = int(c.gross * 100)
    else:
        read = c.remote.get_lead.side_effect

        async def read_unavailable(lead_id):
            lead = await read(lead_id)
            if unavailable == "wrong_lead_id":
                lead["id"] = lead_id + 1
            elif unavailable == "wrong_crm_link":
                for field in lead["custom_fields_values"]:
                    if field["field_id"] == CF["ms_order_id"]:
                        field["values"] = [{"value": str(uuid4())}]
            elif unavailable == "tag_not_acknowledged":
                lead["_embedded"]["tags"] = []
            else:
                lead["status_id"] = 143  # Closed/lost in amoCRM.
            return lead
        c.remote.get_lead.side_effect = read_unavailable
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    order = _get_order(c.oid)
    status = client.get("/api/v1/payments/status", headers=c.headers,
                        params={"order_id": c.oid, "automatic_checkout": True})
    assert status.is_success, status.text
    payload = status.json()
    assert payload.get("manager_handoff_reason") != "selected_manager"
    if unavailable != "paid_ms_order":
        assert job(c.oid).status in {"error", "retrying"}
        assert payload["checkout_progress"] in {"processing", "needs_review"}
        c.remote.get_lead.assert_any_await(order.amocrm_lead_id)
    assert not payload["invoice_id"] and not payload["qr_url"] and not order.is_paid
    assert_no_collection(c)


@pytest.mark.parametrize("state", ["declined", "closed", "paid"])
def test_worker_cannot_publish_normal_delivery_for_terminal_order(client, submit, state):
    c = submit(False, SPEND, False, "later", shared=True, delayed=True)
    with Session(sync_engine) as db:
        order = db.get(Order, c.oid)
        if state == "paid":
            order.is_paid, order.payment_status = True, "paid"
        elif state == "closed":
            order.is_canceled = True
        else:
            order.payment_status = "error"
        db.commit()
    client.portal.call(jobs.execute_integration_run, job(c.oid).id)
    status = client.get("/api/v1/payments/status", headers=c.headers,
                        params={"order_id": c.oid, "automatic_checkout": True})
    assert status.is_success, status.text
    assert status.json().get("manager_handoff_reason") != "selected_manager"
    assert status.json()["is_paid"] is (state == "paid")
    assert (_get_order(c.oid).checkout_snapshot.get("manager_delivery") or {}).get("reason") != "selected_manager"
    assert not c.accounting.writes
    c.remote.create_lead.assert_not_awaited()
    for call in (c.remote.invoice, c.remote.sbp, c.remote.purchase_info, c.remote.bank_state):
        call.assert_not_awaited()
