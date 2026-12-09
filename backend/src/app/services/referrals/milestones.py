"""Event-driven loyalty milestones. Only an explicit acceptance changes program."""
from decimal import Decimal
import re

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from config import LOYALTY_COMPANY_PROMO_CODE, LOYALTY_USE_SETTLEMENT_BALANCE
from src.app.services.benefits.settlement import (
    OWN_PROMO_ATTRIBUTE_ID, PROGRAM_ATTRIBUTE_ID, PROGRAM_NAMES, REFERRER_ATTRIBUTE_ID,
    DISCOUNT_ATTRIBUTE_ID, get_account_settlement,
)
from src.app.services.benefits.settlement_cache import invalidate_account_settlement
from src.app.services.benefits.settlement_schemas import ms_referrer_code
from src.app.services.orders.settlement_payment import settlement_lock
from src.database.models import PersonalPromoClaim, User
from src.integrations.moysklad.client import get_moysklad_client
from .calculations import MIN_PERSONAL_DISCOUNT_SPEND, PARTNER_UNLOCK_SPEND
from .ms_codes import find_ms_code_owners
from .order_attribution import lock_order_referrer, require_no_competing_referral
from .registration import _attribute_builder


def _result(program, total, own, incoming):
    company = (LOYALTY_COMPANY_PROMO_CODE or "").strip()
    offer = bool(company and program == 1 and total >= MIN_PERSONAL_DISCOUNT_SPEND
                 and (not incoming or incoming.casefold() == company.casefold()))
    return {"offer_partner": offer, "own_promo_code": own or None,
            "company_promo_code": company if offer else None, "own_code_eligible": total >= PARTNER_UNLOCK_SPEND}


def _card(card, cid):
    if not card or str(card.get("id")) != str(cid) or card.get("archived"):
        raise ValueError("Wrong or archived counterparty")
    attrs = {a["id"]: a.get("value") for a in card.get("attributes", [])}
    program = PROGRAM_NAMES.get(str((attrs.get(PROGRAM_ATTRIBUTE_ID) or {}).get("name", "")).strip().casefold())
    minor = Decimal(str(card["salesAmount"]))
    if program is None or not minor.is_finite() or minor < 0 or minor != minor.to_integral_value():
        raise ValueError("Unverified program or purchase total")
    discount = attrs.get(DISCOUNT_ATTRIBUTE_ID)
    if isinstance(discount, dict):
        discount = discount["name"]
    rate = Decimal(str(discount or 0).strip().removesuffix("%").strip().replace(",", "."))
    if not rate.is_finite() or not 0 <= rate <= 100:
        raise ValueError("Unverified accounting discount")
    return (program, minor / 100, (attrs.get(OWN_PROMO_ATTRIBUTE_ID) or "").strip(),
            ms_referrer_code(attrs.get(REFERRER_ATTRIBUTE_ID)) or "", rate)


async def _update_locked(client, cid, *, accept):
    first = _card(await client.get_counterparty(cid), cid)
    program, total, own, incoming, rate = first
    state = _result(program, total, own, incoming)
    company = (LOYALTY_COMPANY_PROMO_CODE or "").strip()
    transition = accept and state["offer_partner"]
    if accept and not transition and not (program == 2 and company and incoming.casefold() == company.casefold()):
        raise HTTPException(409, "Условия программы изменились. Обновите профиль.")
    if not transition:
        return state
    if await find_ms_code_owners(company, client):
        raise HTTPException(409, "Код компании совпадает с личным промокодом. Обратитесь в поддержку.")
    if rate > 20:
        raise HTTPException(409, "У клиента особые условия скидки. Обратитесь в поддержку.")
    attribute = await _attribute_builder(client)
    new_rate = max(Decimal(3), rate)
    patch = [await attribute(PROGRAM_ATTRIBUTE_ID, code=2),
             await attribute(REFERRER_ATTRIBUTE_ID, text=company),
             await attribute(DISCOUNT_ATTRIBUTE_ID, number=new_rate)]
    if _card(await client.get_counterparty(cid), cid) != first:
        raise HTTPException(409, "Карточка обновилась. Повторите проверку.")
    try:
        await client._update_entity("counterparty", cid, {"attributes": patch})
        p, spend, actual, ref, actual_rate = _card(await client.get_counterparty(cid), cid)
        if (actual, p, ref, actual_rate) != (own, 2, company, new_rate):
            raise ValueError("Loyalty update was not confirmed")
        return _result(p, spend, actual, ref)
    finally:
        await invalidate_account_settlement(cid)


