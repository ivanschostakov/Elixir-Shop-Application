from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.models import IntegrationRun, Order, OrderItem, Product, Variant
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_history_bucket, get_order_status_code
from src.database.models.orders.order import customer_order_number
from .checkout_lifecycle import public_issue
from src.database.schemas import OrderItemRead, OrderRead
from .serialization_utils import build_order_item_image_url, get_products_by_id, get_variants_by_id
from .stock_reservations import has_exported_reservation
from .checkout_readiness import customer_order_status
from .company_order_view import VIEW_KEY, company_payment_issue, company_view, requires_company_payment_review
from .company_order_payment import KEY as PAYMENT_REVISION_KEY, manager_payment_ready
from . import manager_delivery, sbp_retries
from .manual_review import WAITING_RECEIPT, identity_review, is_open as reviewable, waiting_receipt_issue
from .robot_handoff import confirmed_handoff
from src.integrations.moysklad.settlement_checkout import awaiting_quoted_invoice


def _serialize_order_item(request: Request, item: OrderItem, *, products_by_id: dict[int, Product], variants_by_id: dict[int, Variant]) -> OrderItemRead:
    variant = variants_by_id.get(item.variant_id)
    product = products_by_id.get(item.product_id)
    if product is None and variant is not None:
        product = variant.product
    return OrderItemRead(
        id=item.id,
        user_id=item.user_id,
        order_id=item.order_id,
        product_id=item.product_id,
        variant_id=item.variant_id,
        product_name=item.product_name,
        product_sku=item.product_sku,
        variant_name=item.variant_name,
        variant_sku=item.variant_sku,
        quantity=item.quantity,
        unit_price=item.unit_price,
        line_total=item.line_total,
        image_url=build_order_item_image_url(request, product=product, variant=variant),
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _serialize_order(request: Request, order: Order, *, products_by_id: dict[int, Product], variants_by_id: dict[int, Variant], run=None) -> OrderRead:
    items = [_serialize_order_item(request, item, products_by_id=products_by_id, variants_by_id=variants_by_id) for item in order.items]
    code = get_order_status_code(order) if run else customer_order_status(order)
    issue = None
    if run and not (order.is_paid or order.is_shipped or order.is_canceled or manager_payment_ready(order)) and get_order_history_bucket(order) == "active":
        issue = public_issue(run, order)
        if run.status in {"queued", "running", "retrying"}:
            code = "processing"
        elif run.status in {"error", "canceled"}:
            code = "checkout_failed"
        elif run.status == "success" and awaiting_quoted_invoice(order) and not confirmed_handoff(order):
            code = "checkout_failed"
    elif run and order.is_canceled and not order.is_paid:
        issue = public_issue(run, order)
        if issue: issue = {**issue, "retrying": False}
    delivered = manager_delivery.receipt(order) if manager_delivery.accepted(order) else {}
    manager_confirmed = True if delivered else None
    if identity_review(order) and reviewable(order):
        delivered = {"reason": "order_reconciliation", "verified": False}
        manager_confirmed = None
    elif not delivered and sbp_retries.tracking(order).get("manager_alerted") and reviewable(order):
        delivered = {"reason": "payment_reconciliation", "verified": False}
        manager_confirmed = False
    if delivered:
        code = get_order_status_code(order)
        if code in {"created", "processing", "checkout_failed"}:
            code = "created" if delivered["verified"] and delivered["reason"] != "payment_reconciliation" else "waiting_response"
        issue = None
    received_issue = waiting_receipt_issue(order)
    company_review = received_issue is not None or requires_company_payment_review(order)
    if company_review:
        code = "waiting_response"
        issue = received_issue or company_payment_issue(order)
    view = company_view(order)
    if view and manager_payment_ready(order) and not company_review:
        view = {**view, "payment_revision_applied": True}
    return OrderRead(
        manager_handoff_reason=delivered.get("reason"),
        manager_handoff_confirmed=manager_confirmed,
        id=order.id,
        order_code=order.order_code,
        order_number=(view or {}).get("order_number") or customer_order_number(order),
        draft_id=order.draft_id,
        user_id=order.user_id,
        delivery_address_id=order.delivery_address_id,
        recipient_id=order.recipient_id,
        status=STATUS_LABELS_BY_CODE[code][0] if delivered or company_review or code in {"processing", "checkout_failed", "canceled"} else "Оформляем заказ" if code == "preparing" else order.status,
        checkout_issue=issue,
        company_order=view,
        items_count=order.items_count,
        total_quantity=order.total_quantity,
        basket_subtotal=order.basket_subtotal,
        delivery_total=order.delivery_total,
        grand_total=order.grand_total,
        currency=order.currency,
        delivery_period_min=order.delivery_period_min,
        delivery_period_max=order.delivery_period_max,
        comment=order.comment,
        delivery_string=(view or {}).get("delivery_address") or order.delivery_string,
        selected_delivery_service=order.selected_delivery_service,
        selected_delivery_payload=order.selected_delivery_payload,
        checkout_snapshot={key: value for key, value in (order.checkout_snapshot or {}).items()
                           if key not in {VIEW_KEY, WAITING_RECEIPT, PAYMENT_REVISION_KEY}},
        ms_reservation_confirmed=delivered["verified"] if delivered else has_exported_reservation(order),
        payment_method="later" if delivered else order.payment_method,
        payment_provider=order.payment_provider,
        payment_status="pending" if delivered else order.payment_status,
        payment_invoice_id=None if delivered else order.payment_invoice_id,
        payment_paid_at=order.payment_paid_at,
        payment_error=order.payment_error,
        amocrm_lead_id=order.amocrm_lead_id,
        delivery_created_at=order.delivery_created_at,
        delivery_provider_ref=order.delivery_provider_ref,
        yandex_request_id=order.yandex_request_id,
        is_active=order.is_active,
        is_paid=bool(order.is_paid and order.payment_status != "refunded"),
        is_canceled=order.is_canceled,
        is_shipped=order.is_shipped,
        status_code=code,
        history_bucket=get_order_history_bucket(order),
        delivery_address=order.delivery_address,
        recipient=order.recipient,
        items=items,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


async def serialize_orders(request: Request, session: AsyncSession, orders: list[Order]) -> list[OrderRead]:
    if not orders:
        return []
    product_ids = {item.product_id for order in orders for item in order.items}
    variant_ids = {item.variant_id for order in orders for item in order.items}
    products_by_id = await get_products_by_id(session, product_ids)
    variants_by_id = await get_variants_by_id(session, variant_ids)
    keys = {prefix + str(o.id) for o in orders for prefix in (
        "app:complete-checkout:", "order:auto:moysklad:", "ms:prepare-robot-invoice:")}
    runs = {run.idempotency_key: run for run in (await session.scalars(
        select(IntegrationRun).where(IntegrationRun.idempotency_key.in_(keys)))).all()}
    result = []
    for order in orders:
        run = runs.get(f"app:complete-checkout:{order.id}") or runs.get(f"order:auto:moysklad:{order.id}")
        prep = runs.get(f"ms:prepare-robot-invoice:{order.id}")
        if (prep and prep.status in {"error", "canceled"} and (not run or run.status == "success")
                and ((order.checkout_snapshot or {}).get("settlement_payment") or {}).get("status") == "awaiting_invoice"):
            run = prep
        result.append(_serialize_order(request, order, products_by_id=products_by_id,
                                       variants_by_id=variants_by_id, run=run))
    return result


async def serialize_order(request: Request, session: AsyncSession, order: Order) -> OrderRead:
    serialized_orders = await serialize_orders(request, session, [order])
    return serialized_orders[0]
