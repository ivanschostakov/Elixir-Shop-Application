from dataclasses import asdict
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from config import LOYALTY_BONUS_LIFETIME_DAYS, LOYALTY_ORDER_CASHBACK_PERCENT, LOYALTY_USE_SETTLEMENT_BALANCE
from src.app.services.discounts import product_is_discountable
from src.app.services.catalog_merchandising import catalog_unit_price, apply_percent_discount
from src.app.services.referrals import (
    ensure_default_reward_program,
    normalize_reward_program,
    refresh_profile_discount,
    reward_program_selection_required,
)
from src.app.services.referrals.program import moysklad_program_is_authoritative
from src.app.services.referrals.calculations import MIN_PARTICIPANT_DISCOUNT_PERCENT
from src.app.services.referrals.ms_codes import check_company_threshold, resolve_ms_referrer
from src.app.services.referrals.profile import personal_discount_applies
from src.app.services.referrals.bitrix_sync import refresh_program_profile_from_bitrix
from src.database.crud import get_basket_by_user_id
from src.database.models import ReferralProfile, User, Variant, Product, ProductByCategory
from src.normalize import coerce_uuid, ms_referrer_code
from src.integrations.bitrix_promo import (
    BitrixPromoClient,
    BitrixPromoError,
    bitrix_promo_configured,
)
from src.normalize import lower_optional_str, optional_str

from .money import estimate_discount_amount, preferred_currency, quantize_money
from .moysklad_bonus import bonus_spend_for_subtotal, get_user_moysklad_bonus_wallet
from .loyalty import (
    REWARD_MODE_CASHBACK,
    REWARD_MODE_PROMO,
    cashback_points_for_amount,
    pending_loyalty_bonus_points,
)
from .options import best_option_key, serialize_options
from .types import ResolvedDiscountOption


async def _resolve_subtotals(
    db: AsyncSession,
    *,
    user_id: int,
    explicit_subtotal: Decimal | None,
    explicit_discountable_subtotal: Decimal | None,
) -> tuple[Decimal, Decimal, str]:
    basket = await get_basket_by_user_id(db, user_id)
    if explicit_subtotal is not None:
        subtotal = quantize_money(explicit_subtotal) or Decimal("0.00")
        discountable_subtotal = quantize_money(explicit_discountable_subtotal) if explicit_discountable_subtotal is not None else None
        if discountable_subtotal is None and basket is not None:
            basket_subtotal, basket_discountable_subtotal = _basket_subtotals(basket)
            if basket_subtotal == subtotal:
                discountable_subtotal = basket_discountable_subtotal
        if discountable_subtotal is None:
            discountable_subtotal = subtotal
        return subtotal, min(subtotal, discountable_subtotal or Decimal("0.00")), "request"

    if basket is None: return Decimal("0.00"), Decimal("0.00"), "basket"

    return (*_basket_subtotals(basket), "basket")


def _basket_subtotals(basket) -> tuple[Decimal, Decimal]:
    total = Decimal("0.00")
    discountable_total = Decimal("0.00")
    for item in basket.items:
        line_total = catalog_unit_price(item.variant.price, item.product) * item.quantity
        total += line_total
        if product_is_discountable(item.product):
            discountable_total += line_total
    return quantize_money(total) or Decimal("0.00"), quantize_money(discountable_total) or Decimal("0.00")


