from decimal import Decimal
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException, Request

import config
from src.app.services.orders import payments
from src.app.services.orders.creation.snapshots import _build_checkout_snapshot
from src.integrations.intellectmoney import IntellectMoneyError
from src.integrations.moysklad.app_invoice import direct_zero_checkout
from test_checkout_ms_handoff import checkout  # Reuse its MockTransport MS company.


@pytest.fixture
def anyio_backend():
    return "asyncio"


def benefits(buyer, automatic):
    apps = [{"source_kind": "app_referral", "applied_discount_amount": 2},
            {"source_kind": "app_welcome", "applied_discount_amount": 3}]
    if automatic:
        apps.append({"source_kind": "moysklad_settlement", "source_external_id": str(buyer),
                     "applied_discount_amount": 0, "benefit_units": 0})
    return {"cash_total": 10, "basket_subtotal": 15, "stacked_discount_amount": 5,
            "total_after_discounts": 10, "stacked_discount_options": apps, "use_bonus_rubles": automatic,
            "balance_redemption_mode": "automatic" if automatic else "explicit",
            "bonus_applied_points": 0, "bonus_applied_rubles": 0,
            "settlement_balance_rubles": 0 if automatic else None,
            "settlement_counterparty_id": str(buyer) if automatic else None}


@pytest.fixture
def draft():
    item = Obj(product_id=7, variant_id=1, product_name="Item", variant_name="Standard", product_sku="TEST-7",
               quantity=1, unit_price=Decimal("15.00"), line_total=Decimal("15.00"))
    return Obj(recipient=Obj(name="Test", surname="Buyer", email="test@example.test", phone="+79991234567",
                            is_profile_snapshot=False),
               items=[item], basket_subtotal=item.line_total, delivery_total=Decimal(0), currency="RUB", comment=None)


def snapshot(draft, buyer, method, resolved):
    catalog_sources = {i.variant_id: (i.unit_price, Obj(discount_percent=0)) for i in draft.items}
    return _build_checkout_snapshot(draft, payment_method=method, selected_delivery_service="CDEK",
        selected_delivery_payload={}, resolved_benefits=resolved, linked_buyer_id=buyer, catalog_sources=catalog_sources)


@pytest.mark.parametrize("case", ["no_channel", "guest", "guest_amgroup", "missing_spend", "missing_points", "no_cash",
                                   "unknown_wallet", "positive_wallet", "positive_spend", "conflicting_application"])
