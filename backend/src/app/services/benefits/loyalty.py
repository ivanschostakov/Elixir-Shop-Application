import hashlib
import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from config import (
    LOYALTY_BONUS_LIFETIME_DAYS,
    LOYALTY_EXPIRY_WARNING_DAYS,
    LOYALTY_ORDER_CASHBACK_PERCENT,
    LOYALTY_PHOTO_REVIEW_BONUS_POINTS,
    LOYALTY_TEXT_REVIEW_BONUS_POINTS,
    LOYALTY_USE_SETTLEMENT_BALANCE,
    MOY_SKLAD_BONUS_PROGRAM_ID,
    ufa_now,
)
from src.database.models import LoyaltyBonusCredit, Order, OrderItem, Review, ReviewAttachment, User
from src.integrations.moysklad.client import MoySkladClient, get_moysklad_client
from src.integrations.moysklad.balance_payments import create_bonus_balance_payment
from src.integrations.moysklad.identity import CounterpartyReviewRequired
from src.app.services.counterparty_review import queue_counterparty_review
from src.integrations.moysklad.idempotency import build_counterparty_external_code, build_sync_id
from src.normalize import coerce_uuid, normalize_email, optional_str

from .money import quantize_money
from .moysklad_bonus import MoySkladBonusWallet, get_moysklad_bonus_wallet

logger = logging.getLogger(__name__)
APP_BALANCE_CREDIT_KINDS = ("welcome", "review_text", "review_photo", "checkout_promotion_bonus")

REWARD_MODE_CASHBACK = "cashback"
REWARD_MODE_PROMO = "promo"


def normalize_reward_mode(value: str | None, *, has_entered_code: bool = False) -> str:
    normalized = optional_str(value)
    if normalized in {REWARD_MODE_CASHBACK, REWARD_MODE_PROMO}:
        return normalized
    return REWARD_MODE_PROMO if has_entered_code else REWARD_MODE_CASHBACK


def cashback_points_for_amount(amount: Decimal | int | float | str | None) -> int:
    normalized = quantize_money(amount) or Decimal("0.00")
    percent = max(0, min(100, int(LOYALTY_ORDER_CASHBACK_PERCENT)))
    return max(
        0,
        int((normalized * Decimal(percent) / Decimal("100")).to_integral_value(rounding=ROUND_FLOOR)),
    )


def _external_code(key: str, action: str = "earn") -> str:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    return f"elixir-loyalty-{action}-{digest}"


