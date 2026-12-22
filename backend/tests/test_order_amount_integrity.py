import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from src.app.services.admin.jobs import is_retryable_error, retry_delay_for_error
from src.app.services.orders.common import _require_recipient_phone
from src.app.services.orders.crm import _format_order_for_amocrm
from src.app.services.orders import creation
from src.integrations.moysklad import order_sync
from src.integrations.moysklad.client import MoySkladClient
from src.integrations.moysklad.order_sync.description import _build_customerorder_description
from src.integrations.moysklad.schemas import MoySkladCustomerOrderSyncResult, MoySkladCounterpartySyncResult, MoySkladInvoiceOutSyncResult


ENTITY_ID = UUID("11111111-1111-4111-8111-111111111111")
INVOICE_ID = UUID("22222222-2222-4222-8222-222222222222")


def make_order(prices, quantities, total, delivery, applications=None):
    items = [SimpleNamespace(variant_id=i + 1, product_name=f"Product {i}", quantity=q, unit_price=Decimal(p), line_total=Decimal(p) * q) for i, (p, q) in enumerate(zip(prices, quantities))]
    subtotal = sum((i.line_total for i in items), Decimal(0))
    return SimpleNamespace(
        id=22, order_code="EP-TEST", items=items, basket_subtotal=subtotal,
        grand_total=Decimal(total), delivery_total=Decimal(delivery),
        checkout_snapshot={"benefits": {"applications": applications or []}},
        comment=None, recipient=None, delivery_address=None, delivery_string=None,
        selected_delivery_payload={}, selected_delivery_service="CDEK",
        created_at=datetime(2026, 10, 6, tzinfo=timezone.utc),
        payment_method="sbp", payment_provider="intellectmoney", payment_status="created",
        moysklad_customerorder_id=None, moysklad_invoiceout_id=None,
        amocrm_lead_id=None,
    )


@pytest.mark.parametrize("prices,quantities,total,delivery,expected", [
    (["4890"], [2], "8902.52", "415.92", 848660),
    (["380", "2690"], [2, 5], "13580.82", "370.82", 1321000),
    (["0.03", "0.04"], [3, 2], "0.11", "0", 11),
    (["100"], [3], "0", "0", 0),
    (["4890"], [2], "10195.92", "415.92", 978000),
])
def test_moysklad_positions_preserve_exact_net_total_and_quantities(prices, quantities, total, delivery, expected):
    order = make_order(prices, quantities, total, delivery)
    client = MoySkladClient(token="test")
    refs = {i.variant_id: ("variant", UUID(int=i.variant_id)) for i in order.items}
    positions, missing = order_sync._build_customerorder_positions(moysklad_client=client, assortment_refs=refs, order=order)
    assert not missing
    assert sum(Decimal(str(p["price"])) * Decimal(str(p["quantity"])) for p in positions) == expected
    assert all(p["discount"] == 0 for p in positions)
    for item in order.items:
        assert sum(p["quantity"] for p in positions if p["assortment"]["meta"]["href"].endswith(str(UUID(int=item.variant_id)))) == item.quantity


@pytest.mark.parametrize("amount", ["0", "399.99"])
def test_app_welcome_is_marked_separately_in_both_exports(amount):
    applications = [{"source_kind": "app_welcome", "discount_amount": amount}]
    total = Decimal("1000") - Decimal(amount)
    order = make_order(["800"], [1], total, "200", applications)
    snapshot = {**order.checkout_snapshot, "checkout_data": {"total": "800"}}
    note = _format_order_for_amocrm("EP-TEST", snapshot, "CDEK", None, "", Decimal("200"), grand_total=total)
    for body in [note, order_sync._build_order_description(order)]:
        assert body.count("Приветственные бонусы приложения") == int(Decimal(amount) > 0)
        if Decimal(amount):
            assert "-399.99 ₽ (скидка на товары, не списание с баланса МС)" in body
        assert f"{total:.2f}" in body


