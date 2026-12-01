"""App-only balance reservations for invoice-less IntellectMoney checkout."""

from datetime import datetime, timezone

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select

from src.database.models import Order, OrderBenefitApplication
from src.database.models.orders.history import STATUS_LABELS_BY_CODE
from src.integrations.moysklad.app_invoice import direct_balance_checkout, owned_channel, zero_position_terms
from src.integrations.moysklad.client import get_moysklad_client
from src.integrations.moysklad.settlement_checkout import SOURCE_KIND, display_spent_rubles, entity_id, money
from src.normalize import coerce_uuid

from .payment_rejection import PaymentRejected
from .zero_checkout import verify_invoice_less_order

ACTIVE_RESERVATIONS = ("sbp_reserved", "sbp_paid", "sbp_review")


async def _application(db, order, terms):
    app = await db.scalar(select(OrderBenefitApplication).where(
        OrderBenefitApplication.order_id == order.id, OrderBenefitApplication.source_kind == SOURCE_KIND,
    ).with_for_update())
    if (not app or app.source_external_id != terms["buyer_id"] or app.external_reference
            or money(app.discount_amount) != money(terms["spend_rubles"])
            or money(app.benefit_units) != display_spent_rubles(terms["spend_rubles"])):
        raise PaymentRejected("balance_reservation_mismatch", "Списание бонусов по заказу требует сверки.")
    return app


def _save_state(order, status, **values):
    snapshot = order.checkout_snapshot
    order.checkout_snapshot = {**snapshot, "settlement_payment": {
        **snapshot["settlement_payment"], "status": status, **values,
    }}


async def verify_balance_order(db, order, *, reserved=False):
    terms = direct_balance_checkout(order)
    await verify_invoice_less_order(db, order)
    if reserved:
        app = await _application(db, order, terms)
        if app.status != "sbp_reserved" or app.calculation_snapshot.get("sbp_terms") != terms:
            raise PaymentRejected("balance_reservation_mismatch", "Резерв бонусов по заказу требует сверки.")
        return
    await _verify_available_balance(terms)


async def _verify_available_balance(terms):
    from src.app.services.benefits.moysklad_bonus import get_moysklad_settlement_wallet
    from .payment_attempt import settlement_pending

    try:
        wallet = await get_moysklad_settlement_wallet(coerce_uuid(terms["buyer_id"]))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise settlement_pending(rate_limit=exc.response) from exc
        raise HTTPException(503, "Не удалось проверить баланс МойСклада.") from exc
    except httpx.RequestError as exc:
        raise HTTPException(503, "Не удалось проверить баланс МойСклада.") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise PaymentRejected("balance_identity_changed", "Карточка баланса МойСклада требует сверки.") from exc
    if (not wallet.is_loaded or not wallet.is_settlement or str(wallet.counterparty_id) != terms["buyer_id"]
            or money(wallet.balance_rubles) < money(terms["spend_rubles"])):
        raise PaymentRejected("balance_changed", "Баланс изменился. Проверьте сумму и оформите заказ заново.")


async def reserve_balance(db, order):
    """Caller holds the buyer advisory lock and the order row lock until commit."""
    from .settlement_payment import ensure_no_pending_balance_order

    terms = direct_balance_checkout(order)
    buyer = coerce_uuid(terms["buyer_id"])
    # Share the transaction lock with workers exporting older app orders.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"balance-export:{buyer}", 0))))
    app = await _application(db, order, terms)
    await require_unreserved_balance(db, buyer, exclude_order_id=order.id)
    other_orders = await ensure_no_pending_balance_order(db, counterparty_id=buyer, exclude_order_id=order.id)
    if other_orders:
        raise PaymentRejected("balance_reserved", "Баланс уже используется в другом заказе приложения.")
    if app.status != "pending" or order.checkout_snapshot["settlement_payment"]["status"] != "awaiting_invoice":
        raise PaymentRejected("balance_reservation_mismatch", "Резерв бонусов по заказу требует сверки.")
    app.status = "sbp_reserved"
    app.calculation_snapshot = {**app.calculation_snapshot, "sbp_terms": terms,
                                "verified_customerorder_id": str(order.moysklad_customerorder_id)}
    _save_state(order, "reserved", cash_rubles=terms["cash_rubles"], balance_rubles=terms["spend_rubles"],
                displayed_spent_rubles=display_spent_rubles(terms["spend_rubles"]))