def test_no_inferred_zero(monkeypatch, case, draft):
    buyer = UUID(int=2)
    monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", None if case == "no_channel" else str(UUID(int=10)))
    data = benefits(buyer, case not in {"missing_spend", "missing_points"})
    if case in {"guest", "guest_amgroup"}:
        data = None
        monkeypatch.setattr(config, "MOY_SKLAD_AMGROUP_CHECKOUT_ENABLED", case == "guest_amgroup")
        monkeypatch.setattr(config, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    elif case in {"missing_spend", "missing_points", "unknown_wallet", "no_cash"}:
        del data[{"missing_spend": "bonus_applied_rubles", "missing_points": "bonus_applied_points",
                  "unknown_wallet": "settlement_balance_rubles", "no_cash": "cash_total"}[case]]
    elif case == "positive_wallet":
        data["settlement_balance_rubles"] = 1
    elif case == "positive_spend":
        data["bonus_applied_rubles"] = 1
    elif case == "conflicting_application":
        data["stacked_discount_options"][-1]["applied_discount_amount"] = 1
    result = snapshot(draft, buyer, "sbp", data)
    assert "direct_zero_checkout" not in result
    if case == "guest_amgroup":
        assert result["crm_order_owner"] == "amgroup"
    if case == "unknown_wallet":
        assert result["benefits"]["settlement_balance_rubles"] is None


@pytest.fixture
def scenario(checkout, monkeypatch, draft):
    state, order, export, client = checkout
    db = state.db
    buyer = state.buyer.moysklad_counterparty_id
    monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", str(UUID(int=10)))
    monkeypatch.setattr(payments, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: client)
    monkeypatch.setattr("src.app.services.orders.payment_attempt.get_cache_service", lambda: Obj(client=None))
    order.items, order.basket_subtotal = draft.items, draft.basket_subtotal
    order.payment_provider, order.order_number, order.amocrm_lead_id = None, "EP-TEST", 31
    order.status = "Создан"
    order.recipient = draft.recipient
    db.get = AsyncMock(return_value=state.buyer)
    app = Obj(status="pending", external_reference=None, source_external_id=str(buyer), discount_amount=0,
              benefit_units=0, calculation_snapshot={})
    db.execute.return_value = Obj(scalar_one=lambda: app)

    async def update(_, obj, patch, **kwargs):
        for key, value in patch.model_dump(exclude_unset=True).items():
            setattr(obj, key, value)
        return obj
    monkeypatch.setattr(payments, "update_order", update)
    monkeypatch.setattr(payments, "_move_lead_to_pending_payment", AsyncMock(return_value=order))
    monkeypatch.setattr(payments, "_record_invoice_sent", AsyncMock())
    monkeypatch.setattr(payments, "_resolve_payment_qr_image", AsyncMock(return_value=None))
    monkeypatch.setattr(payments, "sync_paid_order_referral_to_app_safe", AsyncMock())
    monkeypatch.setattr(payments, "record_customer_event_safe", AsyncMock())
    monkeypatch.setattr("src.app.services.orders.payment_effects.queue_payment_effects", AsyncMock(return_value=None))
    gw = payments.intellectmoney
    monkeypatch.setattr(gw, "shop_id", "TEST")
    monkeypatch.setattr(gw, "create_invoice", AsyncMock(return_value={"InvoiceId": "IM-1"}))
    info = {"Result": {"Invoice": {"InvoiceId": "IM-1", "OrderId": "08-3N6A24",
                       "TotalAmount": {"Amount": "10.00", "Currency": "RUB"}}, "Eshop": {"EshopId": "TEST"}}}
    monkeypatch.setattr(gw, "get_purchase_info", AsyncMock(return_value=info))
    qr = {"Result": {"PaymentStep": "Created", "Form3DS": '{"SbpQrCodeUrl":"https://example.test/pay"}'}}
    monkeypatch.setattr(gw, "sbp_payment", AsyncMock(return_value=qr))
    monkeypatch.setattr(gw, "get_bank_card_payment_state", AsyncMock(return_value=qr))
    request = Request({"type": "http", "scheme": "https", "server": ("example.test", 443), "headers": [],
                       "path": "/", "query_string": b"", "client": ("127.0.0.1", 1)})
    async def start(method="sbp", automatic=True):
        order.payment_method = method
        order.checkout_snapshot.update(snapshot(draft, buyer, method, benefits(buyer, automatic)))
        assert direct_zero_checkout(order) and "settlement_payment" not in order.checkout_snapshot
        await export()
        await export()
        assert not any("/entity/invoiceout" in path for _, path in state.calls)
        assert state.calls.count(("POST", "/entity/customerorder")) == 1

    async def pay():
        return await payments._create_payment_for_order(db, order=order, request=request)
    async def status(**kwargs):
        return await payments.get_payment_status_for_order(db, order=order, request=request, **kwargs)
    return Obj(state=state, order=order, client=client, start=start, pay=pay, status=status, gw=gw, info=info, app=app)


@pytest.mark.anyio
@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("method", ["sbp", "later"])
async def test_discounted_zero_handoff_and_replay(scenario, method, automatic):
    s = scenario
    await s.start(method, automatic)
    row, = s.state.posted["positions"]["rows"]
    assert (row["quantity"], row["price"], Decimal(str(row["discount"]))) == (1, 1500, Decimal("33.33333333"))
    for read in (s.pay, s.pay, s.status):
        receipt = await read()
        assert receipt["amount_rubles"] == 10 and not receipt["awaiting_settlement"] and not receipt["is_paid"]
        if method == "sbp":
            assert receipt["qr_url"] == "https://example.test/pay"
        else:
            assert not receipt["qr_url"] and s.order.payment_provider == "manager"
    assert s.order.moysklad_invoiceout_id is None
    if automatic:
        assert s.app.status == "applied" and s.app.external_reference is None
    if method == "sbp":
        s.gw.create_invoice.assert_awaited_once()
        assert s.gw.create_invoice.await_args.kwargs["order_id"] == "08-3N6A24"
        assert s.gw.create_invoice.await_args.kwargs["amount_rub"] == Decimal(10)
        s.gw.sbp_payment.assert_awaited_once()
    else:
        s.gw.create_invoice.assert_not_awaited()
        s.gw.get_purchase_info.assert_not_awaited()
        assert (await s.status(check_invoice=True))["awaiting_settlement"] is False
    await s.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["wrong_sum", "wrong_buyer", "reserve_ok", "invoice", "balance", "channel", "line_price", "application"])
