"""Audit webhook disagreements and manager payments without updating production records."""
import argparse
import asyncio
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, text

from src.app.services.orders.composition_sync import inspect_composition
from src.app.services.orders.manager_payment_reconciliation import inspect_manager_payment
from src.app.services.orders.moysklad_payment_events import process_incoming_payment
from src.database import SessionLocal
from src.database.models import Order, WebhookDelivery
from src.integrations.amocrm import get_amocrm_client
from src.integrations.amocrm.constants import PAID_STATUS_IDS
from src.integrations.moysklad.client import get_moysklad_client


def event_lead_id(row):
    raw = ((row.payload_json or {}).get("event") or {}).get("leads[status][0][id]") or []
    if not isinstance(raw, list) or len(raw) != 1:
        return None
    value = str(raw[0])
    return int(value) if len(value) <= 19 and value.isascii() and value.isdecimal() and 0 < int(value) < 2**63 else None


async def select_orders(codes, limit):
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        if codes:
            return list((await db.scalars(select(Order).where(Order.order_code.in_(codes)))).all())
        after = datetime.now(timezone.utc) - timedelta(days=7)
        receipts = (await db.scalars(select(WebhookDelivery).where(
            WebhookDelivery.provider == "amocrm",
            WebhookDelivery.last_error == "previous_status_mismatch",
            WebhookDelivery.created_at >= after,
        ).order_by(WebhookDelivery.created_at.desc()).limit(1000))).all()
        ids = list(dict.fromkeys(value for row in receipts if (value := event_lead_id(row))))
        if not ids:
            return []
        orders = (await db.scalars(select(Order).where(Order.amocrm_lead_id.in_(ids)))).all()
        by_lead = {order.amocrm_lead_id: order for order in orders}
        return [by_lead[lead_id] for lead_id in ids if lead_id in by_lead][:limit]


def inspect_stage(order, lead, pipeline_id):
    if not lead or lead.get("id") != order.amocrm_lead_id or lead.get("pipeline_id") != pipeline_id:
        return "no_verified_crm_lead"
    return "paid_or_fulfillment_stage" if lead.get("status_id") in PAID_STATUS_IDS else "another_stage"


async def audit_payment(payment_id):
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        return await process_incoming_payment(db, get_moysklad_client(), payment_id)


async def audit_composition(code):
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        order = await db.scalar(select(Order).where(Order.order_code == code))
        if order is None:
            return {"outcome": "order_not_found"}
        return await inspect_composition(db, order, get_moysklad_client(), get_amocrm_client())


async def audit(codes, limit):
    amocrm, moysklad = get_amocrm_client(), get_moysklad_client()
    counts, rows = Counter(), []
    for order in await select_orders(codes, limit):
        row = {"code": order.order_code}
        try:
            if order.amocrm_lead_id:
                lead = await amocrm.get_lead(order.amocrm_lead_id)
                row["amo"] = inspect_stage(order, lead, amocrm.PIPELINE_ID)
            else:
                row["amo"] = "not_linked"
        except Exception as exc:
            row["amo"] = f"error:{type(exc).__name__}"
        try:
            row["ms"] = await inspect_manager_payment(moysklad, order)
        except Exception as exc:
            row["ms"] = {"outcome": f"error:{type(exc).__name__}"}
        counts[f"amo:{row['amo']}"] += 1
        counts[f"ms:{row['ms']['outcome']}"] += 1
        rows.append(row)
        await asyncio.sleep(0.75)
    return {"orders": len(rows), "counts": dict(counts), "details": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order", action="append", default=[])
    parser.add_argument("--payment", type=UUID, help="Inspect a MoySklad paymentin as the trigger")
    parser.add_argument("--composition", help="Compare one order's saved product and variant IDs in all three systems")
    parser.add_argument("--limit", type=int, choices=range(1, 56), default=55)
    args = parser.parse_args()
    if sum(bool(v) for v in (args.payment, args.order, args.composition)) > 1:
        parser.error("--payment, --composition and --order cannot be combined")
    if args.payment:
        job = audit_payment(args.payment)
    elif args.composition:
        job = audit_composition(args.composition)
    else:
        job = audit(args.order[:args.limit], args.limit)
    print(json.dumps(asyncio.run(job), ensure_ascii=False))


if __name__ == "__main__":
    main()
