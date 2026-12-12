import hashlib
import json
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import Text, cast, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import config
from src.database.models import AIChat, AIMessage, Attachment, CustomerConsent, User
from src.database.models.ai.companion import AICompanionDialogue, AICompanionEntry, AICompanionEvent, AICompanionOperation, AICompanionPlan, AICompanionProfile, AICompanionReminder, AIProviderResource
from src.app.services.ai.data_consent import AI_DATA_CONSENT_VERSION, MENTOR_AI_CONSENT_PURPOSE, AIDataConsentPayload, get_ai_data_consent, persist_ai_data_consent
from . import health_notes
from .course_catalog import available_course_products
from .course_preview import course_plan_digest, read_course_preview
from .domain import calculate_nutrition, convert_amount, package_count, parse_package, schedule_events
from .nutrition import calculate_onboarding_nutrition
from .schemas import Action, CourseCatalogPlan, CourseProgram, CourseTrackingPlan, EntryData, Nutrition, PlanData, ProfileData, Proposal, Settings
from .timezones import normalize_timezone, timezone_info

MENTOR_AI_CONSENT_VERSION = "mentor-ai-v1"


def now_utc():
    return datetime.now(timezone.utc)


def dump(row, *, exclude=()):
    if row is None:
        return None
    return {column.name: (value.isoformat() if isinstance(value := getattr(row, column.name), datetime) else value)
            for column in row.__table__.columns if column.name not in exclude}


async def profile_for(db: AsyncSession, user_id: int):
    return (await db.execute(select(AICompanionProfile).where(AICompanionProfile.user_id == user_id).execution_options(populate_existing=True))).scalar_one_or_none()


async def consent_for(db, user_id):
    return (await db.execute(select(CustomerConsent).where(CustomerConsent.user_id == user_id, CustomerConsent.purpose == "ai_companion", CustomerConsent.channel == "app"))).scalar_one_or_none()


def consent_is_current(consent):
    return bool(consent and consent.is_granted and consent.policy_version == config.AI_COMPANION_CONSENT_VERSION)


async def ensure_default_profile(db, user_id, device_timezone=None):
    """All native customers start in companion mode, without granting consent for them."""
    profile = await profile_for(db, user_id)
    if profile is not None:
        return profile  # Preserve an explicit opt-out and all existing data/settings.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    profile = await profile_for(db, user_id)
    if profile is None:
        consent = await consent_for(db, user_id)
        settings = Settings(timezone=device_timezone) if device_timezone else Settings()
        profile = AICompanionProfile(user_id=user_id, enabled=consent is None or consent.is_granted, data={}, settings=settings.model_dump(mode="json"), target_history=[])
        db.add(profile)
        await db.flush()
    return profile


async def sync_device_timezone(db, user_id, value):
    """Technical device setting only: never rewrite history, consent or course instants."""
    zone = normalize_timezone(value)
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    profile = await profile_for(db, user_id)
    if profile is None or profile.settings.get("timezone") == zone:
        return False
    profile.settings = {**profile.settings, "timezone": zone}
    # Do not increment the personal-data version: travel does not invalidate
    # pending profile/plan cards. The same user lock serializes settings writes.
    await db.execute(update(AICompanionReminder).where(
        AICompanionReminder.user_id == user_id, AICompanionReminder.kind.notin_(["course", "mobile"]),
        AICompanionReminder.status == "pending", AICompanionReminder.message_id.is_(None),
        AICompanionReminder.attempts == 0,
    ).values(status="cancelled"))
    await db.flush()
    if profile.enabled and consent_is_current(await consent_for(db, user_id)):
        from .jobs import schedule_recurring
        await schedule_recurring(db, profile, now_utc())
        await db.flush()
    return True


async def require_consent(db, user_id):
    consent = await consent_for(db, user_id)
    if not consent_is_current(consent):
        raise HTTPException(409, "Подтвердите согласие при сохранении личных данных")


async def mentor_ai_consent_row(db, user_id):
    return await db.scalar(select(CustomerConsent).where(CustomerConsent.user_id == user_id,
        CustomerConsent.purpose == MENTOR_AI_CONSENT_PURPOSE, CustomerConsent.channel == "app"))


async def mentor_ai_consent_status(db, user_id):
    row = await mentor_ai_consent_row(db, user_id)
    granted = bool(row and row.is_granted and row.policy_version == MENTOR_AI_CONSENT_VERSION
                   and consent_is_current(await consent_for(db, user_id)) and (await get_ai_data_consent(db, user_id))["granted"])
    return {"version": MENTOR_AI_CONSENT_VERSION, "granted": granted}


async def require_mentor_ai_consent(db, user_id):
    if not (await mentor_ai_consent_status(db, user_id))["granted"]:
        raise HTTPException(403, "Подтвердите согласие при входе в Наставника")


