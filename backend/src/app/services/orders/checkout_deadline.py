"""Irreversible choice between an on-time bank QR and delivery to a manager."""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.database.crud import get_order_by_id
from src.database.models import IntegrationRun


CLOCK = "sbp_deadline_v1"
WATCH = "watch_sbp_checkout_deadline"
QR_WAIT_LIMIT = timedelta(seconds=150)
QR_PUBLICATION_WINDOW = timedelta(seconds=60)


class DeadlineExpired(HTTPException):
    def __init__(self):
        super().__init__(409, {"code": "checkout_deadline", "message": "Checkout is being routed for manager review"})


def now():
    return datetime.now(timezone.utc)


def freeze(start):
    start = start.astimezone(timezone.utc)
    return {"started_at": start.isoformat(), "deadline_at": (start + QR_WAIT_LIMIT).isoformat()}


def elapsed(data):
    return CLOCK in data and now() >= datetime.fromisoformat(data[CLOCK]["deadline_at"])


def require_open(order):
    if elapsed(getattr(order, "checkout_snapshot", None) or {}):
        raise DeadlineExpired()


def ready(intent, invoice_id):
    time = intent.get("qr_ready_at")
    return bool(time and invoice_id and intent.get("ready_invoice_id") == invoice_id
                and intent.get("submitted_invoice_id") == invoice_id and
                datetime.fromisoformat(time) < datetime.fromisoformat(intent[CLOCK]["deadline_at"]))


def manager_due(intent, order):
    from .sbp_retries import tracking

    history = tracking(order).get("history", [])
    initial_invoice_id = history[0]["invoice_id"] if history else order.payment_invoice_id
    return bool(CLOCK in intent and (intent.get("deadline_manager") or
                (elapsed(intent) and not ready(intent, initial_invoice_id))))


def pinned_qr(run, order):
    if (not run or run.status != "running" or CLOCK not in run.input_json or run.input_json.get("deadline_manager")
            or order.is_paid or order.is_canceled or order.is_shipped or order.payment_method != "sbp"
            or order.payment_provider != "intellectmoney" or order.payment_status not in {"pending", "created"}
            or not ready(run.input_json, order.payment_invoice_id)):
        return None
    fields = run.input_json.get("ready_qr") or {}
    # This is a short publication bridge, not a replacement for subsequent bank polling.
    if now() >= datetime.fromisoformat(run.input_json["qr_ready_at"]) + QR_PUBLICATION_WINDOW:
        return None
    if fields.get("expires_at") and now() >= datetime.fromisoformat(fields["expires_at"]).astimezone(timezone.utc):
        return None
    return fields if fields.get("qr_url") or fields.get("qr_image") else None


async def intent_row(db, order_id):
    return await db.scalar(select(IntegrationRun).where(
        IntegrationRun.idempotency_key == f"app:complete-checkout:{order_id}"
    ).with_for_update().execution_options(populate_existing=True))


async def stage_watch(db, order_id, clock):
    await db.execute(insert(IntegrationRun).values(
        provider="app", operation=WATCH, target_type="order", target_id=str(order_id),
        idempotency_key=f"app:sbp-deadline:{order_id}", input_json={}, status="queued",
        next_attempt_at=datetime.fromisoformat(clock["deadline_at"]),
    ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))


async def manager_owns_documents(db, order):
    snapshot = order.checkout_snapshot or {}
    from . import manual_review, sbp_retries
    if snapshot.get("manager_delivery") or manual_review.identity_review(order) or sbp_retries.tracking(order).get("handoff"):
        return True
    expired = elapsed(snapshot)
    if not expired and not snapshot.get("manager_order_handoff"):
        return False
    intent = await db.scalar(select(IntegrationRun.input_json).where(
        IntegrationRun.idempotency_key == f"app:complete-checkout:{order.id}"))
    return (bool(intent and intent.get("method") == "later" and snapshot.get("manager_order_handoff"))
            or (expired and (not intent or manager_due(intent, order))))


