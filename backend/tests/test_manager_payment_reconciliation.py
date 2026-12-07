import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from src.app.services.orders import manager_payment_reconciliation as reconcile, payments, sbp_retries
from src.database.models.orders.history import STATUS_LABELS_BY_CODE
from src.integrations.moysklad import settlement_checkout as settlement
from src.integrations.moysklad.idempotency import build_customerorder_external_code


@pytest.fixture
def case(monkeypatch):
    monkeypatch.setattr(reconcile.config, "LOYALTY_USE_SETTLEMENT_BALANCE", True)
    oid, iid, pid, cid, org, curr = (uuid4() for _ in range(6))
    now = datetime.now(timezone.utc)
    handoff = {"state": "confirmed", "reason": "payment_reconciliation", "original_method": "sbp",
               "lead": "72", "ms_order": str(oid)}
    order = SimpleNamespace(id=18, order_code="EP-ABCD2345", order_number="EP-ABCD2345", grand_total=Decimal("3000.00"),
        currency="RUB", payment_status="error", payment_method="sbp", payment_provider="intellectmoney",
        is_paid=False, is_shipped=False, is_canceled=False, is_active=True, payment_invoice_id="api-invoice",
        moysklad_customerorder_id=oid, moysklad_invoiceout_id=None, amocrm_lead_id=72,
        status=STATUS_LABELS_BY_CODE["waiting_response"][0], created_at=now - timedelta(hours=1),
        updated_at=now, checkout_snapshot={"ms_checkout_version": 2, "manager_delivery": handoff,
            "moysklad_document_identity": {"counterparty_id": str(cid), "organization_id": str(org)}})

    def ref(entity, did):
        return {"meta": {"href": f"https://example.test/entity/{entity}/{did}", "type": entity}}

    def doc(did):
        return {"id": str(did), "applicable": True, "agent": ref("counterparty", cid),
                "organization": ref("organization", org), "rate": {"currency": ref("currency", curr)},
                "sum": 300000, "payedSum": 300000}

    remote = {**doc(oid), "externalCode": build_customerorder_external_code(order_id=order.id),
              "invoicesOut": [ref("invoiceout", iid)], "state": {"name": "Груз доставлен / Успех"}, "shippedSum": 300000}
    invoice = {**doc(iid), "customerOrder": ref("customerorder", oid), "payments": [ref("paymentin", pid)]}
    payment = {**doc(pid), "state": {"name": "Оплата"}, "moment": now.isoformat(),
               "operations": [{**ref("invoiceout", iid), "linkedSum": 300000}]}
    bank = {"State": "Created", "OrderId": order.order_code, "InvoiceRefundsData": [],
            "LeftToPayAmount": {"Amount": "3000.00", "Currency": "RUB"}}
    client = SimpleNamespace(get_customer_order=AsyncMock(return_value=remote), get_invoiceout=AsyncMock(return_value=invoice),
        _get_entity_by_id=AsyncMock(return_value=payment),
        get_currency_identity=AsyncMock(return_value={**ref("currency", curr), "isoCode": "RUB", "code": "643"}))
    monkeypatch.setattr(reconcile, "get_moysklad_client", lambda: client)
    monkeypatch.setattr(payments, "intellectmoney", SimpleNamespace(shop_id="test-shop"))
    monkeypatch.setattr(payments, "_verify_provider_purchase", AsyncMock(return_value=bank))
    db = SimpleNamespace(get=AsyncMock(return_value=order), scalar=AsyncMock(return_value=None),
                         scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [])), commit=AsyncMock(),
                         execute=AsyncMock(), add=Mock())
    alerts = AsyncMock()
    monkeypatch.setattr(reconcile, "raise_admin_alert", alerts)
    monkeypatch.setattr(reconcile, "resolve_admin_alert", AsyncMock())
    return SimpleNamespace(**locals())


def apply(case):
    return asyncio.run(reconcile.reconcile(case.db, case.order.id))


def test_matching_existing_payment_is_local_only_and_idempotent(case):
    assert apply(case) == {"order_id": 18, "paid": True}
    assert case.order.is_paid and case.order.payment_status == "paid"
    assert case.order.payment_provider == "manager" and case.order.payment_invoice_id is None
    assert case.order.moysklad_invoiceout_id == case.iid
    assert case.order.status == STATUS_LABELS_BY_CODE["delivered"][0]
    assert payments._payment_status_payload(case.order)["can_retry"] is False
    assert sbp_retries.archived_event(case.order, "api-invoice", case.order.order_code)
    assert case.order.checkout_snapshot[reconcile.RECEIPT]["moysklad_payment_id"] == str(case.pid)
    assert apply(case) == {"skipped": "ineligible_or_already_paid"}
    case.client._get_entity_by_id.assert_awaited_once_with("paymentin", case.pid)
    case.db.add.assert_called_once()
    case.alerts.assert_not_awaited()


