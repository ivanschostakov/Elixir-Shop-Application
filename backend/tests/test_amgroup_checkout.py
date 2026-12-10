import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

import config
from src.app.modules.webhooks import router as webhook_router
from src.app.services.orders import amgroup_checkout, crm
from src.app.services.orders.company_order_view import VIEW_KEY
from src.integrations.amocrm.constants import AMGROUP_NEW_ORDER_STATUS_ID, CF, CHECKOUT_CHANNEL_ENUMS, STATUS_IDS, TELEGRAM_NEW_ORDER_STATUS_ID
from src.integrations.amocrm.schemas.common import AmoValue
from src.integrations.moysklad.amgroup import linked_lead_id
from src.integrations.moysklad.app_invoice import freeze_zero_checkout
from src.integrations.moysklad.client.common import CUSTOMER_ORDER_ATTR_IDS
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.order_sync.attributes import _moysklad_attr_values

LEAD_ID = 9881
CRM_BASE = "https://shop.amocrm.ru"


def _deal_link(value):
    return {"id": CUSTOMER_ORDER_ATTR_IDS["deal_link"], "value": value}


@pytest.mark.parametrize("link", [
    "https://shop.amocrm.ru.evil.example/leads/detail/9881",
    "https://other@shop.amocrm.ru/leads/detail/9881",
    "http://shop.amocrm.ru/leads/detail/9881",
    "https://shop.amocrm.ru:0/leads/detail/9881",
    "https://shop.amocrm.ru/leads/detail/9881/notes",
    "https://shop.amocrm.ru/leads/detail/9223372036854775808",
])
def test_link_owner_is_the_configured_crm_account(monkeypatch, link):
    monkeypatch.setattr(config, "AMOCRM_BASE_URL", CRM_BASE)
    with pytest.raises(HTTPException) as caught:
        linked_lead_id({"attributes": [_deal_link(link)]})
    assert caught.value.status_code == 409


@pytest.fixture
def widget(monkeypatch):
    monkeypatch.setattr(config, "AMOCRM_BASE_URL", CRM_BASE)
    order = SimpleNamespace(
        id=128, order_code="EP-TEST128", amocrm_lead_id=None, moysklad_customerorder_id=uuid4(), moysklad_invoiceout_id=None,
        checkout_snapshot={"crm_order_owner": "amgroup", "client_platform": "ios", "order_export_version": 1,
                           "sbp_ready_invoice_id": "bank-18"},
        paid_at=None, payment_status="pending", payment_invoice_id="bank-18", payment_method="sbp",
        is_shipped=False, delivery_created_at=None, is_paid=False, is_active=True, is_canceled=False,
        status="Счет отправлен", delivery_string="Доставка", delivery_total=Decimal("20.00"),
        grand_total=Decimal("140.48"), comment=None, selected_delivery_payload={}, selected_delivery_service="CDEK",
    )
    remote = {"id": str(order.moysklad_customerorder_id), "name": "MS-128",
              "externalCode": build_customerorder_external_code(order_id=order.id),
              "attributes": [_deal_link(f"{CRM_BASE}/leads/detail/{LEAD_ID}?from=widget")]}
    lead = {"id": LEAD_ID, "status_id": AMGROUP_NEW_ORDER_STATUS_ID, "pipeline_id": crm.amocrm_client.PIPELINE_ID}
    fields = {}
    db = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(return_value=None), refresh=AsyncMock(), commit=AsyncMock())

    def assert_no_checkout_row_lock():
        assert not any(call.kwargs.get("with_for_update") for call in db.refresh.await_args_list)

    async def get_lead(lead_id):
        assert_no_checkout_row_lock()
        assert lead_id == LEAD_ID
        values = [{"field_id": field_id, "values": [value]} for field_id, value in fields.items()]
        return {**lead, "custom_fields_values": values}

    async def patch_lead(lead_id, updates, *, price=None):
        assert_no_checkout_row_lock()
        assert lead_id == LEAD_ID
        for field_id, value in updates.items():
            fields[field_id] = {"enum_id": value.enum_id} if isinstance(value, AmoValue) else {"value": value}
        if price is not None:
            lead["price"] = price

    async def update_status(lead_id, stage):
        assert_no_checkout_row_lock()
        assert lead_id == LEAD_ID
        lead["status_id"] = stage

    update = AsyncMock(side_effect=patch_lead)
    move = AsyncMock(side_effect=update_status)
    monkeypatch.setattr(amgroup_checkout, "get_moysklad_client", lambda: SimpleNamespace(
        get_customer_order=AsyncMock(return_value=remote)))
    monkeypatch.setattr(crm.amocrm_client, "get_lead", get_lead)
    monkeypatch.setattr(crm.amocrm_client, "update_lead_order_fields", update)
    monkeypatch.setattr(crm.amocrm_client, "update_lead_status", move)
    return SimpleNamespace(order=order, db=db, remote=remote, lead=lead, fields=fields, update=update, move=move)


