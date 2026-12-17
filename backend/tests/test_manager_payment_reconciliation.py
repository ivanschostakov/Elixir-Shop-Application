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
        get_paymentin=AsyncMock(return_value=payment),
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
    case.client.get_paymentin.assert_awaited_once_with(case.pid)
    case.db.add.assert_called_once()
    case.alerts.assert_not_awaited()


def test_waiting_does_not_poll_gateway_or_open_payment(case):
    case.remote["payedSum"] = 0
    assert apply(case) == {"waiting_for_payment": True}
    case.client.get_invoiceout.assert_not_awaited()
    payments._verify_provider_purchase.assert_not_awaited()
    case.db.add.assert_not_called()


def test_moysklad_payment_without_offset_uses_moscow_time(case):
    received_at = case.order.created_at + timedelta(minutes=22)
    case.payment["moment"] = (received_at + timedelta(hours=3)).replace(tzinfo=None).isoformat(sep=" ")

    assert apply(case) == {"order_id": 18, "paid": True}
    assert case.order.payment_paid_at == received_at


@pytest.mark.parametrize("gross_kopecks, expected", [
    (300000, "к оплате деньгами было 0,00 ₽, на баланс приходилось 3 000,00 ₽"),
    (300001, "отличается от суммы приложения до списания 3000.00 ₽"),
])
def test_pending_manager_balance_quote_does_not_compare_gross_to_cash(case, gross_kopecks, expected):
    case.order.payment_provider = "manager"
    case.order.payment_invoice_id = None
    case.order.grand_total = Decimal("0.00")
    case.order.checkout_snapshot["settlement_payment"] = {
        "version": 1, "status": "awaiting_invoice", "counterparty_id": str(case.cid),
        "gross_rubles": "3000.00", "quoted_cash_rubles": "0.00", "maximum_balance_rubles": "3000.00",
    }
    case.remote["sum"] = gross_kopecks

    with pytest.raises(ValueError, match=expected):
        asyncio.run(reconcile._moysklad_payment(case.client, case.order, None))
    case.client.get_paymentin.assert_not_awaited()


