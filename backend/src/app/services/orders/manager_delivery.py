"""Deliver one order to its existing CRM deal. Never issue an invoice or collect money here."""
import asyncio
from datetime import datetime, timezone
import logging

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from src.database.models import Order
from src.integrations.amocrm.constants import AMGROUP_NEW_ORDER_STATUS_ID, CF, CHECKOUT_PAYMENT_ENUMS, NEW_ORDER_STATUS_IDS, STATUS_IDS
from src.integrations.amocrm.schemas.common import AmoValue
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.settlement_checkout import entity_id, money, order_settlement, verify_ruble_currency
from src.normalize import coerce_uuid
from . import crm
from .payment_attempt import PaymentDocuments, settlement_pending
from .stock_reservations import has_exported_reservation, verify_remote_reservation

KEY = "manager_delivery"
TAGS = {
    "selected_manager": "Менеджеру: заказ из приложения",
    "qr_timeout": "Менеджеру: QR не выдан",
    "payment_reconciliation": "Проверить оплату: не выставлять повторно",
    "order_reconciliation": "Менеджеру: сверить заказ до оплаты",
}
log = logging.getLogger(__name__)


class _UnlinkedDeal(Exception):
    """The deal exists but the MS export hasn't attached its document yet."""


class ManagerDeliveryConflict(HTTPException):
    """Repeating this handoff cannot resolve the CRM state or document identity."""

    def __init__(self, detail):
        super().__init__(409, detail)


def receipt(order):
    return (getattr(order, "checkout_snapshot", None) or {}).get(KEY) or {}


def _closed(order):
    return (order.is_paid or order.is_canceled or order.is_shipped
            or order.payment_status in {"paid", "refunded", "canceled"})


def accepted(order):
    r = receipt(order)
    return bool(r.get("state") == "confirmed" and not _closed(order)
                and order.amocrm_lead_id and str(order.amocrm_lead_id) == r.get("lead")
                and r.get("reason") in TAGS and r.get("original_method") in {"sbp", "later"}
                and (not r.get("verified") or (has_exported_reservation(order)
                     and r.get("ms_order") == str(order.moysklad_customerorder_id))))


def response(order):
    from .payments import _payment_status_payload
    if not accepted(order):
        raise settlement_pending()
    r = receipt(order)
    verified = r.get("verified") is True
    settlement = order_settlement(order)
    cash_known = verified and r["reason"] != "payment_reconciliation" and (
        not settlement or settlement.get("status") == "confirmed")
    return {**_payment_status_payload(order), "payment_method": "later", "payment_status": "pending",
            "status_code": "created" if verified and r["reason"] != "payment_reconciliation" else "waiting_response",
            "invoice_id": None, "qr_url": None, "qr_image": None, "can_retry": False,
            "amount_rubles": float(order.grand_total) if cash_known else None,
            "ms_reservation_confirmed": verified, "awaiting_settlement": False,
            "manager_review": r["reason"] != "selected_manager", "manager_handoff_reason": r["reason"],
            "manager_handoff_confirmed": True}


async def _lock(db, order):
    await db.scalar(select(Order.id).where(Order.id == order.id).with_for_update())
    await db.refresh(order, attribute_names=["checkout_snapshot", "amocrm_lead_id", "moysklad_customerorder_id",
        "is_paid", "is_canceled", "is_shipped", "payment_method", "payment_provider", "payment_invoice_id",
        "payment_status", "grand_total"])
    if _closed(order):
        raise HTTPException(409, "Order no longer open for manager delivery")


async def _verify_order_only(order):
    if not order.moysklad_customerorder_id or not has_exported_reservation(order):
        return False
    docs = PaymentDocuments(with_stock=True)
    await verify_remote_reservation(order, documents=docs)
    remote = await docs.order(order.moysklad_customerorder_id)
    ident = order.checkout_snapshot.get("moysklad_document_identity") or {}
    agent, org = (coerce_uuid(ident.get(k)) for k in ("counterparty_id", "organization_id"))
    settlement = order_settlement(order) or {}
    gross = money(settlement.get("gross_rubles", order.grand_total))
    if (not agent or not org or order.currency != "RUB" or entity_id(remote) != order.moysklad_customerorder_id
            or entity_id(remote.get("organization")) != org or entity_id(remote.get("agent")) != agent
            or money(remote.get("sum")) != gross * 100 or money(remote.get("payedSum")) != 0
            or money(remote.get("shippedSum", 0)) != 0 or money((remote.get("rate") or {}).get("value", 1)) != 1
            or (settlement and coerce_uuid(settlement.get("counterparty_id")) != agent)):
        return False
    await verify_ruble_currency(docs.client, remote)
    return True