@pytest.mark.parametrize("profile_snapshot,same_buyer,show_recipient", [
    (True, False, False),  # A profile change after checkout does not change the selection.
    (False, False, True),
    (False, True, True),  # The customer explicitly selected a saved recipient.
    (None, True, False),
    (None, False, True),
])
def test_recipient_line_follows_checkout_selection(profile_snapshot, same_buyer, show_recipient):
    order = make_order(["800"], [1], "1000", "200")
    order.comment = "Позвонить перед доставкой"
    user = SimpleNamespace(name="Иван", surname="Иванов", phone_number="8 (999) 000-00-01", email="buyer@example.test")
    recipient = SimpleNamespace(name="Иван" if same_buyer else "Пётр", surname="Иванов" if same_buyer else "Петров",
                                phone="+79990000001" if same_buyer else "+79990000002", email="recipient@example.test",
                                is_profile_snapshot=profile_snapshot)
    order.recipient = recipient

    base = order_sync._build_order_description(order)
    extra = f"\nПолучатель: {recipient.surname} {recipient.name}, {recipient.phone}" if show_recipient else ""
    assert _build_customerorder_description(order, user) == base + extra
    assert "recipient@example.test" not in base + extra
    assert "Позвонить перед доставкой" in base


def test_inconsistent_totals_do_not_produce_moysklad_positions():
    order = make_order(["10"], [1], "11", "0")
    with pytest.raises(ValueError, match="inconsistent"):
        order_sync._build_customerorder_positions(moysklad_client=MoySkladClient(token="test"), assortment_refs={1: ("variant", ENTITY_ID)}, order=order)


@pytest.mark.parametrize("subtotal,total,delivery,applications", [
    ("9780", "8902.52", "415.92", [{"source_kind": "bitrix_promo", "code": "Elena", "discount_amount": "293.40"}, {"source_kind": "moysklad_bonus", "discount_amount": "1000"}]),
    ("14210", "13580.82", "370.82", [{"source_kind": "moysklad_bonus", "discount_amount": "1000"}]),
])
def test_crm_note_uses_persisted_total_with_discount_breakdown(subtotal, total, delivery, applications):
    payload = {"checkout_data": {"total": subtotal, "items": []}, "benefits": {"applications": applications, "total_after_discounts": "99999"}}
    note = _format_order_for_amocrm("EP-TEST", payload, "CDEK", None, "", Decimal(delivery), grand_total=Decimal(total), order_date=datetime(2026, 10, 4))
    assert f"Итого к оплате: {total}" in note
    assert "Бонусы: -1000.00" in note
    assert "Дата заказа: 04.10.2026" in note
    if len(applications) == 2: assert "Elena: -293.40" in note


@pytest.mark.parametrize("phone", [None, "", "123", "+7abc9999999", "0000000000000000"])
def test_checkout_rejects_missing_or_invalid_phone(phone):
    with pytest.raises(HTTPException) as exc:
        _require_recipient_phone(phone)
    assert exc.value.status_code == 422


def test_checkout_accepts_formatted_phone():
    assert _require_recipient_phone("+7 (913) 537-23-98") == "+79135372398"


@pytest.mark.parametrize("field,value", [("name", " "), ("surname", ""), ("email", ""), ("email", "invalid")])
def test_checkout_rejects_missing_or_invalid_recipient_fields(field, value):
    from src.app.services.orders.common import validate_checkout_recipient

    recipient = SimpleNamespace(name="Anna", surname="Tester", phone="+7 (913) 537-23-98", email="anna@example.com")
    setattr(recipient, field, value)
    with pytest.raises(HTTPException) as error:
        validate_checkout_recipient(recipient)
    assert error.value.status_code == 422
    assert recipient.phone == "+7 (913) 537-23-98"


