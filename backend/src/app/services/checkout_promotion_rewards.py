"""Turn a frozen promotion promise into one credit after payment and shipment."""
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert

import config
from src.database.models import AdminAlert, CheckoutPromotionUse, LoyaltyBonusCredit, Order, User

KIND = "checkout_promotion_bonus"


def returned(order):
    view = (order.checkout_snapshot or {}).get("confirmed_company_order") or {}
    fulfillment = view.get("fulfillment") or {}
    return (order.is_canceled or order.payment_status in {"refunded", "canceled"}
            or (fulfillment.get("returns_count") or 0) > 0
            or Decimal(str(fulfillment.get("refunded_rubles") or 0)) > 0)


def ready(order):
    view = (order.checkout_snapshot or {}).get("confirmed_company_order") or {}
    return (order.is_paid and order.is_shipped and order.payment_status == "paid" and not returned(order)
            and not view.get("payment_revision_pending") and bool(order.moysklad_customerorder_id))


async def prepare_promotion_reward_credits(db, *, limit=100):
    if not config.LOYALTY_USE_SETTLEMENT_BALANCE or not config.MOY_SKLAD_BONUS_PAYMENT_TEMPLATE_ID:
        return 0
    uses = CheckoutPromotionUse
    credits = LoyaltyBonusCredit
    key = func.concat("promotion:", uses.promotion_id, ":order:", uses.order_id)
    applied = select(credits.id).where(credits.idempotency_key == key).exists()
    view = Order.checkout_snapshot["confirmed_company_order"]
    fulfillment = view["fulfillment"]
    pending = (await db.execute(select(uses, Order).join(Order, Order.id == uses.order_id).join(User, User.id == Order.user_id)
        .where(uses.bonus_rubles > 0, ~applied, Order.is_paid.is_(True), Order.is_shipped.is_(True),
               Order.is_canceled.is_(False), Order.payment_status == "paid", Order.moysklad_customerorder_id.is_not(None),
               uses.buyer_key == func.concat("ms:", User.moysklad_counterparty_id),
               func.coalesce(fulfillment["returns_count"].as_integer(), 0) == 0,
               func.coalesce(view["payment_revision_pending"].as_boolean(), False).is_(False))
        .order_by(uses.order_id, uses.promotion_id).limit(limit))).all()
    now = datetime.now(timezone.utc)
    count = 0
    for use, order in pending:
        if not ready(order):
            continue
        result = await db.execute(insert(credits).values(user_id=order.user_id, order_id=order.id, source_kind=KIND,
            idempotency_key=f"promotion:{use.promotion_id}:order:{order.id}", points=use.bonus_rubles,
            status="pending", earned_at=now, available_at=now).on_conflict_do_nothing(index_elements=[credits.idempotency_key]))
        count += result.rowcount
    from src.app.services.admin.alerts import raise_admin_alert
    alert_key = func.concat("promotion-bonus-return:", credits.id)
    has_alert = select(AdminAlert.id).where(AdminAlert.fingerprint == alert_key).exists()
    returns = (await db.execute(select(credits, Order).join(Order, Order.id == credits.order_id).where(
        credits.source_kind == KIND, credits.status == "applied", ~has_alert,
        or_(Order.is_canceled.is_(True), Order.payment_status.in_(["refunded", "canceled"]),
            fulfillment["returns_count"].as_integer() > 0)).order_by(credits.id).limit(limit))).all()
    for credit, order in returns:
        await raise_admin_alert(db, severity="warning", source="moysklad", code="promotion_bonus_return",
            title_ru="Сверить бонусные рубли после возврата", title_en="Review promotion credit after return",
            message=f"В заказе {order.order_code} есть возврат. По акции ранее начислено {credit.points} бонусных ₽. Проверьте, какую сумму нужно скорректировать в МойСкладе; автоматически бонусы не списаны.",
            fingerprint=f"promotion-bonus-return:{credit.id}", entity_type="order", entity_id=order.id,
            path=f"/sales/orders/{order.id}")
    await db.commit()
    return count
