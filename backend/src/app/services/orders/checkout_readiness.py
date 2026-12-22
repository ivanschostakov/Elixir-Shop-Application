"""Customer-visible checkout status, separate from the CRM pipeline stage."""

import uuid

import config
from src.database.models.orders.history import get_order_status_code
from src.integrations.moysklad.app_invoice import direct_balance_checkout, direct_zero_checkout
from src.integrations.moysklad.amgroup import uses_amgroup
from src.integrations.moysklad.settlement_checkout import awaiting_quoted_invoice, order_settlement
from .robot_handoff import confirmed_handoff
from .stock_reservations import has_exported_reservation
from .manager_delivery import accepted as manager_delivery_accepted
from .company_order_payment import manager_payment_ready


def checkout_preparing(order) -> bool:
    snapshot = getattr(order, "checkout_snapshot", None) or {}
    if not config.MOY_SKLAD_ORDER_SYNC_ENABLED or snapshot.get("order_export_version") != 1:
        return False
    if order.is_paid or order.is_canceled or order.is_shipped or get_order_status_code(order) not in {"created", "invoice_sent"}:
        return False
    if manager_delivery_accepted(order) or manager_payment_ready(order):
        return False
    if not order.moysklad_customerorder_id or (not order.amocrm_lead_id and (
            not uses_amgroup(order) or order.payment_method == "later")):
        return True
    if confirmed_handoff(order):
        return False
    direct = direct_zero_checkout(order)
    if direct_balance_checkout(order):
        return (awaiting_quoted_invoice(order) or not has_exported_reservation(order)
                or not order.payment_invoice_id or snapshot.get("sbp_ready_invoice_id") != str(order.payment_invoice_id))
    if direct and not has_exported_reservation(order):
        return True
    if order.payment_method == "later" and snapshot.get("ms_checkout_version") == 2:
        receipt = snapshot.get("manager_handoff") or {}
        if direct and (receipt.get("direct_zero") != snapshot["direct_zero_checkout"]
                       or order.moysklad_invoiceout_id or order.payment_invoice_id):
            return True
        return awaiting_quoted_invoice(order) or not (receipt.get("lead") == str(order.amocrm_lead_id)
                    and receipt.get("order") == str(order.moysklad_customerorder_id)
                    and order.payment_provider == "manager" and order.payment_status == "pending")
    if not order.moysklad_invoiceout_id and not direct:
        return True
    settlement = order_settlement(order)
    if settlement and settlement.get("status") != "confirmed":
        return True
    if order.payment_method == "later":
        return order.payment_provider != "manager" or order.payment_status != "pending"
    return not order.payment_invoice_id or snapshot.get("sbp_ready_invoice_id") != str(order.payment_invoice_id)


def customer_order_status(order):
    return "preparing" if checkout_preparing(order) else get_order_status_code(order)


async def record_created_when_ready(db, order, *, verified_checkout=False):
    from src.app.services.customer_intelligence import record_customer_event_safe
    from .manual_review import identity_review
    if identity_review(order) or order.is_canceled or order.payment_status in {"error", "refunded", "canceled"} or (
        not verified_checkout and checkout_preparing(order)
    ):
        return
    await record_customer_event_safe(
        db, user_id=order.user_id, event_name="order_created",
        event_id=uuid.uuid5(uuid.NAMESPACE_URL, f"elixir-shop:user:{order.user_id}:order:{order.id}:created"),
        entity_type="order", entity_id=order.id,
        properties={"order_code": order.order_code, "grand_total": str(order.grand_total), "currency": order.currency},
        commit=True,
    )
