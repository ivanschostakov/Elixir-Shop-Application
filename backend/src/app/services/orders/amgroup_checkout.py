"""Link and update the deal created by amgroup, outside payment processing."""
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from src.database.models import IntegrationRun, Order
from src.integrations.amocrm.constants import AMGROUP_NEW_ORDER_STATUS_ID, CF, CHECKOUT_PAYMENT_ENUMS, STATUS_IDS, TELEGRAM_NEW_ORDER_STATUS_ID
from src.integrations.amocrm.payloads import build_order_lead_custom_fields
from src.integrations.amocrm.schemas.common import AmoValue
from src.integrations.moysklad.amgroup import linked_lead_id, uses_amgroup
from src.integrations.moysklad.app_invoice import direct_balance_checkout, invoice_less_checkout
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.idempotency import build_customerorder_external_code
from src.integrations.moysklad.settlement_checkout import entity_id, money, order_settlement
from src.normalize import coerce_uuid

OPERATION = "sync_amgroup_lead"
SITE_NEW_ORDER_STATUS_ID = 81928950
ROUTED_STAGES = {STATUS_IDS["main"], SITE_NEW_ORDER_STATUS_ID, TELEGRAM_NEW_ORDER_STATUS_ID}
AMGROUP_ROUTING_STAGES = ROUTED_STAGES | {AMGROUP_NEW_ORDER_STATUS_ID}


async def queue_amgroup_sync(db, order, event):
    if not uses_amgroup(order) or not order.moysklad_customerorder_id:
        return
    await db.execute(insert(IntegrationRun).values(
        provider="amocrm", operation=OPERATION, target_type="order", target_id=str(order.id),
        status="queued", attempts=0, max_attempts=20, next_attempt_at=datetime.now(timezone.utc),
        idempotency_key=f"amgroup:order:{order.id}:{event}",
    ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))


async def lock_amgroup_deal(db, lead_id):
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"amgroup-lead:{lead_id}"))))


def _verified_lead_fields(lead, order, remote):
    """Accept an empty backlink on first sync, but never overwrite another document link."""
    fields = {}
    expected = {CF["ms_order_id"]: order.moysklad_customerorder_id,
                CF["ms_invoice_id"]: order.moysklad_invoiceout_id}
    invoice_ids = [entity_id(invoice) for invoice in remote.get("invoicesOut") or []]
    if not expected[CF["ms_invoice_id"]] and len(invoice_ids) == 1:
        expected[CF["ms_invoice_id"]] = invoice_ids[0]

    for field in lead.get("custom_fields_values") or []:
        field_id = field.get("field_id")
        if field_id in fields:
            raise HTTPException(409, "Duplicate custom fields on the amgroup deal")
        values = field.get("values") or []
        fields[field_id] = values
        if field_id not in expected or not values:
            continue
        if len(values) != 1 or (
                values[0].get("value") not in (None, "")
                and (not expected[field_id] or coerce_uuid(values[0]["value"]) != expected[field_id])):
            raise HTTPException(409, "The amgroup deal points to another accounting document")
    return fields


def _payment_target(order, crm):
    from .company_order_payment import manager_payment_ready

    if order.is_shipped or order.delivery_created_at:
        return None
    if (order.is_canceled or not order.is_active) and order.payment_status in {"paid", "hold", "partial", "error"}:
        return None
    if order.payment_status == "paid" and direct_balance_checkout(order):
        settlement_status = order_settlement(order).get("status")
        if settlement_status == "review":
            return STATUS_IDS["waiting_response"]
        if settlement_status not in {"ready_for_accounting", "accounted"}:
            return None
    target = crm._payment_status_to_amocrm_status_id(order.payment_status)
    if manager_payment_ready(order) and order.moysklad_invoiceout_id:
        return STATUS_IDS["pending_payment"]
    if (not target and order.payment_status in {"created", "pending"} and order.payment_invoice_id
            and order.checkout_snapshot.get("sbp_ready_invoice_id") == str(order.payment_invoice_id)
            and order.payment_method == "sbp"):
        return STATUS_IDS["pending_payment"]
    return target