def _build_app_referral_option(profile: ReferralProfile, *, user: User, subtotal: Decimal, discountable_subtotal: Decimal, order_referrer=None, percent=None) -> ResolvedDiscountOption | None:
    if order_referrer is None and not personal_discount_applies(profile):
        return None
    attached_promo = order_referrer.code if order_referrer else None
    if not attached_promo and not moysklad_program_is_authoritative(profile):
        attached_promo = ms_referrer_code(user.promo_code)
    authoritative_discount = profile.reward_program_selection_source == "moysklad" and (profile.reward_program_snapshot or {}).get("moysklad_program_code") != 0
    if not attached_promo and not authoritative_discount:
        return None
    discount_percent = profile.current_discount_percent if percent is None else percent
    if discount_percent <= Decimal("0.00"):
        return None

    estimated_discount_amount = estimate_discount_amount(
        subtotal=discountable_subtotal,
        calculation_mode="percent",
        discount_percent=discount_percent,
        discount_amount=None,
    )
    return ResolvedDiscountOption(
        source_kind="app_referral",
        source_record_id=profile.id,
        source_external_id=str(order_referrer.id) if order_referrer and order_referrer.id else None,
        code=attached_promo,
        title="Персональная скидка / Personal discount",
        status="available",
        is_applicable=True,
        is_personal=True,
        is_stackable=False,
        calculation_mode="percent",
        discount_percent=discount_percent,
        discount_amount=None,
        currency="RUB",
        estimated_discount_amount=estimated_discount_amount,
        estimated_total_after=max(Decimal("0.00"), subtotal - (estimated_discount_amount or Decimal("0.00"))),
        reason=None,
    )


def _basket_quote_items(basket) -> list[dict]:
    if basket is None:
        return []
    return [
        {
            "variant_system_id": str(item.variant.system_id),
            "product_system_id": str(item.product.system_id),
            "sku": item.variant.sku or item.product.sku,
            "quantity": item.quantity,
        }
        for item in basket.items
        if item.variant is not None and item.product is not None
    ]


async def _rounded_personal_discount(db, items, percent, *, subtotal, priced_items=None):
    """Use the same rounded unit price as the catalog, then multiply quantity."""
    ids = {coerce_uuid(item.get("variant_system_id")) for item in items}
    if not ids or None in ids:
        return None
    variants = (await db.execute(select(Variant).where(Variant.system_id.in_(ids)).options(
        selectinload(Variant.product).selectinload(Product.products_by_category)
        .selectinload(ProductByCategory.category)))).scalars().all()
    by_id = {str(variant.system_id): variant for variant in variants}
    total = discount = Decimal("0.00")
    lines = []
    for item in items:
        variant = by_id.get(str(item["variant_system_id"]))
        if variant is None:
            return None
        quantity = Decimal(str(item["quantity"]))
        unit = catalog_unit_price(variant.price, variant.product)
        total += unit * quantity
        final_unit = unit
        if product_is_discountable(variant.product):
            final_unit = apply_percent_discount(unit, percent)
            discount += (unit - final_unit) * quantity
        lines.append({"variant_id": variant.id, "quantity": int(quantity),
            "unit_price": str(final_unit), "line_total": str(final_unit * quantity)})
    # Drafts are explicitly repriced before purchase; do not mix two price snapshots.
    if total == subtotal and priced_items is not None:
        priced_items.extend(lines)
    return discount if total == subtotal else None


def _build_bitrix_promo_option(
    *,
    code: str,
    lookup: dict,
    quote: dict | None,
    subtotal: Decimal,
    discountable_subtotal: Decimal,
    fixed_discount_percent: Decimal | None = None,
) -> ResolvedDiscountOption:
    discount_percent = quantize_money(
        quote.get("effective_discount_percent")
        if quote is not None and quote.get("effective_discount_percent") is not None
        else lookup.get("discount_percent")
    )
    discount_amount = quantize_money(quote.get("discount_amount")) if quote is not None else None
    is_applicable = bool(quote and quote.get("is_applicable") and discount_amount and discount_amount > 0)
    calculation_mode = "fixed_amount"
    estimated_total_after = (
        quantize_money(quote.get("final_total"))
        if quote is not None
        else None
    )
    if fixed_discount_percent is not None:
        discount_percent = fixed_discount_percent
        calculation_mode = "percent"
        discount_amount = None
        estimated_discount_amount = estimate_discount_amount(
            subtotal=discountable_subtotal,
            calculation_mode="percent",
            discount_percent=fixed_discount_percent,
            discount_amount=None,
        ) if is_applicable else None
        estimated_total_after = (
            max(Decimal("0.00"), subtotal - estimated_discount_amount)
            if estimated_discount_amount is not None
            else None
        )
    else:
        estimated_discount_amount = discount_amount
    status = "available" if is_applicable else ("requires_cart" if quote is None else "not_applicable")
    reason = None
    if quote is None:
        reason = "Добавьте товары в корзину для расчёта / Add products to the cart for calculation"
    elif not is_applicable:
        reason = "Промокод не применяется к этой корзине / Promo code does not apply to this cart"

    return ResolvedDiscountOption(
        source_kind="bitrix_promo",
        source_record_id=int(lookup["discount_id"]) if lookup.get("discount_id") else None,
        code=str(lookup.get("promo") or code),
        title=str(lookup.get("discount_name") or "Промокод Bitrix / Bitrix promo"),
        status=status,
        is_applicable=is_applicable,
        is_personal=True,
        is_stackable=False,
        calculation_mode=calculation_mode,
        discount_percent=discount_percent,
        discount_amount=discount_amount,
        currency=str(quote.get("currency")) if quote and quote.get("currency") else None,
        estimated_discount_amount=estimated_discount_amount,
        estimated_total_after=estimated_total_after,
        reason=reason,
    )


