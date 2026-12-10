"""Order-scoped review cases that are durable without an external service."""
from re import findall
from sqlalchemy import select

from src.app.services.order_review_copy import identity_copy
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


async def flag_identity(db, order, error):
    from src.app.services.admin.alerts import raise_admin_alert

    if not is_open(order):
        return
    order.checkout_snapshot = {**(order.checkout_snapshot or {}), IDENTITY: True}
    order.status = STATUS_LABELS_BY_CODE["waiting_response"][0]
    title, message = identity_copy(error.field, len(error.candidates))
    if error.candidates:
        message += " Карточки МойСклада: " + ", ".join(error.candidates)
    await raise_admin_alert(db, severity="error", source="moysklad", code=IDENTITY,
        title_ru=title, title_en="Review MoySklad customer", message=message,
        fingerprint=f"order:identity-review:{order.id}", entity_type="order", entity_id=order.id,
        path=f"/sales/orders/{order.id}")


def response(order, *, payment=False):
    from .payments import _payment_status_payload

    return {**_payment_status_payload(order), "payment_method": "later", "payment_status": "pending",
            "status_code": "processing" if payment else "waiting_response",
            **({"checkout_progress": "processing", "manager_handoff_confirmed": False} if payment else {}),
            "invoice_id": None, "qr_url": None, "qr_image": None,
            "expires_at": None, "can_retry": False, "amount_rubles": None, "ms_reservation_confirmed": False,
            "awaiting_settlement": False, "manager_review": True,
            "manager_handoff_reason": "payment_reconciliation" if payment else "order_reconciliation"}
