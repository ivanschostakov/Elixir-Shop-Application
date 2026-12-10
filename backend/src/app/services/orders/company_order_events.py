"""Refresh linked app orders from MoySklad events and bounded pilot catch-up."""
import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

from src.app.modules.webhooks.moysklad import PROVIDER
from src.database import SessionLocal
from src.database.models import Order, WebhookDelivery
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.webhook_settings import webhook_account
from src.normalize import coerce_uuid

from .company_fulfillment import KINDS, read_fulfillment, resolve_order_reference
from .company_order_view import (
    MAX_CANARIES, VIEW_KEY, _verified_identity, canary_codes, company_order_events_enabled,
    save_company_view,
)
from .moysklad_payment_events import _claim, _complete


log = logging.getLogger(__name__)
RECHECK_PROVIDER = "company_order_recheck"
RECHECK_SECONDS = 15 * 60


async def enqueue_recheck(db, *, codes, bucket):
    ids = (await db.scalars(select(Order.moysklad_customerorder_id).where(
        Order.order_code.in_(codes), Order.moysklad_customerorder_id.is_not(None),
    ).limit(MAX_CANARIES))).all()
    rows = [{"provider": RECHECK_PROVIDER, "status": "received", "delivery_id": f"{bucket}:{identity}",
             "payload_hash": f"{bucket}:{identity}", "payload_json": {
                 "event": {"id": str(identity), "type": "customerorder", "action": "UPDATE"},
             }} for identity in set(ids)]
    if rows:
        await db.execute(insert(WebhookDelivery).values(rows).on_conflict_do_nothing())
        await db.commit()


async def refresh_company_order(db, client, event, *, codes):
    identity = coerce_uuid(event.get("id"))
    kind, action = event.get("type"), event.get("action")
    if ((codes is not None and not codes) or not identity or kind not in KINDS | {"customerorder"}
            or action not in {"CREATE", "UPDATE", "DELETE"}):
        return {"outcome": "unsupported_event"}
    base = select(Order).where(Order.moysklad_customerorder_id.is_not(None))
    if codes is not None:
        base = base.where(Order.order_code.in_(codes))
    if kind in KINDS and action == "DELETE":
        clause = Order.checkout_snapshot[VIEW_KEY]["fulfillment"]["document_refs"].has_key(str(identity))  # noqa: W601
        orders = (await db.scalars(base.where(clause).limit(2))).all()
    else:
        try:
            parent = await resolve_order_reference(client, kind, identity)
        except (ValueError, KeyError, TypeError):
            parent = None
        if parent is None:
            return {"outcome": "unverified_order_reference"}
        orders = (await db.scalars(base.where(Order.moysklad_customerorder_id == parent).limit(2))).all()
    if len(orders) != 1:
        return {"outcome": "no_unique_app_order"}
    order = orders[0]
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"company-order-view:{order.id}"))))
    await db.refresh(order)
    observed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    remote = await client.get_customer_order(order.moysklad_customerorder_id, expand=True)
    if not remote or not _verified_identity(order, remote):
        return {"outcome": "unverified_order_document"}
    try:
        fulfillment = await read_fulfillment(client, remote)
    except (ValueError, KeyError, TypeError):
        # A stale or incomplete chain isn't evidence that an existing refund vanished.
        fulfillment = None
    result = await save_company_view(db, order, remote, fulfillment=fulfillment, observed_at=observed_at)
    return {"code": order.order_code, "fulfillment": "verified" if fulfillment is not None else "incomplete", **result}


async def drain_company_orders(stop_event):
    codes = canary_codes()
    event_rollout = company_order_events_enabled()
    if not codes and not event_rollout:
        return
    account = webhook_account()
    event = WebhookDelivery.payload_json
    scope = WebhookDelivery.provider == RECHECK_PROVIDER
    if account:
        scope = or_(scope, (WebhookDelivery.provider == PROVIDER) & (event["account_id"].astext == str(account))
                    & event["event"]["type"].astext.in_(KINDS | {"customerorder"}))
    last_bucket = None
    client = get_moysklad_client()
    while not stop_event.is_set():
        try:
            bucket = int(datetime.now(timezone.utc).timestamp()) // RECHECK_SECONDS
            if codes and bucket != last_bucket:
                async with SessionLocal() as db:
                    await enqueue_recheck(db, codes=codes, bucket=bucket)
                last_bucket = bucket
            if item := await _claim(scope):
                row_id, lease, attempts, payload = item
                try:
                    async with SessionLocal() as db:
                        event_scope = None if event_rollout and payload.get("account_id") == str(account) else codes
                        result = await asyncio.wait_for(refresh_company_order(db, client, payload["event"], codes=event_scope), 110)
                    await _complete(row_id, lease, attempts, payload, result=result,
                                    error="superseded" if result.get("customer_view") == "superseded" else None)
                except Exception as exc:
                    await _complete(row_id, lease, attempts, payload, error=type(exc).__name__)
        except Exception:
            log.exception("MoySklad company order inbox failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10)
        except TimeoutError:
            pass