def _apply_discount_option(option: ResolvedDiscountOption, *, subtotal: Decimal, discountable_subtotal: Decimal, sequence: int) -> tuple[dict, Decimal]:
    applied_amount = estimate_discount_amount(
        subtotal=discountable_subtotal,
        calculation_mode=option.calculation_mode,
        discount_percent=option.discount_percent,
        discount_amount=option.discount_amount,
    ) or Decimal("0.00")
    applied_amount = min(discountable_subtotal, quantize_money(applied_amount) or Decimal("0.00"))
    next_total = quantize_money(max(Decimal("0.00"), subtotal - applied_amount)) or Decimal("0.00")
    payload = asdict(option)
    payload.update(
        {
            "sequence": sequence,
            "applied_discount_amount": applied_amount,
            "subtotal_before": discountable_subtotal,
            "subtotal_after": next_total,
        }
    )
    return payload, next_total


def _stack_discount_options(*, selected_option: ResolvedDiscountOption | None, subtotal: Decimal, discountable_subtotal: Decimal) -> tuple[list[dict], Decimal, Decimal]:
    if selected_option is None or not selected_option.is_applicable:
        return [], Decimal("0.00"), subtotal

    application, total_after_discount = _apply_discount_option(
        selected_option,
        subtotal=subtotal,
        discountable_subtotal=discountable_subtotal,
        sequence=1,
    )
    discount_total = quantize_money(subtotal - total_after_discount) or Decimal("0.00")
    return [application], discount_total, total_after_discount