def test_waiting_does_not_poll_gateway_or_open_payment(case):
    case.remote["payedSum"] = 0
    assert apply(case) == {"waiting_for_payment": True}
    case.client.get_invoiceout.assert_not_awaited()
    payments._verify_provider_purchase.assert_not_awaited()
    case.db.add.assert_not_called()


@pytest.mark.parametrize("problem, text", [
    ("price", "отличается"),
    ("bonus", "списание бонусов"),
    ("multiple", "однозначно связанный счёт"),
    ("wrong_invoice", "не принадлежит"),
    ("wrong_link", "не проведён или не совпадает"),
    ("unposted", "не проведён или не совпадает"),
    ("partial_payment", "частичная оплата"),
    ("non_ruble", "Валюта"),
    ("bank_paid", "двойную оплату"),
    ("bank_refund_unknown", "проверьте возврат"),
    ("duplicate", "уже привязан"),
])
def test_uncertain_or_mismatching_evidence_only_opens_one_review(case, problem, text):
    if problem == "price":
        case.remote["sum"] = 300001
    if problem == "bonus":
        case.invoice["attributes"] = [{"id": settlement.INVOICE_SPENT_ATTRIBUTE, "value": 100}]
    if problem == "multiple":
        case.remote["invoicesOut"].append(case.ref("invoiceout", uuid4()))
    if problem == "wrong_invoice":
        case.invoice["customerOrder"] = case.ref("customerorder", uuid4())
    if problem == "wrong_link":
        case.payment["operations"][0] = {**case.ref("invoiceout", uuid4()), "linkedSum": 300000}
    if problem == "unposted":
        case.payment["applicable"] = False
    if problem == "partial_payment":
        case.remote["payedSum"] = 100000
    if problem == "non_ruble":
        case.invoice["rate"] = {"currency": case.ref("currency", uuid4())}
    if problem == "bank_paid":
        case.bank.update(State="Paid", LeftToPayAmount={"Amount": 0, "Currency": "RUB"})
    if problem == "bank_refund_unknown":
        case.bank.update(State="Refund", LeftToPayAmount={"Amount": 0, "Currency": "RUB"})
    if problem == "duplicate":
        case.db.scalar.return_value = 99
    assert apply(case) == {"manager_review": True}
    assert not case.order.is_paid and case.order.payment_invoice_id == "api-invoice"
    assert case.order.moysklad_invoiceout_id is None
    case.alerts.assert_awaited_once()
    assert text.casefold() in case.alerts.await_args.kwargs["message"].casefold()
    assert case.alerts.await_args.kwargs["fingerprint"] == "app:manager-payment:review:18"
    case.db.add.assert_not_called()


def test_only_unspent_matching_reserve_is_released(case, monkeypatch):
    terms = {"buyer_id": str(case.cid), "gross_rubles": "3000.00", "cash_rubles": "2900.00", "spend_rubles": "100.00"}
    case.order.grand_total = Decimal("2900.00")
    case.bank["LeftToPayAmount"]["Amount"] = "2900.00"
    case.order.checkout_snapshot.update(direct_balance_checkout=terms, settlement_payment={
        "version": 1, "status": "reserved", "cash_rubles": "2900.00", "balance_rubles": "100.00",
        "quoted_cash_rubles": "2900.00",
    })
    monkeypatch.setattr(reconcile, "direct_balance_checkout", lambda order: terms)
    benefit = SimpleNamespace(status="sbp_reserved", discount_amount=Decimal(100), benefit_units=Decimal(100),
        external_reference=None, source_external_id=str(case.cid), calculation_snapshot={
            "verified_customerorder_id": str(case.oid), "sbp_terms": terms,
        })
    case.db.scalars.return_value = SimpleNamespace(all=lambda: [benefit])
    assert apply(case)["paid"]
    assert benefit.status == "sbp_released"
    assert case.order.grand_total == Decimal("3000.00")
    assert "direct_balance_checkout" not in case.order.checkout_snapshot
    assert case.order.checkout_snapshot["settlement_payment"]["balance_rubles"] == "0.00"
    assert payments._payment_status_payload(case.order)["amount_rubles"] == 3000


def test_payment_callback_can_win_race_before_local_reconciliation(case):
    async def bank(*args):
        case.order.is_paid = True
        return case.bank
    payments._verify_provider_purchase.side_effect = bank
    assert apply(case) == {"skipped": "ineligible_or_already_paid"}
    assert case.order.payment_invoice_id == "api-invoice"
    case.db.add.assert_not_called()