def _sync_error_message(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        message = f"MoySklad HTTP {error.response.status_code}"
        try:
            body = error.response.json()
        except ValueError:
            body = None
        errors = body.get("errors") if isinstance(body, dict) else None
        if isinstance(errors, list):
            details = [
                f"{item.get('code', '?')}: {item.get('error', 'Request rejected')}"
                for item in errors[:3]
                if isinstance(item, dict)
            ]
            if details:
                message += "; " + "; ".join(details)
        return message[:500]
    return (str(error) or error.__class__.__name__)[:500]


async def _ensure_moysklad_wallet(
    db: AsyncSession,
    *,
    user: User,
    client: MoySkladClient,
) -> MoySkladBonusWallet:
    if not client.is_configured():
        raise RuntimeError("MoySklad is not configured")

    if user.moysklad_counterparty_id is None:
        external_code = build_counterparty_external_code(user_id=user.id)
        counterparty = await client.resolve_or_sync_counterparty(
            existing_counterparty_id=None,
            external_code=external_code,
            sync_id=build_sync_id(scope="counterparty", key=external_code),
            name=" ".join(part for part in (user.name, user.surname) if part).strip() or f"App user {user.id}",
            email=user.email,
            phone=user.phone_number,
            actual_address=None,
        )
        user.moysklad_counterparty_id = counterparty.counterparty_id
        await db.commit()

    wallet = await get_moysklad_bonus_wallet(user.moysklad_counterparty_id, moysklad_client=client)
    if wallet.program_id is not None:
        return wallet

    configured_program_id = coerce_uuid(MOY_SKLAD_BONUS_PROGRAM_ID)
    if configured_program_id is None:
        default_program = await client.get_default_bonus_program()
        configured_program_id = coerce_uuid((default_program or {}).get("id"))
    if configured_program_id is None:
        raise RuntimeError("No active MoySklad bonus program is configured")

    await client.assign_counterparty_bonus_program(user.moysklad_counterparty_id, configured_program_id)
    wallet = await get_moysklad_bonus_wallet(user.moysklad_counterparty_id, moysklad_client=client)
    if wallet.program_id is None:
        raise RuntimeError("MoySklad bonus program could not be assigned")
    return wallet


async def _credit_by_key(db: AsyncSession, key: str) -> LoyaltyBonusCredit | None:
    return (
        await db.execute(
            select(LoyaltyBonusCredit).where(LoyaltyBonusCredit.idempotency_key == key).limit(1)
        )
    ).scalar_one_or_none()


async def sync_loyalty_bonus_credit(
    db: AsyncSession,
    *,
    credit: LoyaltyBonusCredit,
    client: MoySkladClient | None = None,
) -> bool:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        return await _sync_balance_credit(db, credit=credit, client=client)
    if credit.source_kind == "app_welcome":
        return False  # Local discounts must not enter the historical wallet either.
    credit_id = credit.id
    if credit.status == "applied" and credit.moysklad_bonus_transaction_id is not None:
        return True
    user = await db.get(User, credit.user_id)
    if user is None:
        credit.status = "failed"
        credit.sync_error = "User not found"
        await db.commit()
        return False

    moysklad_client = client or get_moysklad_client()
    try:
        wallet = await _ensure_moysklad_wallet(db, user=user, client=moysklad_client)
        if wallet.counterparty_id is None or wallet.program_id is None:
            raise RuntimeError("MoySklad bonus wallet is unavailable")
        transaction = await moysklad_client.resolve_or_create_bonus_transaction(
            counterparty_id=wallet.counterparty_id,
            bonus_program_id=wallet.program_id,
            bonus_points=credit.points,
            transaction_type="EARNING",
            external_code=_external_code(credit.idempotency_key),
            name=f"Начисление бонусов: {credit.source_kind} #{credit_id}",
            description=f"Elixir Shop loyalty credit #{credit.id}",
        )
        transaction_id = coerce_uuid(transaction.get("id"))
        if transaction_id is None or transaction.get("applicable") is False:
            raise RuntimeError("MoySklad rejected the bonus credit")
        credit.moysklad_bonus_program_id = wallet.program_id
        credit.moysklad_bonus_transaction_id = transaction_id
        credit.status = "applied"
        credit.sync_error = None
        await db.commit()
        return True
    except Exception as exc:
        await db.rollback()
        persisted = await db.get(LoyaltyBonusCredit, credit_id)
        if persisted is not None:
            if isinstance(exc, CounterpartyReviewRequired):
                await queue_counterparty_review(exc, user_id=persisted.user_id)
            persisted.status = "identity_review" if isinstance(exc, CounterpartyReviewRequired) else "failed"
            persisted.sync_error = _sync_error_message(exc)
            await db.commit()
        logger.exception("Could not sync loyalty bonus credit id=%s: %s", credit_id, _sync_error_message(exc))
        return False


async def _sync_balance_credit(db: AsyncSession, *, credit: LoyaltyBonusCredit, client=None) -> bool:
    credit_id = credit.id
    if credit.status in {"applied", "already_granted"}:
        # Historical native credits stay in the audit ledger, never copied.
        return True
    if credit.source_kind not in APP_BALANCE_CREDIT_KINDS:
        return False
    user = await db.get(User, credit.user_id)
    client = client or get_moysklad_client()
    reported = None
    try:
        if user is None:
            raise RuntimeError("User not found")
        if credit.source_kind == "checkout_promotion_bonus":
            from src.app.services.checkout_promotion_rewards import ready, returned
            from src.database.models import CheckoutPromotionUse
            order = await db.get(Order, credit.order_id, with_for_update=True) if credit.order_id else None
            if order is None or returned(order):
                credit.status = "reversed"
                await db.commit()
                return False
            original_buyer = await db.scalar(select(CheckoutPromotionUse.buyer_key).where(
                CheckoutPromotionUse.order_id == order.id,
                func.concat("promotion:", CheckoutPromotionUse.promotion_id, ":order:", order.id) == credit.idempotency_key,
            ))
            if not ready(order) or not user.moysklad_counterparty_id or original_buyer != f"ms:{user.moysklad_counterparty_id}":
                await db.rollback()
                return False
        if not client.is_configured():
            raise RuntimeError("MoySklad is not configured")
        if user.moysklad_counterparty_id is None:
            from src.app.services.auth.service import _link_moysklad_counterparty_by_email
            reported = await _link_moysklad_counterparty_by_email(user, db)
            if isinstance(reported, CounterpartyReviewRequired):
                raise reported
        if user.moysklad_counterparty_id is None:
            email = normalize_email(user.email)
            if email:
                contact = await client.get_counterparty_by_email(email)
                if contact:
                    raise CounterpartyReviewRequired("email", [contact])
            external_code = build_counterparty_external_code(user_id=user.id)
            result = await client.resolve_or_sync_counterparty(
                existing_counterparty_id=None, external_code=external_code,
                sync_id=build_sync_id(scope="counterparty", key=external_code),
                name=" ".join(filter(None, (user.name, user.surname))) or f"App user {user.id}",
                email=user.email, phone=user.phone_number, actual_address=None,
            )
            user.moysklad_counterparty_id = result.counterparty_id
            await db.commit()
        # Serialize rewards for the accounting customer, including separate app
        # accounts linked to that same customer. The lock lasts until commit.
        lock_key = int.from_bytes(hashlib.sha256(
            f"loyalty-balance:{user.moysklad_counterparty_id}".encode()
        ).digest()[:8], "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(lock_key)))
        await db.refresh(credit)
        if credit.status in {"applied", "already_granted"}:
            await db.commit()
            return True
        label = {"welcome": "Приветственное начисление за регистрацию в приложении",
                 "checkout_promotion_bonus": f"Бонусы за акцию приложения по заказу {credit.order_id}"}.get(
                     credit.source_kind, "Начисление за отзыв в приложении")
        payment = await create_bonus_balance_payment(
            client, counterparty_id=user.moysklad_counterparty_id, amount=Decimal(credit.points),
            external_code=_external_code(credit.idempotency_key),
            description=f"Начисление бонусных рублей: {label.lower()} №{credit_id}",
            payment_purpose=f"{label} №{credit_id}",
            is_welcome=credit.source_kind == "welcome",
        )
        payment_id = coerce_uuid(payment["id"])
        if payment_id is None:
            raise RuntimeError("MoySklad incoming payment is missing its id")
        owner = (await db.execute(select(LoyaltyBonusCredit).where(
            LoyaltyBonusCredit.moysklad_paymentin_id == payment_id,
            LoyaltyBonusCredit.id != credit_id,
        ))).scalar_one_or_none()
        if owner is not None:
            if credit.source_kind != "welcome" or owner.source_kind != "welcome" or owner.status != "applied":
                raise RuntimeError("Incoming payment already belongs to another reward")
            credit.reconciled_to_credit_id = owner.id
            credit.reconciliation_note = f"Welcome reward already posted by credit #{owner.id}, payment {payment_id}"
            credit.status = "already_granted"
        else:
            credit.moysklad_paymentin_id = payment_id
            credit.status = "applied"
            if payment.get("externalCode") and payment["externalCode"] != _external_code(credit.idempotency_key):
                credit.reconciliation_note = f"Linked existing posted welcome payment {payment_id}; no new payment created"
        credit.expires_at = None
        credit.sync_error = None
        await db.commit()
        try:
            from .settlement_cache import invalidate_account_settlement
            await invalidate_account_settlement(user.moysklad_counterparty_id)
        except Exception:
            logger.warning("Could not invalidate settlement cache credit_id=%s", credit_id)
        return True
    except Exception as error:
        await db.rollback()
        persisted = await db.get(LoyaltyBonusCredit, credit_id)
        if persisted is not None:
            if isinstance(error, CounterpartyReviewRequired) and error is not reported:
                await queue_counterparty_review(error, user_id=persisted.user_id)
            persisted.status = "identity_review" if isinstance(error, CounterpartyReviewRequired) else "failed"
            persisted.sync_error = _sync_error_message(error)
            await db.commit()
        if isinstance(error, CounterpartyReviewRequired):
            logger.warning("Loyalty credit requires identity review credit_id=%s; no payment created", credit_id)
        else:
            logger.exception("Could not post loyalty incoming payment credit_id=%s: %s", credit_id, _sync_error_message(error))
        return False


async def create_loyalty_bonus_credit(
    db: AsyncSession,
    *,
    user: User,
    source_kind: str,
    idempotency_key: str,
    points: int,
    earned_at: datetime | None = None,
    order_id: int | None = None,
    review_id: int | None = None,
    sync_immediately: bool = True,
) -> LoyaltyBonusCredit | None:
    normalized_points = max(0, int(points))
    if normalized_points <= 0:
        return None
    existing = await _credit_by_key(db, idempotency_key)
    if existing is not None:
        if sync_immediately and (existing.status in {"pending", "failed"} or
                                 existing.status == "identity_review" and user.moysklad_counterparty_id is not None):
            await sync_loyalty_bonus_credit(db, credit=existing)
        return existing

    origin = earned_at or ufa_now()
    credit = LoyaltyBonusCredit(
        user_id=user.id,
        order_id=order_id,
        review_id=review_id,
        source_kind=source_kind,
        idempotency_key=idempotency_key,
        points=normalized_points,
        spent_points=0,
        status="pending",
        earned_at=origin,
        available_at=origin,
        expires_at=None if LOYALTY_USE_SETTLEMENT_BALANCE else origin + timedelta(days=max(1, int(LOYALTY_BONUS_LIFETIME_DAYS))),
    )
    db.add(credit)
    await db.commit()
    await db.refresh(credit)
    if sync_immediately:
        await sync_loyalty_bonus_credit(db, credit=credit)
    return credit


def _order_benefits(order: Order) -> dict:
    snapshot = order.checkout_snapshot if isinstance(order.checkout_snapshot, dict) else {}
    benefits = snapshot.get("benefits")
    return benefits if isinstance(benefits, dict) else {}


async def grant_order_cashback_safe(db: AsyncSession, *, order: Order, user: User) -> LoyaltyBonusCredit | None:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        return None
    if not order.is_paid or order.is_canceled:
        return None
    benefits = _order_benefits(order)
    reward_program = benefits.get("reward_program")
    reward_mode = normalize_reward_mode(
        benefits.get("reward_mode"),
        has_entered_code=bool(benefits.get("entered_code")),
    )
    if (
        reward_program == "partner"
        or bool(benefits.get("entered_code"))
        or reward_mode != REWARD_MODE_CASHBACK
    ):
        return None
    points = int(benefits.get("cashback_earned_points") or 0)
    if points <= 0:
        merchandise_total = benefits.get("total_after_discounts")
        if merchandise_total is None:
            merchandise_total = max(Decimal("0.00"), order.grand_total - order.delivery_total)
        points = cashback_points_for_amount(merchandise_total)
    return await create_loyalty_bonus_credit(
        db,
        user=user,
        source_kind="order_cashback",
        idempotency_key=f"cashback:order:{order.id}",
        points=points,
        earned_at=order.payment_paid_at or ufa_now(),
        order_id=order.id,
    )


async def reverse_loyalty_bonus_credit(
    db: AsyncSession,
    *,
    credit: LoyaltyBonusCredit,
    client: MoySkladClient | None = None,
) -> bool:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        # Settlement money may already have paid for an order on another site.
        return False
    credit_id = credit.id
    if credit.status in {"reversed", "expired"}:
        return True
    if credit.status in {"pending", "failed"} and credit.moysklad_bonus_transaction_id is None:
        credit.status = "reversed"
        credit.reversed_at = ufa_now()
        credit.sync_error = None
        await db.commit()
        return True

    unspent = max(0, credit.points - credit.spent_points)
    if unspent <= 0:
        credit.status = "reversed"
        credit.reversed_at = ufa_now()
        credit.sync_error = None
        await db.commit()
        return True

    user = await db.get(User, credit.user_id)
    moysklad_client = client or get_moysklad_client()
    try:
        if user is None:
            raise RuntimeError("User not found")
        wallet = await _ensure_moysklad_wallet(db, user=user, client=moysklad_client)
        if wallet.counterparty_id is None or wallet.program_id is None:
            raise RuntimeError("MoySklad bonus wallet is unavailable")
        transaction = await moysklad_client.resolve_or_create_bonus_transaction(
            counterparty_id=wallet.counterparty_id,
            bonus_program_id=wallet.program_id,
            bonus_points=unspent,
            transaction_type="SPENDING",
            external_code=_external_code(credit.idempotency_key, "reverse"),
            name=f"Отмена начисления бонусов #{credit_id}",
            description=f"Reversed Elixir Shop loyalty credit #{credit.id}",
        )
        transaction_id = coerce_uuid(transaction.get("id"))
        if transaction_id is None or transaction.get("applicable") is False:
            raise RuntimeError("MoySklad rejected the bonus reversal")
        credit.moysklad_debit_transaction_id = transaction_id
        credit.status = "reversed"
        credit.reversed_at = ufa_now()
        credit.sync_error = None
        await db.commit()
        return True
    except Exception as exc:
        await db.rollback()
        persisted = await db.get(LoyaltyBonusCredit, credit_id)
        if persisted is not None:
            persisted.status = "reversal_pending"
            persisted.sync_error = _sync_error_message(exc)
            await db.commit()
        logger.exception("Could not reverse loyalty bonus credit id=%s: %s", credit_id, _sync_error_message(exc))
        return False


async def reverse_order_cashback_safe(db: AsyncSession, *, order: Order) -> dict[str, object] | None:
    credit = await _credit_by_key(db, f"cashback:order:{order.id}")
    if credit is None:
        return None
    reversed_ok = await reverse_loyalty_bonus_credit(db, credit=credit)
    return {
        "credit_id": credit.id,
        "outcome": "reversed" if reversed_ok else "reversal_pending",
    }


async def grant_review_bonus_safe(db: AsyncSession, *, review: Review, user: User) -> LoyaltyBonusCredit | None:
    has_paid_purchase = (
        await db.execute(
            select(OrderItem.id)
            .join(Order, Order.id == OrderItem.order_id)
            .where(
                Order.user_id == user.id,
                OrderItem.product_id == review.product_id,
                Order.is_paid.is_(True),
                Order.is_canceled.is_(False),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if has_paid_purchase is None:
        return None
    attachment_count = int(
        (
            await db.execute(
                select(func.count(ReviewAttachment.id)).where(ReviewAttachment.review_id == review.id)
            )
        ).scalar_one()
        or 0
    )
    has_text = bool(optional_str(review.text))
    if not has_text and attachment_count <= 0:
        return None
    points = LOYALTY_PHOTO_REVIEW_BONUS_POINTS if attachment_count > 0 else LOYALTY_TEXT_REVIEW_BONUS_POINTS
    return await create_loyalty_bonus_credit(
        db,
        user=user,
        source_kind="review_photo" if attachment_count > 0 else "review_text",
        idempotency_key=f"review:user:{user.id}:product:{review.product_id}",
        points=points,
        review_id=review.id,
    )


async def allocate_bonus_spend_to_credits(db: AsyncSession, *, user_id: int, points: int) -> int:
    remaining = max(0, int(points))
    if remaining <= 0:
        return 0
    rows = list(
        (
            await db.execute(
                select(LoyaltyBonusCredit)
                .where(
                    LoyaltyBonusCredit.user_id == user_id,
                    LoyaltyBonusCredit.status == "applied",
                    LoyaltyBonusCredit.expires_at > ufa_now(),
                    LoyaltyBonusCredit.spent_points < LoyaltyBonusCredit.points,
                )
                .order_by(LoyaltyBonusCredit.expires_at.asc(), LoyaltyBonusCredit.id.asc())
                .with_for_update()
            )
        ).scalars().all()
    )
    allocated = 0
    for credit in rows:
        available = max(0, credit.points - credit.spent_points)
        consumed = min(available, remaining)
        credit.spent_points += consumed
        allocated += consumed
        remaining -= consumed
        if remaining <= 0:
            break
    return allocated


async def pending_loyalty_bonus_points(db: AsyncSession, *, user_id: int) -> int:
    value = (
        await db.execute(
            select(func.coalesce(func.sum(LoyaltyBonusCredit.points), 0)).where(
                LoyaltyBonusCredit.user_id == user_id,
                LoyaltyBonusCredit.status.in_(("pending", "failed", "identity_review")),
                or_(LoyaltyBonusCredit.expires_at.is_(None), LoyaltyBonusCredit.expires_at > ufa_now()),
                *([LoyaltyBonusCredit.source_kind.in_(APP_BALANCE_CREDIT_KINDS)] if LOYALTY_USE_SETTLEMENT_BALANCE else []),
            )
        )
    ).scalar_one()
    return max(0, int(value or 0))


async def loyalty_bonus_expiration_summary(
    db: AsyncSession,
    *,
    user_id: int,
    now: datetime | None = None,
) -> dict[str, object]:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        return {"next_expires_at": None, "expiring_points": 0, "warning_days": max(1, int(LOYALTY_EXPIRY_WARNING_DAYS))}
    current_time = now or ufa_now()
    warning_cutoff = current_time + timedelta(
        days=max(1, int(LOYALTY_EXPIRY_WARNING_DAYS))
    )
    rows = list(
        (
            await db.execute(
                select(LoyaltyBonusCredit)
                .where(
                    LoyaltyBonusCredit.user_id == user_id,
                    LoyaltyBonusCredit.status.in_(("applied", "pending", "failed")),
                    LoyaltyBonusCredit.expires_at > current_time,
                    LoyaltyBonusCredit.spent_points < LoyaltyBonusCredit.points,
                )
                .order_by(LoyaltyBonusCredit.expires_at.asc(), LoyaltyBonusCredit.id.asc())
            )
        ).scalars().all()
    )
    expiring_points = sum(
        max(0, row.points - row.spent_points)
        for row in rows
        if row.expires_at <= warning_cutoff
    )
    return {
        "next_expires_at": rows[0].expires_at if rows else None,
        "expiring_points": expiring_points,
        "warning_days": max(1, int(LOYALTY_EXPIRY_WARNING_DAYS)),
    }


async def sync_pending_loyalty_bonus_credits(db: AsyncSession, *, limit: int = 100) -> dict[str, int]:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        await db.execute(update(LoyaltyBonusCredit).where(
            LoyaltyBonusCredit.source_kind == "order_cashback",
            LoyaltyBonusCredit.status.in_(("pending", "failed")),
            LoyaltyBonusCredit.moysklad_bonus_transaction_id.is_(None),
            LoyaltyBonusCredit.moysklad_paymentin_id.is_(None),
        ).values(status="superseded", sync_error=None,
            reconciliation_note="Native cashback queue retired: cashback is handled by MoySklad shipment automation in settlement mode"))
        await db.commit()
    rows = list(
        (
            await db.execute(
                select(LoyaltyBonusCredit.id)
                .where(or_(
                    LoyaltyBonusCredit.status.in_(("pending", "failed", "reversal_pending")),
                    (LoyaltyBonusCredit.status == "identity_review") &
                    LoyaltyBonusCredit.user.has(User.moysklad_counterparty_id.is_not(None)),
                ))
                .where(*([LoyaltyBonusCredit.source_kind.in_(APP_BALANCE_CREDIT_KINDS), LoyaltyBonusCredit.status != "reversal_pending"] if LOYALTY_USE_SETTLEMENT_BALANCE else []))
                .order_by(LoyaltyBonusCredit.id.asc())
                .limit(max(1, min(limit, 500)))
            )
        ).scalars().all()
    )
    synced = 0
    failed = 0
    # A failed credit rolls back the session and expires every loaded ORM object.
    for credit_id in rows:
        credit = await db.get(LoyaltyBonusCredit, credit_id, populate_existing=True)
        if credit is None or credit.status not in {"pending", "failed", "reversal_pending", "identity_review"}:
            continue
        if credit.status == "reversal_pending":
            success = await reverse_loyalty_bonus_credit(db, credit=credit)
        else:
            success = await sync_loyalty_bonus_credit(db, credit=credit)
        if success:
            synced += 1
        else:
            failed += 1
    return {"processed": len(rows), "synced": synced, "failed": failed}


async def expire_loyalty_bonus_credits(db: AsyncSession, *, limit: int = 100) -> dict[str, int]:
    if LOYALTY_USE_SETTLEMENT_BALANCE:
        return {"processed": 0, "expired": 0, "failed": 0}
    now = ufa_now()
    rows = list(
        (
            await db.execute(
                select(LoyaltyBonusCredit.id)
                .where(
                    LoyaltyBonusCredit.status == "applied",
                    LoyaltyBonusCredit.expires_at <= now,
                )
                .order_by(LoyaltyBonusCredit.expires_at.asc())
                .limit(max(1, min(limit, 500)))
            )
        ).scalars().all()
    )
    expired = 0
    failed = 0
    client = get_moysklad_client()
    for credit_id in rows:
        credit = await db.get(LoyaltyBonusCredit, credit_id, populate_existing=True)
        if credit is None or credit.status != "applied" or credit.expires_at > now:
            continue
        unspent = max(0, credit.points - credit.spent_points)
        try:
            if unspent > 0:
                user = await db.get(User, credit.user_id)
                if user is None:
                    raise RuntimeError("User not found")
                wallet = await _ensure_moysklad_wallet(db, user=user, client=client)
                if wallet.counterparty_id is None or wallet.program_id is None:
                    raise RuntimeError("MoySklad bonus wallet is unavailable")
                transaction = await client.resolve_or_create_bonus_transaction(
                    counterparty_id=wallet.counterparty_id,
                    bonus_program_id=wallet.program_id,
                    bonus_points=unspent,
                    transaction_type="SPENDING",
                    external_code=_external_code(credit.idempotency_key, "expire"),
                    name=f"Сгорание бонусов #{credit_id}",
                    description=f"Expired Elixir Shop loyalty credit #{credit.id}",
                )
                credit.moysklad_debit_transaction_id = coerce_uuid(transaction.get("id"))
                if credit.moysklad_debit_transaction_id is None or transaction.get("applicable") is False:
                    raise RuntimeError("MoySklad expiration transaction has no id")
            credit.status = "expired"
            credit.expired_at = now
            credit.sync_error = None
            await db.commit()
            expired += 1
        except Exception as exc:
            await db.rollback()
            persisted = await db.get(LoyaltyBonusCredit, credit_id)
            if persisted is not None:
                persisted.sync_error = _sync_error_message(exc)
                await db.commit()
            failed += 1
    return {"processed": len(rows), "expired": expired, "failed": failed}
