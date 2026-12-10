from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.app.services.admin import alerts
from src.app.services.orders import automatic_checkout
from src.app.services.orders import company_order_view as view
from src.database.schemas.orders.order import CompanyOrderView
from src.integrations.moysklad.client.common import CUSTOMER_ORDER_ATTR_IDS
from src.integrations.moysklad.idempotency import build_customerorder_external_code


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def company_order(monkeypatch):
    agent, org, currency, ms_id = (uuid4() for _ in range(4))
    monkeypatch.setattr(view.config, "MOY_SKLAD_CURRENCY_ID", str(currency))
    order = SimpleNamespace(id=9, order_code="EP-TESTVIEW", order_number="EP-TESTVIEW", currency="RUB", grand_total=Decimal("100"),
        delivery_total=Decimal("30"), updated_at=1, is_paid=False, is_canceled=False, is_shipped=False,
        payment_method="sbp", payment_status="pending", payment_invoice_id="old-qr",
        delivery_created_at=None, delivery_provider_ref=None, yandex_request_id=None,
        moysklad_customerorder_id=ms_id, amocrm_lead_id=42, checkout_snapshot={
            "moysklad_document_identity": {"counterparty_id": str(agent), "organization_id": str(org)},
            "settlement_payment": {"version": 1, "status": "confirmed", "gross_rubles": "120.00"},
        })

    def row(name, kind, price, discount=0):
        return {"id": str(uuid4()), "assortment": {"id": str(uuid4()), "name": name, "meta": {"type": kind}},
                "quantity": 1, "price": price, "discount": discount}

    remote = {"id": str(ms_id), "externalCode": build_customerorder_external_code(order_id=9),
        "name": "09-LONG-ACCOUNTING-ORDER-NUMBER", "updated": "2026-12-09 04:00:00.000", "applicable": True,
        "agent": {"id": str(agent)}, "organization": {"id": str(org)}, "rate": {"currency": {"id": str(currency)}},
        "sum": 12000, "payedSum": 10000, "shipmentAddress": "MS street 10",
        "attributes": [{"id": CUSTOMER_ORDER_ATTR_IDS["deal_link"], "value": f"{view.config.AMOCRM_BASE_URL}/leads/detail/42"},
                       {"id": CUSTOMER_ORDER_ATTR_IDS["tracking_number"], "value": "TRACK-1"}],
        "positions": {"meta": {"size": 2}, "rows": [row("Product", "variant", 10000, 10),
                      row(view.DELIVERY_NAME, "service", 3000)]}}
    return order, remote


def test_view_uses_order_prices_and_keeps_money_received_separate(company_order):
    order, remote = company_order
    result = CompanyOrderView.model_validate(view.build_company_view(order, remote))
    assert result.source_updated_at.isoformat() == "2026-12-09T01:00:00+00:00"
    assert result.order_number == remote["name"]
    assert result.items[0].catalog_unit_rubles == Decimal("100.00")
    assert result.items[0].discount_percent == Decimal("10")
    assert result.items[0].line_rubles == Decimal("90.00")
    assert len(result.items) == 1
    assert result.total_rubles == Decimal("120.00") and result.delivery_rubles == Decimal("30.00")
    assert result.recorded_cash_rubles == Decimal("100.00") and not order.is_paid
    assert result.tracking_number == "TRACK-1" and result.delivery_address == "MS street 10"
    assert not result.payment_revision_pending


def test_company_view_event_rollout_requires_authenticated_receiver(monkeypatch, company_order):
    order, remote = company_order
    order.checkout_snapshot[view.VIEW_KEY] = view.build_company_view(order, remote)
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", [])
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_EVENT_ENABLED", True)
    monkeypatch.setattr(view.config, "ORDER_SYNC_MS_ACCOUNT_ID", str(uuid4()))
    monkeypatch.setattr(view.config, "ORDER_SYNC_MS_WEBHOOK_SECRET", "")
    assert view.company_view(order) is None

    monkeypatch.setattr(view.config, "ORDER_SYNC_MS_WEBHOOK_SECRET", "test-secret-" * 4)
    assert view.company_view(order)["order_number"] == remote["name"]
    monkeypatch.setattr(view.config, "ORDER_SYNC_MS_WEBHOOK_SECRET", "")
    monkeypatch.setattr(view.config, "ORDER_SYNC_MS_DIRECT_KEY_SHA256", "b" * 64)
    assert view.company_view(order)["order_number"] == remote["name"]
    order.moysklad_customerorder_id = None
    assert view.company_view(order) is None


