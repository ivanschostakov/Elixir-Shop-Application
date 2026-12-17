"""Order-scoped review cases that are durable without an external service."""
from re import findall
from sqlalchemy import select

from src.app.services.order_review_copy import identity_copy, rubles
from src.database.models import AdminAlert
from src.database.models.orders.history import STATUS_LABELS_BY_CODE
from src.integrations.moysklad.identity import CounterpartyReviewRequired
from src.normalize import coerce_uuid

IDENTITY = "counterparty_order_review"
PAYMENT = "handoff_failed_sbp"
WAITING_RECEIPT = "manager_payment_waiting_qr_close"


def identity_review(order):
    return (order.checkout_snapshot or {}).get(IDENTITY) is True


def is_open(order):
    return not (order.is_paid or order.is_canceled or order.is_shipped
                or order.payment_status in {"paid", "refunded", "canceled"})


def waiting_receipt_issue(order):
    held = (getattr(order, "checkout_snapshot", None) or {}).get(WAITING_RECEIPT)
    if (held and not order.is_paid and not order.is_canceled
            and order.payment_status in {"created", "pending", "error", "hold", "partial"}
            and order.payment_invoice_id and held.get("bank_invoice") == str(order.payment_invoice_id)):
        return {"code": WAITING_RECEIPT,
                "message": "Оплата через менеджера найдена. Проверяем старый QR. Повторно платить не нужно.",
                "retrying": False, "retry_until": None}
    return None


async def unresolved_identity(db, user):
    # Reuse evidence from login/registration. A new customer has no such alert.
    if user.moysklad_counterparty_id is not None:
        return
    message = await db.scalar(select(AdminAlert.message).where(
        AdminAlert.fingerprint == f"moysklad:identity:customer:{user.id}",
        AdminAlert.resolved_at.is_(None),
    ))
    if message:
        candidates = [str(cid) for raw in findall(r"[0-9a-fA-F-]{36}", message) if (cid := coerce_uuid(raw))]
        raise CounterpartyReviewRequired("данным профиля", [{"id": cid} for cid in candidates])


async def flag_identity(db, order, error, *, mobile_welcome=False):
    from src.app.services.admin.alerts import raise_admin_alert

    if not is_open(order):
        return
    order.checkout_snapshot = {**(order.checkout_snapshot or {}), IDENTITY: True}
    order.status = STATUS_LABELS_BY_CODE["waiting_response"][0]
    title, message = identity_copy(error.field, len(error.candidates))
    if mobile_welcome and order.currency == "RUB":
        from src.app.services.benefits import app_welcome

        credit, available = await app_welcome.wallet(db, order.user_id)
        maximum = app_welcome.discount(available, order.basket_subtotal)
        if credit and maximum > 0:
            expires = credit.expires_at.astimezone(app_welcome.MOSCOW)
            message += (
                f" При оформлении действовала приветственная скидка до {rubles(maximum)}"
                f" со сроком до {expires:%d.%m.%Y %H:%M} МСК. "
                "Перед выставлением счёта проверьте её остаток и пересчитайте сумму заказа."
            )
    if error.candidates:
        message += " Карточки МойСклада: " + ", ".join(error.candidates)
    await raise_admin_alert(db, severity="error", source="moysklad", code=IDENTITY,
        title_ru=title, title_en="Review MoySklad customer", message=message,
        fingerprint=f"order:identity-review:{order.id}", entity_type="order", entity_id=order.id,
        path=f"/sales/orders/{order.id}")


async def finish_expired_identity_review(db, order):
    snapshot = order.checkout_snapshot or {}
    hold = snapshot.get("stock_reservation") or {}
    if (not identity_review(order) or not order.is_canceled or order.is_paid or order.is_shipped
            or order.payment_status != "canceled" or order.payment_paid_at
            or order.payment_provider == "intellectmoney" or order.payment_invoice_id
            or order.moysklad_customerorder_id or order.moysklad_invoiceout_id or order.amocrm_lead_id
            or hold.get("status") != "released" or hold.get("remote_export_attempted")):
        return False

    from src.app.services.admin.alerts import resolve_admin_alert

    await resolve_admin_alert(db, fingerprint=f"order:identity-review:{order.id}")
    order.checkout_snapshot = {key: value for key, value in snapshot.items() if key != IDENTITY}
    order.status = STATUS_LABELS_BY_CODE["canceled"][0]
    return True


def response(order, *, payment=False):
    from .payments import _payment_status_payload

    return {**_payment_status_payload(order), "payment_method": "later", "payment_status": "pending",
            "status_code": "processing" if payment else "waiting_response",
            **({"checkout_progress": "processing", "manager_handoff_confirmed": False} if payment else {}),
            "invoice_id": None, "qr_url": None, "qr_image": None,
            "expires_at": None, "can_retry": False, "amount_rubles": None, "ms_reservation_confirmed": False,
            "awaiting_settlement": False, "manager_review": True,
            "manager_handoff_reason": "payment_reconciliation" if payment else "order_reconciliation"}
