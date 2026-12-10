import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from src.app.services.orders import sbp_incoming_payment as receipt


def ref(kind, identifier):
    return {"meta": {"href": f"https://api.example.test/entity/{kind}/{identifier}", "type": kind}}


@pytest.fixture
def posting(monkeypatch):
    agent, org, account_id, currency, order_id, invoice_id = (uuid4() for _ in range(6))
    account = {**ref("account", account_id), "id": str(account_id), "accountNumber": "example"}
    state = {**ref("paymentin/metadata/states", uuid4()), "name": "Оплата"}
    dictionary = uuid4()
    field = {**ref("paymentin/metadata/attributes", uuid4()), "name": "Способ оплаты",
             "customEntityMeta": ref("customentity", f"{dictionary}/metadata")["meta"]}
    method = {**ref(f"customentity/{dictionary}", uuid4()), "name": "IntellectMoney"}
    order = SimpleNamespace(
        id=32, order_code="EP-SBP", order_number="EP-SBP", created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        payment_method="sbp", payment_provider="intellectmoney", payment_status="paid", payment_invoice_id="im-32",
        is_paid=True, is_canceled=False, currency="RUB", grand_total=Decimal("1612.10"),
        moysklad_customerorder_id=order_id, moysklad_invoiceout_id=None,
        checkout_snapshot={"ms_checkout_version": 2, "intellectmoney_order_reference": "MS-32", "moysklad_document_identity":
                           {"counterparty_id": str(agent), "organization_id": str(org)}},
    )
    remote = {**ref("customerorder", order_id), "name": "MS-32", "sum": 161210, "vatSum": 0,
              "payedSum": 0, "applicable": True, "agent": ref("counterparty", agent),
              "organization": ref("organization", org), "rate": {"currency": ref("currency", currency)},
              "salesChannel": ref("saleschannel", uuid4())}
    invoice = {**remote, **ref("invoiceout", invoice_id), "customerOrder": ref("customerorder", order_id)}
    provider_invoice = {
        "InvoiceId": "im-32", "OrderId": "MS-32", "State": "Paid", "TotalAmount": {"Currency": "RUB", "Amount": 1612.10},
        "LeftToPayAmount": {"Currency": "RUB", "Amount": 0}, "InvoiceRefundsData": [],
        "ChangeDate": "2026-12-01T10:25:06.39+03:00",
    }
    bank_step = {"PaymentStep": "Ok"}
    gateway = SimpleNamespace(
        shop_id="shop", get_bank_card_payment_state=AsyncMock(return_value={"Result": bank_step}),
        get_purchase_info=AsyncMock(return_value={"Result": {"Invoice": provider_invoice, "Eshop": {"EshopId": "shop"}}}),
    )
    created = {}
    payment_id = uuid4()

    async def create(kind, payload):
        assert kind == "paymentin"
        created.update({**payload, **ref("paymentin", payment_id), "id": str(payment_id)})
        target = invoice if order.moysklad_invoiceout_id else remote
        target["payments"] = [ref("paymentin", payment_id)]
        remote["payedSum"] = payload["sum"]
        return created

    async def lookup(kind, code):
        return created or None

    def read(path):
        if path.endswith("/metadata"):
            return {"states": [state]}
        return account

    client = SimpleNamespace(
        get_customer_order=AsyncMock(return_value=remote), get_invoiceout=AsyncMock(return_value=invoice),
        get_currency_identity=AsyncMock(return_value={"id": str(currency), "isoCode": "RUB", "code": "643"}),
        get_all=AsyncMock(side_effect=lambda path: [field] if path.endswith("/attributes") else [method]),
        _create_entity=AsyncMock(side_effect=create), _get_entity_by_id=AsyncMock(),
        _find_entity_by_external_code=AsyncMock(side_effect=lookup),
    )
    monkeypatch.setattr(receipt.config, "MOY_SKLAD_APP_SBP_PAYMENT_ACCOUNT_ID", str(account_id))
    monkeypatch.setattr(receipt.config, "MOY_SKLAD_APP_SBP_PAYMENTS_FROM", "2026-12-01T00:00:00+00:00")
    monkeypatch.setattr(receipt, "get_intellectmoney_client", lambda: gateway)
    monkeypatch.setattr(receipt, "get_moysklad_client", lambda: client)
    monkeypatch.setattr(receipt, "_read_entity", AsyncMock(side_effect=lambda _, path: read(path)))
    monkeypatch.setattr(receipt, "direct_balance_checkout", lambda _: None)
    monkeypatch.setattr(receipt, "invoice_less_checkout", lambda o: not o.moysklad_invoiceout_id)
    return SimpleNamespace(order=order, remote=remote, invoice=invoice, invoice_id=invoice_id, client=client,
                           gateway=gateway, provider_invoice=provider_invoice, bank_step=bank_step, created=created,
                           payment_id=payment_id, account_id=account_id)