@pytest.mark.parametrize("source", ["basket", "draft"])
def test_phone_is_checked_before_stock_quotes_and_order_creation(monkeypatch, source):
    recipient = SimpleNamespace(name="Anna", surname="Tester", email="anna@example.test", phone="",
                                is_profile_snapshot=False)
    value = SimpleNamespace(id=1, items=[SimpleNamespace(product_id=7)], recipient=recipient, delivery_address=object())
    user = SimpleNamespace(id=44, moysklad_counterparty_id=ENTITY_ID)
    async def get(*args, **kwargs): return value
    async def no_existing(*args, **kwargs): return None
    monkeypatch.setattr("src.app.services.referrals.program.ensure_default_reward_program",
                        AsyncMock(return_value=SimpleNamespace(reward_program_selection_source="app")))
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [7])))
    if source == "basket":
        monkeypatch.setattr('src.app.services.orders.creation.basket.get_basket_by_user_id', get)
        call = creation.create_order_from_basket_for_user(session, user=user, payment_method="sbp")
    else:
        _patched_value_101 = get
        for target in ('src.app.services.orders.creation.draft.get_order_draft_by_id', 'src.app.services.orders.creation.repeat.get_order_draft_by_id',):
            monkeypatch.setattr(target, _patched_value_101)
        monkeypatch.setattr('src.app.services.orders.creation.draft.get_order_by_draft_id', no_existing)
        call = creation.create_order_from_draft_for_user(session, user=user, draft_id=1, payment_method="sbp")
    with pytest.raises(HTTPException) as exc: asyncio.run(call)
    assert exc.value.status_code == 422
    assert "телефон получателя" in exc.value.detail


@pytest.mark.parametrize("status", [429, 500, 503])
def test_lookup_errors_never_mean_document_does_not_exist(monkeypatch, status):
    client = MoySkladClient(token="test")
    async def fail(*args, **kwargs):
        response = httpx.Response(status, request=httpx.Request("GET", "https://example.test/entity/customerorder"))
        response.raise_for_status()
    monkeypatch.setattr(client, "get_page", fail)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(client._find_entity_by_external_code("customerorder", "app_order:22"))


def test_duplicate_external_codes_require_manual_review(monkeypatch):
    client = MoySkladClient(token="test")
    async def get(*args, **kwargs):
        return {"rows": [{"id": "1", "externalCode": "app_order:22"}, {"id": "2", "externalCode": "app_order:22"}]}
    monkeypatch.setattr(client, "get_page", get)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(client._find_entity_by_external_code("customerorder", "app_order:22"))
    assert exc.value.status_code == 409


@pytest.mark.parametrize("page,status", [
    ({}, 503), ({"rows": [None]}, 503), ({"rows": [], "errors": [{}]}, 503),
    ({"rows": [], "meta": {"size": 2}}, 409), ({"rows": [], "meta": {"nextHref": "next"}}, 409),
])
def test_incomplete_payment_lookup_is_not_an_absent_payment(monkeypatch, page, status):
    client = MoySkladClient(token="test")
    read = AsyncMock(return_value=page)
    monkeypatch.setattr(client, "get_page", read)
    with pytest.raises(HTTPException) as error:
        asyncio.run(client._find_entity_by_external_code("paymentin", "checkout:22"))
    assert error.value.status_code == status
    read.assert_awaited_once()


def test_existing_document_with_wrong_total_is_not_rewritten():
    with pytest.raises(HTTPException) as exc:
        MoySkladClient._validate_document_sum({"id": "existing", "sum": 848708}, [{"price": 424330, "quantity": 2, "discount": 0}])
    assert exc.value.status_code == 409
    assert "manual review" in exc.value.detail


def test_rate_limit_retry_waits_for_retry_after():
    response = httpx.Response(429, headers={"Retry-After": "120"}, request=httpx.Request("GET", "https://example.test"))
    error = httpx.HTTPStatusError("rate limit", request=response.request, response=response)
    assert is_retryable_error(error)
    assert retry_delay_for_error(error, 1) == 120
    assert not is_retryable_error(HTTPException(status_code=409, detail="manual review"))