async def require_unreserved_balance(db, counterparty_id, *, exclude_order_id=None):
    query = select(OrderBenefitApplication, Order).join(Order, Order.id == OrderBenefitApplication.order_id).where(
        OrderBenefitApplication.source_kind == SOURCE_KIND,
        OrderBenefitApplication.source_external_id == str(counterparty_id),
        OrderBenefitApplication.status.in_(ACTIVE_RESERVATIONS),
    ).with_for_update(of=OrderBenefitApplication)
    if exclude_order_id is not None:
        query = query.where(OrderBenefitApplication.order_id != exclude_order_id)
    for application, order in (await db.execute(query)).all():
        if application.status == "sbp_paid" and await _accounting_visible(order, application):
            application.status = "applied"
            application.applied_at = datetime.now(timezone.utc)
            application.external_reference = str(order.moysklad_customerorder_id)
            continue
        raise PaymentRejected("balance_reserved", f"Баланс уже используется в заказе {order.order_code}.")


async def record_bank_result(db, order, *, bank_status):
    terms = direct_balance_checkout(order)
    if not terms or bank_status not in {"paid", "canceled", "refunded"} or not order.payment_invoice_id:
        return
    app = await db.scalar(select(OrderBenefitApplication).where(
        OrderBenefitApplication.order_id == order.id, OrderBenefitApplication.source_kind == SOURCE_KIND,
    ).with_for_update())
    if not app or app.calculation_snapshot.get("sbp_terms") != terms:
        raise PaymentRejected("balance_reservation_mismatch", "Банковский платёж требует сверки резерва.")
    if bank_status == "paid" and app.status == "sbp_reserved":
        app.status = "sbp_paid"
        _save_state(order, "bank_paid")
    elif bank_status == "canceled" and app.status == "sbp_reserved":
        app.status = "sbp_released"
        _save_state(order, "released")
    elif ((bank_status == "paid" and app.status == "sbp_released")
          or (bank_status == "refunded" and app.status in {"sbp_reserved", "sbp_paid", "applied"})):
        app.status = "sbp_review"
        _save_state(order, "review")
    else:
        return
    app.calculation_snapshot = {**app.calculation_snapshot, "bank_invoice_id": str(order.payment_invoice_id)}


def _matching_accounting_order(order, remote, terms):
    identity = order.checkout_snapshot.get("moysklad_document_identity") or {}
    org = coerce_uuid(identity.get("organization_id"))
    return (bool(remote) and bool(org) and entity_id(remote) == order.moysklad_customerorder_id
            and entity_id(remote.get("agent")) == coerce_uuid(terms["buyer_id"])
            and entity_id(remote.get("organization")) == org and entity_id(remote.get("salesChannel")) == owned_channel(order)
            and remote.get("applicable") is True and not remote.get("deleted") and not remote.get("invoicesOut")
            and (remote.get("state") or {}).get("stateType") != "Unsuccessful"
            and money(remote.get("sum")) == money(terms["gross_rubles"]) * 100)


async def _accounting_visible(order, app):
    terms = direct_balance_checkout(order)
    if (not terms or app.calculation_snapshot.get("bank_invoice_id") != str(order.payment_invoice_id)
            or app.calculation_snapshot.get("sbp_terms") != terms or not order.is_paid
            or order.checkout_snapshot["settlement_payment"]["status"] != "ready_for_accounting"):
        return False
    remote = await get_moysklad_client().get_customer_order(order.moysklad_customerorder_id)
    return _matching_accounting_order(order, remote, terms) and _accounting_totals_posted(remote, terms)


def _accounting_totals_posted(remote, terms):
    return (money(remote.get("shippedSum", 0)) == money(terms["gross_rubles"]) * 100
            and money(remote.get("payedSum", 0)) == money(terms["cash_rubles"]) * 100)


async def authorize_accounting(db, order):
    """The bank paid the cash portion. Keep the local hold until linked documents reflect it."""
    terms = direct_balance_checkout(order)
    settlement = order.checkout_snapshot["settlement_payment"]
    if settlement["status"] == "ready_for_accounting":
        return True
    if settlement["status"] != "bank_paid":
        return False
    app = await _application(db, order, terms)
    try:
        remote = await get_moysklad_client().get_customer_order(order.moysklad_customerorder_id, expand=True)
        if (app.status != "sbp_paid" or app.calculation_snapshot.get("bank_invoice_id") != str(order.payment_invoice_id)
                or not _matching_accounting_order(order, remote, terms)
                or zero_position_terms(remote["positions"]["rows"]) != order.checkout_snapshot.get("ms_zero_position_terms")):
            raise PaymentRejected("balance_order_changed", "Условия оплаченного заказа требуют сверки.")
        if not _accounting_totals_posted(remote, terms):
            await _verify_available_balance(terms)
    except (PaymentRejected, ValueError, KeyError, TypeError):
        app.status = "sbp_review"
        _save_state(order, "review")
        if not (order.is_canceled or order.is_shipped):
            order.status = STATUS_LABELS_BY_CODE["waiting_response"][0]
        return False
    _save_state(order, "ready_for_accounting")
    return True
