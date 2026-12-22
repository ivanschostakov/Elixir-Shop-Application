"""Replace a definitively closed SBP invoice without replacing the order."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import logging
import re
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from src.database.crud import get_order_by_id
from src.app.services.order_review_copy import sbp_copy
from src.database.models import AdminAlert, IntegrationRun
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_status_code
from src.integrations.intellectmoney import IntellectMoneyError
from src.integrations.moysklad.app_invoice import direct_balance_checkout
from src.integrations.moysklad.settlement_checkout import entity_id, order_settlement
from src.normalize import optional_str

from .payment_attempt import PaymentDocuments, settlement_pending
from .settlement_payment import settlement_lock
from .stock_reservations import has_exported_reservation
from .payment_rejection import PaymentRejected
from . import checkout_deadline, manual_review


KEY = "sbp_retries"
REFERENCE_KEY = "intellectmoney_order_reference"
HANDOFF = manual_review.PAYMENT
MAX_RETRIES = 5
MAX_PROVIDER_ORDER_ID_LENGTH = 50
INVOICE_LIFETIME = timedelta(minutes=8)
MINIMUM_PAYMENT_WINDOW = timedelta(minutes=2)
CLOSE_CONFIRM_WINDOW = timedelta(seconds=45)
LEGACY_REVIEW_WINDOW = timedelta(minutes=30)
MOSCOW = ZoneInfo("Europe/Moscow")
RETRY_REFERENCE = re.compile(r"(EP-[A-Z2-9]{8})-SBP-[1-5]")
log = logging.getLogger(__name__)


def tracking(order):
    return (getattr(order, "checkout_snapshot", None) or {}).get(KEY) or {}


def supports_retries(order):
    return "attempt" in tracking(order)


def _update(order, **changes):
    order.checkout_snapshot = {**(order.checkout_snapshot or {}), KEY: {**tracking(order), **changes}}


def _saved_provider_reference(order):
    snapshot = getattr(order, "checkout_snapshot", None) or {}
    return tracking(order).get("reference") or snapshot.get(REFERENCE_KEY)


def provider_reference(order):
    return _saved_provider_reference(order) or order.order_number


def matches_provider_reference(order, reference, *, allow_legacy_numeric=True):
    if saved := _saved_provider_reference(order):
        return str(reference) == saved
    return str(reference) == str(order.order_number) or (
        allow_legacy_numeric and str(reference) == str(order.id)
    )


async def moysklad_order_number(order):
    """Read the linked customer order's number before claiming an invoice."""
    number = optional_str(getattr(order, "moysklad_customerorder_number", None))
    if not number:
        order_id = order.moysklad_customerorder_id
        if not order_id:
            raise settlement_pending()
        try:
            remote = await PaymentDocuments().order(order_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                raise settlement_pending(rate_limit=exc.response) from exc
            raise
        if entity_id(remote) == order_id and not remote.get("deleted"):
            number = optional_str(remote.get("name"))
    if not number:
        raise settlement_pending()
    if len(number) > MAX_PROVIDER_ORDER_ID_LENGTH:
        raise PaymentRejected("provider_order_number_invalid", "Номер заказа МойСклада слишком длинный для оплаты.")
    return number


def checkout_code(reference):
    match = RETRY_REFERENCE.fullmatch(reference)
    return match[1] if match else reference


def archived_event(order, invoice_id, reference):
    return any(row["invoice_id"] == invoice_id and row["reference"] == reference
               for row in tracking(order).get("history", []))


def _time(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def _hold_end(order):
    hold = (order.checkout_snapshot or {}).get("stock_reservation") or {}
    return _time(hold.get("expires_at"))


def _invoice_end(hold_end):
    return min(hold_end, datetime.now(timezone.utc) + INVOICE_LIFETIME).replace(microsecond=0)


def expire_date(deadline):
    return deadline.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M:%S")


def _closed(order):
    return (order.is_paid or order.is_canceled or order.is_shipped
            or order.payment_status in {"paid", "refunded", "canceled"})


async def _queue_handoff(db, order, *, deadline=None, document_conflict=False, reason=None, expiring_invoice=None):
    if _closed(order):
        return
    job = "reserve_deadline" if deadline else "payment_failed"
    if expiring_invoice is not None:
        job = f"bank_expiry:{expiring_invoice}"
    await db.execute(insert(IntegrationRun).values(
        provider="app", operation=HANDOFF, target_type="order", target_id=str(order.id),
        idempotency_key=f"app:sbp-retry-handoff:{order.id}:{job}",
        input_json={"expiring_invoice": expiring_invoice} if expiring_invoice is not None else {},
        status="queued", max_attempts=24, next_attempt_at=deadline or datetime.now(timezone.utc),
    ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))
    if deadline is None:
        await record_manager_review(db, order, document_conflict=document_conflict, reason=reason)


async def record_manager_review(db, order, *, document_conflict=False, reason=None, actual=None):
    if document_conflict:
        _update(order, document_conflict=True)
    state = tracking(order)
    reason = "document" if state.get("document_conflict") else reason or "unknown"
    attempts = [str(row["invoice_id"]) for row in state.get("history", [])]
    title, message = sbp_copy(reason, order.payment_invoice_id, attempts, expected=order.grand_total, actual=actual)
    fingerprint = f"sbp-retry-handoff:{order.id}"
    if state.get("manager_alerted"):
        if reason != "unknown":
            await db.execute(update(AdminAlert).where(
                AdminAlert.fingerprint == fingerprint, AdminAlert.resolved_at.is_(None),
                AdminAlert.title_ru.in_(("Оплата СБП требует сверки", sbp_copy("unknown")[0])),
            ).values(title_ru=title, message=message))
        return
    await db.execute(insert(AdminAlert).values(
        severity="error", source="intellectmoney", code=HANDOFF,
        title_ru=title, title_en="SBP payment needs review", message=message,
        fingerprint=fingerprint, entity_type="order", entity_id=str(order.id),
        path=f"/sales/orders/{order.id}",
    ).on_conflict_do_nothing(index_elements=[AdminAlert.fingerprint]))
    _update(order, handoff=True, manager_alerted=True)
    if get_order_status_code(order) in {"created", "processing", "checkout_failed", "invoice_sent"}:
        order.status = STATUS_LABELS_BY_CODE["waiting_response"][0]


async def start(db, order, *, order_number) -> tuple[datetime, bool]:
    now = datetime.now(timezone.utc)
    hold_end = _hold_end(order)
    snapshot = order.checkout_snapshot or {}
    if (not snapshot.get("sbp_retry_supported") or snapshot.get("ms_checkout_version") != 2
            or not has_exported_reservation(order)
            or not hold_end or hold_end - now < MINIMUM_PAYMENT_WINDOW):
        order.checkout_snapshot = {**snapshot, REFERENCE_KEY: order_number}
        review_at = now + LEGACY_REVIEW_WINDOW
        expiry = (min(hold_end, review_at) if hold_end else review_at).replace(microsecond=0)
        await _queue_handoff(db, order, deadline=expiry)
        return expiry, False
    expiry = _invoice_end(hold_end)
    _update(order, attempt=0, reference=order_number, moysklad_order_number=order_number,
            expiry=expiry.isoformat(), history=[])
    await _queue_handoff(db, order, deadline=hold_end)
    return expiry, True


def verify_expiry(order, invoice):
    expected = _time(tracking(order).get("expiry"))
    received = _time(invoice.get("ExpireDate"))
    if not expected or not received or abs(received - expected) > timedelta(seconds=1):
        raise HTTPException(503, "IntellectMoney did not confirm the SBP invoice expiry")


def record_qr(order):
    if tracking(order) and order.payment_invoice_id:
        _update(order, qr_invoice=str(order.payment_invoice_id))


async def record_failure(db, order, *, invoice_id, canceled):
    state = tracking(order)
    if "attempt" not in state:
        await _queue_handoff(db, order)
        return
    _update(order, failed_invoice=invoice_id, closed_invoice=invoice_id if canceled else state.get("closed_invoice"))
    if state["attempt"] >= MAX_RETRIES:
        await _queue_handoff(db, order)


async def request_review(db, order, *, document_conflict=False, reason=None):
    await _queue_handoff(db, order, document_conflict=document_conflict, reason=reason)


async def review_archived_event(db, order, invoice_id):
    from src.app.services.admin.alerts import raise_admin_alert

    if not _closed(order):
        await _queue_handoff(db, order)
    await raise_admin_alert(
        db, severity="error", source="integration", code="sbp_archived_status",
        title_ru="Банк прислал новое сообщение по старому счёту", title_en="An older SBP invoice received a payment update",
        message=(f"Проверьте старый счёт №{invoice_id}."
                 + (f" Текущий счёт №{order.payment_invoice_id}." if order.payment_invoice_id else "")
                 + " Уточните, по какому счёту поступили деньги. Новый счёт не выставляйте."),
        fingerprint=f"sbp-archived-status:{order.id}:{invoice_id}", entity_type="order", entity_id=order.id,
        path=f"/sales/orders/{order.id}",
    )
    await db.commit()


def _fully_unpaid(invoice, expected_amount):
    try:
        left = invoice["LeftToPayAmount"]
        return (invoice.get("InvoiceRefundsData") == []
                and str(left.get("Currency")).upper() in {"RUB", "RUR"}
                and Decimal(str(left["Amount"])) == expected_amount)
    except (KeyError, AttributeError, TypeError, InvalidOperation):
        return False


def _partial_payment(invoice, expected):
    try:
        left = invoice["LeftToPayAmount"]
        amount = Decimal(str(left["Amount"]))
        if (invoice.get("InvoiceRefundsData") == [] and str(left.get("Currency")).upper() in {"RUB", "RUR"}
                and amount.is_finite() and 0 < amount < expected):
            return expected - amount
    except (KeyError, AttributeError, TypeError, InvalidOperation):
        pass
    return None


def _closed_without_payment(invoice, state, invoice_id, expected_amount):
    return ((invoice.get("State") in {"Canceled", "Cancelled"}
             or (state.get("closed_invoice") == invoice_id and invoice.get("State") == "Created"))
            and _fully_unpaid(invoice, expected_amount))


async def _ready_qr(db, order, state, invoice_id):
    if state.get("qr_invoice") == invoice_id:
        return True
    snapshot = order.checkout_snapshot or {}
    if checkout_deadline.CLOCK not in snapshot:
        return snapshot.get("sbp_ready_invoice_id") == invoice_id
    intent = await db.scalar(select(IntegrationRun.input_json).where(
        IntegrationRun.idempotency_key == f"app:complete-checkout:{order.id}"))
    return bool(intent and checkout_deadline.CLOCK in intent and not intent.get("deadline_manager")
                and checkout_deadline.ready(intent, invoice_id))


def _retry_window_open(order, state):
    hold_end = _hold_end(order)
    return ("attempt" in state and state["attempt"] < MAX_RETRIES and not state.get("handoff")
            and hold_end and hold_end - datetime.now(timezone.utc) >= MINIMUM_PAYMENT_WINDOW)


async def _handoff_closed_invoice(db, order, invoice):
    from src.app.services.admin.alerts import resolve_admin_alert
    from . import manager_delivery
    from .balance_checkout import record_bank_result

    invoice_id = order.payment_invoice_id
    await record_bank_result(db, order, bank_status="canceled")
    history = [*tracking(order).get("history", []), {"invoice_id": invoice_id, "reference": str(invoice["OrderId"])}]
    _update(order, history=history, qr_invoice=None, handoff=False, closed_for_manager=invoice_id)
    order.checkout_snapshot = {**order.checkout_snapshot, manager_delivery.KEY: {
        "version": 1, "state": "sending", "original_method": "sbp", "reconcile_payment": False,
    }}
    order.payment_provider = "manager"
    order.payment_invoice_id, order.payment_status, order.payment_error = None, "pending", ""
    await resolve_admin_alert(db, fingerprint=f"sbp-retry-handoff:{order.id}")
    await db.commit()
    return await manager_delivery.ensure_delivery(db, order, original_method="sbp")


def failure_payload(order, *, closed=False):
    from .payments import _payment_status_payload

    state = tracking(order)
    remaining = MAX_RETRIES - state["attempt"]
    return {**_payment_status_payload(order, payment_step="Error"), "status_code": "invoice_sent",
            "payment_status": "error",
            "can_retry": closed and remaining > 0 and not state.get("handoff") and bool(order.payment_invoice_id),
            "sbp_retries_left": remaining}


async def _failed_checkout_response(db, request, order):
    from . import payments

    state = tracking(order)
    invoice_id = order.payment_invoice_id
    if invoice_id:
        try:
            invoice = await asyncio.wait_for(payments._verify_provider_purchase(order, invoice_id), timeout=4)
        except (HTTPException, IntellectMoneyError, TimeoutError):
            invoice = {}
        if invoice.get("State") == "Paid":
            await payments.reconcile_sbp_payment(db, order, payment_status_code=5, invoice_id=invoice_id)
            return {**payments._payment_status_payload(order), "can_retry": False}
        if _closed_without_payment(invoice, state, invoice_id, order.grand_total):
            return failure_payload(order, closed=True)
    return await _wait_for_close(db, request, order, state)


def _handoff_pending(order):
    return manual_review.response(order, payment=True)


async def checkout_response(db, request, order):
    from . import payments

    if _closed(order):
        return {**payments._payment_status_payload(order), "can_retry": False}
    state = tracking(order)
    if state.get("handoff"):
        return _handoff_pending(order)
    if order.payment_status == "error":
        return await _failed_checkout_response(db, request, order)
    if not order.payment_invoice_id:
        return {**payments._payment_status_payload(order), "checkout_progress": "processing",
                "status_code": "processing", "can_retry": False}
    result = await payments.get_payment_status_for_order(db, request=request, order=order)
    if result["is_paid"]:
        return {**result, "can_retry": False}
    if tracking(order).get("handoff"):
        return _handoff_pending(order)
    if order.payment_status == "error":
        return await _failed_checkout_response(db, request, order)
    expiry = _time(state.get("expiry"))
    if expiry and datetime.now(timezone.utc) >= expiry:
        return {**result, "status_code": "processing", "checkout_progress": "processing", "can_retry": False,
                "qr_url": None, "qr_image": None, "expires_at": expiry}
    return {**result, "expires_at": expiry, "status_code": "invoice_sent",
            "sbp_retries_left": MAX_RETRIES - state["attempt"]}


async def _wait_for_close(db, request, order, state):
    from . import payments

    expires = _time(state.get("expiry"))
    if expires and datetime.now(timezone.utc) < expires + CLOSE_CONFIRM_WINDOW:
        return {**failure_payload(order), "checkout_progress": "processing", "status_code": "processing",
                "can_retry": False, "sbp_retry_after": expires}
    await payments._lock_payment_state(db, order)
    if not _closed(order):
        await _queue_handoff(db, order)
        await db.commit()
    return await checkout_response(db, request, order)


async def replace(db, request, order, previous_id):
    from . import manager_delivery, payments

    order_id = order.id
    settlement = order_settlement(order)
    key = settlement["counterparty_id"] if settlement else f"order:{order.id}"
    async with settlement_lock(key, payment=True):
        order = await get_order_by_id(db, order_id)
        if review := payments.payment_reconciliation_response(order):
            return review
        state = tracking(order)
        if manual_review.identity_review(order) and manual_review.is_open(order):
            return manual_review.response(order)
        if state.get("handoff") and not _closed(order):
            return await checkout_response(db, request, order)
        if _closed(order) or order.payment_method != "sbp" or order.payment_provider != "intellectmoney" or "attempt" not in state:
            return {**payments._payment_status_payload(order), "can_retry": False}
        if manager_delivery.accepted(order):
            return manager_delivery.response(order)
        if manager_delivery.receipt(order):
            return _handoff_pending(order)
        if state.get("handoff") or str(order.payment_invoice_id) != previous_id:
            return await checkout_response(db, request, order)
        hold_end = _hold_end(order)
        if (not hold_end or hold_end - datetime.now(timezone.utc) < MINIMUM_PAYMENT_WINDOW
                or state["attempt"] >= MAX_RETRIES or order.payment_status in {"hold", "partial"}):
            await payments._lock_payment_state(db, order)
            if not _closed(order):
                await _queue_handoff(db, order)
                await db.commit()
            return await checkout_response(db, request, order)

        try:
            invoice = await payments._verify_provider_purchase(order, previous_id)
        except (HTTPException, IntellectMoneyError):
            return await _wait_for_close(db, request, order, state)
        if invoice.get("State") == "Paid":
            await payments.reconcile_sbp_payment(db, order, payment_status_code=5, invoice_id=previous_id)
            return payments._payment_status_payload(order)
        if not _closed_without_payment(invoice, state, previous_id, order.grand_total):
            return await _wait_for_close(db, request, order, state)

        terms = payments._verified_terms(order)
        if direct_balance_checkout(order):
            await payments.verify_balance_order(db, order, reserved=True)
        else:
            await payments._verify_sbp_documents(db, order, settlement)
        number = state.get("moysklad_order_number") or await moysklad_order_number(order)
        await payments._lock_payment_state(db, order)
        if (_closed(order) or order.payment_status in {"hold", "partial"}
                or payments._verified_terms(order) != terms or manager_delivery.receipt(order)
                or tracking(order).get("handoff") or str(order.payment_invoice_id) != previous_id):
            raise HTTPException(409, "Payment changed while preparing the retry")
        expires = _invoice_end(hold_end)
        if expires - datetime.now(timezone.utc) < MINIMUM_PAYMENT_WINDOW:
            await _queue_handoff(db, order)
            await db.commit()
            return await checkout_response(db, request, order)
        attempt = state["attempt"] + 1
        reference = f"{number}-SBP-{attempt}"
        if len(reference) > MAX_PROVIDER_ORDER_ID_LENGTH:
            raise PaymentRejected("provider_order_number_invalid", "Номер заказа МойСклада слишком длинный для повторной оплаты.")
        history = [*state["history"], {"invoice_id": previous_id, "reference": state["reference"]}]
        _update(order, attempt=attempt, reference=reference, moysklad_order_number=number, expiry=expires.isoformat(), history=history,
                failed_invoice=None, closed_invoice=None)
        order.payment_invoice_id, order.payment_status, order.payment_error = None, "created", ""
        await db.execute(insert(IntegrationRun).values(
            provider="app", operation=HANDOFF, target_type="order", target_id=str(order_id),
            idempotency_key=f"app:sbp-retry-opening:{order_id}:{attempt}", input_json={"opening_attempt": attempt},
            status="queued", max_attempts=24, next_attempt_at=datetime.now(timezone.utc) + MINIMUM_PAYMENT_WINDOW,
        ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))
        if attempt == MAX_RETRIES:
            await db.execute(insert(IntegrationRun).values(
                provider="app", operation=HANDOFF, target_type="order", target_id=str(order_id),
                idempotency_key=f"app:sbp-retry-final:{order_id}", input_json={},
                status="queued", max_attempts=24, next_attempt_at=expires + CLOSE_CONFIRM_WINDOW,
            ).on_conflict_do_nothing(index_elements=[IntegrationRun.idempotency_key]))
        await db.commit()
        try:
            return await payments.issue_replacement_sbp(db, request, order, expires)
        except (HTTPException, IntellectMoneyError, TimeoutError) as exc:
            # A lost response can hide a payable invoice. Never open another one.
            log.warning("SBP retry requires review order_id=%s attempt=%s cause=%s",
                        order_id, attempt, type(exc).__name__)
            await db.rollback()
            order = await get_order_by_id(db, order_id)
            await payments._lock_payment_state(db, order)
            if not _closed(order):
                await _queue_handoff(db, order)
                await db.commit()
            return await checkout_response(db, request, order)


async def handoff(db, order, *, opening_attempt=None, expiring_invoice=None):
    from . import manager_delivery, payments
    from .company_order_view import company_view

    settlement = order_settlement(order)
    key = settlement["counterparty_id"] if settlement else f"order:{order.id}"
    async with settlement_lock(key, payment=True):
        await payments._lock_payment_state(db, order)
        if _closed(order) or manual_review.identity_review(order):
            return {"skipped": "closed"}
        if (company_view(order) or {}).get("payment_revision_waiting_for_qr"):
            return {"skipped": "company_payment_revision_waits_for_bank"}
        state = tracking(order)
        if (state.get("closed_for_manager") and order.payment_provider == "manager"
                and not order.payment_invoice_id):
            return await manager_delivery.ensure_delivery(db, order, original_method="sbp")
        if order.payment_provider != "intellectmoney":
            return {"skipped": "closed"}
        invoice = order.payment_invoice_id
        if expiring_invoice is not None and expiring_invoice != invoice:
            return {"skipped": "invoice_replaced"}
        if opening_attempt is not None and (state.get("attempt") != opening_attempt
                                            or (invoice and invoice in (state.get("qr_invoice"), state.get("failed_invoice")))):
            return {"skipped": "attempt_resolved"}
        if manager_delivery.accepted(order):
            return {"manager_review": True}
        reason = order.payment_status if order.payment_status in {"partial", "hold"} else None
        actual = None
        if invoice:
            try:
                provider_invoice = await asyncio.wait_for(payments._verify_provider_purchase(order, invoice), timeout=4)
            except PaymentRejected as exc:
                actual = getattr(exc, "provider_amount", None)
                reason = "amount_mismatch" if actual is not None else "invoice_identity"
            except (HTTPException, IntellectMoneyError, TimeoutError):
                log.info("Manager must verify SBP invoice for order_id=%s", order.id)
                reason = reason or "provider_unavailable"
            else:
                if provider_invoice.get("State") == "Paid":
                    try:
                        await payments.reconcile_sbp_payment(db, order, payment_status_code=5, invoice_id=invoice)
                        return {"paid": True}
                    except PaymentRejected:
                        reason = "document"
                partial = _partial_payment(provider_invoice, order.grand_total)
                if partial is not None and not reason:
                    reason, actual = "partial", partial
                if (not manager_delivery.receipt(order) and not state.get("document_conflict")
                        and _fully_unpaid(provider_invoice, order.grand_total)):
                    bank_state = provider_invoice.get("State")
                    expiry = _time(provider_invoice.get("ExpireDate"))
                    if (bank_state == "Created" and expiry and expiry > datetime.now(timezone.utc)
                            and order.payment_status in {"created", "pending"} and not state.get("handoff")
                            and await _ready_qr(db, order, state, invoice)):
                        await _queue_handoff(db, order, deadline=expiry + CLOSE_CONFIRM_WINDOW, expiring_invoice=invoice)
                        await db.commit()
                        return {"waiting_for_payment": True}
                    if bank_state == "Created" and not reason:
                        reason = "expiry_unconfirmed" if expiry and expiry <= datetime.now(timezone.utc) else "qr_unconfirmed"
                    if bank_state in {"Canceled", "Cancelled"} and order.payment_status not in {"hold", "partial"}:
                        if _retry_window_open(order, state):
                            order.payment_status, order.payment_error = "error", "Ошибка оплаты"
                            _update(order, failed_invoice=invoice, closed_invoice=invoice)
                            await db.commit()
                            return {"retry_available": True}
                        try:
                            return await _handoff_closed_invoice(db, order, provider_invoice)
                        except PaymentRejected as exc:
                            if exc.reason_code != "balance_reservation_mismatch":
                                raise
                            await record_manager_review(db, order, document_conflict=True)
        await record_manager_review(db, order, reason=reason or ("invoice_unconfirmed" if not invoice else "unknown"),
                                    actual=actual)
        await db.commit()
        return await manager_delivery.ensure_delivery(db, order, original_method="sbp", reconcile_payment=True)