@pytest.mark.parametrize("provider_delay,scheduled", [(120, 120), (7200, 3600)])
def test_first_retry_deadline_is_persisted_so_queue_recovery_does_not_skip_delay(monkeypatch, provider_delay, scheduled):
    import src.app.services.admin.jobs as jobs
    calls = []
    class Session:
        async def execute(self, *args): return SimpleNamespace(scalar_one_or_none=lambda: None)
        def add(self, run): self.run = run
        async def flush(self): self.run.id = 1
        async def commit(self): pass
    async def enqueue(run_id, **kwargs): calls.append((run_id, kwargs))
    monkeypatch.setattr(jobs, "enqueue_integration_run", enqueue)
    response = httpx.Response(429, headers={"Retry-After": str(provider_delay)}, request=httpx.Request("GET", "https://example.test"))
    error = httpx.HTTPStatusError("rate limit", request=response.request, response=response)
    run = asyncio.run(order_sync._record_automatic_order_sync(Session(), order_id=22, status="queued", enqueue=True, retry_error=error))
    assert (run.next_attempt_at - run.started_at).total_seconds() == scheduled
    assert calls == [(1, {"delay_seconds": scheduled})]


def test_customerorder_id_is_committed_before_invoice_failure_and_reused(monkeypatch):
    order = make_order(["4890"], [2], "8902.52", "415.92")
    order.recipient = SimpleNamespace(name="Test", surname="Recipient", email="recipient@example.test",
                                      phone="+79990000002", is_profile_snapshot=False)
    order.checkout_snapshot["order_export_version"] = 1
    order.amocrm_lead_id = 123
    links = AsyncMock()
    monkeypatch.setattr("src.app.services.orders.crm.sync_moysklad_document_links", links)
    user = SimpleNamespace(id=47, moysklad_counterparty_id=ENTITY_ID, name="Test", surname="User", email="test@example.test", phone_number="+79990000000")
    committed = []
    class Session:
        async def execute(self, *args): pass
        async def refresh(self, *args, **kwargs): pass
        async def flush(self): pass
        async def commit(self): committed.append((order.moysklad_customerorder_id, order.moysklad_invoiceout_id, order.moysklad_customerorder_number))
    class Client(MoySkladClient):
        fail_invoice = True
        customer_creates = 0
        async def resolve_or_sync_counterparty(self, **kwargs):
            return MoySkladCounterpartySyncResult(counterparty_id=ENTITY_ID, external_code="app_user:47", created=False, updated=False)
        async def resolve_or_sync_customerorder(self, **kwargs):
            exists = kwargs["existing_customerorder_id"] is not None
            if not exists: self.customer_creates += 1
            assert sum(p["price"] * p["quantity"] for p in kwargs["positions"]) == 890252
            assert kwargs["positions"][-1]["price"] == 41592
            assert kwargs["description"].splitlines().count("Получатель: Recipient Test, +79990000002") == 1
            return MoySkladCustomerOrderSyncResult(customerorder_id=ENTITY_ID, external_code="app_order:22", created=not exists, name="01-P58DS8")
        async def resolve_or_sync_invoiceout(self, **kwargs):
            assert committed[0] == (ENTITY_ID, None, "01-P58DS8")
            assert "Получатель:" not in kwargs["description"]
            if self.fail_invoice: raise TimeoutError("invoice failed")
            assert [a["meta"]["href"].rsplit("/", 1)[-1] for a in kwargs["attributes"]] == [
                "5e19b6f1-9237-11f1-0a80-165d0006d805", "c30a00ec-9238-11f1-0a80-1e970007bc2a"]
            return MoySkladInvoiceOutSyncResult(invoiceout_id=INVOICE_ID, external_code="app_order:22:invoiceout", created=True, name="456")
        async def get_all(self, *args, **kwargs):
            return [{"id": str(INVOICE_ID)}]
        def build_customerorder_attributes(self, **kwargs): return []
    client = Client(token="test")
    async def organization(*args): return ENTITY_ID
    async def assortment(*args, **kwargs): return {1: ("variant", ENTITY_ID)}
    async def refs(*args): return {"store": {}, "state": {}, "sales_channel": {}}
    async def empty(*args, **kwargs):
        return {"payment_method": "https://example.test/payment", "delivery_method": "https://example.test/delivery"}
    _patched_value_190 = True
    for target in ('src.integrations.moysklad.order_sync.service.MOY_SKLAD_ORDER_SYNC_ENABLED', 'src.integrations.moysklad.order_sync.states.MOY_SKLAD_ORDER_SYNC_ENABLED',):
        monkeypatch.setattr(target, _patched_value_190)
    _patched_value_191 = lambda: client
    for target in ('src.integrations.moysklad.order_sync.service.get_moysklad_client', 'src.integrations.moysklad.order_sync.states.get_moysklad_client',):
        monkeypatch.setattr(target, _patched_value_191)
    _patched_value_192 = organization
    for target in ('src.integrations.moysklad.order_sync.organization._resolve_organization_id', 'src.integrations.moysklad.order_sync.service._resolve_organization_id',):
        monkeypatch.setattr(target, _patched_value_192)
    _patched_value_193 = assortment
    for target in ('src.integrations.moysklad.order_sync.positions._load_assortment_refs', 'src.integrations.moysklad.order_sync.service._load_assortment_refs',):
        monkeypatch.setattr(target, _patched_value_193)
    _patched_value_194 = refs
    for target in ('src.integrations.moysklad.order_sync.attributes._resolve_customerorder_refs', 'src.integrations.moysklad.order_sync.service._resolve_customerorder_refs',):
        monkeypatch.setattr(target, _patched_value_194)
    _patched_value_195 = empty
    for target in ('src.integrations.moysklad.order_sync.attributes._moysklad_custom_attr_refs', 'src.integrations.moysklad.order_sync.service._moysklad_custom_attr_refs',):
        monkeypatch.setattr(target, _patched_value_195)
    _patched_value_196 = empty
    for target in ('src.integrations.moysklad.order_sync.address._shipment_address_full', 'src.integrations.moysklad.order_sync.service._shipment_address_full',):
        monkeypatch.setattr(target, _patched_value_196)
    with pytest.raises(TimeoutError): asyncio.run(order_sync.sync_order_to_moysklad(Session(), order=order, user=user))
    assert order.moysklad_customerorder_id == ENTITY_ID
    client.fail_invoice = False
    asyncio.run(order_sync.sync_order_to_moysklad(Session(), order=order, user=user))
    assert client.customer_creates == 1
    assert committed[-1] == (ENTITY_ID, INVOICE_ID, "01-P58DS8")
    links.assert_awaited_once_with(order, customerorder_name="01-P58DS8", invoice_name="456")


