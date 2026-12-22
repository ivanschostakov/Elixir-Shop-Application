"""Calculate a composition update without using titles or amoCRM list prices."""
import asyncio
import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert

import config
from src.app.modules.webhooks.moysklad import PROVIDER as MS_PROVIDER
from src.database import SessionLocal
from src.database.models import Order, WebhookDelivery
from src.integrations.amocrm import get_amocrm_client
from src.integrations.amocrm.constants import CF
from src.integrations.moysklad.amgroup import linked_lead_id
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.order_sync.positions import _load_assortment_refs
from src.integrations.moysklad.settlement_checkout import entity_id
from src.integrations.moysklad.webhook_settings import webhook_account
from src.normalize import coerce_uuid

PRODUCTS_CATALOG = 6629
MAX_COMPOSITION_ROWS = 40
AMO_PROVIDER = "amocrm_composition_shadow"
log = logging.getLogger(__name__)


def _add(items, item_id, value):
    if item_id is None:
        raise ValueError("unmapped_item_id")
    try:
        quantity = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid_quantity") from exc
    if not quantity.is_finite() or not 0 < quantity <= 1000000:
        raise ValueError("invalid_quantity")
    items[item_id] += quantity


def _crm_link_verified(lead, order, amo_pipeline):
    if not lead or lead.get("id") != order.amocrm_lead_id or lead.get("pipeline_id") != amo_pipeline:
        return False
    refs = [coerce_uuid(v.get("value")) for f in lead.get("custom_fields_values") or []
            if f.get("field_id") == CF["ms_order_id"] for v in f.get("values") or []]
    return refs == [order.moysklad_customerorder_id]


def _ms_items(remote):
    positions = remote.get("positions") or {}
    rows = positions.get("rows")
    if (not isinstance(rows, list) or len(rows) > MAX_COMPOSITION_ROWS
            or (positions.get("meta") or {}).get("size", len(rows)) != len(rows)):
        raise ValueError("incomplete_ms_positions")
    items, delivery_ids = defaultdict(Decimal), set()
    for row in rows:
        assortment = row.get("assortment") or {}
        sku = entity_id(assortment)
        if (assortment.get("meta") or {}).get("type") == "service" and assortment.get("name") == "Доставка заказа":
            if not sku:
                raise ValueError("delivery_item_id_missing")
            delivery_ids.add(sku)
        else:
            _add(items, sku, row.get("quantity"))
    return dict(items), delivery_ids


def _amo_sku(element, catalog_id, expected_id):
    if (not element or element.get("id") != expected_id
            or element.get("catalog_id", catalog_id) != catalog_id or element.get("is_deleted")):
        raise ValueError("invalid_crm_catalog_item")
    values = [coerce_uuid(value.get("value")) for field in element.get("custom_fields_values") or []
              if field.get("field_code") == "EXTERNAL_ID" for value in field.get("values") or []]
    if len(values) != 1 or values[0] is None:
        raise ValueError("missing_or_ambiguous_crm_product_binding")
    return values[0]


def composition_direction(app, ms, amo):
    if app == ms == amo:
        return "in_sync"
    if ms == amo:
        return "confirmed_by_ms_for_app"
    if app == ms:
        return "candidate_amo_to_ms"
    if app == amo:
        return "candidate_ms_to_amo"
    return "conflicting_revisions"


async def inspect_composition(db, order, ms_client, amo_client, *, publish_view=False, retry_qr=True):
    if not order.moysklad_customerorder_id or not order.amocrm_lead_id:
        return {"outcome": "not_linked"}
    from .manager_payment_reconciliation import native_amgroup_order

    if not native_amgroup_order(order):
        return {"outcome": "not_native_app_order"}
    remote = await ms_client.get_customer_order(order.moysklad_customerorder_id, expand=True)
    if (not remote or remote.get("deleted") or entity_id(remote) != order.moysklad_customerorder_id
            or remote.get("externalCode") != build_customerorder_external_code(order_id=order.id)
            or linked_lead_id(remote) != order.amocrm_lead_id):
        return {"outcome": "no_verified_ms_link"}
    lead = await amo_client.get_lead(order.amocrm_lead_id)
    if not _crm_link_verified(lead, order, amo_client.PIPELINE_ID):
        return {"outcome": "no_verified_crm_link"}
    view_result = {}
    if publish_view:
        from .company_order_view import save_company_view

        try:
            view_result = await save_company_view(db, order, remote, client=ms_client, retry_qr=retry_qr)
        except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
            view_result = {"customer_view": "incomplete", "customer_view_reason": str(exc)}
    transport = amo_client.transport
    try:
        ms, delivery = _ms_items(remote)
        snapshot = (order.checkout_snapshot.get("checkout_data") or {}).get("items")
        if not isinstance(snapshot, list) or not snapshot or len(snapshot) > MAX_COMPOSITION_ROWS:
            raise ValueError("incomplete_app_order_items")
        refs = await _load_assortment_refs(db, variant_ids=list({int(item["featureId"]) for item in snapshot}))
        app, amo = defaultdict(Decimal), defaultdict(Decimal)
        for item in snapshot:
            item_id = refs.get(int(item["featureId"]), (None, None))[1]
            _add(app, item_id, item["qty"])
        links = await transport.get(f"/api/v4/leads/{order.amocrm_lead_id}/links", params={"limit": 100})
        if (links.get("_links") or {}).get("next"):
            raise ValueError("incomplete_crm_item_links")
        product_links = [row for row in (links.get("_embedded") or {}).get("links", [])
                         if row.get("to_entity_type") == "catalog_elements"
                         and (row.get("metadata") or {}).get("catalog_id") == PRODUCTS_CATALOG]
        if len(product_links) > MAX_COMPOSITION_ROWS:
            raise ValueError("too_many_crm_items")
        for row in product_links:
            element_id = row["to_entity_id"]
            if type(element_id) is not int or element_id <= 0:
                raise ValueError("invalid_crm_catalog_item_id")
            await asyncio.sleep(0.25)
            element = await transport.get(f"/api/v4/catalogs/{PRODUCTS_CATALOG}/elements/{element_id}")
            sku = _amo_sku(element, PRODUCTS_CATALOG, element_id)
            if sku not in delivery:
                _add(amo, sku, row["metadata"]["quantity"])
    except (ValueError, KeyError, TypeError) as exc:
        return {"outcome": "incomplete_composition", "reason": str(exc), **view_result}
    direction = composition_direction(app, ms, amo)
    changed = sorted(key for key in set(app) | set(ms) | set(amo) if not app.get(key) == ms.get(key) == amo.get(key))
    return {"outcome": direction, **view_result, "changed_items": [
        {"moysklad_id": str(key), "app": str(app.get(key, 0)), "ms": str(ms.get(key, 0)), "amo": str(amo.get(key, 0))}
        for key in changed
    ]}