async def _read_existing(order):
    lead_id = int(order.amocrm_lead_id)
    try:
        lead = await crm.amocrm_client.get_lead(lead_id)
    except HTTPException as exc:
        status = exc.detail.get("status_code") if isinstance(exc.detail, dict) else None
        if exc.status_code != 404 and status != 404:
            raise
        lead = None
    if not lead or str(lead.get("id")) != str(lead_id) or lead.get("is_deleted"):
        raise ManagerDeliveryConflict("CRM deal no longer open for manager delivery")
    stage = lead.get("status_id")
    if stage not in NEW_ORDER_STATUS_IDS | {STATUS_IDS["waiting_response"], STATUS_IDS["pending_payment"]}:
        if (uses_amgroup(order) and stage == AMGROUP_NEW_ORDER_STATUS_ID
                and lead.get("pipeline_id") == crm.amocrm_client.PIPELINE_ID):
            raise HTTPException(503, "Waiting for amoCRM sales-channel routing after amgroup export")
        raise ManagerDeliveryConflict("CRM deal no longer open for manager delivery")
    fields = {f["field_id"]: f.get("values") or [] for f in lead.get("custom_fields_values") or []}
    linked = [str(v.get("value")) for v in fields.get(CF["ms_order_id"], []) if v.get("value")]
    if linked and linked != [str(order.moysklad_customerorder_id)]:
        raise ManagerDeliveryConflict("Manager deal linked to a different MoySklad order")
    if not linked and uses_amgroup(order):
        raise HTTPException(503, "Waiting for the amgroup deal document link")
    return lead, fields, linked


async def _ack_existing(order, reason, *, existing=None):
    lead_id = int(order.amocrm_lead_id)
    tag = TAGS[reason]
    change_method = reason in {"selected_manager", "qr_timeout"}
    async def acknowledged(data):
        lead, fields, linked = data
        if not linked:
            if change_method:
                raise _UnlinkedDeal()
            found = await crm.amocrm_client.find_lead_by_order_number(order.order_number)
            if not found or str(found.get("id")) != str(lead_id):
                raise ManagerDeliveryConflict("Manager deal identity not confirmed")
        tags = {t.get("name") for t in (lead.get("_embedded") or {}).get("tags", [])}
        enums = [v.get("enum_id") for v in fields.get(CF["checkout_payment_method"], [])]
        return tag in tags and (not change_method or enums == [CHECKOUT_PAYMENT_ENUMS["later"]])
    if await acknowledged(existing or await _read_existing(order)):
        return
    fields = {CF["checkout_payment_method"]: AmoValue(enum_id=CHECKOUT_PAYMENT_ENUMS["later"]),
              CF["payment"]: "Оплата позже"} if change_method else {}
    await crm.amocrm_client.update_lead_order_fields(lead_id, fields, add_tag=tag)
    if not await acknowledged(await _read_existing(order)):
        raise settlement_pending()


async def ensure_delivery(db, order, *, original_method, reconcile_payment=False):
    from .sbp_retries import tracking

    if original_method not in {"sbp", "later"}:
        raise ValueError("Invalid manager delivery method")
    await _lock(db, order)
    r = receipt(order)
    if accepted(order):
        return response(order)
    if r and r.get("original_method") != original_method:
        raise HTTPException(409, "Manager delivery method changed")
    reconcile_payment = bool(reconcile_payment or r.get("reconcile_payment") or order.payment_invoice_id
                             or order.payment_provider == "intellectmoney" or order.payment_status in {"partial", "hold"})
    if not r or reconcile_payment != r.get("reconcile_payment"):
        r = {**r, "version": 1, "state": "sending", "original_method": original_method,
             "reconcile_payment": reconcile_payment}
        order.checkout_snapshot = {**order.checkout_snapshot, KEY: r}
    await db.commit()
    if not order.amocrm_lead_id:
        if uses_amgroup(order):
            raise HTTPException(503, "Waiting for amgroup to link the MoySklad order")
        await crm.ensure_order_has_amocrm_lead(db, order, user=order.user, single_send=True)
        await db.commit()
    existing = await _read_existing(order)
    try:
        verified = await asyncio.wait_for(_verify_order_only(order), timeout=2)
    except (HTTPException, httpx.HTTPError, ValueError, TimeoutError) as exc:
        log.info("Order %s needs manual reserve/amount verification: %s", order.id, type(exc).__name__)
        verified = False
    closed_sbp = (order.payment_provider == "manager" and not order.payment_invoice_id
                  and tracking(order).get("closed_for_manager"))
    if closed_sbp and (settlement := order_settlement(order)) and settlement.get("status") != "confirmed":
        verified = False
    reason = ("payment_reconciliation" if reconcile_payment else "order_reconciliation" if not verified
              else "qr_timeout" if original_method == "sbp" and not closed_sbp else "selected_manager")
    lead_id, ms_id = order.amocrm_lead_id, order.moysklad_customerorder_id
    try:
        await _ack_existing(order, reason, existing=existing)
    except _UnlinkedDeal:
        reason, verified = "order_reconciliation", False
        await _ack_existing(order, reason, existing=existing)
    await _lock(db, order)
    if (receipt(order) != r or order.amocrm_lead_id != lead_id or order.moysklad_customerorder_id != ms_id
            or not reconcile_payment and (order.payment_invoice_id or order.payment_provider == "intellectmoney")):
        raise HTTPException(409, "Manager delivery changed during acknowledgement")
    order.checkout_snapshot = {**order.checkout_snapshot, KEY: {**r, "state": "confirmed", "reason": reason,
        "lead": str(lead_id), "ms_order": str(ms_id) if ms_id else None, "verified": verified,
        "confirmed_at": datetime.now(timezone.utc).isoformat()}}
    if not reconcile_payment:
        order.payment_method, order.payment_provider, order.payment_status = "later", "manager", "pending"
    else:
        from .manager_payment_reconciliation import schedule

        await schedule(db, order)
    await db.commit()
    return response(order)