def _routed_stages(order):
    platform = order.checkout_snapshot.get("client_platform")
    if platform in {"ios", "android"}:
        return {STATUS_IDS["main"]}
    if platform == "web":
        # In-app web requests are the Telegram mini app. Site orders are external.
        return {TELEGRAM_NEW_ORDER_STATUS_ID}
    return ROUTED_STAGES


def _changed_fields(fields, current):
    changed = {}
    for field_id, value in fields.items():
        if value is None:
            continue
        existing = current.get(field_id, [])
        key, expected = ("enum_id", value.enum_id) if isinstance(value, AmoValue) else ("value", value)
        if len(existing) != 1 or existing[0].get(key) != expected:
            changed[field_id] = value
    return changed


async def sync_amgroup_lead(db, order):
    from . import crm
    from .company_order_payment import manager_payment_ready
    from .company_order_view import company_view, requires_company_payment_review
    from .fulfillment_payloads import normalize_address_for_cf

    if requires_company_payment_review(order):
        return {"skipped": "company_order_revision"}

    ms_id = order.moysklad_customerorder_id
    if not uses_amgroup(order) or not ms_id:
        return {"skipped": "no_amgroup_order"}
    remote = await get_moysklad_client().get_customer_order(ms_id)
    if (entity_id(remote) != ms_id or remote.get("deleted")
            or remote.get("externalCode") != build_customerorder_external_code(order_id=order.id)):
        raise HTTPException(409, "The amgroup link is on a different MoySklad order")
    lead_id = linked_lead_id(remote)
    if lead_id is None:
        raise HTTPException(503, "Waiting for amgroup to link the MoySklad order")

    # Serialize worker updates to this deal without blocking payments on the order row.
    await lock_amgroup_deal(db, lead_id)
    await db.refresh(order)
    _check_local_link(order, ms_id, lead_id)
    if requires_company_payment_review(order):
        return {"skipped": "company_order_revision"}
    other = await db.scalar(select(Order.id).where(Order.amocrm_lead_id == lead_id, Order.id != order.id).limit(1))
    if other is not None:
        raise HTTPException(409, "The amgroup deal is linked to another app order")

    lead = await crm.amocrm_client.get_lead(lead_id)
    if not lead or lead.get("id") != lead_id or lead.get("is_deleted") or lead.get("pipeline_id") != crm.amocrm_client.PIPELINE_ID:
        raise HTTPException(409, "amgroup linked an invalid deal")
    current = _verified_lead_fields(lead, order, remote)

    fields = {}
    if not order.amocrm_lead_id:
        address = normalize_address_for_cf((order.selected_delivery_payload or {}).get("address"))
        address = address or order.delivery_string or "Не указан"
        fields = crm._checkout_lead_fields(order, address)
        fields.pop(CF["payment_status"], None)
        if invoice_less_checkout(order):
            # amgroup syncs this field back to MoySklad. Keep its dedicated checkout channel.
            fields.pop(CF["sales_channel"], None)
        legacy_fields = build_order_lead_custom_fields(cf=CF, address_str=address, order_number=order.order_code,
            delivery_service=order.selected_delivery_service, payment_method=crm._amocrm_payment_label(order.payment_method),
            delivery_sum=order.delivery_total)
        fields.update({field_id: value for field_id, value in legacy_fields.items() if not current.get(field_id)})
        fields.update({CF["ms_order_id"]: str(ms_id), CF["ms_order_number"]: remote.get("name"),
                       CF["ms_order_url"]: f"https://online.moysklad.ru/app/#customerorder/edit?id={ms_id}"})

    # A paid historical order can still have revised terms. Sync its status,
    # but don't replay the app's original pricing through the widget.
    terms_changed = (company_view(order) or {}).get("payment_revision_pending")
    invoice_id = None if terms_changed else order.moysklad_invoiceout_id
    settlement = None if terms_changed else order_settlement(order)
    if invoice_id:
        fields.update({CF["ms_invoice_id"]: str(invoice_id),
                       CF["ms_invoice_url"]: f"https://online.moysklad.ru/app/#invoiceout/edit?id={invoice_id}"})
    if not terms_changed and manager_payment_ready(order):
        fields.update({CF["cash_due"]: float(order.grand_total), CF["balance_spent"]: 0,
                       CF["checkout_payment_method"]: AmoValue(enum_id=CHECKOUT_PAYMENT_ENUMS["later"]),
                       CF["payment"]: "Оплата позже"})
    if settlement and settlement.get("status") == "confirmed":
        receipt = (order.checkout_snapshot or {}).get("external_payment_reconciliation") or {}
        direct_manager_receipt = (order.is_paid and order.payment_provider == "manager"
                                  and receipt.get("source") == "moysklad_incoming_payment"
                                  and coerce_uuid(receipt.get("moysklad_payment_id"))
                                  and not receipt.get("moysklad_invoice_id") and not settlement.get("invoice_id"))
        if (money(settlement.get("cash_rubles")) != order.grand_total or
                (not direct_manager_receipt and (not invoice_id or coerce_uuid(settlement.get("invoice_id")) != invoice_id))):
            raise HTTPException(409, "The confirmed MoySklad settlement changed")
        fields.update({
            CF["ms_invoice_number"]: settlement.get("invoice_name"),
            CF["cash_due"]: float(order.grand_total),
            CF["balance_spent"]: int(settlement["displayed_spent_rubles"]),
        })
    elif not terms_changed and (balance := direct_balance_checkout(order)) and settlement.get("status") in {
            "reserved", "bank_paid", "ready_for_accounting", "accounted", "review"}:
        fields.update({CF["cash_due"]: float(money(balance["cash_rubles"])),
                       CF["balance_spent"]: settlement["displayed_spent_rubles"]})

    changed = _changed_fields(fields, current)
    if changed:
        # The widget owns the native lead budget. App settlement only publishes exact cash due.
        await crm.amocrm_client.update_lead_order_fields(lead_id, changed)
        lead = await crm.amocrm_client.get_lead(lead_id)
        if not lead or lead.get("id") != lead_id or lead.get("is_deleted") or lead.get("pipeline_id") != crm.amocrm_client.PIPELINE_ID:
            raise HTTPException(409, "The amgroup deal changed during update")
        current = _verified_lead_fields(lead, order, remote)
    backlink = current.get(CF["ms_order_id"], [])
    if not backlink or not backlink[0].get("value"):
        raise HTTPException(503, "Waiting for the amoCRM order ID to be readable")

    previous_status = order.status
    target = _payment_target(order, crm)
    stage = lead.get("status_id")
    allowed = _routed_stages(order) | {STATUS_IDS["pending_payment"], STATUS_IDS["waiting_response"]}
    if target == STATUS_IDS["refund_declined"]:
        allowed |= {STATUS_IDS["check_paid"], STATUS_IDS["canceled"]}
    move_error = None
    if target and target != stage and stage in allowed:
        try:
            await crm.amocrm_client.update_lead_status(lead_id, target)
        except (HTTPException, httpx.RequestError) as exc:
            move_error = exc

    await db.refresh(order, with_for_update=True)
    _check_local_link(order, ms_id, lead_id)
    order.amocrm_lead_id = lead_id
    if (not move_error and target and (stage in allowed or stage == target)
            and _payment_target(order, crm) == target and order.status == previous_status):
        patch = crm._order_state_patch_for_amocrm_status(target)
        patch.pop("is_paid", None)
        for name, value in patch.items():
            setattr(order, name, value)
    await db.commit()

    if move_error:
        raise move_error
    if (target and stage not in allowed and stage != target
            and (stage in AMGROUP_ROUTING_STAGES or stage not in crm.amocrm_client.STATUS_WORDS)):
        raise HTTPException(503, "Waiting for amoCRM to route the deal by sales channel")
    return {"lead_id": lead_id}


def _check_local_link(order, ms_id, lead_id):
    if not uses_amgroup(order) or order.moysklad_customerorder_id != ms_id or order.amocrm_lead_id not in (None, lead_id):
        raise HTTPException(409, "The amgroup document link changed")
