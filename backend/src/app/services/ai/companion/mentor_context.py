from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import Field

from . import dialogue, service
from .food_suggestions import next_meal_context
from .mentor import remaining_nutrition
from .schemas import Nutrition, ProfileData, Settings, StrictModel
from .timezones import timezone_info


DiaryKind = Literal["meal", "water", "weight", "wellbeing", "workout", "measurement", "intake", "progress_photo"]
ContextSection = Literal["profile", "nutrition", "records", "progress", "settings", "dialogue"]
RECORD_LIMIT = 50


class MentorContextRequest(StrictModel):
    sections: list[ContextSection] = Field(min_length=1, max_length=6)
    from_date: date | None = None
    to_date: date | None = None
    diary_kind: DiaryKind | None = None
    query: str | None = Field(default=None, max_length=200)


def turn_metadata(settings, now):
    return {"as_of": now.isoformat(), "timezone": Settings.model_validate(settings).timezone}


async def read_mentor_context(db, user_id, request: MentorContextRequest):
    profile = await service.profile_for(db, user_id)
    if profile is None or not profile.enabled:
        return {"ok": False, "error": "companion_disabled"}
    if not service.consent_is_current(await service.consent_for(db, user_id)):
        return {"ok": False, "error": "personal_data_not_confirmed"}

    now = service.now_utc()
    data = turn_metadata(profile.settings, now)
    zone = timezone_info(data["timezone"])
    today = now.astimezone(zone).date()
    last = request.to_date or (today + timedelta(days=1))
    first = request.from_date or (last - timedelta(days=7))
    max_days = 90 if "progress" in request.sections else 731
    if not 0 < (last - first).days <= max_days:
        return {"ok": False, "error": "invalid_period", "message": f"Укажите период от 1 до {max_days} дней."}
    start, end = (datetime.combine(day, time.min, zone).astimezone(timezone.utc) for day in (first, last))

    if "profile" in request.sections:
        data["profile"] = profile.data
        data["profile_version"] = profile.version
    if "settings" in request.sections:
        data["settings"] = Settings.model_validate(profile.settings).model_dump(mode="json")
        data["profile_version"] = profile.version
    if "records" in request.sections:
        rows = await service.entries_for(db, user_id, start, end, request.diary_kind, limit=RECORD_LIMIT + 1, query=request.query)
        data["records"] = {"entries": [service.dump(row) for row in rows[:RECORD_LIMIT]], "has_more": len(rows) > RECORD_LIMIT}
        if request.diary_kind == "weight":
            data["latest_weight"] = service.dump(await service.latest_weight(db, user_id, now))
    if "progress" in request.sections:
        data["progress"] = await service.summary_for(db, user_id, start, end)
    if "dialogue" in request.sections:
        data["dialogue"] = await dialogue.snapshot(db, user_id, include_recent_entries=False)
    if "nutrition" in request.sections:
        midnight = datetime.combine(today, time.min, zone).astimezone(timezone.utc)
        meals = await service.entries_for(db, user_id, midnight, now + timedelta(microseconds=1), "meal", limit=10001)
        if len(meals) > 10000:
            return {"ok": False, "error": "too_many_entries"}
        target = ProfileData.model_validate(profile.data).nutrition
        consumed = {key: sum((Decimal(str(row.data["nutrition"][key])) for row in meals), Decimal(0)) for key in Nutrition.model_fields}
        remaining = remaining_nutrition(consumed, target)
        next_meal = next_meal_context({
            **turn_metadata(profile.settings, now),
            "confirmed_food_today": [service.dump(row) for row in meals],
            "remaining_nutrition": remaining,
        })
        data["nutrition"] = {
            "target": target.model_dump(mode="json") if target else None,
            "logged_today": {key: str(value) for key, value in consumed.items()},
            "meals_today": [service.dump(row) for row in meals[:RECORD_LIMIT]],
            "has_more": len(meals) > RECORD_LIMIT,
            "next_meal": next_meal.model_dump(mode="json"),
        }

    return {"ok": True, "data": data}