@pytest.mark.parametrize("problem, text", [
    ("price", "разница 0,01 ₽"),
    ("bonus", "списание бонусов"),
    ("multiple", "несколько счетов"),
    ("wrong_invoice", "не принадлежит"),
    ("wrong_link", "с другим счётом"),
    ("unposted", "ещё не проведён"),
    ("partial_payment", "получено: 1 000,00 ₽"),
    ("invoice_not_paid", "по заказу и 0,00 ₽ по счёту"),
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
    if problem == "invoice_not_paid":
        case.invoice["payedSum"] = 0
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


def mixed(case, monkeypatch):
    terms = {"buyer_id": str(case.cid), "gross_rubles": "4522.10", "cash_rubles": "3749.10", "spend_rubles": "773.00"}
    case.order.grand_total = Decimal("3749.10")
    case.order.checkout_snapshot.update(client_platform="ios", crm_order_owner="amgroup",
                                        direct_balance_checkout=terms, settlement_payment={
        "version": 1, "status": "reserved", "cash_rubles": terms["cash_rubles"], "balance_rubles": terms["spend_rubles"],
        "quoted_cash_rubles": terms["cash_rubles"],
    })
    monkeypatch.setattr(reconcile, "direct_balance_checkout", lambda order: terms)
    case.remote.update(sum=452210, payedSum=374910, shippedSum=452210,
                       attributes=[{"id": settlement.ORDER_SPENT_ATTRIBUTE, "value": 773}])
    case.invoice.update(sum=452210, payedSum=374910,
                        attributes=[{"id": settlement.INVOICE_SPENT_ATTRIBUTE, "value": 773}])
    case.payment.update(sum=374910, operations=[{**case.ref("invoiceout", case.iid), "linkedSum": 374910}])
    case.bank["LeftToPayAmount"]["Amount"] = terms["cash_rubles"]
    benefit = SimpleNamespace(status="sbp_reserved", discount_amount=Decimal("773.00"), benefit_units=Decimal(773),
        external_reference=None, source_external_id=str(case.cid), calculation_snapshot={
            "verified_customerorder_id": str(case.oid), "sbp_terms": terms,
        })
    case.db.scalars.return_value = SimpleNamespace(all=lambda: [benefit])
    return benefit


def test_mixed_payment_shadow_and_open_qr_only_report(case, monkeypatch):
    benefit = mixed(case, monkeypatch)
    result = asyncio.run(reconcile.inspect_manager_payment(case.client, case.order))
    assert result == {"outcome": "old_qr_not_closed", "cash_rubles": "3749.10",
                      "balance_rubles": "773.00", "shipped": True, "delivered": True}
    assert not case.order.is_paid and benefit.status == "sbp_reserved"
    case.db.commit.assert_not_awaited()
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MIXED_MANAGER_ENABLED", True)
    assert apply(case) == {"manager_review": True, "waiting_for_qr_close": True, "waiting_for_payment": True}
    assert not case.order.is_paid and benefit.status == "sbp_reserved"
    assert payments.manual_review.waiting_receipt_issue(case.order)["code"] == reconcile.WAITING_RECEIPT
    assert case.order.checkout_snapshot[reconcile.WAITING_RECEIPT]["cash_rubles"] == "3749.10"

    case.bank["State"] = "Canceled"
    assert apply(case)["paid"]
    assert payments.manual_review.waiting_receipt_issue(case.order) is None
    assert reconcile.WAITING_RECEIPT not in case.order.checkout_snapshot
    assert benefit.status == "applied"


def test_mixed_receipt_is_applied_once_without_releasing_or_respending(case, monkeypatch):
    benefit = mixed(case, monkeypatch)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MIXED_MANAGER_ENABLED", True)
    case.bank["State"] = "Canceled"
    assert apply(case)["paid"]
    recorded = case.order.checkout_snapshot[reconcile.RECEIPT]
    assert recorded["balance_confirmed_rubles"] == "773.00"
    assert recorded["local_balance_released_rubles"] == "0.00"
    assert case.order.checkout_snapshot["settlement_payment"]["gross_rubles"] == "4522.10"
    assert case.order.grand_total == Decimal("3749.10")
    assert benefit.status == "applied" and benefit.external_reference == str(case.oid)
    assert apply(case) == {"skipped": "ineligible_or_already_paid"}
    case.client.get_paymentin.assert_awaited_once()


@pytest.mark.parametrize("valid_dashboard", [False, True])
def test_canceled_dashboard_invoice_reporting_refund_requires_exact_operator_evidence(case, monkeypatch, valid_dashboard):
    benefit = mixed(case, monkeypatch)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MIXED_MANAGER_ENABLED", True)
    case.bank.update(State="Refund", LeftToPayAmount={"Amount": 0, "Currency": "RUB"},
                     InvoiceRefundsData=[], PayerAmount={})
    proof = (reconcile.VerifiedDashboardCancellation(case.order.payment_invoice_id, "2204999254")
             if valid_dashboard else None)
    result = asyncio.run(reconcile.reconcile(case.db, case.order.id, dashboard_cancellation=proof))
    if valid_dashboard:
        assert result["paid"] and benefit.status == "applied"
        assert case.order.checkout_snapshot[reconcile.RECEIPT]["bank_canceled_operation"] == "2204999254"
    else:
        assert result == {"manager_review": True} and benefit.status == "sbp_reserved"


@pytest.mark.parametrize("matches", [False, True])
def test_recovers_verified_mixed_payment_after_cancel_webhook_releases_local_lock(case, monkeypatch, matches):
    benefit = mixed(case, monkeypatch)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MIXED_MANAGER_ENABLED", True)
    case.bank["State"] = "Canceled"
    benefit.status = "sbp_released"
    benefit.calculation_snapshot["bank_invoice_id"] = case.order.payment_invoice_id if matches else "other-invoice"
    case.order.checkout_snapshot["settlement_payment"]["status"] = "released"
    result = apply(case)
    if matches:
        assert result["paid"] and benefit.status == "applied"
        assert case.order.checkout_snapshot[reconcile.RECEIPT]["local_balance_released_rubles"] == "0.00"
    else:
        assert result == {"manager_review": True} and benefit.status == "sbp_released"


@pytest.mark.parametrize("missing", ["order", "invoice"])
def test_mixed_refuses_one_sided_balance_marker(case, monkeypatch, missing):
    mixed(case, monkeypatch)
    (case.remote if missing == "order" else case.invoice)["attributes"] = []
    assert asyncio.run(reconcile.inspect_manager_payment(case.client, case.order))["outcome"] == "review"
    case.client.get_paymentin.assert_not_awaited()


def test_mixed_switch_does_not_allow_telegram(case, monkeypatch):
    mixed(case, monkeypatch)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MIXED_MANAGER_ENABLED", True)
    case.order.checkout_snapshot["client_platform"] = "web"
    case.bank["State"] = "Canceled"
    assert apply(case) == {"manager_review": True}
    assert not case.order.is_paid


def configure_direct_payment(case, monkeypatch):
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_MODE", "apply")
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_WEBHOOK_SECRET", "test-only-token-" * 3)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_ACCOUNT_ID", str(uuid4()))
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_CANARY_CODES", [case.order.order_code])
    case.order.checkout_snapshot.update(client_platform="android", crm_order_owner="amgroup")
    case.order.checkout_snapshot["manager_delivery"].update(
        reason="selected_manager", verified=True, original_method="later",
    )
    case.order.payment_method, case.order.payment_provider = "later", "manager"
    case.order.payment_status, case.order.payment_invoice_id = "pending", None
    case.remote.update(invoicesOut=[], payments=[{**case.ref("paymentin", case.pid), "linkedSum": 300000}])
    case.payment["operations"] = [{**case.ref("customerorder", case.oid), "linkedSum": 300000}]


def test_canary_only_accepts_a_posted_payment_signal_and_does_not_need_an_invoice(case, monkeypatch):
    configure_direct_payment(case, monkeypatch)
    assert apply(case) == {"skipped": "wrong_payment_trigger"}
    assert not case.order.is_paid
    result = asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid))
    assert result == {"order_id": case.order.id, "paid": True}
    assert case.order.checkout_snapshot[reconcile.RECEIPT]["moysklad_invoice_id"] is None
    assert case.order.moysklad_invoiceout_id is None
    jobs = [call.args[0] for call in case.db.execute.await_args_list if "integration_runs" in str(call.args[0])]
    assert len(jobs) == 1 and f"amgroup:order:{case.order.id}:verified-paymentin:{case.pid}" in jobs[0].compile().params.values()
    case.client.get_invoiceout.assert_not_awaited()
    payments._verify_provider_purchase.assert_not_awaited()
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid)) == {
        "skipped": "ineligible_or_already_paid",
    }