def test_unlinked_order_is_left_for_the_widget(widget):
    link = f"{CRM_BASE}/leads/detail/{LEAD_ID}"
    widget.order.checkout_snapshot["moysklad"] = {"deal_link": link}
    attributes = _moysklad_attr_values(widget.order)
    assert attributes["created_by_widget"] is False
    assert "deal_link" not in attributes

    widget.order.checkout_snapshot.pop("crm_order_owner")
    attributes = _moysklad_attr_values(widget.order)
    assert attributes["created_by_widget"] is True
    assert attributes["deal_link"] == link


def test_links_only_after_remote_id_is_readable_and_waits_for_routing(widget):
    with pytest.raises(HTTPException) as caught:
        asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    assert caught.value.status_code == 503
    assert widget.order.amocrm_lead_id == LEAD_ID
    assert widget.fields[CF["ms_order_id"]]["value"] == str(widget.order.moysklad_customerorder_id)
    assert widget.fields[CF["sales_channel"]]["enum_id"] == CHECKOUT_CHANNEL_ENUMS["ios"]
    widget.db.commit.assert_awaited_once()
    widget.move.assert_not_awaited()

    widget.db.refresh.reset_mock()
    widget.lead["status_id"] = STATUS_IDS["main"]
    assert asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order)) == {"lead_id": LEAD_ID}
    widget.move.assert_awaited_once_with(LEAD_ID, STATUS_IDS["pending_payment"])
    widget.update.assert_awaited_once()


def test_conflicting_reciprocal_link_is_not_overwritten(widget):
    widget.fields[CF["ms_order_id"]] = {"value": str(uuid4())}
    with pytest.raises(HTTPException) as caught:
        asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    assert caught.value.status_code == 409
    assert widget.order.amocrm_lead_id is None
    widget.update.assert_not_awaited()
    widget.db.commit.assert_not_awaited()


def test_amgroup_keeps_its_dedicated_sales_channel_for_direct_sbp(widget, monkeypatch):
    monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", str(uuid4()))
    order = widget.order
    order.currency = "RUB"
    order.checkout_snapshot.update(payment_method="sbp", ms_checkout_version=2, benefits={
        "balance_redemption_mode": "explicit", "use_bonus_rubles": False, "bonus_applied_rubles": 0,
        "bonus_applied_points": 0, "cash_total": str(order.grand_total), "applications": [],
    })
    freeze_zero_checkout(order.checkout_snapshot, currency=order.currency)
    assert order.checkout_snapshot.get("direct_zero_checkout")
    widget.lead["status_id"] = STATUS_IDS["main"]
    widget.fields[CF["sales_channel"]] = {"enum_id": 1235318}

    assert asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, order)) == {"lead_id": LEAD_ID}
    assert CF["sales_channel"] not in widget.update.await_args.args[1]
    assert widget.fields[CF["sales_channel"]] == {"enum_id": 1235318}


def test_telegram_order_and_advanced_order_status(widget):
    widget.order.checkout_snapshot["client_platform"] = "web"
    widget.lead["status_id"] = TELEGRAM_NEW_ORDER_STATUS_ID
    asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    widget.move.assert_awaited_once_with(LEAD_ID, STATUS_IDS["pending_payment"])

    widget.db.refresh.reset_mock()
    widget.lead["status_id"] = STATUS_IDS["packaged"]
    widget.order.status = crm.amocrm_client.STATUS_WORDS[STATUS_IDS["packaged"]]
    asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    widget.move.assert_awaited_once()
    assert widget.order.status == crm.amocrm_client.STATUS_WORDS[STATUS_IDS["packaged"]]


