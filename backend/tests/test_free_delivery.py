from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.orm import Session

from conftest import app
from src.app.modules.admin import checkout_promotions as admin_api
from src.app.services.admin import permissions as admin_permissions
from src.app.services.free_delivery import FreeDeliverySettings
from src.database.models import CatalogSettings, Order
from test_automatic_checkout_db import checkout, registered_user
from test_guest_checkout_api import (
    _build_guest_order_payload,
    _build_pickup_payload,
    guest_email,
    stub_amocrm,
    sync_engine,
    variant_factory,
)


def test_free_delivery_uses_inclusive_ruble_subtotal_and_can_be_disabled():
    settings = FreeDeliverySettings()
    assert not settings.applies(Decimal("19999.99"), "RUB")
    assert settings.applies(Decimal("20000"), "RUB")
    assert not settings.applies(Decimal("20000"), "KZT")
    custom = FreeDeliverySettings(minimum_subtotal=Decimal("1000.01"))
    assert not custom.applies(Decimal("1000"), "RUB")
    assert custom.applies(Decimal("1000.01"), "RUB")
    assert not FreeDeliverySettings(enabled=False).applies(Decimal("30000"), "RUB")


@pytest.fixture
def delivery_settings():
    with Session(sync_engine) as db:
        row = db.get(CatalogSettings, 1)
        previous = row.free_delivery_enabled, row.free_delivery_minimum
        row.free_delivery_enabled, row.free_delivery_minimum = True, Decimal("20000.00")
        db.commit()
    try:
        yield
    finally:
        with Session(sync_engine) as db:
            row = db.get(CatalogSettings, 1)
            row.free_delivery_enabled, row.free_delivery_minimum = previous
            db.commit()


def test_admin_can_toggle_free_delivery_and_save_a_custom_threshold(client, delivery_settings, monkeypatch):
    permissions = set()
    app.dependency_overrides[admin_permissions.get_current_admin_context] = lambda: admin_permissions.AdminContext(
        user=SimpleNamespace(id=42), admin=SimpleNamespace(user_id=42), session=SimpleNamespace(id=7),
        roles=("content",), permissions=frozenset(permissions),
    )
    monkeypatch.setattr(admin_permissions, "ADMIN_READ_ONLY", False)
    audit = AsyncMock()
    monkeypatch.setattr(admin_api, "add_admin_audit", audit)
    url = "/api/v1/admin/checkout-promotions/free-delivery"
    assert client.put(url, json={"enabled": False, "minimum_subtotal": "15000.50"}).status_code == 403
    permissions.add("catalog.merchandise")
    initial = client.get(url)
    assert initial.status_code == 200, initial.text
    assert Decimal(initial.json()["minimum_subtotal"]) == Decimal("20000.00")
    assert initial.json()["enabled"] is True
    assert client.put(url, json={"enabled": True, "minimum_subtotal": "0"}).status_code == 422
    save = client.put(url, json={"enabled": False, "minimum_subtotal": "15000.50"})
    assert save.status_code == 200, save.text
    assert client.get(url).json() == {"enabled": False, "minimum_subtotal": "15000.50"}
    assert audit.await_args.kwargs["action"] == "checkout.free_delivery.update"


@pytest.mark.parametrize("source", ["basket", "draft"])
def test_checkout_quotes_and_orders_preserve_carrier_tariff_but_charge_zero(
    client, checkout, registered_user, variant_factory, delivery_settings, source,
):
    catalog = variant_factory(price=Decimal("10000"))
    headers = {**registered_user["headers"], "X-App-Platform": "android"}
    basket = "/api/v1/users/me/basket"
    response = client.post(f"{basket}/items", headers=headers, json={"variant_id": catalog["variant_id"], "quantity": 2})
    assert response.is_success, response.text
    recipient = {"name": "Test", "surname": "Buyer", "phone": "+79991234567", "email": registered_user["email"]}
    order_payload = {"payment_method": "later", "automatic_checkout": True, "expected_total_kopecks": 2_000_000}
    benefits = {}
    if source == "basket":
        quote = client.patch(f"{basket}/checkout", headers=headers, json={
            "new_delivery_address": _build_pickup_payload(), "new_recipient": recipient,
        })
        benefits["use_basket"] = True
    else:
        drafts = "/api/v1/users/me/order-drafts"
        created = client.post(drafts, headers=headers, json=_build_pickup_payload())
        assert created.is_success, created.text
        draft_id = created.json()["id"]
        quote = client.patch(f"{drafts}/{draft_id}", headers=headers, json={"new_recipient": recipient})
        benefits["draft_id"] = order_payload["draft_id"] = draft_id
    assert quote.is_success, quote.text
    assert Decimal(str(quote.json()["delivery_total"])) == 0
    assert Decimal(str(quote.json()["grand_total"])) == 20000
    checked = client.post("/api/v1/users/me/benefits/check", headers=headers, json=benefits)
    assert checked.is_success, checked.text
    assert Decimal(str(checked.json()["cash_total"])) == 20000
    order_response = client.post("/api/v1/users/me/orders", headers=headers, json=order_payload)
    assert order_response.is_success, order_response.text
    with Session(sync_engine) as db:
        order = db.get(Order, order_response.json()["id"])
        assert order.delivery_total == 0 and order.grand_total == 20000
        assert Decimal(order.checkout_snapshot["checkout_promotions"]["carrier_delivery_rubles"]) == 199
        assert order.checkout_snapshot["checkout_promotions"]["applications"] == []


@pytest.mark.parametrize("expected_total", [2_000_000, 2_019_900])
def test_guest_checkout_accepts_only_current_total_or_original_carrier_quote(
    client, checkout, guest_email, variant_factory, delivery_settings, expected_total,
):
    catalog = variant_factory(price=Decimal("10000"))
    payload = _build_guest_order_payload(variant_id=catalog["variant_id"], email=guest_email)
    quote = client.post("/api/v1/guest/basket/quote", json={"items": payload["items"]})
    assert quote.is_success, quote.text
    assert quote.json()["free_delivery_eligible"] is True
    order_response = client.post("/api/v1/guest/orders", json={
        **payload, "automatic_checkout": True, "expected_total_kopecks": expected_total,
    })
    assert order_response.is_success, order_response.text
    with Session(sync_engine) as db:
        order = db.get(Order, order_response.json()["order"]["id"])
        assert order.delivery_total == 0 and order.grand_total == 20000
        assert Decimal(order.checkout_snapshot["checkout_promotions"]["carrier_delivery_rubles"]) == 199