def _updated_leads(payload):
    groups = {}
    for key, values in payload.items():
        match = re.fullmatch(r"leads\[update\]\[([0-9]{1,3})\]\[(id|updated_at|last_modified)\]", key)
        if match and len(values) == 1 and re.fullmatch(r"[0-9]{1,19}", values[0]):
            groups.setdefault(match[1], {})[match[2]] = int(values[0])
    bucket = int(datetime.now(timezone.utc).timestamp()) // 300
    return {f["id"]: f.get("updated_at") or f.get("last_modified") or -bucket
            for f in groups.values() if 0 < f.get("id", 0) < 2**63}


async def queue_amo_composition(db, payload):
    if not config.ORDER_SYNC_COMPOSITION_SHADOW_ENABLED or not any(k.startswith("leads[update]") for k in payload):
        return None
    ids = _updated_leads(payload)
    if not ids or len(ids) > 100:
        return 0
    known = (await db.scalars(select(Order.amocrm_lead_id).where(
        Order.amocrm_lead_id.in_(ids), Order.moysklad_customerorder_id.is_not(None),
        Order.checkout_snapshot["crm_order_owner"].astext == "amgroup",
        Order.checkout_snapshot["client_platform"].astext.in_(("ios", "android")),
    ))).all()
    if not known:
        return 0
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    rows = []
    for lead_id in set(known):
        key = hashlib.sha256(json.dumps([lead_id, ids[lead_id], digest]).encode()).hexdigest()
        rows.append({"provider": AMO_PROVIDER, "delivery_id": key, "payload_hash": key,
                     "status": "received", "payload_json": {"lead_id": lead_id}})
    await db.execute(insert(WebhookDelivery).values(rows).on_conflict_do_nothing())
    await db.commit()
    return len(rows)


async def _inspect_delivery(payload, *, retry_qr=True):
    lead_id = payload.get("lead_id")
    ms_id = coerce_uuid((payload.get("event") or {}).get("id"))
    if not lead_id and not ms_id:
        return {"outcome": "unrecognized_reference"}
    clause = Order.amocrm_lead_id == lead_id if lead_id else Order.moysklad_customerorder_id == ms_id
    async with SessionLocal() as db:
        orders = (await db.scalars(select(Order).where(clause).limit(2))).all()
        if len(orders) != 1:
            return {"outcome": "no_unique_app_order"}
        order = orders[0]
        return {"code": order.order_code, **await inspect_composition(
            db, order, get_moysklad_client(), get_amocrm_client(), publish_view=True, retry_qr=retry_qr,
        )}


async def drain_composition_shadow(stop_event):
    if not config.ORDER_SYNC_COMPOSITION_SHADOW_ENABLED:
        return
    from .company_order_events import _retry_reason
    from .company_order_view import canary_codes, company_order_events_enabled
    from .moysklad_payment_events import MAX_ATTEMPTS, _claim, _complete

    event = WebhookDelivery.payload_json
    account = webhook_account()
    handles_ms_events = bool(account and not canary_codes() and not company_order_events_enabled())
    while not stop_event.is_set():
        try:
            scope = WebhookDelivery.provider == AMO_PROVIDER
            # The projection worker owns these events when its canary is active.
            if handles_ms_events:
                scope = or_(scope, (WebhookDelivery.provider == MS_PROVIDER)
                            & (event["account_id"].astext == str(account))
                            & (event["event"]["type"].astext == "customerorder")
                            & event["event"]["action"].astext.in_(("CREATE", "UPDATE")))
            item = await _claim(scope)
            if item:
                row_id, lease, attempts, payload = item
                try:
                    result = await asyncio.wait_for(_inspect_delivery(payload, retry_qr=attempts < MAX_ATTEMPTS), timeout=120)
                    await _complete(row_id, lease, attempts, payload, result=result,
                                    error=_retry_reason(result, "customerorder"))
                except Exception as exc:
                    await _complete(row_id, lease, attempts, payload, error=type(exc).__name__)
        except Exception:
            log.exception("Composition shadow inbox failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10)
        except TimeoutError:
            pass