@pytest.mark.parametrize("change", [
    {"payment_status": "created"},
    {"payment_status": "hold"},
    {"payment_status": "partial"},
    {"payment_status": "refunded"},
    {"is_paid": False},
    {"is_canceled": True},
    {"payment_invoice_id": "other"},
    {"payment_method": "later"},
    {"payment_provider": "moysklad_balance", "grand_total": Decimal(0)},
    {"created_at": datetime(2026, 11, 30, tzinfo=timezone.utc)},
])
def test_ineligible_orders_never_queue_or_post(posting, change):
    async def check():
        for key, value in change.items():
            setattr(posting.order, key, value)
        db = SimpleNamespace(execute=AsyncMock())
        await receipt.queue_incoming_payment(db, posting.order, "im-32")
        assert await receipt.post_incoming_payment(posting.order, "im-32") == {"skipped": "ineligible_or_superseded"}
        db.execute.assert_not_awaited()
        posting.gateway.get_purchase_info.assert_not_awaited()
        posting.client._create_entity.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("change", [
    {"State": "Created"},
    {"State": "PartPaid"},
    {"State": "Held"},
    {"State": "Refund"},
    {"LeftToPayAmount": {"Currency": "RUB", "Amount": 1}},
    {"InvoiceRefundsData": [{"State": 1}]},
    {"TotalAmount": {"Currency": "RUB", "Amount": 1612.11}},
    {"TotalAmount": {"Currency": "TST", "Amount": 1612.10}},
    {"OrderId": "wrong-order"},
    {"InvoiceId": "wrong-invoice"},
])
def test_bank_result_overrides_local_paid_status(posting, change):
    posting.provider_invoice.update(change)
    with pytest.raises(HTTPException):
        asyncio.run(receipt.post_incoming_payment(posting.order, "im-32"))
    posting.client._create_entity.assert_not_awaited()


def test_bank_payment_step_must_also_confirm_payment(posting):
    posting.bank_step["PaymentStep"] = "InProcess"
    with pytest.raises(HTTPException):
        asyncio.run(receipt.post_incoming_payment(posting.order, "im-32"))
    posting.client._create_entity.assert_not_awaited()


@pytest.mark.parametrize("with_invoice", [False, True])
def test_post_verified_payment_once_to_the_correct_basis(posting, with_invoice):
    async def check():
        if with_invoice:
            posting.order.moysklad_invoiceout_id = posting.invoice_id
            posting.remote["invoicesOut"] = [ref("invoiceout", posting.invoice_id)]
        result = await receipt.post_incoming_payment(posting.order, "im-32")
        assert result == {"paymentin_id": str(posting.payment_id), "existing": False}
        assert await receipt.post_incoming_payment(posting.order, "im-32") == {**result, "existing": True}
        payload = posting.client._create_entity.await_args.args[1]
        assert payload["sum"] == 161210
        assert payload["moment"] == "2026-12-01 10:25:06"
        assert payload["operations"] == [{**ref("invoiceout" if with_invoice else "customerorder",
                                              posting.invoice_id if with_invoice else posting.order.moysklad_customerorder_id),
                                           "linkedSum": 161210}]
        assert receipt.entity_id(payload["organizationAccount"]) == posting.account_id
        assert UUID(payload["syncId"]) == receipt._identity(posting.order, "im-32")
        assert payload["applicable"] is True
        posting.client._create_entity.assert_awaited_once()
        posting.gateway.get_purchase_info.assert_awaited_once()

    asyncio.run(check())


def test_bonus_order_records_only_bank_amount(posting, monkeypatch):
    monkeypatch.setattr(receipt, "direct_balance_checkout", lambda _: {"gross_rubles": "2112.10"})
    posting.remote["sum"] = 211210
    asyncio.run(receipt.post_incoming_payment(posting.order, "im-32"))
    assert posting.created["sum"] == posting.created["operations"][0]["linkedSum"] == 161210


def test_conflicting_manual_payment_blocks_posting(posting):
    posting.remote["payments"] = [ref("paymentin", uuid4())]
    posting.remote["payedSum"] = 100
    posting.client._get_entity_by_id.return_value = {}
    with pytest.raises(HTTPException, match="уже есть платёж"):
        asyncio.run(receipt.post_incoming_payment(posting.order, "im-32"))
    posting.client._create_entity.assert_not_awaited()


def test_unknown_shop_blocks_posting(posting):
    posting.gateway.get_purchase_info.return_value["Result"]["Eshop"]["EshopId"] = "another-shop"
    with pytest.raises(HTTPException, match="Реквизиты IntellectMoney"):
        asyncio.run(receipt.post_incoming_payment(posting.order, "im-32"))
    posting.client._create_entity.assert_not_awaited()