async def resolve_benefits_for_user(
    db: AsyncSession,
    *,
    user: User,
    entered_code: str | None = None,
    subtotal: Decimal | None = None,
    discountable_subtotal: Decimal | None = None,
    delivery_total: Decimal | None = None,
    currency: str | None = None,
    quote_items: list[dict] | None = None,
    use_bonus_rubles: bool = False, bonus_rubles_to_use: Decimal | None = None,
    reward_mode: str | None = None,
    mobile_welcome: bool = False,
    promotion_plan=None,
) -> dict:
    normalized_code = lower_optional_str(entered_code)
    trimmed_code = optional_str(entered_code)
    effective_subtotal, effective_discountable_subtotal, subtotal_source = await _resolve_subtotals(
        db,
        user_id=user.id,
        explicit_subtotal=subtotal,
        explicit_discountable_subtotal=discountable_subtotal,
    )
    referral_profile = await ensure_default_reward_program(db, user=user)
    authoritative = moysklad_program_is_authoritative(referral_profile)
    explicit_referral = reward_mode == "order_referral" and bool(trimmed_code)
    if LOYALTY_USE_SETTLEMENT_BALANCE and not authoritative and (explicit_referral or (
        getattr(user, "moysklad_counterparty_id", None) and (trimmed_code or user.promo_code)
    )):
        raise HTTPException(409, "Сначала подтвердите программу лояльности в МойСкладе.")
    if referral_profile.reward_program_selection_source == "registration" and LOYALTY_USE_SETTLEMENT_BALANCE:
        raise HTTPException(503, "Программа ещё синхронизируется с МойСкладом. Повторите расчёт позже.")
    if authoritative:
        if not getattr(user, "moysklad_counterparty_id", None):
            raise HTTPException(409, "Не подтверждена карточка покупателя в МойСкладе.")
        from .settlement import get_account_settlement
        account = await get_account_settlement(user.moysklad_counterparty_id)
        if account.status != "fresh":
            raise HTTPException(503, "Не удалось обновить условия МойСклада. Повторите расчёт позже.")
    reward_program = normalize_reward_program(referral_profile.reward_program) or "bonus"
    if not authoritative and (optional_str(user.promo_code) or reward_program == "partner"):
        remote_program_profile = await refresh_program_profile_from_bitrix(
            db,
            user=user,
        )
        if remote_program_profile is None:
            refresh_profile_discount(
                referral_profile,
                has_promo_code=bool(optional_str(user.promo_code)),
            )
    else:
        refresh_profile_discount(
            referral_profile,
            has_promo_code=bool(optional_str(user.promo_code)),
        )
    bonus_wallet = await get_user_moysklad_bonus_wallet(user)
    automatic_settlement = (LOYALTY_USE_SETTLEMENT_BALANCE and authoritative
        and (referral_profile.reward_program_snapshot or {}).get("moysklad_program_code") in {1, 2})
    if automatic_settlement:
        if not bonus_wallet.is_loaded or not bonus_wallet.is_settlement:
            raise HTTPException(503, "Не удалось обновить баланс МойСклада. Повторите расчёт позже.")
        # Robots 05/06 always apply the available balance. Old clients cannot
        # select a partial amount or opt out while those robots own settlement.
        use_bonus_rubles = True
        bonus_rubles_to_use = None
    # Old clients may still send reward_mode/code from a previous program.
    # The confirmed program determines the benefit; keep promo history intact.
    active_reward_program = normalize_reward_program(referral_profile.reward_program) or "bonus"
    order_referrer = None
    promo_percent = None
    accounting = referral_profile.reward_program_snapshot or {}
    if authoritative and (active_reward_program == "partner" or explicit_referral):
        attached = ms_referrer_code(account.referrer_promo_code)
        candidate = trimmed_code or attached
        if candidate:
            if attached and candidate.casefold() != attached.casefold():
                raise HTTPException(409, "У вас уже закреплён другой промокод. Для смены обратитесь в поддержку.")
            if accounting.get("moysklad_program_code") == 0 and getattr(account, "balance_rubles", None) != Decimal("0"):
                raise HTTPException(409, "Перед сменой программы нужно сверить баланс с менеджером.")
            order_referrer = await resolve_ms_referrer(candidate, buyer_id=user.moysklad_counterparty_id)
            check_company_threshold(code=order_referrer.code, program=accounting.get("moysklad_program_code"),
                                    incoming=attached, spend=getattr(account, "total_purchases_rubles", None))
            promo_percent = MIN_PARTICIPANT_DISCOUNT_PERCENT
            if attached and active_reward_program == "partner":
                promo_percent = max(promo_percent, referral_profile.current_discount_percent)
            active_reward_program = "partner"
            trimmed_code = order_referrer.code
    effective_code = None
    if active_reward_program == "partner":
        effective_code = trimmed_code if authoritative else (trimmed_code or ms_referrer_code(user.promo_code))
    normalized_code = lower_optional_str(trimmed_code) if active_reward_program == "partner" else None
    resolved_reward_mode = REWARD_MODE_PROMO if active_reward_program == "partner" else REWARD_MODE_CASHBACK
    bitrix_option = None
    app_referral_option = (
        _build_app_referral_option(
            referral_profile,
            user=user,
            subtotal=effective_subtotal,
            discountable_subtotal=effective_discountable_subtotal,
            order_referrer=order_referrer, percent=promo_percent,
        )
        if effective_code or active_reward_program == "partner" or referral_profile.reward_program_selection_source == "moysklad"
        else None
    )
    if not authoritative and bitrix_promo_configured() and effective_code:
        client = BitrixPromoClient()
        try:
            lookup = await client.lookup(effective_code)
            resolved_quote_items = quote_items
            if resolved_quote_items is None:
                resolved_quote_items = _basket_quote_items(await get_basket_by_user_id(db, user.id))
            quote = (
                await client.quote(
                    promo=effective_code,
                    items=resolved_quote_items,
                    user_email=user.email,
                )
                if resolved_quote_items
                else None
            )
            bitrix_option = _build_bitrix_promo_option(
                code=effective_code,
                lookup=lookup,
                quote=quote,
                subtotal=effective_subtotal,
                discountable_subtotal=effective_discountable_subtotal,
                fixed_discount_percent=None,
            )
        except BitrixPromoError as error:
            if error.status_code >= 500:
                raise HTTPException(
                    status_code=503,
                    detail="Расчёт промокода временно недоступен / Promo calculation is temporarily unavailable",
                ) from error

    personal_discount_candidates = [
        option
        for option in (bitrix_option, app_referral_option)
        if option is not None and option.is_applicable
    ]
    personal_discount = (
        max(personal_discount_candidates, key=best_option_key)
        if personal_discount_candidates
        else None
    )
    available_discount_options = (
        [personal_discount] if personal_discount is not None and personal_discount.is_applicable else []
    )
    best_discount = max(available_discount_options, key=best_option_key) if available_discount_options else None
    code_matches = []
    for option in (bitrix_option, app_referral_option):
        if option is not None and normalized_code and lower_optional_str(option.code) == normalized_code:
            code_matches.append(option)

    applicable_code_matches = [option for option in code_matches if option.is_applicable]
    selected_option = max(applicable_code_matches, key=best_option_key) if applicable_code_matches else personal_discount
    stacked_discount_options, stacked_discount_amount, total_after_discounts = _stack_discount_options(
        selected_option=selected_option,
        subtotal=effective_subtotal,
        discountable_subtotal=effective_discountable_subtotal,
    )
    priced_items = []
    if selected_option and selected_option.source_kind == "app_referral" and selected_option.discount_percent:
        local_items = quote_items if quote_items is not None else _basket_quote_items(await get_basket_by_user_id(db, user.id))
        rounded_discount = await _rounded_personal_discount(db, local_items,
            selected_option.discount_percent, subtotal=effective_subtotal, priced_items=priced_items)
        if rounded_discount is not None:
            stacked_discount_amount = rounded_discount
            total_after_discounts = effective_subtotal - rounded_discount
            stacked_discount_options[0].update(applied_discount_amount=rounded_discount,
                estimated_discount_amount=rounded_discount, estimated_total_after=total_after_discounts,
                subtotal_after=total_after_discounts)
    if promotion_plan and any(entry.rules.discount for entry in promotion_plan.applied):
        from src.app.services.checkout_promotions import proportion
        if priced_items:
            net = {item["variant_id"]: Decimal(item["line_total"]) for item in priced_items}
        else:
            net = {key: line.subtotal for key, line in promotion_plan.lines.items()}
            shares = proportion(stacked_discount_amount, {key: amount for key, amount in net.items()
                                if product_is_discountable(promotion_plan.lines[key].variant.product)})
            net = {key: amount - shares.get(key, 0) for key, amount in net.items()}
        if sum(net.values()) != total_after_discounts or net.keys() != promotion_plan.lines.keys():
            raise HTTPException(409, "Состав или цены изменились. Обновите оформление заказа.")
        net, campaign_discounts = promotion_plan.merchandise_discounts(net)
        for entry, amount in campaign_discounts:
            option = ResolvedDiscountOption(source_kind="checkout_promotion", source_record_id=entry.id,
                source_external_id=str(entry.id), code=None, title=entry.title[:120], status="available",
                is_applicable=True, is_personal=False, is_stackable=True, calculation_mode="fixed_amount",
                discount_percent=None, discount_amount=amount, currency="RUB", estimated_discount_amount=amount,
                estimated_total_after=total_after_discounts-amount, reason=None)
            application, total_after_discounts = _apply_discount_option(option, subtotal=total_after_discounts,
                discountable_subtotal=total_after_discounts, sequence=len(stacked_discount_options)+1)
            stacked_discount_options.append(application)
            stacked_discount_amount += amount
        priced_items = [{"variant_id": key, "quantity": line.quantity, "line_total": str(net[key]),
                         "unit_price": str(quantize_money(net[key] / line.quantity))}
                        for key, line in promotion_plan.lines.items()]
    welcome_available, welcome_expires = Decimal("0"), None
    if mobile_welcome and (currency or "RUB").upper() == "RUB":
        from .app_welcome import KIND, discount, wallet
        credit, welcome_available = await wallet(db, user.id)
        welcome_expires = credit.expires_at if credit else None
        amount = discount(welcome_available, total_after_discounts)
        if amount > 0:
            option = ResolvedDiscountOption(source_kind=KIND, source_record_id=credit.id, code=None,
                title="Приветственные бонусы", status="available", is_applicable=True, is_personal=True,
                is_stackable=True, calculation_mode="fixed_amount", discount_percent=None, discount_amount=amount,
                currency="RUB", estimated_discount_amount=amount, estimated_total_after=total_after_discounts-amount,
                reason=None)
            application, total_after_discounts = _apply_discount_option(option, subtotal=total_after_discounts,
                discountable_subtotal=total_after_discounts, sequence=len(stacked_discount_options)+1)
            stacked_discount_options.append(application)
            stacked_discount_amount += amount
    delivery = max(Decimal("0.00"), quantize_money(delivery_total) or Decimal("0.00"))
    payable_before_balance = total_after_discounts + delivery
    bonus_subtotal = payable_before_balance if bonus_wallet.is_settlement else total_after_discounts
    bonus_points, bonus_rubles = bonus_spend_for_subtotal(
        bonus_wallet,
        bonus_subtotal,
    )
    if use_bonus_rubles and bonus_rubles_to_use is not None:
        requested = quantize_money(bonus_rubles_to_use)
        if requested is None or not requested.is_finite() or requested < 0 or requested > bonus_rubles:
            raise HTTPException(409, "Выбранная сумма превышает доступный баланс или сумму заказа. Обновите расчёт.")
        bonus_rubles = requested
        bonus_points = int(requested.to_integral_value(rounding="ROUND_CEILING"))
    bonus_option = (
        ResolvedDiscountOption(
            source_kind="moysklad_settlement" if bonus_wallet.is_settlement else "moysklad_bonus",
            source_record_id=None,
            source_external_id=str(bonus_wallet.counterparty_id if bonus_wallet.is_settlement else bonus_wallet.program_id),
            code=None,
            title="Оплата с баланса" if bonus_wallet.is_settlement else "Бонусные рубли",
            status="available" if bonus_points > 0 else "not_applicable",
            is_applicable=bonus_points > 0,
            is_personal=True,
            is_stackable=True,
            calculation_mode="fixed_amount",
            discount_percent=None,
            discount_amount=bonus_rubles,
            currency="RUB",
            estimated_discount_amount=bonus_rubles,
            estimated_total_after=quantize_money(bonus_subtotal - bonus_rubles),
            reason=None if bonus_points > 0 else "Бонусные рубли недоступны для этой корзины",
            benefit_units=Decimal(bonus_points),
            benefit_unit_name="rubles" if bonus_wallet.is_settlement else "points",
        )
        if bonus_wallet.program_id is not None or bonus_wallet.is_settlement
        else None
    )
    if use_bonus_rubles and bonus_option is not None and (bonus_option.is_applicable or automatic_settlement):
        bonus_application, _ = _apply_discount_option(
            bonus_option,
            subtotal=bonus_subtotal,
            discountable_subtotal=bonus_subtotal,
            sequence=len(stacked_discount_options) + 1,
        )
        # Keep the legacy goods subtotal nonnegative; cash_total also covers delivery.
        total_after_discounts = max(Decimal("0.00"), total_after_discounts - bonus_rubles)
        stacked_discount_options.append(bonus_application)
        stacked_discount_amount = (
            quantize_money(stacked_discount_amount + bonus_rubles) or Decimal("0.00")
        )
    cashback_eligible = (active_reward_program == "bonus"
        and (referral_profile.reward_program_snapshot or {}).get("moysklad_program_code") != 0)
    cashback_earned_points = cashback_points_for_amount(total_after_discounts) if cashback_eligible else 0
    pending_bonus_points = await pending_loyalty_bonus_points(db, user_id=user.id)
    pending_bonus_rubles = (
        quantize_money(
            Decimal(pending_bonus_points) / Decimal(max(1, bonus_wallet.spend_rate_points_to_ruble))
        )
        or Decimal("0.00")
    )
    resolved_currency = preferred_currency(requested_currency=currency, available_options=available_discount_options)

    unresolved_code_reason = None
    if active_reward_program == "partner" and trimmed_code and not code_matches:
        unresolved_code_reason = "Промокод не найден или неактивен / Promo code was not found or is not active"
    elif active_reward_program == "partner" and trimmed_code and code_matches and not applicable_code_matches:
        unresolved_code_reason = code_matches[0].reason

    return {
        "referral_profile_id": referral_profile.id,
        "reward_program": active_reward_program,
        "program_selection_required": reward_program_selection_required(referral_profile),
        "reward_mode": resolved_reward_mode,
        "subtotal_source": subtotal_source,
        "basket_subtotal": effective_subtotal,
        "currency": resolved_currency,
        "entered_code": trimmed_code if active_reward_program == "partner" else None,
        "ms_referrer_id": str(order_referrer.id) if order_referrer and order_referrer.id else None,
        "ms_order_promo": order_referrer.code if order_referrer else None,
        "ms_promo_buyer_id": str(user.moysklad_counterparty_id) if order_referrer else None,
        "ms_promo_buyer_state": ({
            "program": accounting.get("moysklad_program_code"),
            "incoming": attached,
            "discount": accounting.get("moysklad_discount_percent"),
        } if order_referrer else None),
        "entered_code_matches": serialize_options(code_matches),
        "unresolved_code_reason": unresolved_code_reason,
        "available_discount_options": serialize_options(available_discount_options),
        "personal_discount": asdict(personal_discount) if personal_discount is not None else None,
        "best_discount": asdict(best_discount) if best_discount is not None else None,
        "stacked_discount_options": stacked_discount_options,
        "priced_items": priced_items,
        "welcome_balance_rubles": welcome_available,
        "welcome_expires_at": welcome_expires,
        "stacked_discount_amount": stacked_discount_amount,
        "total_after_discounts": total_after_discounts,
        "cash_total": payable_before_balance - (bonus_rubles if use_bonus_rubles else Decimal("0.00")) if delivery_total is not None else None,
        "bonus_option": asdict(bonus_option) if bonus_option is not None else None,
        "bonus_balance_points": bonus_wallet.balance_points + (0 if LOYALTY_USE_SETTLEMENT_BALANCE else pending_bonus_points),
        "bonus_balance_rubles": bonus_wallet.balance_rubles + (Decimal("0.00") if LOYALTY_USE_SETTLEMENT_BALANCE else pending_bonus_rubles),
        "bonus_pending_points": pending_bonus_points,
        "bonus_pending_rubles": pending_bonus_rubles,
        "bonus_program_name": bonus_wallet.program_name,
        "settlement_counterparty_id": str(bonus_wallet.counterparty_id) if bonus_wallet.is_settlement else None,
        "settlement_balance_rubles": bonus_wallet.balance_rubles if bonus_wallet.is_settlement else None,
        "bonus_max_paid_rate_percent": bonus_wallet.max_paid_rate_percent,
        "use_bonus_rubles": use_bonus_rubles,
        "balance_redemption_mode": "automatic" if automatic_settlement else "explicit",
        "bonus_applied_points": bonus_points if use_bonus_rubles else 0,
        "bonus_applied_rubles": bonus_rubles if use_bonus_rubles else Decimal("0.00"),
        "cashback_percent": Decimal(str(max(0, min(100, int(LOYALTY_ORDER_CASHBACK_PERCENT))))) if cashback_eligible else Decimal("0"),
        "cashback_earned_points": cashback_earned_points,
        "cashback_expires_in_days": 0 if LOYALTY_USE_SETTLEMENT_BALANCE else max(1, int(LOYALTY_BONUS_LIFETIME_DAYS)),
    }
