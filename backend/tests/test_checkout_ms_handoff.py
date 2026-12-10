import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException

from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync import service


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def checkout(monkeypatch):
    org, buyer, oid, iid, sku = [UUID(int=n) for n in range(1, 6)]
    client = MoySkladClient(token="test", base_url="https://ms.test")
    def ref(kind, key):
        return {"meta": {"type": kind, "href": f"https://ms.test/entity/{kind}/{key}", "mediaType": "application/json"}}
    line = SimpleNamespace(variant_id=1, product_name="Item", quantity=1, unit_price=Decimal(10), line_total=Decimal(10))
    buyer_row = SimpleNamespace(id=1, moysklad_counterparty_id=buyer)
    order = SimpleNamespace(id=22, user_id=1, currency="RUB", order_code="EP-TEST", items=[line], basket_subtotal=Decimal(10),
        grand_total=Decimal(10), delivery_total=Decimal(0), recipient=None, delivery_address=None,
        delivery_string=None, selected_delivery_payload={}, selected_delivery_service="CDEK", comment=None,
        checkout_snapshot={"order_export_version": 1, "ms_checkout_version": 2, "ms_buyer_at_checkout": str(buyer),
            "benefits": {"applications": []}, "stock_reservation": {"status": "held", "quantities": {"1": 1}}},
        payment_method="later", payment_provider="manager", is_canceled=False, created_at=datetime.now(timezone.utc),
        is_shipped=False, is_paid=False, payment_invoice_id=None, payment_status="draft",
        amocrm_lead_id=None, moysklad_customerorder_id=None, moysklad_invoiceout_id=None)
    db = SimpleNamespace(execute=AsyncMock(), refresh=AsyncMock(), flush=AsyncMock(), commit=AsyncMock())
    state = SimpleNamespace(calls=[], posted=None, first_response=200, missing=False, invoice=False,
        wrong_buyer=False, wrong_sum=False, reserve_ok=True, inline=True, linked_invoice_id=iid,
        db=db, buyer=buyer_row, balance=0, app_invoice=None, lose_invoice_reply=False)
    def respond(request):
        path = request.url.path
        state.calls.append((request.method, path))
        if path == f"/entity/counterparty/{buyer}":
            from src.app.services.benefits.settlement import PROGRAM_ATTRIBUTE_ID
            return httpx.Response(200, json={"id": str(buyer), "salesAmount": 0,
                "attributes": [{"id": PROGRAM_ATTRIBUTE_ID, "value": {"name": "Бонусная"}}]})
        if path == f"/report/counterparty/{buyer}":
            return httpx.Response(200, json={"counterparty": {"id": str(buyer)}, "balance": state.balance})
        if path == f"/entity/currency/{sku}":
            return httpx.Response(200, json={"id":str(sku), "isoCode":"RUB", "code":"643"})
        if request.method == "POST" and path == "/entity/customerorder":
            assert order.checkout_snapshot["ms_post_status"] == "submitted"
            body = json.loads(request.content)
            if state.first_response == 429:
                return httpx.Response(429)
            state.posted = {**body, "id": str(oid), "name": "08-3N6A24", "sum": 1000, "applicable": True,
                "positions": {"rows": body["positions"], "meta": {"size": len(body["positions"])}}}
            if state.first_response == "timeout":
                raise httpx.ReadTimeout("lost reply", request=request)
            return httpx.Response(200, json=state.posted)
        if path == "/entity/customerorder":
            return httpx.Response(200, json={"rows": [] if state.missing else [state.posted]})
        invoice = {**ref("invoiceout", iid), "id": str(iid), "sum": 1000, "applicable": True, "payedSum": 0,
            "state": {"stateType": "Regular"}, "rate": {"value": 1, "currency": ref("currency", sku)},
            "attributes": [], "customerOrder": ref("customerorder", oid), "agent": ref("counterparty", buyer),
            "organization": ref("organization", org)}
        invoice["meta"]["href"] += "?expand=state"
        if path == "/entity/invoiceout":
            if request.method == "GET":
                return httpx.Response(200, json={"rows": [state.app_invoice] if state.app_invoice else []})
            assert not state.app_invoice and order.checkout_snapshot["ms_invoice_post_status"] == "submitted"
            state.app_invoice = {**invoice, **json.loads(request.content)}
            state.invoice = True
            if state.lose_invoice_reply:
                raise httpx.ReadTimeout("lost invoice response", request=request)
            return httpx.Response(200, json=state.app_invoice)
        invoice = state.app_invoice or invoice
        if path == f"/entity/invoiceout/{iid}":
            return httpx.Response(200, json=invoice)
        assert path == f"/entity/customerorder/{oid}"
        data = {**state.posted, "rate": invoice["rate"], "payedSum": 0, "shippedSum": 0,
            "invoicesOut": [invoice if state.inline else ref("invoiceout", iid)] if state.invoice else []}
        if request.url.params.get("fields") == "stock":
            for row in data["positions"]["rows"]:
                row["stock"] = {"quantity": 4, "reserve": 1}
        if state.wrong_buyer: data["agent"] = ref("counterparty", sku)
        if state.wrong_sum: data["sum"] += 1
        if not state.reserve_ok: data["positions"]["rows"][0]["reserve"] = 0
        return httpx.Response(200, json=data)
    client._client = httpx.AsyncClient(base_url="https://ms.test", transport=httpx.MockTransport(respond))
    monkeypatch.setattr(service, "get_moysklad_client", lambda: client)
    monkeypatch.setattr(service, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr(service, "_resolve_organization_id", AsyncMock(return_value=org))
    monkeypatch.setattr(service, "_resolve_customerorder_refs", AsyncMock(return_value={
        "state":ref("state",sku), "store":ref("store",sku), "sales_channel":ref("saleschannel",sku)}))
    monkeypatch.setattr(service, "_load_assortment_refs", AsyncMock(return_value={1: ("variant",sku)}))
    monkeypatch.setattr(service, "_moysklad_custom_attr_refs", AsyncMock(return_value={
        "payment_method":"https://ms.test/method", "delivery_method":"https://ms.test/delivery"}))
    monkeypatch.setattr(service, "_shipment_address_full", AsyncMock(return_value=None))
    monkeypatch.setattr("src.app.services.orders.crm.sync_moysklad_document_links", AsyncMock())
    async def ack(_, obj, *, remote_quantities):
        obj.checkout_snapshot["stock_reservation"].update(status="exported", remote_quantities=remote_quantities)
    monkeypatch.setattr("src.app.services.orders.stock_reservations.acknowledge_remote_reservation", ack)
    async def export():
        return await service.sync_order_to_moysklad(db, order=order, user=buyer_row)
    return state, order, export, client


def set_owned(monkeypatch, state, order, *, zero):
    import config
    from src.integrations.moysklad.app_invoice import assign_invoice_channel
    monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", str(UUID(int=10)))
    snapshot = order.checkout_snapshot
    snapshot["benefits"].update(use_bonus_rubles=zero, settlement_balance_rubles="0", stacked_discount_amount=0)
    if zero:
        snapshot["settlement_payment"] = {"version": 1, "mode": "automatic", "status": "awaiting_invoice",
            "counterparty_id": str(state.buyer.moysklad_counterparty_id), "gross_rubles": "10",
            "maximum_balance_rubles": "0", "requested_balance_rubles": None}
    assign_invoice_channel(snapshot)
    assert snapshot["app_invoice_channel_id"] == str(UUID(int=10))


@pytest.mark.anyio
@pytest.mark.parametrize("zero", [False, True])
@pytest.mark.parametrize("scenario", ["later", "sbp", "wrong_purchase"])
async def test_exclusive_channel_full_price_without_robot(monkeypatch, checkout, zero, scenario):
    import config
    from src.app.services.orders import payments, settlement_payment
    state, order, export, ms = checkout
    method = "later" if scenario == "later" else "sbp"
    order.order_number, order.amocrm_lead_id = "test", 33
    order.payment_method, order.payment_provider = method, None
    set_owned(monkeypatch, state, order, zero=zero)
    monkeypatch.setattr(config, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr(payments, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr("src.app.services.orders.crm.sync_settlement_amount_to_crm", AsyncMock())
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: ms)
    monkeypatch.setattr(settlement_payment, "get_moysklad_client", lambda: ms)
    state.db.get = AsyncMock(return_value=state.buyer)
    application = SimpleNamespace(calculation_snapshot={})
    state.db.execute.return_value = SimpleNamespace(scalar_one=lambda: application)
    await export()
    await export()
    assert state.calls.count(("POST", "/entity/invoiceout")) == 1
    assert not any("processed" in a or a.get("value") is True for a in state.app_invoice["attributes"])
    async def update(_, row, patch, **kwargs):
        for key, value in patch.model_dump(exclude_unset=True).items():
            setattr(row, key, value)
        return row
    monkeypatch.setattr(payments, "update_order", update)
    if method == "later":
        receipt = await payments._create_payment_for_order(state.db, order=order, request=None)
        assert receipt["amount_rubles"] == 10 and not receipt["awaiting_settlement"] and not receipt["is_paid"]
        assert receipt["payment_status"] == "pending" and order.payment_provider == "manager"
    else:
        from fastapi import Request
        order.recipient = SimpleNamespace(name="Test", surname="Buyer", email="test@example.test")
        request = Request({"type": "http", "scheme": "https", "server": ("example.test", 443), "headers": [],
                           "path": "/", "query_string": b"", "client": ("127.0.0.1", 1)})
        gateway = payments.intellectmoney
        monkeypatch.setattr(gateway, "shop_id", "test")
        monkeypatch.setattr(gateway, "create_invoice", AsyncMock(return_value={"InvoiceId": "gw-id"}))
        monkeypatch.setattr(gateway, "get_purchase_info", AsyncMock(return_value={"Result": {
            "Invoice": {"InvoiceId": "gw-id", "OrderId": order.moysklad_customerorder_number,
                        "TotalAmount": {"Amount": "10.01" if scenario == "wrong_purchase" else "10.00",
                                        "Currency": "RUB"}}, "Eshop": {"EshopId": "test"}}}))
        qr = {"Result": {"PaymentStep": "Created", "Form3DS": '{"SbpQrCodeUrl":"https://example.test/pay"}'}}
        monkeypatch.setattr(gateway, "sbp_payment", AsyncMock(return_value=qr))
        monkeypatch.setattr(gateway, "get_bank_card_payment_state", AsyncMock(return_value=qr))
        monkeypatch.setattr(payments, "_move_lead_to_pending_payment", AsyncMock(return_value=order))
        monkeypatch.setattr(payments, "_record_invoice_sent", AsyncMock())
        monkeypatch.setattr(payments, "_resolve_payment_qr_image", AsyncMock(return_value=None))
        if scenario == "wrong_purchase":
            for _ in range(2):
                with pytest.raises(HTTPException):
                    await payments._create_payment_for_order(state.db, order=order, request=request)
            gateway.create_invoice.assert_awaited_once()
            gateway.sbp_payment.assert_not_awaited()
            assert not order.is_paid and order.payment_invoice_id == "gw-id"
            await ms.aclose()
            return
        receipt = await payments._create_payment_for_order(state.db, order=order, request=request)
        assert receipt["qr_url"] == "https://example.test/pay" and not receipt["is_paid"]
        assert gateway.create_invoice.await_args.kwargs["order_id"] == "08-3N6A24"
        assert gateway.create_invoice.await_args.kwargs["amount_rub"] == Decimal("10.00")
        gateway.get_purchase_info.assert_awaited_once_with(invoice_id="gw-id")
        gateway.sbp_payment.assert_awaited_once()
    if zero:
        assert application.discount_amount == 0 and application.external_reference == str(order.moysklad_invoiceout_id)
        assert state.calls.count(("GET", f"/report/counterparty/{state.buyer.moysklad_counterparty_id}")) >= 2
    assert order.grand_total == Decimal(10)
    await ms.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["balance_changed", "foreign_invoice", "late_invoice", "lost_response",
                                  "lost_invisible", "balance_after_export"])
async def test_exclusive_channel_never_replaces_or_reprices(monkeypatch, checkout, case):
    from src.app.services.orders.settlement_payment import confirm_settlement_invoice
    state, order, export, ms = checkout
    set_owned(monkeypatch, state, order, zero=True)
    state.balance = 1 if case == "balance_changed" else 0
    state.invoice = case == "foreign_invoice"
    state.lose_invoice_reply = case.startswith("lost")
    if case == "late_invoice":
        get = ms.get_customer_order
        async def race(*args, **kwargs):
            if kwargs.get("include_stock"):
                state.invoice = True
            return await get(*args, **kwargs)
        monkeypatch.setattr(ms, "get_customer_order", race)
    if case == "balance_after_export":
        await export()
        state.balance = 1
        state.db.get = AsyncMock(return_value=state.buyer)
        with pytest.raises(HTTPException, match="не совпадает"):
            await confirm_settlement_invoice(state.db, order=order, client=ms)
    else:
        with pytest.raises((ValueError, HTTPException, httpx.ReadTimeout)):
            await export()
        assert not order.moysklad_invoiceout_id
        if case == "lost_response":
            await export()
            assert order.moysklad_invoiceout_id
        elif case == "lost_invisible":
            state.app_invoice, state.invoice = None, False
            with pytest.raises(HTTPException, match="reconciliation"):
                await export()
    assert state.calls.count(("POST", "/entity/invoiceout")) == int(case.startswith("lost") or case == "balance_after_export")
    assert order.grand_total == Decimal(10) and order.checkout_snapshot["settlement_payment"]["status"] != "confirmed"
    await ms.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("method,invoice,inline,count", [
    ("later", False, False, 2), ("sbp", True, True, 2), ("sbp", True, False, 3)])
async def test_export_call_budget_and_optional_invoice(checkout, method, invoice, inline, count):
    state, order, export, client = checkout
    order.payment_method = method
    state.invoice, state.inline = invoice, inline
    await export()
    assert len(state.calls) == count
    assert state.calls[0] == ("POST", "/entity/customerorder")
    assert order.checkout_snapshot["stock_reservation"]["status"] == "exported"
    assert order.moysklad_invoiceout_id == (state.linked_invoice_id if invoice else None)
    await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("lost", [False, True])
async def test_standard_v2_sbp_issues_one_invoice_without_channel_or_robot(checkout, monkeypatch, lost):
    import config
    state, order, export, client = checkout
    monkeypatch.setattr(config, "MOY_SKLAD_APP_INVOICE_CHANNEL_ID", None)
    order.payment_method, order.payment_provider = "sbp", None
    state.lose_invoice_reply = lost
    assert not state.invoice and not order.checkout_snapshot.get("settlement_payment")
    if lost:
        with pytest.raises(httpx.ReadTimeout):
            await export()
        assert order.moysklad_invoiceout_id is None
    await export()
    await export()
    assert order.moysklad_invoiceout_id == state.linked_invoice_id
    assert state.calls.count(("POST", "/entity/customerorder")) == 1
    assert state.calls.count(("POST", "/entity/invoiceout")) == 1
    assert not any(path.startswith("/report") for _, path in state.calls)
    await client.aclose()


@pytest.mark.anyio
async def test_three_ms_requests_through_returned_qr(monkeypatch, checkout):
    import config
    from src.app.services.orders import payments, invoice_preparation
    state, order, export, ms = checkout
    order.payment_method, order.payment_provider, order.payment_status = "sbp", None, "draft"
    order.order_number, order.payment_invoice_id, order.is_paid = "EP-TEST", None, False
    order.checkout_snapshot["benefits"]["use_bonus_rubles"] = False
    state.invoice = True
    await ms.get_currency_identity(UUID(int=5))
    state.calls.clear()
    await export()
    order.recipient = SimpleNamespace(name="Test", surname="Buyer", email="test@example.test")
    for obj in (config, payments):
        monkeypatch.setattr(obj, "MOY_SKLAD_ORDER_SYNC_ENABLED", True)
    monkeypatch.setattr(config, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    monkeypatch.setattr("src.integrations.moysklad.client.get_moysklad_client", lambda: ms)
    monkeypatch.setattr(payments, "_intellectmoney_urls", lambda *_: dict.fromkeys(
        ["success_url","fail_url","back_url","result_url"], "https://example.test"))
    monkeypatch.setattr(payments, "_detect_request_ip", lambda _: "127.0.0.1")
    async def update(_, row, patch, **kwargs):
        for key, value in patch.model_dump(exclude_unset=True).items():
            setattr(row, key, value)
        return row
    monkeypatch.setattr(payments, "update_order", update)
    monkeypatch.setattr(payments.intellectmoney, "create_invoice", AsyncMock(return_value={"InvoiceId":"test-invoice"}))
    qr = {"payment_step":"Created","qr_url":"https://example.test/test-qr","qr_image":None}
    monkeypatch.setattr(payments.intellectmoney, "sbp_payment", AsyncMock(return_value=qr))
    monkeypatch.setattr(payments.intellectmoney, "get_bank_card_payment_state", AsyncMock(return_value=qr))
    monkeypatch.setattr(payments.intellectmoney, "parse_payment_state", lambda response: response)
    monkeypatch.setattr(payments, "_resolve_payment_qr_image", AsyncMock(return_value=None))
    monkeypatch.setattr(payments, "_move_lead_to_pending_payment", AsyncMock(return_value=order))
    queued = AsyncMock()
    monkeypatch.setattr(invoice_preparation, "queue_invoice_sent", queued)
    payload = await payments._create_payment_for_order(state.db, request=None, order=order, payment_method="sbp")
    assert payload["qr_url"] == qr["qr_url"]
    assert state.calls == [("POST","/entity/customerorder"), ("GET",f"/entity/customerorder/{order.moysklad_customerorder_id}"),
                           ("GET",f"/entity/customerorder/{order.moysklad_customerorder_id}")]
    queued.assert_awaited_once()
    await ms.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("visible", [True, False])
async def test_lost_post_response_never_posts_again(checkout, visible):
    state, order, export, client = checkout
    state.first_response = "timeout"
    with pytest.raises(httpx.ReadTimeout):
        await export()
    assert order.checkout_snapshot["stock_reservation"]["status"] == "held"
    state.missing = not visible
    if visible:
        await export()
        assert order.moysklad_customerorder_id
    else:
        with pytest.raises(HTTPException, match="reconcile"):
            await export()
        assert order.moysklad_customerorder_id is None
    assert sum(m == "POST" for m, _ in state.calls) == 1
    await client.aclose()


@pytest.mark.anyio
async def test_explicit_throttling_allows_retry_with_same_identity(checkout):
    state, order, export, client = checkout
    state.first_response = 429
    with pytest.raises(httpx.HTTPStatusError): await export()
    assert order.checkout_snapshot["ms_post_status"] == "rejected"
    state.first_response = 200
    await export()
    assert state.posted["externalCode"] and state.posted["syncId"]
    assert order.moysklad_customerorder_id
    await client.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["wrong_buyer", "reserve_unavailable", "wrong_sum"])
async def test_changed_order_never_acknowledged(checkout, change):
    state, order, export, client = checkout
    state.wrong_buyer, state.reserve_ok = change == "wrong_buyer", change != "reserve_unavailable"
    state.wrong_sum = change == "wrong_sum"
    with pytest.raises(HTTPException if state.wrong_sum else ValueError): await export()
    assert order.checkout_snapshot["stock_reservation"]["status"] == "held"
    assert not order.moysklad_invoiceout_id
    await client.aclose()


@pytest.mark.anyio
async def test_invoice_post_guard_survives_loss_of_response():
    db = SimpleNamespace(execute=AsyncMock(), refresh=AsyncMock(), commit=AsyncMock())
    order = SimpleNamespace(id=7, is_canceled=False, moysklad_invoiceout_id=None, grand_total=Decimal(10),
                            moysklad_customerorder_id=uuid4(), is_paid=False, is_shipped=False,
                            payment_method="later", payment_provider=None, payment_status="draft", payment_invoice_id=None,
                            checkout_snapshot={"stock_reservation": {"status": "exported"}})
    await service._claim_invoice_post(db, order)
    db.commit.assert_awaited_once()
    with pytest.raises(HTTPException, match="reconciliation"):
        await service._claim_invoice_post(db, order)


@pytest.mark.anyio
async def test_one_durable_robot_job_even_if_export_repeats():
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool
    from src.app.services.orders.invoice_preparation import queue_invoice_preparation
    from src.database import engine
    from src.database.models import IntegrationRun
    order = SimpleNamespace(id=uuid4().int % (2**62))
    isolated = create_async_engine(engine.url, poolclass=NullPool)
    async with async_sessionmaker(isolated)() as db:
        await queue_invoice_preparation(db, order)
        await queue_invoice_preparation(db, order)
        assert await db.scalar(select(func.count()).select_from(IntegrationRun).where(
            IntegrationRun.idempotency_key == f"ms:prepare-robot-invoice:{order.id}")) == 1
        await db.rollback()
    await isolated.dispose()


@pytest.mark.anyio
async def test_robot_wait_does_not_charge_or_recreate_order(monkeypatch):
    from src.app.services.admin.jobs import retry_delay_for_error
    from src.app.services.orders import settlement_payment as settlement
    from src.app.services.orders.invoice_preparation import InvoicePreparationPending, prepare_robot_invoice
    from src.app.services.orders import payments
    @asynccontextmanager
    async def lock(*args, **kwargs):
        yield
    monkeypatch.setattr(settlement, "settlement_lock", lock)
    gateway = AsyncMock(side_effect=AssertionError("Background wait cannot start a payment"))
    monkeypatch.setattr(payments.intellectmoney, "create_invoice", gateway)
    attempt = AsyncMock(side_effect=HTTPException(409, {"code":"settlement_pending", "retry_after_seconds":71}))
    monkeypatch.setattr(settlement, "prepare_settlement_payment", attempt)
    order = SimpleNamespace(id=uuid4().int % (2**62), is_paid=False, is_canceled=False, payment_status="pending", payment_method="later",
        moysklad_customerorder_id=uuid4(),checkout_snapshot={"stock_reservation":{"status":"exported"},
        "settlement_payment":{"version":1,"status":"awaiting_invoice","counterparty_id":str(uuid4())}})
    db = SimpleNamespace(refresh=AsyncMock())
    with pytest.raises(InvoicePreparationPending) as err:
        await prepare_robot_invoice(db, order)
    assert retry_delay_for_error(err.value, 1) == 71
    order.is_canceled = True
    assert (await prepare_robot_invoice(db, order))["skipped"] == "no_longer_waiting"
    attempt.assert_awaited_once()
    gateway.assert_not_awaited()