async def record_ready(db, order, receipt):
    """Pin a verified, bound QR before publication. Caller commits; never own callbacks."""
    snapshot = getattr(order, "checkout_snapshot", None) or {}
    if CLOCK not in snapshot or receipt.get("is_paid"):
        return
    invoice = receipt.get("invoice_id")
    if (not invoice or not (receipt.get("qr_url") or receipt.get("qr_image"))
            or order.is_paid or order.is_shipped or order.is_canceled or order.payment_provider != "intellectmoney"
            or order.payment_method != "sbp" or order.payment_status not in {"pending", "created"}
            or receipt.get("payment_status") not in {None, "created", "pending"}):
        raise HTTPException(503, "Waiting for a verified payment QR")
    run = await intent_row(db, order.id)
    if (not run or run.input_json.get(CLOCK) != snapshot[CLOCK] or
            not run.input_json.get("payment_submitted") or run.input_json.get("submitted_invoice_id") != invoice
            or order.payment_invoice_id != invoice):
        raise HTTPException(409, "Checkout receipt does not match the submitted invoice")
    if run.input_json.get("deadline_manager"):
        raise DeadlineExpired()
    if ready(run.input_json, invoice):
        return
    received = now()
    if received >= datetime.fromisoformat(snapshot[CLOCK]["deadline_at"]):
        raise DeadlineExpired()
    fields = {k: receipt[k] for k in ("qr_url", "qr_image", "expires_at", "payment_step") if isinstance(receipt.get(k), str)}
    run.input_json = {**run.input_json, "qr_ready_at": received.isoformat(),
                      "ready_invoice_id": invoice, "ready_qr": fields}


async def deliver(db, order, *, original_method, reconcile_payment=False):
    from . import manager_delivery

    await manager_delivery.ensure_delivery(db, order, original_method=original_method,
                                          reconcile_payment=reconcile_payment)
    order = await get_order_by_id(db, order.id)
    if order.is_paid or order.payment_status == "paid":
        return {"order_id": order.id, "paid": True}
    if not manager_delivery.accepted(order):
        raise HTTPException(503, "Manager delivery is awaiting acknowledgement")
    return {"order_id": order.id, "manager_review": True}


async def route_due(db, order_id):
    """Do not acquire the worker's settlement lock or wait for an export/QR retry."""
    from .company_order_payment import revision

    run = await intent_row(db, order_id)
    if not run or CLOCK not in run.input_json:
        return {"skipped": "legacy_intent"}
    order = await get_order_by_id(db, order_id)
    if not order or order.is_paid or order.is_shipped or order.is_canceled or order.payment_status in {"paid", "refunded", "canceled"}:
        return {"skipped": "closed"}
    if revision(order):
        return {"skipped": "company_payment_revised"}
    from .manual_review import identity_review
    if identity_review(order):
        return {"skipped": "identity_review"}
    if not manager_due(run.input_json, order):
        if ready(run.input_json, run.input_json.get("submitted_invoice_id")):
            return {"skipped": "on_time_qr"}
        raise HTTPException(503, "Checkout deadline has not arrived")
    from .robot_handoff import confirmed_handoff
    if confirmed_handoff(order):
        return {"skipped": "manager_already_confirmed"}
    reconcile = bool(run.input_json.get("payment_submitted") or order.payment_invoice_id
                     or order.payment_provider == "intellectmoney")
    run.input_json = {**run.input_json, "deadline_manager": True}
    if reconcile:
        from .sbp_retries import record_manager_review
        from .payments import _lock_payment_state
        # Persist the review even if the CRM is down. Lock the order before changing its snapshot.
        await db.commit()
        await _lock_payment_state(db, order)
        from .manual_review import is_open
        if not is_open(order):
            return {"skipped": "closed"}
        if revision(order):
            return {"skipped": "company_payment_revised"}
        await record_manager_review(db, order)
    await db.commit()  # Persist the fence before CRM I/O; release the intent-row lock.
    return await deliver(db, order, original_method="sbp", reconcile_payment=reconcile)