def test_link_survives_retryable_stage_write_error(widget):
    widget.lead["status_id"] = STATUS_IDS["main"]
    widget.move.side_effect = HTTPException(503, "amoCRM rate limit")
    with pytest.raises(HTTPException) as caught:
        asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    assert caught.value.status_code == 503
    assert widget.order.amocrm_lead_id == LEAD_ID
    widget.db.commit.assert_awaited_once()


def test_late_provider_payment_does_not_reopen_closed_order(widget):
    widget.lead["status_id"] = STATUS_IDS["main"]
    widget.order.payment_status = "paid"
    widget.order.is_active = False
    widget.order.is_canceled = True
    asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, widget.order))
    widget.move.assert_not_awaited()


def test_does_not_replay_original_prices_to_amgroup_after_a_paid_order_changed(widget, monkeypatch):
    order = widget.order
    monkeypatch.setattr(config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", {order.order_code})
    order.amocrm_lead_id = LEAD_ID
    order.moysklad_invoiceout_id = uuid4()
    order.is_paid, order.payment_status = True, "paid"
    order.checkout_snapshot.update({VIEW_KEY: {"payment_revision_pending": True}, "settlement_payment": {
        "version": 1, "status": "confirmed", "invoice_id": str(order.moysklad_invoiceout_id),
        "cash_rubles": str(order.grand_total), "displayed_spent_rubles": 15,
    }})
    widget.fields[CF["ms_order_id"]] = {"value": str(order.moysklad_customerorder_id)}
    widget.lead.update(price=200, status_id=STATUS_IDS["pending_payment"])
    update_price = AsyncMock()
    monkeypatch.setattr(crm.amocrm_client, "update_lead_price", update_price)
    assert asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, order)) == {"lead_id": LEAD_ID}
    widget.move.assert_awaited_once()
    widget.update.assert_not_awaited()
    update_price.assert_not_awaited()


def test_amgroup_updates_exact_cash_due_without_overwriting_native_budget(widget, monkeypatch):
    order = widget.order
    order.amocrm_lead_id = LEAD_ID
    order.moysklad_invoiceout_id = uuid4()
    order.grand_total = Decimal("3749.10")
    order.checkout_snapshot["settlement_payment"] = {
        "version": 1, "status": "confirmed", "invoice_id": str(order.moysklad_invoiceout_id),
        "gross_rubles": "4522.10", "cash_rubles": "3749.10", "displayed_spent_rubles": 773,
    }
    widget.fields[CF["ms_order_id"]] = {"value": str(order.moysklad_customerorder_id)}
    widget.lead.update(price=4522, status_id=STATUS_IDS["pending_payment"])
    update_price = AsyncMock()
    monkeypatch.setattr(crm.amocrm_client, "update_lead_price", update_price)
    assert asyncio.run(amgroup_checkout.sync_amgroup_lead(widget.db, order)) == {"lead_id": LEAD_ID}
    assert widget.fields[CF["cash_due"]] == {"value": 3749.10}
    assert widget.fields[CF["balance_spent"]] == {"value": 773}
    assert widget.lead["price"] == 4522
    assert widget.update.await_args.kwargs.get("price") is None
    update_price.assert_not_awaited()


def test_routing_webhook_does_not_take_checkout_lock(widget, monkeypatch):
    widget.order.amocrm_lead_id = LEAD_ID
    monkeypatch.setattr(webhook_router, "get_order_by_amocrm_lead_id", AsyncMock(return_value=widget.order))
    read = AsyncMock(side_effect=AssertionError("routing-only event contacted amoCRM"))
    monkeypatch.setattr(webhook_router, "_current_amo_lead", read)
    payload = {"leads[status][0][id]": [str(LEAD_ID)], "leads[status][0][status_id]": [str(AMGROUP_NEW_ORDER_STATUS_ID)]}
    result = asyncio.run(webhook_router._apply_amocrm_event(widget.db, payload, datetime.now(timezone.utc)))
    assert result == {"ok": True, "ignored": "amgroup_routing"}
    widget.db.refresh.assert_not_awaited()
    read.assert_not_awaited()