async def check_milestones(db, *, user, accept=False):
    cid = user.moysklad_counterparty_id
    if not user.is_verified or not cid or not LOYALTY_USE_SETTLEMENT_BALANCE:
        if accept:
            raise HTTPException(409, "Для смены программы нужен подтверждённый профиль МойСклад.")
        return _result(None, 0, None, None)
    if not accept:
        view = await get_account_settlement(cid)
        if view.status != "fresh" or view.total_purchases_rubles is None or view.loyalty_program not in (0, 1, 2):
            raise HTTPException(503, "Не удалось проверить покупки в МойСклад. Повторите позже.")
        return _result(view.loyalty_program, view.total_purchases_rubles, view.own_promo_code, view.referrer_promo_code)
    async with settlement_lock(cid):
        linked = (await db.scalars(select(User.id).where(User.moysklad_counterparty_id == cid).limit(2))).all()
        if linked != [user.id]:
            raise HTTPException(409, "Нужна сверка привязки карточки МойСклад.")
        if accept:
            await lock_order_referrer(db, cid)
            await require_no_competing_referral(db, cid, LOYALTY_COMPANY_PROMO_CODE or "")
        try:
            return await _update_locked(get_moysklad_client(), cid, accept=accept)
        except (ValueError, TypeError, KeyError, RuntimeError, AttributeError, ArithmeticError, httpx.HTTPError) as exc:
            raise HTTPException(503, "МойСклад не подтвердил изменение. Обновите профиль.") from exc


def _personal_code(value):
    code = value.strip()
    if (not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9_-]{2,31}", code)
            or code.casefold() in {"null", "none", "undefined", "not_set", "не_указан", "не_указано"}):
        raise HTTPException(422, "Используйте от 3 до 32 букв, цифр, дефисов или знаков подчёркивания.")
    return code


async def _reserve_personal_code(db, cid, code):
    key = code.casefold()
    await db.execute(insert(PersonalPromoClaim).values(code_key=key, code=code, counterparty_id=cid)
                     .on_conflict_do_nothing())
    row = await db.get(PersonalPromoClaim, key)
    if row is None:
        raise HTTPException(409, "У вас уже есть начатое создание промокода. Повторите с тем же кодом.")
    if row.counterparty_id != cid:
        raise HTTPException(409, "Этот промокод уже занят.")
    # Keep the claim if the remote write succeeds but its reply is lost.
    canonical = row.code
    await db.commit()
    return canonical


async def _claim_personal_code(db, cid, code, client):
    first = _card(await client.get_counterparty(cid), cid)
    program, spend, own, referrer, rate = first
    if own and own.casefold() != code.casefold():
        raise HTTPException(409, "У вас уже есть личный промокод. Мы его не меняли.")
    if not own and spend < PARTNER_UNLOCK_SPEND:
        raise HTTPException(409, "Личный промокод доступен после 100 000 ₽ личных покупок.")
    if code.casefold() == (LOYALTY_COMPANY_PROMO_CODE or "").strip().casefold():
        raise HTTPException(409, "Этот промокод уже занят.")
    owners = await find_ms_code_owners(code, client, include_archived=True)
    if set(owners) - {cid}:
        raise HTTPException(409, "Этот промокод уже занят.")
    if own:
        if set(owners) != {cid}:
            raise ValueError("Code ownership is not confirmed")
        return _result(program, spend, own, referrer)
    if owners:
        raise ValueError("Inconsistent own promo lookup")
    canonical = await _reserve_personal_code(db, cid, code)
    attribute = await _attribute_builder(client)
    patch = await attribute(OWN_PROMO_ATTRIBUTE_ID, text=canonical)
    if _card(await client.get_counterparty(cid), cid) != first:
        raise HTTPException(409, "Карточка обновилась. Повторите проверку.")
    try:
        await client._update_entity("counterparty", cid, {"attributes": [patch]})
        p, total, actual, ref, actual_rate = _card(await client.get_counterparty(cid), cid)
        owners = await find_ms_code_owners(canonical, client, include_archived=True)
        if (actual, p, ref, actual_rate) != (canonical, program, referrer, rate) or set(owners) != {cid}:
            raise ValueError("Code ownership is not confirmed")
        return _result(p, total, actual, ref)
    finally:
        await invalidate_account_settlement(cid)


async def claim_personal_code(db, *, user, code):
    cid = user.moysklad_counterparty_id
    if not user.is_verified or not cid or not LOYALTY_USE_SETTLEMENT_BALANCE:
        raise HTTPException(409, "Для создания промокода нужен подтверждённый профиль МойСклад.")
    canonical = _personal_code(code)
    async with settlement_lock(cid):
        linked = (await db.scalars(select(User.id).where(User.moysklad_counterparty_id == cid).limit(2))).all()
        if linked != [user.id]:
            raise HTTPException(409, "Нужна сверка привязки карточки МойСклад.")
        try:
            return await _claim_personal_code(db, cid, canonical, get_moysklad_client())
        except (ValueError, TypeError, KeyError, RuntimeError, AttributeError, ArithmeticError, httpx.HTTPError) as exc:
            raise HTTPException(503, "МойСклад не подтвердил создание. Повторите с тем же промокодом.") from exc
