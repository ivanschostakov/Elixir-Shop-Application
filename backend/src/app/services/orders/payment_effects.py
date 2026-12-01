from hashlib import sha256
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from src.database.models import IntegrationRun
from src.integrations.moysklad.app_invoice import direct_balance_checkout, invoice_less_checkout
from src.integrations.moysklad.amgroup import uses_amgroup

async def queue_payment_effects(db, order):
    if order.payment_status not in {"paid", "refunded", "canceled", "error", "hold", "partial"}:
        return None
    key = "payment-effects:" + sha256(f"{order.id}:{order.payment_invoice_id}:{order.payment_status}".encode()).hexdigest()
    if uses_amgroup(order) and (order.payment_status != "paid" or not direct_balance_checkout(order)):
        from .amgroup_checkout import queue_amgroup_sync
        await queue_amgroup_sync(db, order, key)
    await db.execute(insert(IntegrationRun).values(provider="app", operation="payment_effects",
        target_type="order", target_id=str(order.id), status="queued", attempts=0, max_attempts=12,
        next_attempt_at=datetime.now(timezone.utc), idempotency_key=key,
        input_json={"invoice_id": order.payment_invoice_id, "payment_status": order.payment_status}, counters_json={}
    ).on_conflict_do_nothing())
    return (await db.execute(select(IntegrationRun.id).where(IntegrationRun.idempotency_key == key))).scalar_one()

async def try_payment_effects(run_id):
    if run_id is None: return
    from src.app.services.admin.jobs import execute_integration_run
    try:
        await execute_integration_run(run_id)
    except Exception:
        # The committed run is recovered by the existing durable job worker.
        import logging
        logging.getLogger(__name__).exception("Payment effects deferred run_id=%s", run_id)

async def apply_payment_effects(db, order, expected):
    from src.database.models import Order
    await db.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await db.refresh(order)
    if order.payment_invoice_id != expected.get("invoice_id") or order.payment_status != expected.get("payment_status"):
        return {"skipped": "superseded"}
    from .crm import _move_lead_to_payment_result_status, _order_state_patch_for_amocrm_status, _payment_status_to_amocrm_status_id
    from src.integrations.moysklad.order_sync import sync_moysklad_customerorder_state, sync_moysklad_invoiceout_state, MOY_SKLAD_STATE_INVOICE_PAID, MOY_SKLAD_INVOICEOUT_STATE_PAID
    if not uses_amgroup(order):
        await _move_lead_to_payment_result_status(db, order, payment_status=order.payment_status)
    await db.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    await db.refresh(order)
    if order.payment_status != expected.get("payment_status") or order.payment_invoice_id != expected.get("invoice_id"):
        return {"skipped": "superseded"}
    if order.payment_status == "paid":
        direct = invoice_less_checkout(order)
        if direct and order.moysklad_invoiceout_id:
            raise ValueError("Unexpected invoice on paid direct SBP order; reconciliation required")
        balance = direct_balance_checkout(order)
        if balance:
            from .amgroup_checkout import queue_amgroup_sync
            from .balance_checkout import authorize_accounting

            if not await authorize_accounting(db, order):
                await queue_amgroup_sync(db, order, f"balance-review:{order.payment_invoice_id}")
                await db.commit()
                raise ValueError("Paid IntellectMoney order has a bonus reservation requiring reconciliation")

        await sync_moysklad_customerorder_state(order, state_name=MOY_SKLAD_STATE_INVOICE_PAID, strict=True)
        if balance:
            from src.database.models.orders.history import get_order_status_code

            if (order.is_active and not (order.is_canceled or order.is_shipped or order.delivery_created_at)
                    and get_order_status_code(order) not in {"canceled", "packaged", "sent", "delivered", "completed"}):
                patch = _order_state_patch_for_amocrm_status(_payment_status_to_amocrm_status_id("paid"))
                order.status = patch["status"]
            await queue_amgroup_sync(db, order, f"balance-accounting:{order.payment_invoice_id}")
        if not direct:
            await sync_moysklad_invoiceout_state(order, state_name=MOY_SKLAD_INVOICEOUT_STATE_PAID, strict=True)
    await db.commit()
    return {"order_id": order.id, "payment_status": order.payment_status}