async def grant_mentor_ai_consent(db, user_id, version, adult_confirmed, device_timezone=None):
    if version != MENTOR_AI_CONSENT_VERSION or not adult_confirmed:
        raise HTTPException(422, "Подтвердите совершеннолетие и актуальное согласие")
    await persist_ai_data_consent(db, user_id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
    await grant_consent(db, user_id, Action(kind="enable", request_key="mentor-consent",
        consent_version=config.AI_COMPANION_CONSENT_VERSION, adult_confirmed=True))
    row = await mentor_ai_consent_row(db, user_id)
    if row is None:
        row = CustomerConsent(user_id=user_id, purpose=MENTOR_AI_CONSENT_PURPOSE, channel="app", source="app")
        db.add(row)
    row.is_granted, row.policy_version, row.granted_at, row.revoked_at = True, version, now_utc(), None
    row.last_changed_at = row.granted_at
    profile = await ensure_default_profile(db, user_id, device_timezone)
    if not profile.enabled:
        profile.enabled = True
        profile.version += 1
    await db.flush()


async def grant_consent(db, user_id, action):
    if action.consent_version != config.AI_COMPANION_CONSENT_VERSION or not action.adult_confirmed:
        raise HTTPException(422, "Необходимо подтвердить совершеннолетие и актуальное согласие")
    consent = await consent_for(db, user_id)
    if consent is None:
        consent = CustomerConsent(user_id=user_id, purpose="ai_companion", channel="app", source="app")
        db.add(consent)
    consent.is_granted, consent.policy_version, consent.granted_at, consent.revoked_at = True, action.consent_version, now_utc(), None
    consent.last_changed_at = now_utc()
    await db.flush()


async def revoke_consent(db, user_id):
    # Also remember opt-outs made before the first saved personal record.
    consent = await consent_for(db, user_id)
    if consent is None:
        consent = CustomerConsent(user_id=user_id, purpose="ai_companion", channel="app", source="app", policy_version=config.AI_COMPANION_CONSENT_VERSION)
        db.add(consent)
    consent.is_granted, consent.revoked_at, consent.last_changed_at = False, now_utc(), now_utc()
    if sharing := await mentor_ai_consent_row(db, user_id):
        sharing.is_granted, sharing.revoked_at, sharing.last_changed_at = False, now_utc(), now_utc()
    await db.flush()


async def require_chat_consent(db, user_id, profile):
    consent = await consent_for(db, user_id)
    # An empty default profile can chat and propose drafts immediately. Never
    # reuse previously saved personal state after consent expires or is revoked.
    if consent is None and not profile.data and not profile.target_history:
        return
    if not consent or not consent.is_granted or consent.policy_version != config.AI_COMPANION_CONSENT_VERSION:
        await require_consent(db, user_id)


async def assert_session_active(db, user_id, profile_id):
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    profile = await profile_for(db, user_id)
    if profile is None or profile.id != profile_id or not profile.enabled:
        raise HTTPException(409, "Сопровождение отключено или его данные удалены")
    await require_chat_consent(db, user_id, profile)
    return profile


async def current_plan(db: AsyncSession, user_id: int):
    return (await db.execute(select(AICompanionPlan).where(AICompanionPlan.user_id == user_id, AICompanionPlan.is_current.is_(True)).order_by(AICompanionPlan.id.desc()).limit(1))).scalar_one_or_none()


async def entries_for(db, user_id, start, end, kind=None, limit=200, *, course_checkins=False, query=None):
    stmt = select(AICompanionEntry).where(AICompanionEntry.user_id == user_id, AICompanionEntry.occurred_at >= start, AICompanionEntry.occurred_at < end)
    if kind:
        stmt = stmt.where(AICompanionEntry.kind == kind)
    if query:
        stmt = stmt.where(cast(AICompanionEntry.data, Text).icontains(query, autoescape=True))
    if course_checkins:
        stmt = stmt.where(AICompanionEntry.kind == "wellbeing", AICompanionEntry.data["course_checkin"].as_string().is_not(None))
    return list((await db.execute(stmt.order_by(AICompanionEntry.occurred_at.desc(), AICompanionEntry.id.desc()).limit(limit))).scalars().all())


async def latest_weight(db, user_id, now=None):
    return (await db.execute(select(AICompanionEntry).where(
        AICompanionEntry.user_id == user_id, AICompanionEntry.kind == "weight",
        AICompanionEntry.occurred_at <= (now or now_utc()),
    ).order_by(AICompanionEntry.occurred_at.desc(), AICompanionEntry.id.desc()).limit(1))).scalar_one_or_none()


async def favorite_meals_for(db, user_id):
    profile = await profile_for(db, user_id)
    if profile is None or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    await require_consent(db, user_id)
    rows = list((await db.execute(select(AICompanionEntry).where(
        AICompanionEntry.user_id == user_id, AICompanionEntry.kind == "meal",
        AICompanionEntry.data["favorite"].as_boolean().is_(True),
        AICompanionEntry.occurred_at <= now_utc(),
    ).order_by(AICompanionEntry.occurred_at.desc(), AICompanionEntry.id.desc()).limit(201))).scalars())
    return {"entries": [dump(row) for row in rows[:200]], "limit": 200, "may_have_more": len(rows) > 200}


async def summary_for(db, user_id, start, end):
    from .mentor import progress_totals
    # Totals use the complete bounded period, not the UI's paginated entries.
    entries = await entries_for(db, user_id, start, min(end, now_utc() + timedelta(microseconds=1)), limit=10001)
    if len(entries) > 10000:
        raise HTTPException(422, "Слишком много записей; сократите период")
    meals = [e for e in entries if e.kind == "meal"]
    weights = sorted([e for e in entries if e.kind == "weight"], key=lambda e: (e.occurred_at, e.id))
    totals = {key: str(sum((Decimal(str(e.data["nutrition"][key])) for e in meals), Decimal(0))) for key in ("kcal", "protein", "fat", "carbs")}
    events = list((await db.execute(select(AICompanionEvent).where(AICompanionEvent.user_id == user_id, AICompanionEvent.scheduled_at >= start, AICompanionEvent.scheduled_at < end, AICompanionEvent.status != "cancelled"))).scalars().all())
    profile = await profile_for(db, user_id)
    zone = timezone_info(Settings.model_validate(profile.settings if profile else {}).timezone)
    return {"from": start.isoformat(), "to": end.isoformat(), "nutrition": totals, "water_ml": sum(e.data.get("water_ml") or 0 for e in entries if e.kind in {"meal", "water"}), "meals_logged": len(meals), "days_with_meals": len({e.occurred_at.astimezone(zone).date() for e in meals}), "weight_measurements": len(weights), "weight_change_kg": str(Decimal(weights[-1].data["weight_kg"]) - Decimal(weights[0].data["weight_kg"])) if len(weights) > 1 else None, "events": {status: sum(e.status == status for e in events) for status in ("done", "skipped", "pending")}, "coverage_note": "Итоги только по внесённым записям; отсутствие записи не означает отсутствие еды или выполненного действия.", **progress_totals(entries)}


async def get_state(db, user_id):
    from .mentor import dashboard
    from .photos import serialize_entries
    base = {"as_of": now_utc().isoformat(), "available": True, "consent_version": config.AI_COMPANION_CONSENT_VERSION,
            "dialogue_protocol": 2, "health_notes_available": health_notes.cipher() is not None}
    if not base["available"]:
        return base
    profile = await profile_for(db, user_id)
    if profile is None:
        return {**base, "consent_required": True, "profile": None, "plan": None, "events": [], "entries": [], "mentor": None}
    base["consent_required"] = not consent_is_current(await consent_for(db, user_id))
    settings = Settings.model_validate(profile.settings)
    now = now_utc()
    local = now.astimezone(timezone_info(settings.timezone))
    today = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    tomorrow = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(timezone.utc)
    events = list((await db.execute(select(AICompanionEvent).where(AICompanionEvent.user_id == user_id, AICompanionEvent.scheduled_at >= today, AICompanionEvent.scheduled_at < now + timedelta(days=7), AICompanionEvent.status != "cancelled").order_by(AICompanionEvent.scheduled_at).limit(100))).scalars().all())
    if profile.enabled and not base["consent_required"] and not settings.notifications_paused and {"rest", "unfinished"}.intersection(settings.mobile.topics):
        active = await db.scalars(select(AICompanionEntry).where(AICompanionEntry.user_id == user_id, AICompanionEntry.kind == "workout",
            AICompanionEntry.data["workout"]["status"].as_string() == "in_progress").order_by(AICompanionEntry.id.desc()).limit(51))
        base["open_workouts"] = [dump(e) for e in active]
    return {**base, "profile": dump(profile, exclude={"private_health_notes"}), "plan": dump(await current_plan(db, user_id)),
            "events": [dump(e) for e in events], "entries": await serialize_entries(db, user_id, await entries_for(db, user_id, today - timedelta(days=7), tomorrow, limit=100)), "today": await summary_for(db, user_id, today, tomorrow), "mentor": await dashboard(db, user_id)}


async def read_health_notes(db, user_id, source):
    profile = await profile_for(db, user_id)
    if not profile or not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    if profile.private_health_notes:
        await require_consent(db, user_id)
    excluded = {"lab_results", "medical_history"} if source == "course" else set()
    return {"notes": health_notes.read(profile.private_health_notes).model_dump(exclude=excluded),
            "version": profile.version, "profile_id": profile.id}


async def context_for(db, user_id):
    state = await get_state(db, user_id)
    if not state.get("profile") or not state["profile"]["enabled"]:
        return None
    profile = state["profile"]
    if state["consent_required"]:
        return {"as_of": now_utc().isoformat(), "profile": {}, "profile_version": profile["version"], "timezone": profile["settings"].get("timezone", "Europe/Moscow"), "active_plan": None, "today": None, "latest_weight": None, "upcoming_events": [], "pending_confirmations": [], "storage_consent_required": True}
    pending_messages = list((await db.execute(select(AIMessage).where(AIMessage.user_id == user_id, AIMessage.is_sensitive.is_(True), AIMessage.sender == "ai").order_by(AIMessage.id.desc()).limit(5))).scalars().all())
    pending = [card for message in pending_messages for card in (message.context_json or {}).get("companion_cards", []) if card.get("state") == "pending"][:3]
    now = now_utc()
    weights = await latest_weight(db, user_id, now)
    zone = timezone_info(Settings.model_validate(profile["settings"]).timezone)
    start = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    meals = await entries_for(db, user_id, start, now + timedelta(microseconds=1), "meal", limit=10001)
    recent = await entries_for(db, user_id, start - timedelta(days=7), now + timedelta(microseconds=1), limit=10001)
    return {"as_of": now.isoformat(), "pending_confirmations": [{"kind": c["kind"], "summary": c["summary"], "proposal": c["proposal"]} for c in pending], "profile": profile["data"], "profile_version": profile["version"], "timezone": profile["settings"].get("timezone", "Europe/Moscow"), "active_plan": {key: state["plan"][key] for key in ("id", "version", "status", "data")} if state["plan"] else None, "today": state["today"], "latest_weight": dump(weights), "upcoming_events": state["events"][:8],
        "confirmed_food_today": [dump(e) for e in meals], "remaining_nutrition": state["mentor"]["today"]["nutrition"]["remaining"],
        "recent_wellbeing": [dump(e) for e in recent if e.kind == "wellbeing"][:14],
        "recent_workouts": [dump(e) for e in recent if e.kind == "workout"][:14],
        "recent_measurements": [dump(e) for e in recent if e.kind == "measurement"][:14],
        "workout_plan": state["mentor"]["workout_plan"], "week": state["mentor"]["week"],
        "record_policy": "Only confirmed entries are actual. Pending proposals and workout targets are not consumption, completed exercise or measurements. Remaining nutrition is based on logged food only."}


async def nutrition_suggestion(db, user_id):
    profile = await profile_for(db, user_id)
    now = now_utc()
    weights = (await db.execute(select(AICompanionEntry).where(AICompanionEntry.user_id == user_id, AICompanionEntry.kind == "weight", AICompanionEntry.occurred_at <= now, AICompanionEntry.occurred_at >= now - timedelta(days=30)).order_by(AICompanionEntry.occurred_at.desc(), AICompanionEntry.id.desc()).limit(1))).scalar_one_or_none()
    if not profile or not weights:
        return {"available": False, "reason": "Заполните профиль и внесите вес за последние 30 дней."}
    try:
        return calculate_nutrition(ProfileData.model_validate(profile.data), Decimal(weights.data["weight_kg"]), eligibility_confirmed=Settings.model_validate(profile.settings).nutrition_auto_eligible)
    except (ValueError, KeyError, TypeError):
        return {"available": False, "reason": "Правила питания недоступны. Используйте ручной ввод."}


async def prepare_plan(db, plan, existing=None):
    if plan.source == "ai_recommended_plan":
        raise HTTPException(422, "Нельзя сохранять назначенный ИИ курс или дозировки. Внесите готовое назначение специалиста.")
    from src.database.models import Variant
    value = plan.model_copy(deep=True)
    previous = {item.get("variant_id"): item for item in existing.data["items"]} if existing else {}
    for item in value.items:
        if item.variant_id:
            variant = (await db.execute(select(Variant).options(selectinload(Variant.product)).where(Variant.id == item.variant_id, Variant.archived.is_(False)))).scalar_one_or_none()
            if variant is None or variant.product.archived or getattr(variant.product, "is_visible_in_app", True) is False:
                if item.variant_id in previous:
                    item.package_source_name = previous[item.variant_id].get("package_source_name")
                    continue  # Unavailable catalog rows must not destroy a user's course history.
                raise HTTPException(422, "Вариант товара не найден; сохраните позицию без привязки")
            parsed = parse_package(variant.product.name, variant.name)
            if item.package_amount is None and parsed["known"]:
                item.package_amount, item.package_unit = Decimal(parsed["amount"]), parsed["unit"]
            item.package_source_name = f"{variant.product.name} / {variant.name}"
    return value


async def activate_course_plan(db, user_id, profile, plan, reminders=None, *, after_consultation=False):
    previous = await current_plan(db, user_id)
    plan = await prepare_plan(db, plan, previous)
    try:
        events = schedule_events(plan)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    now = now_utc()
    if after_consultation and (not events or events[0]["scheduled_at"] < now):
        raise HTTPException(422, "Уточните дату начала курса. Первый приём должен быть в будущем.")
    if reminders is not None:
        profile.settings = {**profile.settings, "course_reminders": reminders}
    if previous:
        previous.is_current = False
        await db.execute(update(AICompanionEvent).where(AICompanionEvent.plan_id == previous.id, AICompanionEvent.status == "pending",
                                                        AICompanionEvent.scheduled_at >= now).values(status="cancelled"))
        await db.flush()
    is_revision = previous is not None and previous.status in {"active", "paused"}
    row = AICompanionPlan(user_id=user_id, course_key=previous.course_key if is_revision else str(uuid4()),
                          version=previous.version + 1 if is_revision else 1, status="active", data=plan.model_dump(mode="json"))
    db.add(row)
    await db.flush()
    for event in events:
        if not is_revision or event["scheduled_at"] >= now:
            db.add(AICompanionEvent(user_id=user_id, plan_id=row.id, **event))


async def supply_for(db, user_id, days=30):
    from src.database.models import Product, Variant
    row = await current_plan(db, user_id)
    if row is None or row.status != "active":
        return {"available": False, "reason": "Нет активного курса."}
    plan = PlanData.model_validate(row.data)
    now = now_utc()
    events = list((await db.execute(select(AICompanionEvent).where(AICompanionEvent.plan_id == row.id, AICompanionEvent.scheduled_at >= now, AICompanionEvent.scheduled_at < now + timedelta(days=days), AICompanionEvent.status == "pending"))).scalars().all())
    done = list((await db.execute(select(AICompanionEvent).where(AICompanionEvent.plan_id == row.id, AICompanionEvent.status == "done", AICompanionEvent.occurred_at >= row.created_at))).scalars().all())
    items = []
    for index, item in enumerate(plan.items):
        if item.stages[0].unit == "event":
            continue
        result = {"name": item.name, "variant_id": item.variant_id, "available": False}
        if not item.package_amount:
            items.append({**result, "reason": "Уточните содержимое упаковки в плане."})
            continue
        if item.home_amount is None:
            items.append({**result, "reason": "Уточните фактический домашний запас; если его нет, укажите 0."})
            continue
        try:
            required = sum((convert_amount(Decimal(e.data["amount"]), e.data["unit"], item.package_unit) for e in events if e.data["item_index"] == index), Decimal(0))
            consumed = sum((convert_amount(Decimal(e.data["amount"]), e.data["unit"], item.package_unit) for e in done if e.data["item_index"] == index), Decimal(0))
            remaining = max(Decimal(0), item.home_amount - consumed)
            count = package_count(required, remaining, item.package_amount)
            balance = remaining
            shortage_at = None
            for event in sorted((e for e in events if e.data["item_index"] == index), key=lambda e: e.scheduled_at):
                balance -= convert_amount(Decimal(event.data["amount"]), event.data["unit"], item.package_unit)
                if balance < 0:
                    shortage_at = event.scheduled_at.isoformat()
                    break
            result["projected_shortage_at"] = shortage_at
            variant = (await db.execute(
                select(Variant).where(
                    Variant.id == item.variant_id,
                    Variant.product.has(Product.is_visible_in_app.is_(True)),
                )
            )).scalar_one_or_none() if item.variant_id else None
            items.append({**result, "available": True, "required": str(required), "home_remaining": str(remaining), "unit": item.package_unit, "packages": count, "price": str(variant.price) if variant and not variant.archived else None, "stock": variant.stock if variant and not variant.archived else None, "estimated_cost": str(variant.price * count) if variant and not variant.archived else None})
        except ValueError as error:
            items.append({**result, "reason": str(error)})
    return {"available": True, "plan_id": row.id, "days": days, "items": items, "note": "Прогноз по расписанию и подтверждённому запасу. Неотмеченные действия могут менять фактический остаток. Доставка и скидки — при оформлении."}


def require_version(actual, expected):
    if expected is None or actual != expected:
        raise HTTPException(409, "Данные изменились. Обновите карточку и подтвердите заново.")


async def cancel_reminders(db, user_id):
    await db.execute(update(AICompanionReminder).where(AICompanionReminder.user_id == user_id, AICompanionReminder.status == "pending").values(status="cancelled"))


async def sync_course_reminders(db, profile):
    await db.execute(update(AICompanionReminder).where(AICompanionReminder.user_id == profile.user_id, AICompanionReminder.kind == "course", AICompanionReminder.status == "pending").values(status="cancelled"))
    settings = Settings.model_validate(profile.settings)
    plan = await current_plan(db, profile.user_id)
    if not profile.enabled or settings.notifications_paused or not settings.course_reminders or not plan or plan.status != "active":
        return
    events = list((await db.execute(select(AICompanionEvent).where(AICompanionEvent.plan_id == plan.id, AICompanionEvent.status == "pending", AICompanionEvent.scheduled_at >= now_utc()))).scalars().all())
    for event in events:
        db.add(AICompanionReminder(user_id=profile.user_id, event_id=event.id, kind="course", dedupe_key=f"course:{event.id}:settings:{profile.version}", due_at=event.scheduled_at))


def settings_data(settings, profile):
    values = settings.model_dump(mode="json")
    for field in ("mobile", "notifications_paused"):
        if field not in settings.model_fields_set and field in profile.settings:
            values[field] = profile.settings[field]
    return values


def action_fingerprint(action):
    # Keep receipts generated by installed clients valid across additive schema changes.
    exclude = {"consent_version": True, "adult_confirmed": True} if action.kind.startswith("dialogue_") or action.kind == "onboard" else {}
    if action.meal_estimate_request is None:
        exclude["meal_estimate_request"] = True
    for name in ("course_program", "course_profile", "plan_reminders", "health_notes", "health_notes_consent", "intake_decision"):
        if getattr(action, name) is None:
            exclude[name] = True
    if action.entry:
        entry = {}
        if action.entry.stress_change is None:
            entry["stress_change"] = True
        if action.entry.course_checkin is None:
            entry["course_checkin"] = True
        if action.entry.workout:
            entry["workout"] = {k: True for k in ("finished_at", "effort", "reported_duration_seconds") if getattr(action.entry.workout, k) is None}
        exclude["entry"] = entry
    if action.settings:
        exclude["settings"] = {key: True for key in ("mobile", "notifications_paused") if key not in action.settings.model_fields_set}
    if action.workout_plan and not action.workout_plan.moves:
        exclude["workout_plan"] = {"moves": True}
    if action.course_program:
        exclude["course_program"] = {
            field: True for field in ("review_focus", "catalog_plan", "tracking_plan", "presentation", "intake_proposal", "intake_decision")
            if getattr(action.course_program, field) is None
        }
    if action.plan:
        exclude["plan"] = {"items": {
            i: {
                **({"purpose": True} if item.purpose is None else {}),
                "stages": {j: {"route": True} for j, stage in enumerate(item.stages) if stage.route is None},
            }
            for i, item in enumerate(action.plan.items)
        }}
    if action.health_notes and "doctor_restrictions" not in action.health_notes.model_fields_set:
        exclude["health_notes"] = {"doctor_restrictions": True}
    if action.profile and action.profile.workout_plan and not action.profile.workout_plan.moves:
        exclude["profile"] = {"workout_plan": {"moves": True}}
    payload = action.model_dump_json(exclude=exclude).encode()
    if action.health_notes is not None:
        # Omitted fields stay unchanged; explicitly empty fields clear a note.
        fields = ",".join(sorted(action.health_notes.model_fields_set)).encode()
        return health_notes.fingerprint(fields + b":" + payload)
    return hashlib.sha256(payload).hexdigest()


async def apply_action(db: AsyncSession, user_id: int, action: Action, *, allow_commerce=True):
    # Serialize short mutations for this user; do not hold this lock during AI calls.
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    # Consent metadata can disappear after a successful but timed-out first save.
    # It is not a different v2 operation on a retry with the same request key.
    fingerprint = action_fingerprint(action)
    receipt = (await db.execute(select(AICompanionOperation).where(AICompanionOperation.user_id == user_id, AICompanionOperation.request_key == action.request_key))).scalar_one_or_none()
    if receipt:
        if receipt.fingerprint != fingerprint:
            raise HTTPException(409, "Ключ запроса уже использован для другого действия")
        return receipt.result
    profile = await profile_for(db, user_id)
    photo_notice = None
    if action.meal_estimate_request:
        if action.kind != "entry" or not action.entry or not action.entry.food_photo_attachment_ids:
            raise HTTPException(422, "Нужна подтверждённая оценка фото")
        await require_consent(db, user_id)
        if not profile or not profile.enabled:
            raise HTTPException(403, "Сопровождение отключено")
        photo_key = "photo:" + hashlib.sha256(action.meal_estimate_request.encode()).hexdigest()
        photo_notice = await db.scalar(select(AICompanionReminder).where(AICompanionReminder.user_id == user_id,
            AICompanionReminder.dedupe_key == photo_key))
        if photo_notice and (photo_notice.context or {}).get("photo_saved"):
            return {"ok": True, "profile_version": profile.version}
    if action.kind == "onboard":
        if profile is None:
            raise HTTPException(409, "Откройте анкету заново")
        if action.consent_version is not None:
            await grant_consent(db, user_id, action)
        await require_consent(db, user_id)
        await apply_payload(db, user_id, profile, action)
        profile.enabled = True
    elif action.kind == "enable":
        await grant_consent(db, user_id, action)
        if profile is None:
            profile = AICompanionProfile(user_id=user_id, data={}, settings=(action.settings or Settings()).model_dump(mode="json"), target_history=[])
            db.add(profile)
            await db.flush()
        profile.enabled = True
    elif profile is None:
        raise HTTPException(409, "Сначала включите сопровождение")
    elif action.kind == "disable":
        require_version(profile.version, action.expected_version)
        profile.enabled = False
        await cancel_reminders(db, user_id)
        await revoke_consent(db, user_id)
        # The next ordinary chat must not inherit medical context from this session.
        await invalidate_conversation(db, user_id)
    elif not profile.enabled:
        raise HTTPException(403, "Сопровождение отключено")
    else:
        if action.kind not in {"cancel", "delete_entry", "dialogue_cancel", "dialogue_edit"}:
            if action.consent_version is not None:
                await grant_consent(db, user_id, action)
            await require_consent(db, user_id)
        if action.kind.startswith("dialogue_"):
            from .dialogue import apply_card as apply_dialogue_card
            await apply_dialogue_card(db, user_id, action, allow_commerce=allow_commerce)
        elif action.kind in {"confirm", "cancel"}:
            await apply_card(db, user_id, profile, action)
        else:
            await apply_payload(db, user_id, profile, action)
    if photo_notice:
        photo_notice.context = {**(photo_notice.context or {}), "photo_saved": True, "result": {"screen": "done", "message": "Запись сохранена"}}
        if photo_notice.status == "pending":
            photo_notice.status = "cancelled"
    profile.version += 1
    if action.kind in {"enable", "settings", "plan", "plan_status", "disable", "confirm", "event"} or (
        action.kind == "course_intake_review" and action.intake_decision.outcome != "rejected"
    ) or action.kind == "onboarding_details" and action.settings is not None:
        await sync_course_reminders(db, profile)
    result = {"ok": True, "profile_version": profile.version}
    db.add(AICompanionOperation(user_id=user_id, request_key=action.request_key, fingerprint=fingerprint, result=result))
    await db.flush()
    return result


async def apply_payload(db, user_id, profile, action, source_message_id=None):
    if action.kind in {"onboard", "onboarding_details", "profile", "settings", "plan", "plan_status", "nutrition", "workout_plan", "course_program", "course_intake_review", "health_notes"}:
        require_version(profile.version, action.expected_version)
    if action.kind == "onboard":
        if action.onboarding is None:
            raise HTTPException(422, "Нет данных анкеты")
        values = action.onboarding.model_dump(exclude={"current_weight_kg"})
        data = ProfileData.model_validate({**profile.data, **values})
        reference = calculate_onboarding_nutrition(data, action.onboarding.current_weight_kg)
        data.onboarding_nutrition_reason = reference.get("reason", "")
        if reference["available"]:
            new_nutrition = Nutrition.model_validate(reference["nutrition"])
            if data.nutrition is not None and data.nutrition != new_nutrition:
                profile.target_history = [*profile.target_history, {"changed_at": now_utc().isoformat(), "previous": data.nutrition.model_dump(mode="json")}]
            data.nutrition = new_nutrition
            data.nutrition_source = "calculated"
            data.nutrition_rule_version = reference["rule_version"]
        weight = await latest_weight(db, user_id)
        if weight is None or Decimal(str(weight.data["weight_kg"])) != action.onboarding.current_weight_kg:
            entry = EntryData(kind="weight", occurred_at=now_utc(), weight_kg=action.onboarding.current_weight_kg)
            db.add(AICompanionEntry(user_id=user_id, kind="weight", occurred_at=entry.occurred_at, data=entry.model_dump(mode="json"), source="manual"))
        profile.data = data.model_dump(mode="json")
    elif action.kind == "onboarding_details":
        if action.onboarding_details is None:
            raise HTTPException(422, "Нет дополнительных ответов анкеты")
        data = ProfileData.model_validate(profile.data)
        if any(getattr(data, key) is None for key in ("age", "sex", "height_cm", "activity", "target_weight_kg")):
            raise HTTPException(409, "Сначала заполните обязательную часть анкеты")
        details = action.onboarding_details
        for field, value in details.model_dump(exclude={"next_step"}, exclude_none=True).items():
            setattr(data, field, value.strip())
        data.onboarding_optional_step = max(data.onboarding_optional_step, details.next_step)
        if action.settings is not None:
            if details.next_step != 6:
                raise HTTPException(422, "Напоминания настраиваются в последнем шаге")
            await cancel_reminders(db, user_id)
            profile.settings = settings_data(action.settings, profile)
        profile.data = data.model_dump(mode="json")
    elif action.kind == "profile":
        if action.profile is None:
            raise HTTPException(422, "Нет данных профиля")
        # A submitted form must be complete. Conversation turns can still save
        # confirmed facts one at a time, as in Telegram onboarding.
        if source_message_id is None:
            required = {"goal": "цель", "age": "возраст", "sex": "пол", "height_cm": "рост", "activity": "активность"}
            missing = [label for field, label in required.items() if field not in action.profile.model_fields_set or getattr(action.profile, field) is None]
            if missing:
                raise HTTPException(422, "Заполните обязательные поля профиля: " + ", ".join(missing) + ".")
            if await latest_weight(db, user_id) is None:
                raise HTTPException(422, "Укажите текущий вес")
        old = ProfileData.model_validate(profile.data)
        new = ProfileData.model_validate({**profile.data, **action.profile.model_dump(exclude_unset=True)}) if source_message_id is not None else action.profile.model_copy(deep=True)
        for field in ("lifestyle", "training_experience", "training_conditions", "onboarding_optional_step", "onboarding_nutrition_reason"):
            if field not in action.profile.model_fields_set:
                setattr(new, field, getattr(old, field))
        # Older clients and AI profile cards do not own the workout schedule.
        if new.workout_plan is None:
            new.workout_plan = old.workout_plan
        if "nutrition" not in action.profile.model_fields_set:
            new.nutrition, new.nutrition_source, new.nutrition_rule_version = old.nutrition, old.nutrition_source, old.nutrition_rule_version
        if old.nutrition != new.nutrition:
            profile.target_history = [*profile.target_history, {"changed_at": now_utc().isoformat(), "previous": old.nutrition.model_dump(mode="json") if old.nutrition else None}]
        data = new.model_dump(mode="json")
        if "goal" not in action.profile.model_fields_set and "goal" not in profile.data:
            data.pop("goal", None)  # An unanswered goal must not become weight loss by default.
        profile.data = data
    elif action.kind == "workout_plan":
        if "workout_plan" not in action.model_fields_set:
            raise HTTPException(422, "Нет плана тренировок")
        new = ProfileData.model_validate(profile.data)
        new.workout_plan = action.workout_plan
        profile.data = new.model_dump(mode="json")
    elif action.kind == "nutrition":
        if action.nutrition is None:
            raise HTTPException(422, "Нет значений КБЖУ")
        if action.nutrition_rule_version:
            suggestion = await nutrition_suggestion(db, user_id)
            if not suggestion.get("available") or suggestion["rule_version"] != action.nutrition_rule_version or Nutrition.model_validate(suggestion["nutrition"]) != action.nutrition:
                raise HTTPException(409, "Расчёт изменился. Получите актуальное предложение.")
        new = ProfileData.model_validate(profile.data)
        profile.target_history = [*profile.target_history, {"changed_at": now_utc().isoformat(), "previous": new.nutrition.model_dump(mode="json") if new.nutrition else None}]
        new.nutrition = action.nutrition
        new.nutrition_source = "calculated" if action.nutrition_rule_version else "manual"
        new.nutrition_rule_version = action.nutrition_rule_version
        profile.data = new.model_dump(mode="json")
    elif action.kind == "settings":
        if action.settings is None:
            raise HTTPException(422, "Нет настроек")
        await cancel_reminders(db, user_id)
        profile.settings = settings_data(action.settings, profile)
    elif action.kind == "health_notes":
        save_health_notes(profile, action)
    elif action.kind == "course_program":
        program = action.course_program
        if program is None:
            raise HTTPException(422, "Нет данных программы")
        zone = timezone_info(Settings.model_validate(profile.settings).timezone)
        today = now_utc().astimezone(zone).date()
        if program.week_start and program.week_start > today:
            raise HTTPException(422, "Дата начала программы ещё не наступила")
        details = action.course_profile
        if details is not None or action.health_notes is not None:
            fields = details.model_dump(mode="json", exclude={"weight_kg"}, exclude_none=True) if details else {}
            values = {field: value for field, value in fields.items() if profile.data.get(field) is None}
            sex = profile.data.get("sex") or values.get("sex")
            answers = program.answers
            if answers.restrictions == "skip" or (sex == "female" and "skip" in (answers.pregnancy, answers.breastfeeding)):
                raise HTTPException(422, "Ответьте на все вопросы о здоровье")
            # A signed draft was already validated against the questionnaire, even if private notes storage is disabled.
            if answers.restrictions == "yes" and not action.action_token and not (action.health_notes and action.health_notes.doctor_restrictions):
                raise HTTPException(422, "Опишите ограничения врача")
            if sex != "female":
                program = program.model_copy(update={"answers": answers.model_copy(update={"pregnancy": "skip", "breastfeeding": "skip"})})
            if action.health_notes is not None:
                save_health_notes(profile, action)
            if values:
                profile.data = {**profile.data, **values}
            if details is not None and details.weight_kg is not None and await latest_weight(db, user_id) is None:
                entry = EntryData(kind="weight", occurred_at=now_utc(), weight_kg=details.weight_kg)
                db.add(AICompanionEntry(user_id=user_id, kind="weight", occurred_at=entry.occurred_at, data=entry.model_dump(mode="json"), source="manual"))
        previous = getattr(profile, "course_program", None) or {}
        same_answers = previous.get("answers") == program.answers.model_dump(mode="json")
        if "catalog_plan" not in program.model_fields_set and previous.get("catalog_plan") and same_answers:
            program.catalog_plan = CourseCatalogPlan.model_validate(previous["catalog_plan"])
        catalog_data = program.catalog_plan.model_dump(mode="json") if program.catalog_plan else None
        same_selection = same_answers and catalog_data == previous.get("catalog_plan")
        if same_selection and previous.get("tracking_plan") and "tracking_plan" not in program.model_fields_set:
            program.tracking_plan = CourseTrackingPlan.model_validate(previous["tracking_plan"])
            if "review_focus" not in program.model_fields_set:
                program.review_focus = previous.get("review_focus")
        tracking_data = program.tracking_plan.model_dump(mode="json") if program.tracking_plan else None
        same_draft = same_selection and tracking_data == previous.get("tracking_plan") and program.review_focus == previous.get("review_focus")
        if same_draft and not action.action_token and "presentation" not in program.model_fields_set and previous.get("presentation"):
            from .schemas import CoursePresentation
            program.presentation = CoursePresentation.model_validate(previous["presentation"])
        presentation = program.presentation.model_dump(mode="json") if program.presentation else None
        same_draft = same_draft and presentation == previous.get("presentation")
        if action.action_token:
            if program.intake_decision is not None:
                raise HTTPException(422, "Сохраните решение по расписанию после консультации")
        elif same_draft:
            saved_program = CourseProgram.model_validate(previous) if previous else None
            for field in ("intake_proposal", "intake_decision"):
                saved = getattr(saved_program, field, None)
                if field in program.model_fields_set and getattr(program, field) != saved:
                    raise HTTPException(409, "Расписание изменилось. Откройте курс заново.")
                setattr(program, field, saved)
        elif program.intake_proposal is not None or program.intake_decision is not None:
            raise HTTPException(409, "Получите новый черновик расписания")
        if action.action_token or ((program.tracking_plan is not None or program.presentation is not None) and not same_draft):
            await require_mentor_ai_consent(db, user_id)
            preview = read_course_preview(action.action_token or "", "course", user_id, profile.id)
            if (program.catalog_plan is None or program.tracking_plan is None or preview["version"] != profile.version
                    or preview["plan"] != course_plan_digest(program.answers, program.review_focus, program.catalog_plan,
                                                             program.tracking_plan, program.presentation, program.intake_proposal)):
                raise HTTPException(409, "Черновик курса изменился. Получите новый черновик.")
            products = await available_course_products(db, ids=program.catalog_plan.product_ids)
            if len(products) != len(program.catalog_plan.product_ids):
                raise HTTPException(409, "Наличие товаров изменилось. Получите новую подборку.")
        elif program.catalog_plan is not None and catalog_data != previous.get("catalog_plan"):
            products = await available_course_products(db, ids=program.catalog_plan.product_ids)
            program.catalog_plan.keep_products({product.id for product in products})
        profile.course_program = program.model_dump(mode="json")
    elif action.kind == "course_intake_review":
        program = CourseProgram.model_validate(profile.course_program) if profile.course_program else None
        if program is None or program.intake_proposal is None or program.intake_decision is not None:
            raise HTTPException(409, "Нет расписания, ожидающего решения после консультации")
        decision = action.intake_decision
        if decision.outcome == "approved" and program.intake_proposal.missing_products:
            raise HTTPException(422, "Внесите расписание, согласованное во время консультации")
        if decision.outcome != "rejected":
            plan = action.plan or program.intake_proposal.plan
            if plan is None:
                raise HTTPException(422, "Внесите расписание, согласованное во время консультации")
            await activate_course_plan(db, user_id, profile, plan.model_copy(update={"source": "user_supplied_plan"}),
                                       action.plan_reminders, after_consultation=True)
        program.intake_decision = decision
        profile.course_program = program.model_dump(mode="json")
    elif action.kind == "plan":
        if action.plan is None:
            raise HTTPException(422, "Нет плана")
        await activate_course_plan(db, user_id, profile, action.plan, action.plan_reminders)
    elif action.kind == "plan_status":
        plan = await current_plan(db, user_id)
        if plan is None or action.status not in {"active", "paused", "completed"}:
            raise HTTPException(422, "Некорректное состояние курса")
        if action.status == "active":
            raise HTTPException(422, "Для возобновления подтвердите обновлённое расписание курса")
        plan.status = action.status
        if action.status in {"paused", "completed"}:
            await db.execute(update(AICompanionEvent).where(AICompanionEvent.plan_id == plan.id, AICompanionEvent.scheduled_at >= now_utc(), AICompanionEvent.status == "pending").values(status="cancelled"))
    elif action.kind in {"entry", "delete_entry"}:
        row = await db.get(AICompanionEntry, action.resource_id) if action.resource_id else None
        if action.resource_id and (row is None or row.user_id != user_id):
            raise HTTPException(404, "Запись не найдена")
        if row:
            require_version(row.version, action.expected_version)
        if action.kind == "delete_entry":
            if row is None:
                raise HTTPException(404, "Запись не найдена")
            await db.delete(row)
            return
        if action.entry is None:
            raise HTTPException(422, "Нет данных записи")
        if row is not None and row.kind != action.entry.kind:
            raise HTTPException(422, "Нельзя менять тип существующей записи")
        instant = now_utc()
        if action.record_now:
            if row is not None or action.entry.kind not in {"meal", "water"}:
                raise HTTPException(422, "Текущее время допустимо только для новой еды или воды")
            action = action.model_copy(update={"entry": action.entry.model_copy(update={"occurred_at": instant})})
        if action.entry.occurred_at > instant + timedelta(minutes=5):
            raise HTTPException(422, "Нельзя отметить фактическую запись в будущем")
        if action.entry.kind in {"meal", "water"} and action.entry.occurred_at > instant:
            action = action.model_copy(update={"entry": action.entry.model_copy(update={"occurred_at": instant})})  # Tolerate device clock skew.
        if action.entry.food_photo_attachment_ids:
            from .photos import validate_photo_attachments
            await validate_photo_attachments(db, user_id, action.entry.food_photo_attachment_ids)
        if row and row.kind == "wellbeing" and "stress_change" not in action.entry.model_fields_set:
            action.entry.stress_change = row.data.get("stress_change")
        if row and row.data.get("course_checkin") is not None and "course_checkin" not in action.entry.model_fields_set:
            from .schemas import CourseCheckin
            action.entry.course_checkin = CourseCheckin.model_validate(row.data["course_checkin"])
        if action.entry.course_checkin is not None:
            zone = timezone_info(Settings.model_validate(profile.settings).timezone)
            day = action.entry.occurred_at.astimezone(zone).date()
            start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
            end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
            duplicate = select(AICompanionEntry.id).where(
                AICompanionEntry.user_id == user_id, AICompanionEntry.kind == "wellbeing",
                AICompanionEntry.occurred_at >= start, AICompanionEntry.occurred_at < end,
                AICompanionEntry.data["course_checkin"].as_string().is_not(None),
            )
            if row:
                duplicate = duplicate.where(AICompanionEntry.id != row.id)
            if await db.scalar(duplicate.limit(1)) is not None:
                raise HTTPException(409, "Отметка за этот день уже есть. Откройте её для редактирования.")
        if action.entry.workout:
            prior = row.data["workout"] if row else {}
            for field in ("effort", "reported_duration_seconds"):
                if field not in action.entry.workout.model_fields_set:
                    setattr(action.entry.workout, field, prior.get(field))
            if action.entry.workout.reported_duration_seconds is not None:
                action.entry.workout.duration_seconds = action.entry.workout.reported_duration_seconds
                action.entry.workout.timer_started_at = action.entry.workout.rest_ends_at = action.entry.workout.paused_at = None
            if action.entry.workout.status == "completed":
                action.entry.workout.finished_at = (datetime.fromisoformat(prior["finished_at"]) if prior.get("finished_at")
                    else row.updated_at if prior.get("status") == "completed" else instant)
            else:
                action.entry.workout.finished_at = None
            await validate_workout_entry(db, user_id, profile, action.entry, row)
        if action.entry.kind == "progress_photo":
            from .photos import validate_photo_attachments
            await validate_photo_attachments(db, user_id, action.entry.photo_attachment_ids)
        if row is None:
            row = AICompanionEntry(user_id=user_id, kind=action.entry.kind, occurred_at=action.entry.occurred_at, data={}, source="ai_confirmed" if source_message_id else "manual", source_message_id=source_message_id)
            db.add(row)
        else:
            row.version += 1
        row.kind, row.occurred_at, row.data = action.entry.kind, action.entry.occurred_at, action.entry.model_dump(mode="json")
    elif action.kind == "event":
        event = await db.get(AICompanionEvent, action.resource_id) if action.resource_id else None
        if event is None or event.user_id != user_id or event.status == "cancelled":
            raise HTTPException(404, "Событие не найдено")
        require_version(event.version, action.expected_version)
        if action.status not in {"pending", "done", "skipped"}:
            raise HTTPException(422, "Некорректная отметка")
        if event.scheduled_at > now_utc() and action.status == "done":
            raise HTTPException(422, "Нельзя отмечать выполнение будущего события")
        event.status = action.status
        event.occurred_at = now_utc() if action.status == "done" else None
        event.version += 1
        await db.execute(update(AICompanionReminder).where(AICompanionReminder.event_id == event.id, AICompanionReminder.status == "pending").values(status="cancelled"))
    else:
        raise HTTPException(422, "Неподдерживаемое действие")
    await db.flush()


def save_health_notes(profile, action):
    if action.resource_id != profile.id:
        raise HTTPException(409, "Откройте медицинские записи заново")
    profile.private_health_notes = health_notes.write(profile.private_health_notes, action.health_notes, action.health_notes_consent, now_utc())


async def validate_workout_entry(db, user_id, profile, entry, existing):
    workout = entry.workout
    identity = (workout.plan_day_key, workout.scheduled_date.isoformat() if workout.scheduled_date else None)
    if existing:
        previous = existing.data["workout"]
        if (previous.get("plan_day_key"), previous.get("scheduled_date")) != identity:
            raise HTTPException(422, "Нельзя менять привязку начатой тренировки")
        if workout.plan_day_key and existing.occurred_at != entry.occurred_at:
            raise HTTPException(422, "Нельзя менять дату запланированной тренировки")
        return  # A plan revision or device timezone change must not strand a session.
    if workout.plan_day_key is None:
        return
    local_date = entry.occurred_at.astimezone(timezone_info(Settings.model_validate(profile.settings).timezone)).date()
    if local_date != workout.scheduled_date:
        raise HTTPException(422, "Дата тренировки должна совпадать с датой записи")
    plan = ProfileData.model_validate(profile.data).workout_plan
    day = next((d for d in plan.days if d.key == workout.plan_day_key), None) if plan else None
    if not day or local_date < plan.start_date or (plan.end_date and local_date > plan.end_date) or day not in plan.scheduled(local_date):
        raise HTTPException(422, "Тренировка не запланирована на выбранный день")
    start = datetime.combine(local_date, datetime.min.time(), timezone_info(Settings.model_validate(profile.settings).timezone))
    rows = await entries_for(db, user_id, start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc), "workout", limit=10001)
    if len(rows) > 10000:
        raise HTTPException(422, "Слишком много тренировок за день")
    if any((e.data["workout"].get("plan_day_key"), e.data["workout"].get("scheduled_date")) == identity for e in rows):
        raise HTTPException(409, "Тренировка уже начата. Обновите существующую запись.")


