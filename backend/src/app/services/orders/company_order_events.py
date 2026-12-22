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
from src.integrations.moysklad.webhook_settings import FULFILLMENT_ENTITIES, webhook_account
from src.normalize import coerce_uuid

from .company_fulfillment import read_fulfillment, resolve_order_references
from .company_order_payment import WAITING_FOR_QR
from .company_order_view import (
    MAX_CANARIES, VIEW_KEY, _verified_identity, canary_codes, company_order_events_enabled,
    save_company_view,
)
from .moysklad_payment_events import MAX_ATTEMPTS, _claim, _complete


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


async def refresh_company_order(db, client, event, *, codes, retry_qr=True):
    identity = coerce_uuid(event.get("id"))
    kind, action = event.get("type"), event.get("action")
    if ((codes is not None and not codes) or not identity or kind not in FULFILLMENT_ENTITIES | {"customerorder"}
            or action not in {"CREATE", "UPDATE", "DELETE"}):
        return {"outcome": "unsupported_event"}
    base = select(Order).where(Order.moysklad_customerorder_id.is_not(None))
    if codes is not None:
        base = base.where(Order.order_code.in_(codes))
    parents = set()
    if action != "DELETE" or kind == "customerorder":
        try:
            parents = await resolve_order_references(client, kind, identity)
        except (ValueError, KeyError, TypeError):
            pass
    clauses = [Order.moysklad_customerorder_id.in_(parents)] if parents else []
    if kind in FULFILLMENT_ENTITIES and action in {"UPDATE", "DELETE"}:
        # Refresh the previous order as well if a return or payment was moved.
        clauses.append(Order.checkout_snapshot[VIEW_KEY]["fulfillment"]["document_refs"].has_key(str(identity)))  # noqa: W601
    if not clauses:
        return {"outcome": "unverified_order_reference"}
    orders = (await db.scalars(base.where(or_(*clauses)).order_by(Order.id).limit(MAX_CANARIES + 1))).all()
    if not orders or len(orders) > MAX_CANARIES or len({o.moysklad_customerorder_id for o in orders}) != len(orders):
        return {"outcome": "no_unique_app_order"}
    results = [await _refresh_linked_order(db, client, order, retry_qr=retry_qr) for order in orders]
    return results[0] if len(results) == 1 else {"orders": results}


async def _refresh_linked_order(db, client, order, *, retry_qr=True):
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
    result = await save_company_view(db, order, remote, fulfillment=fulfillment, observed_at=observed_at,
                                     client=client, retry_qr=retry_qr)
    return {"code": order.order_code, "fulfillment": "verified" if fulfillment is not None else "incomplete", **result}


def _retry_reason(result, kind):
    outcomes = result.get("orders", [result])
    if any(row.get("customer_view") == "superseded" for row in outcomes):
        return "superseded"
    if any(row.get("payment_revision") == WAITING_FOR_QR for row in outcomes):
        return WAITING_FOR_QR
    if kind in FULFILLMENT_ENTITIES and any(row.get("fulfillment") == "incomplete" for row in outcomes):
        return "fulfillment_documents_incomplete"
    return None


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
                    & event["event"]["type"].astext.in_(FULFILLMENT_ENTITIES | {"customerorder"}))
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
                        result = await asyncio.wait_for(refresh_company_order(
                            db, client, payload["event"], codes=event_scope, retry_qr=attempts < MAX_ATTEMPTS,
                        ), 110)
                    await _complete(row_id, lease, attempts, payload, result=result,
                                    error=_retry_reason(result, payload["event"]["type"]))
                except Exception as exc:
                    await _complete(row_id, lease, attempts, payload, error=type(exc).__name__)
        except Exception:
            log.exception("MoySklad company order inbox failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10)
        except TimeoutError:
            pass
