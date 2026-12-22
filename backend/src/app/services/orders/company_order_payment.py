"""Accept revised terms from a verified MoySklad order before payment."""

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select

from src.database.models import AdminAuditLog, OrderBenefitApplication
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_status_code
from src.integrations.intellectmoney import IntellectMoneyError
from src.integrations.moysklad.settlement_checkout import (
    INVOICE_SPENT_ATTRIBUTE, ORDER_SPENT_ATTRIBUTE, attributes, entity_id, money, order_settlement,
)

from . import manual_review, sbp_retries
from .payment_rejection import PaymentRejected

KEY = "revised_company_payment"
WAITING_FOR_QR = "waiting_for_old_qr"


def revision(order):
    return (getattr(order, "checkout_snapshot", None) or {}).get(KEY) or {}


def manager_payment_ready(order):
    return bool(revision(order) and order.payment_method == "later" and order.payment_provider == "manager"
                and order.payment_status == "pending" and not order.payment_invoice_id and manual_review.is_open(order)
                and not sbp_retries.tracking(order).get("handoff"))


def _no_payment(doc):
    return (doc.get("applicable") is True and not doc.get("deleted")
            and (doc.get("state") or {}).get("stateType") != "Unsuccessful"
            and not doc.get("payments") and money(doc.get("payedSum")) == 0
            and all(money(value) == 0 for key, value in attributes(doc).items()
                    if key in {ORDER_SPENT_ATTRIBUTE, INVOICE_SPENT_ATTRIBUTE} and value not in (None, "")))


async def _closed_qr(order):
    from . import payments

    invoice_id = str(order.payment_invoice_id)
    invoice = await payments._verify_provider_purchase(order, invoice_id)
    state = sbp_retries.tracking(order)
    if (invoice.get("InvoiceRefundsData") != []
            or (invoice.get("PayerAmount") or {}).get("Amount") is not None):
        return None, None
    expiry = sbp_retries._time(invoice.get("ExpireDate"))
    now = datetime.now(timezone.utc)
    if sbp_retries._closed_without_payment(invoice, state, invoice_id, order.grand_total):
        return invoice, None
    if invoice.get("State") in {"Canceled", "Cancelled", "Refund"}:
        left = invoice.get("LeftToPayAmount") or {}
        if str(left.get("Currency")).upper() in {"RUB", "RUR"} and money(left.get("Amount")) == 0:
            if (invoice.get("State") in {"Canceled", "Cancelled"}
                    or state.get("closed_invoice") == invoice_id or (expiry and expiry <= now)):
                return invoice, None
            bank_state = await payments.intellectmoney.get_bank_card_payment_state(invoice_id=invoice_id)
            if str((bank_state.get("Result") or {}).get("PaymentStatus")) == "4":
                return invoice, None
    if (invoice.get("State") == "Created" and expiry
            and now <= expiry + sbp_retries.CLOSE_CONFIRM_WINDOW
            and sbp_retries._fully_unpaid(invoice, order.grand_total)):
        return None, WAITING_FOR_QR
    return None, None


