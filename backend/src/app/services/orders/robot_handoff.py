"""Transfer collection, not money: keep the same order, reservation and CRM lead."""
from datetime import datetime, timedelta, timezone
from math import ceil

from fastapi import HTTPException
from sqlalchemy import select

from src.database.models import IntegrationRun
from src.integrations.amocrm.constants import CF, CHECKOUT_PAYMENT_ENUMS, NEW_ORDER_STATUS_IDS, STATUS_IDS
from src.integrations.amocrm.schemas.common import AmoValue
from src.integrations.moysklad.settlement_checkout import money, order_settlement
from . import crm
from .payment_attempt import settlement_pending
from .invoice_preparation import RobotGracePending
from .settlement_payment import verify_manager_handoff

KEY = "robot_manager_handoff"
GRACE = timedelta(seconds=20)
TAG = "Менеджеру: сверить списание МС"


def ticket(order):
    return (getattr(order, "checkout_snapshot", None) or {}).get(KEY) or {}


def _matches(order, receipt):
    from .stock_reservations import has_exported_reservation
    return (order.amocrm_lead_id and order.moysklad_customerorder_id and has_exported_reservation(order)
            and receipt.get("lead") == str(order.amocrm_lead_id)
            and receipt.get("order") == str(order.moysklad_customerorder_id))


def confirmed_handoff(order):
    receipt = ticket(order)
    return bool(receipt.get("state") == "confirmed" and _matches(order, receipt)
                and order.payment_method == "later" and order.payment_provider == "manager"
                and order.payment_status == "pending" and not order.payment_invoice_id
                and not (order.is_paid or order.is_canceled or order.is_shipped))


async def _update_existing_deal(order):
    lead_id = int(order.amocrm_lead_id)
    client = crm.amocrm_client

    async def acknowledged():
        lead = await client.get_lead(lead_id)
        if (not lead or str(lead.get("id")) != str(lead_id) or lead.get("is_deleted")
                or lead.get("status_id") not in NEW_ORDER_STATUS_IDS | {STATUS_IDS["waiting_response"]}):
            raise HTTPException(409, "CRM lead no longer available for manager handoff")
        def values(name):
            return [v for f in lead.get("custom_fields_values") or [] if f["field_id"] == CF[name]
                    for v in f.get("values") or []]
        links = values("ms_order_id")
        if not links:
            raise settlement_pending()
        if [v.get("value") for v in links] != [str(order.moysklad_customerorder_id)]:
            raise HTTPException(409, "CRM lead linked to a different MoySklad order")
        return (any(t.get("name") == TAG for t in (lead.get("_embedded") or {}).get("tags", []))
                and [v.get("enum_id") for v in values("checkout_payment_method")] == [CHECKOUT_PAYMENT_ENUMS["later"]])

    if await acknowledged():
        return
    # Set values on the existing deal. Never create a task, a payment or another deal on retry.
    await client.update_lead_order_fields(lead_id, {
        CF["checkout_payment_method"]: AmoValue(enum_id=CHECKOUT_PAYMENT_ENUMS["later"]),
        CF["payment"]: "Оплата позже",
    }, add_tag=TAG)
    if not await acknowledged():
        raise settlement_pending()


async def route_delayed_invoice(db, order, method, terms, *, resume=False):
    from .automatic_checkout import _approved_terms, _key
    from .payments import lock_checkout_order

    async def lock():
        await lock_checkout_order(db, order, method)
        run = await db.scalar(select(IntegrationRun).where(IntegrationRun.idempotency_key == _key(order.id))
                              .with_for_update().execution_options(populate_existing=True))
        if (not run or run.status != "running" or run.input_json.get("method") != method
                or run.input_json.get("payment_submitted") or not terms or terms != run.input_json.get("terms")
                or terms != _approved_terms(order) or order.payment_provider is not None):
            raise HTTPException(409, "Checkout no longer eligible for manager handoff")
        return run

    state = order_settlement(order) or {}
    if not resume and (state.get("status") != "awaiting_invoice" or money(state["maximum_balance_rubles"]) <= 0):
        raise settlement_pending()
    run = await lock()
    receipt = ticket(order)
    if not receipt:
        now = datetime.now(timezone.utc)
        first = run.input_json.get("robot_wait_since")
        if not first:
            run.input_json = {**run.input_json, "robot_wait_since": now.isoformat()}
            await db.commit()
            raise RobotGracePending(max(1, ceil(GRACE.total_seconds())))
        remaining = (datetime.fromisoformat(first) + GRACE - now).total_seconds()
        if remaining > 0:
            raise RobotGracePending(ceil(remaining))
        # A delay is not proof of ownership: verify the live reserve and order before making the decision.
        invoice = await verify_manager_handoff(db, order, allow_pending=True, read_only=True, robot_review=True)
        if invoice:
            raise settlement_pending()
        await lock()
        receipt = {"state": "sending", "method": method, "lead": str(order.amocrm_lead_id),
                   "order": str(order.moysklad_customerorder_id)}
        if not _matches(order, receipt):
            raise HTTPException(409, "Manager handoff requires an exported order")
        order.checkout_snapshot = {**order.checkout_snapshot, KEY: receipt}
        await db.commit()
    if receipt.get("state") != "sending" or receipt.get("method") != method or not _matches(order, receipt):
        raise HTTPException(409, "Manager handoff identity changed")
    await _update_existing_deal(order)
    await lock()
    if ticket(order) != receipt or not _matches(order, receipt):
        raise HTTPException(409, "Manager handoff changed during confirmation")
    order.checkout_snapshot = {**order.checkout_snapshot, KEY: {**receipt, "state": "confirmed"}}
    order.payment_method, order.payment_provider, order.payment_status = "later", "manager", "pending"
    await db.commit()