async def test_verify_zero_before_gateway(scenario, change):
    s = scenario
    await s.start()
    if change == "channel":
        s.state.posted["salesChannel"]["meta"]["href"] = "https://ms.test/entity/saleschannel/" + str(UUID(int=12))
    elif change == "line_price":
        s.state.posted["positions"]["rows"][0]["price"] += 1
    elif change == "application":
        s.app.discount_amount = 1
    else:
        setattr(s.state, change, False if change == "reserve_ok" else 1)
    with pytest.raises(HTTPException):
        await s.pay()
    s.gw.create_invoice.assert_not_awaited()
    assert not s.order.payment_invoice_id
    await s.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["unknown_id", "recover", "mismatch", "paid"])
async def test_lost_response_never_resubmits(scenario, outcome):
    s = scenario
    await s.start()
    if outcome == "unknown_id":
        s.gw.create_invoice.side_effect = IntellectMoneyError("lost submission response")
    else:
        s.gw.sbp_payment.side_effect = IntellectMoneyError("lost QR response")
    with pytest.raises(HTTPException):
        await s.pay()
    if outcome == "unknown_id":
        pending = await s.pay()
        assert pending["manager_review"] and not pending["qr_url"] and not pending["invoice_id"]
        s.gw.sbp_payment.assert_not_awaited()
    else:
        assert s.order.payment_invoice_id == "IM-1"
        if outcome == "mismatch":
            s.info["Result"]["Invoice"]["TotalAmount"]["Currency"] = "USD"
            with pytest.raises(HTTPException):
                await s.status()
        else:
            if outcome == "paid":
                s.gw.get_bank_card_payment_state.return_value["Result"]["PaymentStatus"] = 5
            receipt = await s.pay()
            assert receipt["is_paid"] == (outcome == "paid")
            assert bool(receipt["qr_url"]) == (outcome == "recover")
        s.gw.sbp_payment.assert_awaited_once()
    s.gw.create_invoice.assert_awaited_once()
    await s.client.aclose()


@pytest.mark.anyio
async def test_paid_effects_do_not_discover_an_invoice(scenario, monkeypatch):
    from src.app.services.orders.payment_effects import apply_payment_effects
    from src.integrations.moysklad import order_sync

    s = scenario
    await s.start()
    await s.pay()
    s.order.is_paid, s.order.payment_status = True, "paid"
    expected = {"invoice_id": s.order.payment_invoice_id, "payment_status": "paid"}
    monkeypatch.setattr("src.app.services.orders.crm._move_lead_to_payment_result_status", AsyncMock())
    monkeypatch.setattr(order_sync, "sync_moysklad_customerorder_state", AsyncMock())
    monkeypatch.setattr(order_sync, "sync_moysklad_invoiceout_state", AsyncMock())
    assert (await apply_payment_effects(s.state.db, s.order, expected))["payment_status"] == "paid"
    assert await apply_payment_effects(s.state.db, s.order, {**expected, "invoice_id": "other"}) == {"skipped": "superseded"}
    order_sync.sync_moysklad_customerorder_state.assert_awaited_once()
    order_sync.sync_moysklad_invoiceout_state.assert_not_awaited()
    await s.client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("bank_paid", [False, True])
async def test_direct_zero_crm_paid_webhook_cannot_replace_bank_confirmation(scenario, monkeypatch, bank_paid):
    from src.app.services.orders import crm
    s = scenario
    await s.start()
    await s.pay()
    s.order.status = "Создан"
    s.order.delivery_created_at = s.order.created_at
    s.order.is_paid = bank_paid
    s.order.payment_status = "paid" if bank_paid else "pending"
    for name in ("update_order", "get_order_by_id", "sync_moysklad_customerorder_state", "sync_moysklad_invoiceout_state",
                 "send_order_status_change_notification_if_needed", "sync_paid_order_referral_to_app_safe"):
        monkeypatch.setattr(crm, name, AsyncMock(return_value=s.order))
    result = await crm.apply_amocrm_status_update(s.state.db, order=s.order, status_id=crm.amocrm_client.STATUS_IDS["check_paid"])
    assert result.is_paid is bank_paid
    assert crm.update_order.await_count == crm.sync_moysklad_customerorder_state.await_count == int(bank_paid)
    crm.sync_moysklad_invoiceout_state.assert_not_awaited()
    await s.client.aclose()