def test_payment_keeps_original_reference_when_displaying_moysklad_order_number(monkeypatch):
    from src.app.services.orders import payments
    from src.database.models import Order

    order = Order(id=22, order_code="EP-TEST", grand_total=Decimal("25.00"),
                  payment_method="sbp", payment_status="created", payment_invoice_id="invoice-1",
                  checkout_snapshot={}, moysklad_customerorder_id=ENTITY_ID, moysklad_customerorder_number="01-P58DS8")
    purchase = AsyncMock(return_value={"Result": {
        "Invoice": {"InvoiceId": "invoice-1", "OrderId": "EP-TEST",
                    "InvoicePayerAmount": {"Amount": "25.00", "Currency": "RUB"}},
        "Eshop": {"EshopId": "shop-1"},
    }})
    monkeypatch.setattr(payments, "intellectmoney", SimpleNamespace(shop_id="shop-1", get_purchase_info=purchase))

    result = payments._payment_status_payload(order)
    assert result["order_number"] == "01-P58DS8"
    assert result["order_code"] == order.order_number == "EP-TEST"
    asyncio.run(payments._verify_provider_purchase(order, "invoice-1"))


@pytest.mark.parametrize("export_started", [False, True])
def test_settlement_order_preserves_gross_and_delivery_without_own_invoice(monkeypatch, export_started):
    order = make_order(["4890"], [2], "9195.92", "415.92")
    order.is_canceled = False
    order.checkout_snapshot["settlement_payment"] = {
        "version": 1, "counterparty_id": str(ENTITY_ID), "gross_rubles": "10195.92",
        "maximum_balance_rubles": "1000.00", "export_started": export_started,
    }
    user = SimpleNamespace(id=47, moysklad_counterparty_id=ENTITY_ID)
    session = SimpleNamespace(execute=AsyncMock(), refresh=AsyncMock(), flush=AsyncMock(), commit=AsyncMock())
    client = MoySkladClient(token="test")
    monkeypatch.setattr(client, "get_counterparty", AsyncMock(return_value={"id": str(ENTITY_ID)}))
    monkeypatch.setattr(client, "resolve_or_sync_counterparty", AsyncMock(side_effect=AssertionError("Do not relink funds")))
    monkeypatch.setattr(client, "resolve_or_sync_invoiceout", AsyncMock(side_effect=AssertionError("No second invoice")))
    monkeypatch.setattr(client, "resolve_or_sync_customerorder", AsyncMock(return_value=
        MoySkladCustomerOrderSyncResult(ENTITY_ID, "app_order:22")))
    monkeypatch.setattr(client, "get_all", AsyncMock(return_value=[{"id": str(INVOICE_ID)}]))
    monkeypatch.setattr(client, "build_customerorder_attributes", lambda **kwargs: [])
    _patched_value_220 = True
    for target in ('src.integrations.moysklad.order_sync.service.MOY_SKLAD_ORDER_SYNC_ENABLED', 'src.integrations.moysklad.order_sync.states.MOY_SKLAD_ORDER_SYNC_ENABLED',):
        monkeypatch.setattr(target, _patched_value_220)
    _patched_value_221 = lambda: client
    for target in ('src.integrations.moysklad.order_sync.service.get_moysklad_client', 'src.integrations.moysklad.order_sync.states.get_moysklad_client',):
        monkeypatch.setattr(target, _patched_value_221)
    _patched_value_222 = AsyncMock(return_value=ENTITY_ID)
    for target in ('src.integrations.moysklad.order_sync.organization._resolve_organization_id', 'src.integrations.moysklad.order_sync.service._resolve_organization_id',):
        monkeypatch.setattr(target, _patched_value_222)
    _patched_value_223 = AsyncMock(return_value={1: ("variant", ENTITY_ID)})
    for target in ('src.integrations.moysklad.order_sync.positions._load_assortment_refs', 'src.integrations.moysklad.order_sync.service._load_assortment_refs',):
        monkeypatch.setattr(target, _patched_value_223)
    _patched_value_224 = AsyncMock(return_value={"store": {}, "state": {}, "sales_channel": {}})
    for target in ('src.integrations.moysklad.order_sync.attributes._resolve_customerorder_refs', 'src.integrations.moysklad.order_sync.service._resolve_customerorder_refs',):
        monkeypatch.setattr(target, _patched_value_224)
    _patched_value_225 = AsyncMock(return_value={})
    for target in ('src.integrations.moysklad.order_sync.attributes._moysklad_custom_attr_refs', 'src.integrations.moysklad.order_sync.service._moysklad_custom_attr_refs',):
        monkeypatch.setattr(target, _patched_value_225)
    _patched_value_226 = AsyncMock(return_value={})
    for target in ('src.integrations.moysklad.order_sync.address._shipment_address_full', 'src.integrations.moysklad.order_sync.service._shipment_address_full',):
        monkeypatch.setattr(target, _patched_value_226)
    check_balance = AsyncMock()
    monkeypatch.setattr("src.app.services.orders.settlement_payment.check_balance_use", check_balance)
    asyncio.run(order_sync.sync_order_to_moysklad(session, order=order, user=user))
    if export_started:
        check_balance.assert_not_awaited()
    else:
        check_balance.assert_awaited_once_with(session, counterparty_id=ENTITY_ID, amount="1000.00",
                                              exclude_order_id=order.id, client=client)
        assert order.checkout_snapshot["settlement_payment"]["export_started"] is True
    positions = client.resolve_or_sync_customerorder.call_args.kwargs["positions"]
    assert sum(Decimal(str(p["price"])) * Decimal(str(p["quantity"])) for p in positions) == Decimal("1019592")
    assert positions[-1]["assortment"]["meta"]["type"] == "service"
    assert positions[-1]["price"] == 41592
    client.resolve_or_sync_counterparty.assert_not_awaited()
    client.resolve_or_sync_invoiceout.assert_not_awaited()
    assert order.moysklad_customerorder_id == ENTITY_ID
