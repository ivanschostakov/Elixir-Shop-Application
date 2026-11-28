from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.app.services.orders.payment_rejection import PaymentRejected
from src.app.services.orders.settlement_payment import _check_frozen_invoice
from test_guest_checkout_api import (
    _build_guest_order_payload, _count_orders_for_user, _get_user_by_email,
    guest_email, registered_user, stub_amocrm,
)
from test_orders_api import _build_pickup_payload, _create_ready_draft, variant_factory


@pytest.mark.parametrize("source", ["draft", "basket", "guest"])
def test_price_change_requires_new_confirmation_before_order_creation(
    client, registered_user, guest_email, variant_factory, stub_amocrm, monkeypatch, source,
):
    wake = AsyncMock()
    monkeypatch.setattr("src.app.services.orders.automatic_checkout.notify_worker", wake)
    vid = variant_factory(price=Decimal("422.72"))["variant_id"]
    headers = registered_user["headers"]
    body = {"automatic_checkout": True, "payment_method": "sbp", "expected_total_kopecks": 104443}
    path = "/api/v1/users/me/orders"
    if source == "guest":
        path = "/api/v1/guest/orders"
        body.update(_build_guest_order_payload(variant_id=vid, email=guest_email))
    elif source == "draft":
        body["draft_id"] = _create_ready_draft(client, headers, vid)["id"]
    else:
        assert client.post("/api/v1/users/me/basket/items", headers=headers,
                           json={"variant_id": vid, "quantity": 2}).is_success
        assert client.patch("/api/v1/users/me/basket/checkout", headers=headers, json={
            "new_delivery_address": _build_pickup_payload(), "new_recipient": {
                "name": "Test", "surname": "Buyer", "phone": "+79991234567", "email": "test@example.com"},
        }).is_success
    # The buyer saw one kopeck less than the server's current quote.
    r = client.post(path, headers=headers, json=body)
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "checkout_total_changed"
    assert r.json()["detail"]["total_kopecks"] == 104444
    assert _count_orders_for_user(registered_user["user_id"]) == 0
    if source == "guest":
        assert _get_user_by_email(guest_email) is None
    wake.assert_not_awaited()
    body["expected_total_kopecks"] = 104444
    accepted = client.post(path, headers=headers, json=body)
    assert accepted.is_success, accepted.text
    wake.assert_awaited_once()


@pytest.mark.parametrize("cash", ["2474.16", "2474.09"])
def test_external_invoice_cannot_replace_the_checkout_quote(cash):
    order = SimpleNamespace(moysklad_invoiceout_id=None)
    result = SimpleNamespace(cash_rubles=Decimal(cash))
    settlement = {"quoted_cash_rubles": "2474.10", "status": "awaiting_invoice"}
    with pytest.raises(PaymentRejected) as exc:
        _check_frozen_invoice(order, settlement, result)
    assert exc.value.reason_code == "settlement_quote_mismatch"
    result.cash_rubles = Decimal("2474.10")
    _check_frozen_invoice(order, settlement, result)