async def apply_unpaid_revision(db, client, order, remote, view):
    from src.app.services.admin.alerts import resolve_admin_alert

    from .amgroup_checkout import queue_amgroup_sync

    snapshot = order.checkout_snapshot
    old_settlement = order_settlement(order) or {}
    benefits = snapshot.get("benefits") or {}
    amount, delivery = money(view["total_rubles"]), money(view["delivery_rubles"])
    if (not order.is_active or not manual_review.is_open(order)
            or order.payment_status not in {"draft", "created", "pending", "error"}
            or order.payment_paid_at or order.payment_provider not in {None, "", "manager", "intellectmoney"}
            or order.payment_method not in {"later", "sbp"} or not amount
            or remote.get("demands") or order.delivery_created_at or order.delivery_provider_ref or order.yandex_request_id
            or snapshot.get(manual_review.IDENTITY) or snapshot.get(manual_review.WAITING_RECEIPT)
            or snapshot.get("external_payment_reconciliation") or snapshot.get("direct_balance_checkout")
            or snapshot.get("robot_manager_handoff")):
        return None
    if (not _no_payment(remote) or money(remote.get("shippedSum", 0))
            or old_settlement and old_settlement.get("counterparty_id") != str(entity_id(remote["agent"]))
            or money(old_settlement.get("gross_rubles", order.grand_total)) != order.grand_total
            or any(money(value) for value in (old_settlement.get("maximum_balance_rubles"),
                   old_settlement.get("balance_rubles"), old_settlement.get("requested_balance_rubles"),
                   benefits.get("bonus_applied_rubles"), benefits.get("bonus_applied_points")) if value is not None)):
        return None
    invoice_id = order.payment_invoice_id
    if bool(invoice_id) != (order.payment_provider == "intellectmoney"):
        return None  # A provider submission can exist before its invoice ID is recorded.
    if invoice_id and order.payment_method != "sbp":
        return None
    refs = remote.get("invoicesOut") or []
    if len(refs) > 1 or (refs and not entity_id(refs[0])):
        return None
    ms_invoice_id = entity_id(refs[0]) if refs else None
    if order.moysklad_invoiceout_id not in (None, ms_invoice_id):
        return None
    invoice = await client.get_invoiceout(ms_invoice_id) if ms_invoice_id else {}
    if ms_invoice_id and (not invoice or entity_id(invoice) != ms_invoice_id or not _no_payment(invoice)
            or entity_id(invoice.get("customerOrder")) != order.moysklad_customerorder_id
            or any(entity_id(invoice.get(name)) != entity_id(remote.get(name)) for name in ("agent", "organization"))
            or entity_id((invoice.get("rate") or {}).get("currency")) != entity_id(remote["rate"]["currency"])
            or money((invoice.get("rate") or {}).get("value", 1)) != 1 or money(invoice.get("sum")) != amount * 100):
        return None
    balance_activity = await db.scalar(select(OrderBenefitApplication.id).where(
        OrderBenefitApplication.order_id == order.id,
        OrderBenefitApplication.status.in_(("pending", "sbp_reserved", "sbp_paid", "applied", "review")),
        OrderBenefitApplication.source_kind.in_(("moysklad_bonus", "moysklad_settlement")),
        OrderBenefitApplication.discount_amount != 0,
    ).limit(1))
    if balance_activity:
        return None
    if invoice_id:
        try:
            bank, pending = await _closed_qr(order)
        except (PaymentRejected, KeyError, TypeError, ValueError):
            return None
        except (HTTPException, IntellectMoneyError):
            return WAITING_FOR_QR
        if not bank:
            return pending

    old_method = order.payment_method
    db.add(AdminAuditLog(action="order.company_payment_revised", entity_type="order", entity_id=str(order.id),
        before_json={"grand_total": str(order.grand_total), "delivery_total": str(order.delivery_total),
                     "bank_invoice_id": invoice_id, "payment_method": old_method, "settlement": old_settlement,
                     "direct_zero_checkout": snapshot.get("direct_zero_checkout")},
        after_json={"grand_total": str(amount), "delivery_total": str(delivery),
                    "moysklad_invoice_id": str(ms_invoice_id) if ms_invoice_id else None},
        context_json={"source_updated_at": view["source_updated_at"]}))
    snapshot = dict(snapshot)
    for key in ("direct_zero_checkout", "ms_zero_position_terms", "manager_delivery", "manager_handoff", "sbp_ready_invoice_id"):
        snapshot.pop(key, None)
    if old_settlement:
        settlement = {**old_settlement, "gross_rubles": str(amount), "balance_rubles": "0.00",
                      "displayed_spent_rubles": 0, "quoted_cash_rubles": str(amount),
                      "organization_id": str(entity_id(remote["organization"])),
                      "status": "confirmed" if ms_invoice_id else "awaiting_invoice"}
        for key in ("invoice_id", "invoice_name", "cash_rubles", "crm_calculation"):
            settlement.pop(key, None)
        if ms_invoice_id:
            settlement.update(invoice_id=str(ms_invoice_id), invoice_name=invoice.get("name"), cash_rubles=str(amount))
        snapshot["settlement_payment"] = settlement
    if invoice_id:
        state = sbp_retries.tracking(order)
        history = [*state.get("history", []), {"invoice_id": str(invoice_id), "reference": str(bank["OrderId"])}]
        snapshot[sbp_retries.KEY] = {"history": history}
        await resolve_admin_alert(db, fingerprint=f"sbp-retry-handoff:{order.id}")
    snapshot[KEY] = {"source_updated_at": view["source_updated_at"], "invoice_id": str(ms_invoice_id) if ms_invoice_id else None}
    order.grand_total, order.delivery_total = amount, delivery
    order.payment_method, order.payment_provider, order.payment_status = "later", "manager", "pending"
    order.payment_invoice_id, order.payment_error = None, ""
    order.moysklad_invoiceout_id = ms_invoice_id
    order.checkout_snapshot = snapshot
    if get_order_status_code(order) in {"created", "invoice_sent", "processing", "checkout_failed", "waiting_response"}:
        order.status = STATUS_LABELS_BY_CODE["invoice_sent" if ms_invoice_id else "created"][0]
    await queue_amgroup_sync(db, order, f"company-price:{view['source_updated_at']}:{ms_invoice_id}")
    return "applied"