@pytest.mark.parametrize("change", ["agent", "organization", "externalCode", "currency", "link", "archived"])
def test_rejects_unverified_ms_document(company_order, change):
    order, remote = company_order
    if change in {"agent", "organization"}:
        remote[change]["id"] = str(uuid4())
    elif change == "currency":
        remote["rate"]["currency"]["id"] = str(uuid4())
    elif change == "link":
        remote["attributes"] = []
    elif change == "archived":
        remote["applicable"] = False
    else:
        remote[change] = "unrelated"
    with pytest.raises(ValueError, match="company_view_identity_mismatch"):
        view.build_company_view(order, remote)


def test_fails_closed_on_missing_rows_or_amount_mismatch(company_order):
    order, remote = company_order
    incomplete = deepcopy(remote)
    incomplete["positions"]["meta"]["size"] = 3
    with pytest.raises(ValueError, match="incomplete_ms_positions"):
        view.build_company_view(order, incomplete)
    remote["sum"] += 1
    with pytest.raises(ValueError, match="ms_totals_do_not_match_position_rounding"):
        view.build_company_view(order, remote)


def test_does_not_replace_shipping_address_after_dispatch(company_order):
    order, remote = company_order
    remote["demands"] = [{"id": str(uuid4())}]
    assert view.build_company_view(order, remote)["delivery_address"] is None


def test_reads_recipient_only_from_configured_fields_on_this_order(company_order, monkeypatch):
    order, remote = company_order
    monkeypatch.setitem(view.CUSTOMER_ORDER_ATTR_IDS, "recipient_name", "recipient-test-name")
    monkeypatch.setitem(view.CUSTOMER_ORDER_ATTR_IDS, "recipient_phone", "recipient-test-phone")
    remote["attributes"].extend([{"id": "recipient-test-name", "value": "New recipient"},
                                 {"id": "recipient-test-phone", "value": "+70000000000"}])
    reply = view.build_company_view(order, remote)
    assert reply["recipient_name"] == "New recipient"
    assert reply["recipient_phone"] == "+70000000000"
    order.delivery_provider_ref = "existing-shipment"
    assert view.build_company_view(order, remote)["recipient_phone"] is None


@pytest.mark.anyio
async def test_only_allowlisted_order_is_updated_and_a_new_amount_hides_old_qr(company_order, monkeypatch):
    order, remote = company_order
    db = SimpleNamespace(refresh=AsyncMock(), commit=AsyncMock(), scalar=AsyncMock(return_value=None))
    raised = AsyncMock()
    monkeypatch.setattr(alerts, "raise_admin_alert", raised)
    monkeypatch.setattr(alerts, "resolve_admin_alert", AsyncMock())
    original = deepcopy(order.checkout_snapshot)
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", set())
    assert await view.save_company_view(db, order, remote) == {"customer_view": "shadow"}
    db.commit.assert_not_awaited()
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", {order.order_code})
    assert await view.save_company_view(db, order, remote) == {"customer_view": "updated"}
    assert await view.save_company_view(db, order, remote) == {"customer_view": "unchanged"}
    previous = deepcopy(remote)
    remote["updated"] = "2026-12-09 04:01:00.000"
    remote["positions"]["rows"][0]["discount"] = 5
    remote["sum"] = 12500
    assert await view.save_company_view(db, order, remote) == {"customer_view": "updated"}
    assert await view.save_company_view(db, order, previous) == {"customer_view": "stale_ms_revision"}
    equal_timestamp = deepcopy(remote)
    equal_timestamp["shipmentAddress"] = "A different address"
    assert await view.save_company_view(db, order, equal_timestamp) == {"customer_view": "conflicting_ms_revision"}
    raised.assert_awaited_once()
    response = await automatic_checkout.checkout_response(db, order, object(), submit=True)
    assert response["manager_review"] and not response["can_retry"]
    assert response["invoice_id"] is None and response["qr_url"] is None
    assert order.payment_invoice_id == "old-qr" and order.grand_total == Decimal("100")
    assert {key: order.checkout_snapshot[key] for key in original} == original
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", set())
    assert view.company_view(order) is None
    monkeypatch.setattr(view.config, "ORDER_SYNC_CUSTOMER_VIEW_CANARY_CODES", {order.order_code})
    order.is_paid = True
    assert not view.requires_company_payment_review(order)