async def attach_proposals(db, user_id, message, proposals, profile, expected_version=None):
    from ..chat_interactive import mint_ai_action_token
    cards = []
    for index, proposal in enumerate(proposals[:3]):
        if proposal.plan:
            proposal.plan = await prepare_plan(db, proposal.plan)
        action_id = f"companion_{index}"
        cards.append({"id": action_id, "kind": proposal.kind, "summary": proposal.summary, "proposal": proposal.model_dump(mode="json"), "profile_version": expected_version if expected_version is not None else profile.version, "state": "pending", "action_token": mint_ai_action_token(user_id=user_id, chat_id=message.chat_id, message_id=message.id, action_id=action_id)})
    context = dict(message.context_json or {})
    context["companion_cards"] = cards
    message.context_json = context
    message.is_sensitive = True


async def apply_card(db, user_id, profile, action):
    from ..chat_interactive import verify_ai_action_token
    try:
        token = verify_ai_action_token(action.action_token or "")
    except ValueError:
        raise HTTPException(401, "Карточка истекла. Запросите актуальные данные.")
    if token.user_id != user_id or token.message_id != action.message_id or token.action_id != action.action_id:
        raise HTTPException(403, "Карточка принадлежит другому запросу")
    message = (await db.execute(select(AIMessage).where(AIMessage.id == action.message_id, AIMessage.user_id == user_id).with_for_update())).scalar_one_or_none()
    if message is None or token.chat_id != message.chat_id:
        raise HTTPException(404, "Карточка не найдена")
    context = json.loads(json.dumps(message.context_json or {}))
    card = next((c for c in context.get("companion_cards", []) if c["id"] == action.action_id), None)
    if not card or card["state"] != "pending":
        raise HTTPException(409, "Действие уже обработано")
    if action.kind == "confirm":
        proposal = Proposal.model_validate(card["proposal"])
        if proposal.kind != "entry":
            require_version(profile.version, card["profile_version"])
        payload = Action(request_key=action.request_key, kind=proposal.kind, expected_version=profile.version, **{proposal.kind: getattr(proposal, proposal.kind)})
        await apply_payload(db, user_id, profile, payload, message.id)
    card["state"] = "confirmed" if action.kind == "confirm" else "cancelled"
    card["action_token"] = None
    message.context_json = context


