"""Bounded reader for posted MoySklad incoming payment events."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update

import config
from src.app.modules.webhooks.moysklad import PROVIDER
from src.database import SessionLocal
from src.database.models import Order, WebhookDelivery
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.settlement_checkout import entity_id
from src.integrations.moysklad.webhook_settings import webhook_account
from src.normalize import coerce_uuid

from . import manager_payment_reconciliation as payments

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 8


async def payment_order_id(client, payment_id):
    payment = await client.get_paymentin(payment_id)
    if (not payment or entity_id(payment) != payment_id or payment.get("applicable") is not True
            or payment.get("deleted") or (payment.get("state") or {}).get("name") != "Оплата"):
        return None, "missing_or_unposted_payment"
    operations = payment.get("operations") or []
    if len(operations) != 1:
        return None, "ambiguous_payment_allocation"
    operation = operations[0]
    kind = (operation.get("meta") or {}).get("type")
    oid = entity_id(operation)
    if oid and kind == "customerorder":
        return oid, None
    if oid and kind == "invoiceout":
        invoice = await client.get_invoiceout(oid)
        if invoice and entity_id(invoice) == oid and invoice.get("applicable") is True and not invoice.get("deleted"):
            parent = invoice.get("customerOrder")
            if entity_id(parent) and (parent.get("meta") or {}).get("type") == "customerorder":
                return entity_id(parent), None
    return None, "no_verified_order_reference"


async def process_incoming_payment(db, client, payment_id, *, apply=False):
    order_id, issue = await payment_order_id(client, payment_id)
    if issue:
        return {"outcome": issue}
    orders = (await db.scalars(select(Order).where(Order.moysklad_customerorder_id == order_id).limit(2))).all()
    if len(orders) != 1 or not payments.native_amgroup_order(orders[0]):
        return {"outcome": "no_unique_native_app_order"}
    order = orders[0]
    if apply and payments.uses_incoming_signal(order):
        result = await payments.reconcile(db, order.id, expected_payment_id=payment_id)
        return {"code": order.order_code, **result}
    codes = config.ORDER_SYNC_MS_PAYMENT_CANARY_CODES
    if codes and order.order_code not in codes:
        return {"outcome": "outside_payment_pilot"}
    return {"code": order.order_code, **await payments.inspect_manager_payment(
        client, order, expected_payment_id=payment_id,
    )}


async def _claim(*scope):
    now = datetime.now(timezone.utc)
    async with SessionLocal() as db:
        row = await db.scalar(select(WebhookDelivery).where(
            *scope,
            or_(WebhookDelivery.status == "received",
                (WebhookDelivery.status == "failed") & (WebhookDelivery.next_attempt_at <= now),
                (WebhookDelivery.status == "processing") & (WebhookDelivery.lease_until <= now)),
        ).order_by(WebhookDelivery.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        if row.attempts >= MAX_ATTEMPTS:
            row.status, row.last_error = "needs_review", "payment_or_sync_attempts_exhausted"
            await db.commit()
            return None
        lease = now + timedelta(minutes=3)
        row.status, row.lease_until = "processing", lease
        row.attempts += 1
        claimed = (row.id, lease, row.attempts, dict(row.payload_json))
        await db.commit()
    return claimed


async def _complete(row_id, lease, attempts, payload, result=None, error=None):
    set_values = {"lease_until": None, "next_attempt_at": None, "last_error": error}
    if error:
        set_values["status"] = "failed" if attempts < MAX_ATTEMPTS else "needs_review"
        if result is not None:
            set_values["payload_json"] = {**payload, "result": result}
        if attempts < MAX_ATTEMPTS:
            set_values["next_attempt_at"] = datetime.now(timezone.utc) + timedelta(seconds=min(1200, 15 * 2**attempts))
    else:
        set_values.update(status="processed", payload_json={**payload, "result": result})
    async with SessionLocal() as db:
        await db.execute(update(WebhookDelivery).where(
            WebhookDelivery.id == row_id, WebhookDelivery.lease_until == lease,
        ).values(**set_values))
        await db.commit()


async def drain_incoming_payments(stop_event):
    """Give accounting its own lane; it must never hold up checkout."""
    account = webhook_account()
    if config.ORDER_SYNC_MS_PAYMENT_MODE not in {"shadow", "apply"} or not account:
        return
    client = get_moysklad_client()
    while not stop_event.is_set():
        try:
            payload = WebhookDelivery.payload_json
            item = await _claim(
                WebhookDelivery.provider == PROVIDER,
                payload["account_id"].astext == str(account),
                payload["event"]["type"].astext == "paymentin",
                payload["event"]["action"].astext.in_(("CREATE", "UPDATE")),
            )
            if item:
                row_id, lease, attempts, payload = item
                try:
                    pid = coerce_uuid(payload["event"]["id"])
                    if not pid:
                        raise ValueError("invalid payment identity")
                    async with SessionLocal() as db:
                        result = await asyncio.wait_for(
                            process_incoming_payment(db, client, pid, apply=config.ORDER_SYNC_MS_PAYMENT_MODE == "apply"),
                            timeout=120,
                        )
                    waiting = (result.get("waiting_for_payment") or result.get("outcome") == "waiting_for_payment")
                    error = ("original_qr_not_closed" if result.get("waiting_for_qr_close")
                             else "payment_document_not_current" if waiting else None)
                    await _complete(row_id, lease, attempts, payload, result=result, error=error)
                except Exception as exc:
                    await _complete(row_id, lease, attempts, payload, error=type(exc).__name__)
        except Exception:
            log.exception("MoySklad incoming payment inbox failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=5)
        except TimeoutError:
            pass
