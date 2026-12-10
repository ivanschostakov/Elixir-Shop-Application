"""Durable shadow inbox; accepting a webhook does not change an order."""
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Mapping
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

import config
from src.database.crud.webhooks import payload_digest
from src.database.models import Order, WebhookDelivery
from src.integrations.moysklad.webhook_settings import FULFILLMENT_ENTITIES, direct_key_digest
from src.normalize import coerce_uuid


PROVIDER = "moysklad_order_shadow"
DIRECT_WEBHOOK_PATH = "/moysklad/direct"
DIRECT_EVENTS = {("customerorder", "UPDATE"), ("paymentin", "CREATE"), ("paymentin", "UPDATE")}
log = logging.getLogger(__name__)
MAX_BODY = 128 * 1024
MAX_EVENTS = 100
ENTITIES = {"customerorder", "invoiceout", "paymentin", "cashin"} | FULFILLMENT_ENTITIES
HREF = re.compile(
    r"https://(?:api|online)\.moysklad\.ru/api/remap/1\.[12]/entity/([a-z]+)/([a-f0-9-]{36})", re.I
)


def normalize_events(payload, account: UUID):
    rows = payload.get("events") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_EVENTS:
        raise HTTPException(400, "Invalid MoySklad event batch")
    result = set()
    for row in rows:
        if not isinstance(row, dict):
            raise HTTPException(400, "Invalid MoySklad event")
        if "accountId" in row and coerce_uuid(row["accountId"]) != account:
            raise HTTPException(403, "Webhook account mismatch")
        meta = row.get("meta")
        kind = meta.get("type") if isinstance(meta, dict) else None
        if not isinstance(kind, str) or kind not in ENTITIES:
            continue
        action = row.get("action")
        href = meta.get("href")
        match = HREF.fullmatch(href) if isinstance(href, str) else None
        entity_id = coerce_uuid(match[2]) if match and match[1] == kind else None
        if not entity_id or not isinstance(action, str) or action not in {"CREATE", "UPDATE", "DELETE"}:
            raise HTTPException(400, "Invalid MoySklad document reference")
        result.add((kind, str(entity_id), action))
    return [{"type": kind, "id": entity_id, "action": action} for kind, entity_id, action in sorted(result)]


async def _shop_events(db, events):
    document_ids = {UUID(event["id"]) for event in events if event["type"] == "customerorder"}
    if not document_ids:
        return events
    known = set((await db.scalars(select(Order.moysklad_customerorder_id).where(
        Order.moysklad_customerorder_id.in_(document_ids),
    ))).all())
    # The local export associates newly created orders after the POST returns.
    # An unrelated creation or update should not create a remote lookup job.
    return [event for event in events if event["type"] != "customerorder" or UUID(event["id"]) in known]


async def accept_shadow_delivery(request: Request, db):
    expected = config.ORDER_SYNC_MS_WEBHOOK_SECRET
    account = coerce_uuid(config.ORDER_SYNC_MS_ACCOUNT_ID)
    if not expected or len(expected) < 32 or not account:
        raise HTTPException(404)
    provided = request.headers.get("x-order-sync-secret", "")
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(403, "Webhook verification failed")
    await store_delivery(request, db, account)


def authenticate_direct_delivery(request: Request):
    digest = direct_key_digest()
    account = coerce_uuid(config.ORDER_SYNC_MS_ACCOUNT_ID)
    supplied = request.query_params.getlist("key")
    if not digest or not account or len(supplied) != 1 or not re.fullmatch(r"[a-f0-9]{64}", supplied[0]):
        raise HTTPException(404)
    if not hmac.compare_digest(hashlib.sha256(supplied[0].encode("ascii")).hexdigest(), digest):
        raise HTTPException(404)
    return account


class DirectWebhookAccessFilter(logging.Filter):
    def filter(self, record):
        # Uvicorn puts the complete request target, including its query, in args[2].
        args = record.args
        return not (isinstance(args, tuple) and len(args) >= 3
                    and f"/webhooks{DIRECT_WEBHOOK_PATH}" in str(args[2]))


async def store_delivery(request: Request, db, account: UUID, *, direct=False):
    request_id = request.query_params.get("requestId", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", request_id):
        raise HTTPException(400, "Missing or invalid MoySklad request ID")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY:
            raise HTTPException(413, "MoySklad webhook body is too large")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Invalid MoySklad webhook JSON") from None
    if isinstance(payload, dict) and "accountId" in payload and coerce_uuid(payload["accountId"]) != account:
        raise HTTPException(403, "Webhook account mismatch")
    normalized = normalize_events(payload, account)
    if direct:
        normalized = [event for event in normalized if (event["type"], event["action"]) in DIRECT_EVENTS
                      or (config.ORDER_SYNC_MS_FULFILLMENT_WEBHOOK_ENABLED and event["type"] in FULFILLMENT_ENTITIES)]
    events = await _shop_events(db, normalized)
    if not events:
        if direct:
            log.info("MoySklad direct notification: no relevant events")
        return
    rows = []
    for event in events:
        body_hash = payload_digest(json.dumps(event, separators=(",", ":"), sort_keys=True).encode())
        rows.append({
            "provider": PROVIDER, "delivery_id": payload_digest(f"{account}:{request_id}:{body_hash}".encode()),
            "status": "received", "payload_json": {"account_id": str(account), "event": event}, "payload_hash": body_hash,
        })
    await db.execute(insert(WebhookDelivery).values(rows).on_conflict_do_nothing())
    await db.commit()
    if direct:
        log.info("MoySklad direct notification: %d linked or payment events accepted", len(events))