async def register_resource(db, user_id, kind, external_id, *, scope="mentor"):
    if not external_id or str(external_id).startswith("reset:"):
        return
    exists = (await db.execute(select(AIProviderResource.id).where(AIProviderResource.kind == kind, AIProviderResource.external_id == external_id))).scalar_one_or_none()
    if exists is None:
        db.add(AIProviderResource(user_id=user_id, scope=scope, kind=kind, external_id=external_id))
        await db.flush()


async def invalidate_conversation(db, user_id):
    chat = (await db.execute(select(AIChat).where(AIChat.user_id == user_id, AIChat.scope == "mentor"))).scalar_one_or_none()
    if chat:
        await register_resource(db, user_id, "conversation", chat.conversation_id)
        # A recognizable tombstone forces creation without carrying old context.
        chat.conversation_id = f"reset:{uuid4()}"
        chat.current_tokens = 0


async def erase_companion(db, user_id):
    await db.execute(select(User.id).where(User.id == user_id).with_for_update())
    profile = await profile_for(db, user_id)
    if profile is None:
        return  # Repeated erasure must not invalidate a new ordinary chat.
    if profile.enabled:
        await invalidate_conversation(db, user_id)
    mentor_chats = select(AIChat.id).where(AIChat.user_id == user_id, AIChat.scope == "mentor")
    files = list((await db.execute(select(Attachment).join(AIMessage).where(AIMessage.user_id == user_id, (AIMessage.is_sensitive.is_(True) | AIMessage.chat_id.in_(mentor_chats)), Attachment.is_private.is_(True)))).scalars().all())
    for attachment in files:
        await register_resource(db, user_id, "local_file", str(attachment.relative_path))
    ordinary_conversations = select(AIChat.conversation_id).where(AIChat.user_id == user_id, AIChat.scope == "ordinary")
    await db.execute(update(AIProviderResource).where(AIProviderResource.user_id == user_id, AIProviderResource.scope == "mentor",
        ~((AIProviderResource.kind == "conversation") & AIProviderResource.external_id.in_(ordinary_conversations))).values(status="pending_delete", next_attempt_at=now_utc() + timedelta(minutes=10)))
    for model in (AICompanionDialogue, AICompanionReminder, AICompanionEvent, AICompanionEntry, AICompanionPlan, AICompanionOperation, AICompanionProfile):
        await db.execute(delete(model).where(model.user_id == user_id))
    # Provider cleanup waits out the maximum in-flight turn (540 s); local records vanish now.
    # Remove actual sensitive message content too, otherwise it can rehydrate memory.
    await db.execute(delete(AIMessage).where(AIMessage.user_id == user_id, (AIMessage.is_sensitive.is_(True) | AIMessage.chat_id.in_(mentor_chats))))
    await revoke_consent(db, user_id)