def test_direct_payment_with_a_different_order_is_not_confirmed(case, monkeypatch):
    configure_direct_payment(case, monkeypatch)
    case.payment["operations"] = [{**case.ref("customerorder", uuid4()), "linkedSum": 300000}]
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid)) == {"manager_review": True}
    assert not case.order.is_paid


def test_payment_signal_observes_direct_payments_without_enabling_writes(case, monkeypatch):
    configure_direct_payment(case, monkeypatch)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_MODE", "shadow")
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid)) == {
        "skipped": "wrong_payment_trigger",
    }
    assert asyncio.run(reconcile.inspect_manager_payment(case.client, case.order, expected_payment_id=case.pid))[
        "outcome"
    ] == "verified_documents"
    assert not case.order.is_paid
    case.db.execute.assert_not_awaited()
    case.db.commit.assert_not_awaited()


def enable_all_payments(case, monkeypatch):
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_MODE", "apply")
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_DIRECT_KEY_SHA256", "a" * 64)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_ACCOUNT_ID", str(uuid4()))
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_ALL_ENABLED", True)
    monkeypatch.setattr(reconcile.config, "ORDER_SYNC_MS_PAYMENT_CANARY_CODES", ["EP-SOMEONEELSE"])
    case.order.checkout_snapshot.update(client_platform="ios", crm_order_owner="amgroup")


@pytest.mark.parametrize("via_webhook", [False, True])
def test_global_rollout_confirms_manual_payment_outside_allowlist(case, monkeypatch, via_webhook):
    configure_direct_payment(case, monkeypatch)
    enable_all_payments(case, monkeypatch)
    pid = case.pid if via_webhook else None
    assert reconcile.uses_incoming_signal(case.order)
    if not via_webhook:
        assert asyncio.run(reconcile.schedule(case.db, case.order, expedite=True))
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=pid))["paid"]
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=pid))["skipped"]
    assert payments._payment_status_payload(case.order)["invoice_id"] is None
    case.db.add.assert_called_once()
    case.client.get_invoiceout.assert_not_awaited()


def test_global_polling_fallback_never_confirms_with_an_open_qr(case, monkeypatch):
    enable_all_payments(case, monkeypatch)
    assert reconcile.uses_incoming_signal(case.order)
    result = apply(case)
    assert result["waiting_for_qr_close"]
    assert not case.order.is_paid and case.order.payment_invoice_id == "api-invoice"
    case.db.add.assert_not_called()
    case.bank["State"] = "Canceled"
    assert apply(case)["paid"]
    assert case.order.payment_invoice_id is None


def test_global_rollout_does_not_claim_an_ordinary_sbp_checkout(case, monkeypatch):
    enable_all_payments(case, monkeypatch)
    case.order.checkout_snapshot.pop("manager_delivery")
    assert not reconcile.uses_incoming_signal(case.order)
    assert asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid)) == {
        "skipped": "wrong_payment_trigger",
    }
    case.client.get_customer_order.assert_not_awaited()


def test_global_webhook_accepts_invoice_allocation_even_if_order_also_lists_the_payment(case, monkeypatch):
    enable_all_payments(case, monkeypatch)
    case.bank["State"] = "Canceled"
    case.remote["payments"] = [case.ref("paymentin", case.pid)]
    result = asyncio.run(reconcile.reconcile(case.db, case.order.id, expected_payment_id=case.pid))
    assert result["paid"] and case.order.moysklad_invoiceout_id == case.iid
    case.client.get_invoiceout.assert_awaited_once_with(case.iid)
