"""Opt-in integration tests; never connect to the application's configured DB.

COMPANION_TEST_DB_URL must name a disposable database called companion_test.
All changes roll back. A temporary PostgreSQL instance is recommended.
"""
import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

import config
from src.database import Base
from src.database.models import AIChat, AIMessage, Attachment, User
from src.database.models.ai.companion import AICompanionEntry, AICompanionEvent, AICompanionOperation, AICompanionPlan, AICompanionProfile, AICompanionReminder, AIProviderResource
from src.app.services.ai.companion import service
from src.app.services.ai.companion.jobs import deliver_reminder, schedule_recurring
from src.app.services.ai.companion.schemas import Action, EntryData, Nutrition, PlanData, ProfileData, Proposal, Settings
from src.integrations.ai.enums import MessageSender

URL = os.environ.get("COMPANION_TEST_DB_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Set an isolated COMPANION_TEST_DB_URL")


@asynccontextmanager
async def database():
    assert URL and make_url(URL).database == "companion_test", "Only a disposable companion_test DB is allowed"
    engine = create_async_engine(URL, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            await connection.run_sync(Base.metadata.create_all)
            async with AsyncSession(connection, expire_on_commit=False, autoflush=False, join_transaction_mode="create_savepoint") as db:
                user = User(name="Test", surname="Companion", password_hash="not-a-password")
                db.add(user)
                await db.flush()
                yield db, user
            await transaction.rollback()
    finally:
        await engine.dispose()


async def act(db, user, kind, **kwargs):
    result = await service.apply_action(db, user.id, Action(request_key=str(uuid4()), kind=kind, **kwargs))
    await db.commit()
    return result


async def enable(db, user):
    await act(db, user, "enable", consent_version=config.AI_COMPANION_CONSENT_VERSION, adult_confirmed=True)
    return await service.profile_for(db, user.id)


def test_device_timezone_changes_local_days_not_history_or_course_instants(monkeypatch):
    from src.app.modules.users.me.companion import bounds
    from datetime import date
    import copy
    now = datetime(2030, 1, 2, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "now_utc", lambda: now)
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            await act(db, user, "settings", expected_version=profile.version, settings=Settings(timezone="Europe/Moscow", daily_time="18:00", course_reminders=True))
            await act(db, user, "entry", entry=EntryData(kind="meal", name="Test", occurred_at=datetime(2030, 1, 2, 0, 30, tzinfo=timezone.utc), nutrition=Nutrition(kcal=100, protein=10, fat=0, carbs=15)))
            plan = PlanData.model_validate({"name": "Unchanged course", "timezone": "Europe/Moscow", "items": [{"name": "Example", "stages": [{"start_date": "2030-01-03", "end_date": "2030-01-04", "amount": 1, "unit": "mg", "times": ["12:00"]}]}]})
            await act(db, user, "plan", expected_version=profile.version, plan=plan)
            await schedule_recurring(db, profile, now)
            await db.commit()
            assert (await service.get_state(db, user.id))["today"]["meals_logged"] == 1
            entry = (await db.execute(select(AICompanionEntry))).scalar_one()
            before_entry = copy.deepcopy(service.dump(entry))
            before_plan = copy.deepcopy(service.dump(await service.current_plan(db, user.id)))
            before_events = [copy.deepcopy(service.dump(e)) for e in (await db.execute(select(AICompanionEvent).order_by(AICompanionEvent.id))).scalars()]
            before_course = [copy.deepcopy(service.dump(e)) for e in (await db.execute(select(AICompanionReminder).where(AICompanionReminder.kind == "course").order_by(AICompanionReminder.id))).scalars()]
            version = profile.version
            assert await service.sync_device_timezone(db, user.id, "America/Chicago")
            await db.commit()
            assert profile.version == version
            assert profile.settings["course_reminders"]
            assert service.dump(entry) == before_entry
            assert service.dump(await service.current_plan(db, user.id)) == before_plan
            assert [service.dump(e) for e in (await db.execute(select(AICompanionEvent).order_by(AICompanionEvent.id))).scalars()] == before_events
            assert [service.dump(e) for e in (await db.execute(select(AICompanionReminder).where(AICompanionReminder.kind == "course").order_by(AICompanionReminder.id))).scalars()] == before_course
            assert (await service.get_state(db, user.id))["today"]["meals_logged"] == 0
            start, end = await bounds(db, user.id, date(2030, 1, 1), date(2030, 1, 2))
            assert (await service.summary_for(db, user.id, start, end))["meals_logged"] == 1
            daily = (await db.execute(select(AICompanionReminder).where(AICompanionReminder.kind == "daily"))).scalar_one()
            assert daily.status == "pending" and daily.due_at == datetime(2030, 1, 3, 0, tzinfo=timezone.utc)
            daily.status = "sent"
            await db.commit()
            assert not await service.sync_device_timezone(db, user.id, "America/Chicago")
            await service.sync_device_timezone(db, user.id, "Europe/Moscow")
            await db.commit()
            assert daily.status == "sent"  # Travel back cannot send the same day's reminder again.
    asyncio.run(run())


def test_device_timezone_sync_is_scoped_and_never_enables_or_grants_consent(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            assert not await service.sync_device_timezone(db, user.id, "Asia/Kathmandu")
            assert await service.profile_for(db, user.id) is None
            profile = await service.ensure_default_profile(db, user.id, "Asia/Kathmandu")
            await db.commit()
            assert profile.settings["timezone"] == "Asia/Kathmandu"
            assert await service.consent_for(db, user.id) is None
            await act(db, user, "disable", expected_version=profile.version)
            version = profile.version
            other = User(name="Other", surname="Test", password_hash="not-a-password")
            db.add(other); await db.flush()
            other_profile = await service.ensure_default_profile(db, other.id, "Europe/Moscow")
            await db.commit()
            await service.sync_device_timezone(db, user.id, "UTC+05:30")
            await db.commit()
            assert not profile.enabled and profile.version == version
            assert not service.consent_is_current(await service.consent_for(db, user.id))
            assert other_profile.settings["timezone"] == "Europe/Moscow"
            assert not list((await db.execute(select(AICompanionReminder))).scalars())
    asyncio.run(run())


def test_default_profile_for_existing_customer_never_fabricates_consent(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            db.add(AIChat(user_id=user.id, conversation_id="existing-customer-chat", current_tokens=0, total_tokens=0))
            await db.commit()
            profile = await service.ensure_default_profile(db, user.id)
            await db.commit()
            assert profile.enabled and profile.version == 1 and profile.data == {}
            assert not profile.settings["course_reminders"] and not profile.settings["nutrition_auto_eligible"]
            assert await service.consent_for(db, user.id) is None
            assert (await service.ensure_default_profile(db, user.id)).id == profile.id
            assert (await service.get_state(db, user.id))["consent_required"]
            assert await service.assert_session_active(db, user.id, profile.id) is profile
            context = await service.context_for(db, user.id)
            assert context["storage_consent_required"] and context["profile"] == {} and context["today"] is None
            with pytest.raises(HTTPException) as missing_consent:
                await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=80, occurred_at=datetime.now(timezone.utc)))
            assert missing_consent.value.status_code == 409
            assert not list((await db.execute(select(AICompanionEntry))).scalars())
            assert await service.consent_for(db, user.id) is None
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=80, occurred_at=datetime.now(timezone.utc)), consent_version=config.AI_COMPANION_CONSENT_VERSION, adult_confirmed=True)
            assert service.consent_is_current(await service.consent_for(db, user.id))
            assert len(list((await db.execute(select(AICompanionEntry))).scalars())) == 1
    asyncio.run(run())


def test_auto_start_preserves_data_and_explicit_opt_out_even_after_erasure(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await service.ensure_default_profile(db, user.id)
            await db.commit()
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=80, occurred_at=datetime.now(timezone.utc)), consent_version=config.AI_COMPANION_CONSENT_VERSION, adult_confirmed=True)
            await act(db, user, "profile", expected_version=profile.version, profile=ProfileData(age=30, goal="course", sex="male", height_cm=180, activity="low"))
            fields = ("id", "version", "enabled", "data", "settings", "target_history")
            original = {field: getattr(profile, field) for field in fields}
            reloaded = await service.ensure_default_profile(db, user.id)
            assert {field: getattr(reloaded, field) for field in fields} == original
            await act(db, user, "disable", expected_version=profile.version)
            assert not (await service.ensure_default_profile(db, user.id)).enabled
            await service.erase_companion(db, user.id)
            await db.commit()
            assert await service.profile_for(db, user.id) is None
            assert not (await service.ensure_default_profile(db, user.id)).enabled
    asyncio.run(run())


def test_opt_out_before_any_consent_is_remembered(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            await service.ensure_default_profile(db, user.id)
            await db.commit()
            await service.erase_companion(db, user.id)
            await db.commit()
            consent = await service.consent_for(db, user.id)
            assert not consent.is_granted and consent.granted_at is None
            assert not (await service.ensure_default_profile(db, user.id)).enabled
    asyncio.run(run())


def test_nutrition_eligibility_confirmation_history_and_stale_draft(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=90, occurred_at=datetime.now(timezone.utc)))
            await act(db, user, "profile", expected_version=profile.version, profile=ProfileData(goal="weight_loss", age=30, sex="male", height_cm=180, activity="low"))
            assert not (await service.nutrition_suggestion(db, user.id))["available"]
            await act(db, user, "settings", expected_version=profile.version, settings=Settings(nutrition_auto_eligible=True))
            result = await service.nutrition_suggestion(db, user.id)
            assert result["available"] and profile.data["nutrition"] is None  # Read-only suggestion.
            nutrition = Nutrition.model_validate({k: float(v) for k, v in result["nutrition"].items()})
            await act(db, user, "nutrition", expected_version=profile.version, nutrition=nutrition, nutrition_rule_version=result["rule_version"])
            assert profile.data["nutrition_source"] == "calculated" and len(profile.target_history) == 1
            saved = profile.data["nutrition"]
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=95, occurred_at=datetime.now(timezone.utc)))
            assert profile.data["nutrition"] == saved  # New weight cannot silently change a goal.
            with pytest.raises(HTTPException) as stale:
                await act(db, user, "nutrition", expected_version=profile.version, nutrition=nutrition, nutrition_rule_version=result["rule_version"])
            assert stale.value.status_code == 409
            await act(db, user, "settings", expected_version=profile.version, settings=Settings(nutrition_auto_eligible=False))
            assert not (await service.nutrition_suggestion(db, user.id))["available"]
            with pytest.raises(HTTPException) as revoked:
                await act(db, user, "nutrition", expected_version=profile.version, nutrition=nutrition, nutrition_rule_version=result["rule_version"])
            assert revoked.value.status_code == 409
            await act(db, user, "nutrition", expected_version=profile.version, nutrition=nutrition)
            assert profile.data["nutrition_source"] == "manual" and len(profile.target_history) == 2
    asyncio.run(run())


def test_nutrition_requires_recent_weight_and_excludes_future_measurements(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            now = datetime.now(timezone.utc)
            for at in (now - timedelta(days=31), now + timedelta(minutes=4)):
                await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=100, occurred_at=at))
            await act(db, user, "profile", expected_version=profile.version, profile=ProfileData(goal="weight_loss", age=30, sex="male", height_cm=180, activity="low"))
            await act(db, user, "settings", expected_version=profile.version, settings=Settings(nutrition_auto_eligible=True))
            assert not (await service.nutrition_suggestion(db, user.id))["available"]
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=90, occurred_at=now))
            assert (await service.nutrition_suggestion(db, user.id))["nutrition"]["kcal"] == "1918"
    asyncio.run(run())


def test_actions_idempotency_scope_and_totals(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            await enable(db, user)
            now = datetime.now(timezone.utc)
            payload = Action(request_key="repeat-entry-01", kind="entry", entry=EntryData(kind="meal", occurred_at=now, name="Example", nutrition=Nutrition(kcal=500, protein=20, fat=10, carbs=80)))
            await service.apply_action(db, user.id, payload); await db.commit()
            await service.apply_action(db, user.id, payload); await db.commit()
            rows = await service.entries_for(db, user.id, now - timedelta(days=1), now + timedelta(days=1))
            assert len(rows) == 1
            summary = await service.summary_for(db, user.id, now - timedelta(days=1), now + timedelta(days=1))
            assert summary["nutrition"]["kcal"] == "500" and summary["weight_change_kg"] is None
            with pytest.raises(HTTPException) as error:
                await service.apply_action(db, user.id, payload.model_copy(update={"kind": "delete_entry"}))
            assert error.value.status_code == 409
            entry_id, entry_version = rows[0].id, rows[0].version
            await db.rollback()
            foreign = User(name="Other", surname="User", password_hash="fake")
            db.add(foreign); await db.flush(); await enable(db, foreign)
            with pytest.raises(HTTPException) as error:
                await act(db, foreign, "delete_entry", resource_id=entry_id, expected_version=entry_version)
            assert error.value.status_code == 404
    asyncio.run(run())


def test_plan_revision_reminders_and_erasure(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            await act(db, user, "settings", expected_version=profile.version, settings=Settings(course_reminders=True))
            day = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
            plan = PlanData.model_validate({"name": "User plan", "items": [{"name": "Example", "home_amount": 3, "package_amount": 5, "package_unit": "mg", "stages": [{"start_date": day, "end_date": day, "amount": 1, "unit": "mg", "times": ["12:00"], "route": "subcutaneous"}]}]})
            profile = await service.profile_for(db, user.id)
            await act(db, user, "plan", expected_version=profile.version, plan=plan)
            first = await service.current_plan(db, user.id)
            events = list((await db.execute(select(AICompanionEvent))).scalars())
            assert len(events) == 1
            assert events[0].data["route"] == "subcutaneous"
            reminders = list((await db.execute(select(AICompanionReminder).where(AICompanionReminder.status == "pending"))).scalars())
            assert len(reminders) == 1
            first_id, event_id = first.id, events[0].id
            with pytest.raises(HTTPException):
                await act(db, user, "event", resource_id=events[0].id, expected_version=1, status="done")
            await db.rollback()
            await db.refresh(user)
            profile = await service.profile_for(db, user.id)
            await act(db, user, "plan", expected_version=profile.version, plan=plan)
            second = await service.current_plan(db, user.id)
            assert second.id != first_id and second.version == 2
            old_event = await db.get(AICompanionEvent, event_id)
            await db.refresh(old_event)
            assert old_event.status == "cancelled"
            state = await service.get_state(db, user.id)
            assert len(state["events"]) == 1
            assert (await service.context_for(db, user.id))["profile_version"] == state["profile"]["version"]
            chat = AIChat(user_id=user.id, scope="mentor", conversation_id="conv_sensitive")
            db.add(chat); await db.flush()
            db.add(AIMessage(user_id=user.id, chat_id=chat.id, sender=MessageSender.AI, text="private", is_sensitive=True))
            await service.register_resource(db, user.id, "file", "file_sensitive"); await db.commit()
            await service.erase_companion(db, user.id); await db.commit()
            assert await service.profile_for(db, user.id) is None
            assert not list((await db.execute(select(AIMessage))).scalars())
            assert {r.kind for r in (await db.execute(select(AIProviderResource).where(AIProviderResource.status == "pending_delete"))).scalars()} == {"file", "conversation"}
            assert chat.conversation_id.startswith("reset:")
    asyncio.run(run())


def test_cards_require_confirmation_and_reject_stale_profile(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            chat = AIChat(user_id=user.id, conversation_id="conv_draft")
            db.add(chat); await db.flush()
            message = AIMessage(user_id=user.id, chat_id=chat.id, sender=MessageSender.AI, text="draft")
            db.add(message); await db.flush()
            proposal = Proposal(kind="entry", summary="weight", entry=EntryData(kind="weight", occurred_at=datetime.now(timezone.utc), weight_kg=80))
            await service.attach_proposals(db, user.id, message, [proposal], profile)
            await db.commit()
            assert not list((await db.execute(select(AICompanionEntry))).scalars())
            card = message.companion_cards[0]
            await act(db, user, "confirm", message_id=message.id, action_id=card["id"], action_token=card["action_token"])
            assert len(list((await db.execute(select(AICompanionEntry))).scalars())) == 1
            await db.refresh(message)
            assert message.companion_cards[0]["state"] == "confirmed"
            with pytest.raises(HTTPException) as error:
                await act(db, user, "confirm", message_id=message.id, action_id=card["id"], action_token=card["action_token"])
            assert error.value.status_code == 409
    asyncio.run(run())


def test_recurring_is_deduplicated_and_available_without_push(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            now = datetime.now(timezone.utc)
            profile.created_at = now - timedelta(days=1)
            profile.settings = Settings(timezone="UTC", daily_time=(now - timedelta(minutes=1)).time().replace(tzinfo=None)).model_dump(mode="json")
            await db.flush()
            await schedule_recurring(db, profile, now); await db.flush()
            await schedule_recurring(db, profile, now); await db.flush()
            rows = list((await db.execute(select(AICompanionReminder))).scalars())
            assert len(rows) == 1
            await deliver_reminder(db, rows[0], profile, now); await db.flush()
            assert rows[0].status == "sent" and rows[0].message_id
            messages = list((await db.execute(select(AIMessage))).scalars())
            assert len(messages) == 1 and messages[0].is_sensitive
    asyncio.run(run())


@pytest.mark.parametrize("has_consent", [True, False])
def test_companion_turn_persists_draft_private_upload_and_deduplicates(monkeypatch, tmp_path, has_consent):
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from starlette.datastructures import UploadFile
    from src.app.services.ai import chat as chat_service
    from src.database.schemas.ai.chat import AIChatWithMessagesRead
    from src.app.services.ai.companion.dialogue_schemas import DialogueOperation, DialogueTurn
    import src.database.models.ai.attachment as attachment_model
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    monkeypatch.setattr(attachment_model, "PRIVATE_MEDIA_DIR", tmp_path)
    monkeypatch.setattr(chat_service, "send_ai_reply_notification", AsyncMock())
    monkeypatch.setattr(chat_service, "record_customer_event_safe", AsyncMock())
    async def run():
        async with database() as (db, user):
            from src.app.services.ai.data_consent import set_ai_data_consent, AIDataConsentPayload, AI_DATA_CONSENT_VERSION
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
            profile = await enable(db, user) if has_consent else await service.ensure_default_profile(db, user.id)
            await db.commit()
            entry = EntryData(kind="weight", occurred_at=datetime.now(timezone.utc), weight_kg=80)
            seen = {}
            async def respond(**kwargs):
                seen.update(kwargs)
                context = await kwargs["function_tool_executor"]("get_mentor_context", {"sections": ["profile"]})
                if has_consent:
                    assert context["data"]["profile"] == profile.data
                    assert "records" not in context["data"]
                else:
                    assert context == {"ok": False, "error": "personal_data_not_confirmed"}
                await kwargs["resource_recorder"]("conversation", "conv_mentor_turn")
                await kwargs["resource_recorder"]("response", "resp_mock")
                return {"text": "Проверьте вес", "structured_output": {"assistant_text": "Проверьте вес", "companion_dialogue": DialogueTurn(operations=[DialogueOperation(kind="entry", entry=entry, summary="Записать вес", evidence="Вес 80 кг", certain=False)]).model_dump(mode="json")}, "openai_model": "mock", "input_tokens": 100, "output_tokens": 10, "conversation_id": "conv_mentor_turn"}
            professor = SimpleNamespace(create_conversation=AsyncMock(return_value="conv_mock"), send_message_v2=AsyncMock(side_effect=respond), _resolve_model_name=lambda _: "mock")
            result = await chat_service.send_user_chat_message(db, user=user, text="Вес 80 кг", attachments=[UploadFile(file=BytesIO(b"private attachment"), filename="note.txt")], professor_client=professor, allow_commerce=False, companion_profile=profile, client_request_id="request-turn-001", dialogue_protocol=2)
            read = AIChatWithMessagesRead.model_validate(result.chat)
            assert len(read.messages) == 2
            assert len(read.messages[-1].dialogue_cards) == 1
            assert read.scope == "mentor"
            assert not list((await db.execute(select(AICompanionEntry))).scalars())
            attachment = read.messages[0].attachments[0]
            assert attachment.is_private and "/attachments/" in attachment.download_path
            assert seen["input_text"] == "Вес 80 кг"
            assert "companion_context" in seen and not seen["companion_context"]["commerce_allowed"]
            assert seen["companion_context"]["channel"] == "app"
            assert set(seen["companion_context"]) == {"channel", "as_of", "timezone", "commerce_allowed"}
            assert seen["conversation_id"] is None
            if not has_consent:
                assert await service.consent_for(db, user.id) is None
            assert "calculate_course_supply" not in {t["name"] for t in seen["function_tools"]}
            repeat = await chat_service.send_user_chat_message(db, user=user, text="Вес 80 кг", attachments=[UploadFile(file=BytesIO(b"private attachment"), filename="note.txt")], professor_client=professor, allow_commerce=False, companion_profile=profile, client_request_id="request-turn-001", dialogue_protocol=2)
            assert len(repeat.chat.messages) == 2
            professor.send_message_v2.assert_awaited_once()
            if not has_consent:
                card = read.messages[-1].dialogue_cards[0]
                await act(db, user, "dialogue_confirm", message_id=read.messages[-1].id, action_id=card["id"], action_token=card["action_token"], consent_version=config.AI_COMPANION_CONSENT_VERSION, adult_confirmed=True)
                assert service.consent_is_current(await service.consent_for(db, user.id))
                assert len(list((await db.execute(select(AICompanionEntry))).scalars())) == 1
    asyncio.run(run())


def test_mentor_context_reads_only_requested_sections_and_owned_records(monkeypatch):
    from fastapi import Response
    from src.app.modules.users.me.companion import mentor_context
    from src.app.services.ai.companion.mentor_context import MentorContextRequest
    from src.app.services.ai.data_consent import AI_DATA_CONSENT_VERSION, AIDataConsentPayload, set_ai_data_consent

    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)

    async def run():
        async with database() as (db, user):
            await enable(db, user)
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
            other = User(name="Other", surname="Companion", password_hash="not-a-password")
            db.add(other)
            await db.flush()
            await enable(db, other)
            now = service.now_utc()
            macros = Nutrition(kcal=100, protein=10, fat=0, carbs=15)
            for owner, name in [(user, "Рис с овощами"), (user, "Суп"), (other, "Рис с рыбой")]:
                await act(db, owner, "entry", entry=EntryData(kind="meal", name=name, occurred_at=now, nutrition=macros))
            response = Response()
            result = await mentor_context(MentorContextRequest(sections=["records"], diary_kind="meal", query="Рис"), response, user, db)
            assert result["ok"] is True
            assert response.headers["cache-control"] == "no-store"
            assert set(result["data"]) == {"as_of", "timezone", "records"}
            assert [item["data"]["name"] for item in result["data"]["records"]["entries"]] == ["Рис с овощами"]
            nutrition = await mentor_context(MentorContextRequest(sections=["nutrition"]), Response(), user, db)
            assert nutrition["data"]["nutrition"]["logged_today"]["kcal"] == "200"
            assert "profile" not in nutrition["data"]

    asyncio.run(run())


def test_migration_upgrade_downgrade_on_minimal_previous_schema():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text
    async def run():
        assert URL and make_url(URL).database == "companion_test"
        engine = create_async_engine(URL, poolclass=NullPool)
        try:
            async with engine.connect() as connection:
                transaction = await connection.begin()
                await connection.execute(text("CREATE TABLE users (id BIGINT PRIMARY KEY)"))
                await connection.execute(text("CREATE TABLE ai_messages (id BIGINT PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(id))"))
                await connection.execute(text("CREATE TABLE attachments (id BIGINT PRIMARY KEY)"))
                def migrate(sync):
                    path = Path(__file__).parents[1] / "migrations/versions/a2c4e6f8b0d2_add_ai_companion.py"
                    spec = importlib.util.spec_from_file_location("companion_migration", path)
                    module = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(module)
                    with Operations.context(MigrationContext.configure(sync)):
                        module.upgrade()
                        assert "ai_companion_profiles" in inspect(sync).get_table_names()
                        assert "is_sensitive" in {c["name"] for c in inspect(sync).get_columns("ai_messages")}
                        module.downgrade()
                        assert "ai_companion_profiles" not in inspect(sync).get_table_names()
                        assert {c["name"] for c in inspect(sync).get_columns("ai_messages")} == {"id", "user_id"}
                await connection.run_sync(migrate)
                await transaction.rollback()
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_erasure_during_generation_cannot_restore_health_messages(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.app.services.ai import chat as chat_service
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    monkeypatch.setattr(chat_service, "record_customer_event_safe", AsyncMock())
    async def run():
        async with database() as (db, user):
            from src.app.services.ai.data_consent import set_ai_data_consent, AIDataConsentPayload, AI_DATA_CONSENT_VERSION
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
            profile = await enable(db, user)
            user_id = user.id
            async def respond(**kwargs):
                await kwargs["resource_recorder"]("conversation", kwargs["conversation_id"])
                await service.erase_companion(db, user_id)
                await db.commit()
                return {"text": "must not persist", "structured_output": {"assistant_text": "must not persist"}, "openai_model": "mock", "conversation_id": kwargs["conversation_id"]}
            professor = SimpleNamespace(create_conversation=AsyncMock(return_value="conv_inflight"), send_message_v2=respond, _resolve_model_name=lambda _: "mock")
            with pytest.raises(HTTPException) as error:
                await chat_service.send_user_chat_message(db, user=user, text="sensitive", attachments=None, professor_client=professor, companion_profile=profile, client_request_id="request-delete-race", dialogue_protocol=2, allow_commerce=False)
            assert error.value.status_code == 409
            assert not list((await db.execute(select(AIMessage).where(AIMessage.user_id == user_id))).scalars())
            chat = (await db.execute(select(AIChat).where(AIChat.user_id == user_id))).scalar_one()
            assert chat.conversation_id.startswith("reset:")
    asyncio.run(run())


def test_pause_cancels_future_and_stale_profile_card_is_rejected(monkeypatch):
    from src.app.services.ai.companion.schemas import ProfileData
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            chat = AIChat(user_id=user.id, conversation_id="conv_stale")
            db.add(chat); await db.flush()
            message = AIMessage(user_id=user.id, chat_id=chat.id, sender=MessageSender.AI, text="draft")
            db.add(message); await db.flush()
            await service.attach_proposals(db, user.id, message, [Proposal(kind="profile", summary="profile", profile=ProfileData(age=30))], profile)
            await db.commit()
            card = message.companion_cards[0]
            await act(db, user, "entry", entry=EntryData(kind="weight", weight_kg=80, occurred_at=datetime.now(timezone.utc)))
            await act(db, user, "profile", expected_version=profile.version, profile=ProfileData(goal="maintain", age=40, sex="male", height_cm=180, activity="low"))
            with pytest.raises(HTTPException) as error:
                await act(db, user, "confirm", message_id=message.id, action_id=card["id"], action_token=card["action_token"])
            assert error.value.status_code == 409
            # Failed confirmation has no partial writes.
            assert (await service.profile_for(db, user.id)).data["age"] == 40
            day = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
            plan = PlanData.model_validate({"name": "Pause", "items": [{"name": "Example", "stages": [{"start_date": day, "end_date": day, "amount": 1, "unit": "mg", "times": ["12:00"]}]}]})
            profile = await service.profile_for(db, user.id)
            await act(db, user, "plan", expected_version=profile.version, plan=plan)
            await act(db, user, "plan_status", expected_version=profile.version, status="paused")
            events = list((await db.execute(select(AICompanionEvent))).scalars())
            assert all(event.status == "cancelled" for event in events)
            assert not (await service.supply_for(db, user.id))["available"]
    asyncio.run(run())


def test_account_deletion_queues_companion_erasure(monkeypatch):
    from unittest.mock import AsyncMock
    from starlette.requests import Request
    from src.app.services.auth import service as auth
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    _patched_value_500 = AsyncMock()
    for target in ('src.app.services.auth.service.email._apply_auth_rate_limit', 'src.app.services.auth.service.phone._apply_auth_rate_limit', 'src.app.services.auth.service.rate_limits._apply_auth_rate_limit', 'src.app.services.auth.service.sessions._apply_auth_rate_limit', 'src.app.services.auth.service.telegram._apply_auth_rate_limit',):
        monkeypatch.setattr(target, _patched_value_500)
    async def run():
        async with database() as (db, user):
            await enable(db, user)
            user_id = user.id
            await service.register_resource(db, user_id, "file", "file_account")
            await db.commit()
            await auth.delete_user_account(Request({"type": "http", "headers": []}), user, db)
            assert (await db.execute(select(User.id).where(User.id == user_id))).scalar_one_or_none() is None
            assert await service.profile_for(db, user_id) is None
            resource = (await db.execute(select(AIProviderResource))).scalar_one()
            assert resource.status == "pending_delete"
    asyncio.run(run())


def test_my_course_keeps_profile_and_schedule_and_deduplicates_checkins(monkeypatch):
    from src.app.services.ai.companion import mobile_push
    from src.app.services.ai.companion.schemas import CourseProgram

    now = datetime(2030, 1, 7, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "now_utc", lambda: now)

    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            program = CourseProgram.model_validate({
                "answers": {"goal": "More peaceful evenings", "pregnancy": "skip", "topics": ["wellbeing", "habits"]},
                "title": "Peaceful evenings", "started_on": "2030-01-07", "week_start": "2030-01-07", "reminder_time": "20:00",
            })
            await act(db, user, "course_program", expected_version=profile.version, course_program=program)
            state = await service.get_state(db, user.id)
            assert state["profile"]["course_program"]["title"] == "Peaceful evenings"
            assert state["profile"]["data"] == {}
            assert (await mobile_push.candidates(db, profile, now))["course-checkin:2030-01-07"].due == now

            plan = PlanData.model_validate({"name": "Existing schedule", "items": [{"name": "Appointment", "stages": [
                {"start_date": "2030-01-07", "end_date": "2030-01-21", "unit": "event", "amount": 1, "weekdays": [0], "times": ["22:00"]},
            ]}]})
            await act(db, user, "plan", expected_version=profile.version, plan=plan, plan_reminders=True)
            assert profile.settings["course_reminders"]
            assert profile.course_program["title"] == "Peaceful evenings"
            assert (await service.supply_for(db, user.id))["items"] == []

            await act(db, user, "entry", entry=EntryData(kind="wellbeing", occurred_at=now, wellbeing=4))
            checkin = EntryData(kind="wellbeing", occurred_at=now, wellbeing=5, course_checkin={"habit_done": False})
            await act(db, user, "entry", entry=checkin)
            start, end = now - timedelta(hours=1), now + timedelta(hours=1)
            matches = await service.entries_for(db, user.id, start, end, course_checkins=True)
            assert len(matches) == 1
            assert matches[0].data["course_checkin"] == {"habit_done": False}
            assert "course-checkin:2030-01-07" not in await mobile_push.candidates(db, profile, now)
            with pytest.raises(HTTPException, match="Отметка за этот день уже есть"):
                await act(db, user, "entry", entry=checkin)
    asyncio.run(run())


def test_course_survey_saves_missing_details_and_weight_once(monkeypatch):
    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)

    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            profile.data = {"height_cm": "170", "goal": "maintain"}
            await db.commit()
            action = Action(
                request_key=str(uuid4()), kind="course_program", expected_version=profile.version,
                course_program={"title": "Better routine", "answers": {
                    "goal": "More energy", "topics": ["wellbeing"], "restrictions": "no", "pregnancy": "no", "breastfeeding": "no",
                }},
                course_profile={"sex": "female", "age": 38, "height_cm": "179", "weight_kg": "70.5", "activity": "light"},
            )
            original = await service.apply_action(db, user.id, action)
            await db.commit()
            assert await service.apply_action(db, user.id, action) == original
            assert profile.data == {"age": 38, "sex": "female", "height_cm": "170", "goal": "maintain", "activity": "light"}
            assert profile.course_program["answers"]["pregnancy"] == "no"
            entries = (await db.scalars(select(AICompanionEntry).where(
                AICompanionEntry.user_id == user.id, AICompanionEntry.kind == "weight",
            ))).all()
            assert [entry.data["weight_kg"] for entry in entries] == ["70.5"]
    asyncio.run(run())


def test_medical_notes_stay_private_when_saved_from_profile_and_course(monkeypatch):
    from cryptography.fernet import Fernet
    from src.app.services.ai.companion import health_notes

    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)
    monkeypatch.setattr(config, "AI_COMPANION_HEALTH_KEY", Fernet.generate_key().decode("ascii"))

    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            args = {"resource_id": profile.id, "health_notes": {"lab_results": "private lab note"}}
            with pytest.raises(HTTPException, match="Подтвердите сохранение"):
                await act(db, user, "health_notes", expected_version=profile.version, **args)
            assert profile.private_health_notes is None
            with pytest.raises(HTTPException, match="Откройте медицинские записи заново"):
                await act(db, user, "health_notes", expected_version=profile.version, **{**args, "resource_id": profile.id + 1}, health_notes_consent="health-notes-v1")
            await act(db, user, "health_notes", expected_version=profile.version, **args, health_notes_consent="health-notes-v1")
            course = {"title": "Better routine", "answers": {"goal": "More energy", "topics": ["wellbeing"], "restrictions": "no"}}
            await act(db, user, "course_program", expected_version=profile.version, resource_id=profile.id,
                      course_program=course, course_profile={}, health_notes={"allergies": "private allergy note"}, health_notes_consent="health-notes-v1")
            assert "private" not in profile.private_health_notes
            assert health_notes.read(profile.private_health_notes).lab_results == "private lab note"
            course_view = (await service.read_health_notes(db, user.id, "course"))["notes"]
            assert course_view == {"allergies": "private allergy note", "medicines": "", "conditions": "", "doctor_restrictions": ""}
            state = await service.get_state(db, user.id)
            assert "private_health_notes" not in state["profile"]
            assert "private allergy note" not in str(state)
            assert "private allergy note" not in str(await service.context_for(db, user.id))
            await act(db, user, "health_notes", expected_version=profile.version, resource_id=profile.id, health_notes=None)
            assert profile.private_health_notes is None
            assert profile.course_program["title"] == course["title"]
    asyncio.run(run())


def test_mentor_entry_records_current_consent_and_revoke_blocks_course_review(monkeypatch):
    from src.app.services.ai.data_consent import AI_DATA_CONSENT_VERSION, AIDataConsentPayload, set_ai_data_consent

    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)

    async def run():
        async with database() as (db, user):
            assert not (await service.mentor_ai_consent_status(db, user.id))["granted"]
            with pytest.raises(HTTPException, match="при входе в Наставника"):
                await service.require_mentor_ai_consent(db, user.id)
            with pytest.raises(HTTPException, match="совершеннолетие"):
                await service.grant_mentor_ai_consent(db, user.id, service.MENTOR_AI_CONSENT_VERSION, False)
            await service.grant_mentor_ai_consent(db, user.id, service.MENTOR_AI_CONSENT_VERSION, True)
            await db.commit()
            assert (await service.mentor_ai_consent_status(db, user.id))["granted"]
            assert not (await service.get_state(db, user.id))["consent_required"]
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=False, version=AI_DATA_CONSENT_VERSION))
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
            assert not (await service.mentor_ai_consent_status(db, user.id))["granted"]
    asyncio.run(run())


def test_course_confirmation_uses_the_available_products_in_the_approved_draft(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.app.modules.users.me.companion import course_catalog, course_draft, course_review
    from src.app.services import rate_limit
    from src.app.services.ai.companion.schemas import CourseDraftRequest, CourseReviewRequest
    from src.database.models import CatalogSettings, Product, Variant
    from src.integrations import ai

    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            eligible = Product(sku="course-paper", name="Paper journal", in_stock=True)
            bottle = Product(sku="course-bottle", name="Water bottle", in_stock=True)
            unavailable = Product(sku="course-unavailable", name="Paper diary", in_stock=True)
            hidden = Product(sku="course-hidden", name="Hidden journal", in_stock=True, is_visible_in_app=False)
            other = Product(sku="not-curated", name="Other product", in_stock=True)
            for product, stock in ((eligible, 5), (bottle, 5), (unavailable, 2), (hidden, 5), (other, 5)):
                product.variants = [Variant(name="Default", stock=stock, price=100)]
            db.add_all([eligible, bottle, unavailable, hidden, other, CatalogSettings(id=1, stock_reduction_enabled=True, stock_reduction=2)])
            await db.flush()
            review_model = AsyncMock(return_value={
                "focus": "goal", "catalog_plan": {"topics": ["habits", "wellbeing"], "products": [
                    {"product_id": bottle.id, "topic": "habits"}, {"product_id": other.id, "topic": "habits"},
                    {"product_id": hidden.id, "topic": "wellbeing"},
                ]},
            })
            draft_model = AsyncMock(return_value={
                "focus": "goal", "catalog_plan": {"topics": ["habits", "wellbeing"], "products": [
                    {"product_id": other.id, "topic": "habits"},
                ]}, "tracking_plan": {"first_checkin": "set_week_goal", "weekly_review": "review_routine"},
            })
            monkeypatch.setattr(ai, "get_professor_client", lambda: SimpleNamespace(
                select_course_categories=AsyncMock(return_value={"category_ids": [0]}),
                review_course_questionnaire=review_model, draft_mentor_course=draft_model,
            ))
            monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())
            monkeypatch.setattr(service, "require_mentor_ai_consent", AsyncMock())
            questionnaire = CourseReviewRequest.model_validate({"profile_id": profile.id,
                "answers": {"goal": "Track my routine", "restrictions": "no", "topics": ["wellbeing"]}, "medical": {},
            })
            review = await course_review(questionnaire, SimpleNamespace(), user, db)
            assert [item["id"] for item in review_model.call_args.args[0]["catalog"]] == [eligible.id, bottle.id, other.id]
            assert review.catalog_plan.product_ids == [bottle.id, other.id]
            draft = await course_draft(CourseDraftRequest(
                questionnaire=questionnaire, selection_token=review.selection_token, product_ids=[other.id],
            ), SimpleNamespace(), user, db)
            assert not profile.course_program
            saved = {"title": "Track routine", "answers": questionnaire.answers, "review_focus": draft.focus,
                     "catalog_plan": draft.catalog_plan, "tracking_plan": draft.tracking_plan}
            with pytest.raises(HTTPException, match="Подборка устарела"):
                await act(db, user, "course_program", expected_version=profile.version, course_program=saved)
            tampered = {**saved, "tracking_plan": {"first_checkin": "set_week_goal", "weekly_review": "review_obstacles"}}
            with pytest.raises(HTTPException, match="Черновик курса изменился"):
                await act(db, user, "course_program", expected_version=profile.version, course_program=tampered, action_token=draft.preview_token)
            other.archived = True
            await db.flush()
            with pytest.raises(HTTPException, match="Наличие товаров изменилось"):
                await act(db, user, "course_program", expected_version=profile.version, course_program=saved, action_token=draft.preview_token)
            assert not profile.course_program
            other.archived = False
            await db.flush()
            await act(db, user, "course_program", expected_version=profile.version, course_program=saved, action_token=draft.preview_token)
            assert profile.course_program["catalog_plan"] == draft.catalog_plan.model_dump()
            await act(db, user, "course_program", expected_version=profile.version, course_program={**saved, "simple": True})
            assert profile.course_program["simple"] is True
            result = await course_catalog(for_program=True, user=user, db=db)
            assert [product["id"] for product in result["products"]] == [other.id]
            other.archived = True
            await db.flush()
            result = await course_catalog(for_program=True, user=user, db=db)
            assert result["products"] == []
            historical = await course_catalog(True, user, db, include_saved_details=True)
            assert historical["products"] == [{
                "id": other.id, "name": "Other product", "image_url": "https://example.test/media/products/product.png", "can_open": False,
            }]
    asyncio.run(run())


@pytest.mark.parametrize("outcome, has_plan, partial", [("approved", True, False), ("amended", True, False),
    ("rejected", True, False), ("approved", False, False), ("amended", False, False), ("rejected", False, False),
    ("approved", True, True), ("amended", True, True)])
def test_course_intake_consultation_stages_the_plan_and_applies_the_decision_once(monkeypatch, outcome, has_plan, partial):
    from unittest.mock import AsyncMock
    from src.app.services.ai.companion.course_preview import course_plan_digest, sign_course_preview
    from src.app.services.ai.companion.schemas import CourseProgram

    now = datetime(2030, 1, 2, 10, tzinfo=timezone.utc)
    monkeypatch.setattr(service, "now_utc", lambda: now)
    monkeypatch.setattr(service, "require_mentor_ai_consent", AsyncMock())

    async def run():
        async with database() as (db, user):
            profile = await enable(db, user)
            program = CourseProgram.model_validate({
                "title": "Track routine", "answers": {"goal": "Track routine", "restrictions": "no", "topics": ["wellbeing"]},
                "review_focus": "wellbeing", "catalog_plan": {"topics": ["wellbeing"], "products": []},
                "tracking_plan": {"first_checkin": "record_baseline", "weekly_review": "review_routine"},
                "intake_proposal": {"source_title": "Fixture protocol", "source_url": "https://example.test/protocol",
                    "plan": {"name": "Fixture plan", "source": "ai_recommended_plan", "timezone": "UTC", "items": [
                        {"name": "Fixture", "stages": [{"start_date": "2030-01-03", "end_date": "2030-01-03", "amount": 1,
                                                          "unit": "tablet", "route": "oral", "times": ["12:00"]}]}]}},
            })
            proposed_plan = program.intake_proposal.plan
            if not has_plan:
                program.intake_proposal.plan = None
            if partial:
                program.intake_proposal.missing_products = ["Unresolved fixture"]
            digest = course_plan_digest(program.answers, program.review_focus, program.catalog_plan, program.tracking_plan,
                                        program.presentation, program.intake_proposal)
            assert digest != course_plan_digest(program.answers, program.review_focus, program.catalog_plan, program.tracking_plan)
            token = sign_course_preview("course", user.id, profile.id, version=profile.version, plan=digest)
            await act(db, user, "course_program", expected_version=profile.version, course_program=program, action_token=token)
            assert await service.current_plan(db, user.id) is None
            assert not (await db.scalars(select(AICompanionEvent))).all()
            assert not (await db.scalars(select(AICompanionReminder).where(AICompanionReminder.kind == "course"))).all()
            modified = None
            if outcome == "amended":
                modified = proposed_plan.model_dump(mode="json")
                modified["items"][0]["stages"][0]["times"] = ["15:00"]
            decision = {"outcome": outcome}
            if outcome != "approved":
                decision["note"] = "Recorded after consultation"
            action = Action(kind="course_intake_review", request_key=str(uuid4()), expected_version=profile.version,
                            intake_decision=decision, plan=modified, plan_reminders=True)
            if outcome == "approved" and (not has_plan or partial):
                with pytest.raises(HTTPException, match="Внесите расписание"):
                    await service.apply_action(db, user.id, action)
                assert await service.current_plan(db, user.id) is None
                return
            first = await service.apply_action(db, user.id, action)
            await db.commit()
            assert await service.apply_action(db, user.id, action) == first
            events = (await db.scalars(select(AICompanionEvent))).all()
            reminders = (await db.scalars(select(AICompanionReminder).where(AICompanionReminder.kind == "course"))).all()
            assert profile.course_program["intake_decision"]["outcome"] == outcome
            assert profile.course_program["intake_decision"]["note"] == decision.get("note", "")
            assert len(events) == len(reminders) == (0 if outcome == "rejected" else 1)
            if events:
                assert events[0].scheduled_at.hour == (15 if outcome == "amended" else 12)
                assert (await service.current_plan(db, user.id)).data["source"] == "user_supplied_plan"
    asyncio.run(run())


def test_course_help_is_private_read_only_and_idempotent(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src.app.services.ai import chat as chat_service
    from src.app.services.ai.data_consent import AI_DATA_CONSENT_VERSION, AIDataConsentPayload, set_ai_data_consent

    monkeypatch.setattr(config, "AI_COMPANION_ENABLED", True)

    async def run():
        async with database() as (db, user):
            await set_ai_data_consent(db, user.id, AIDataConsentPayload(granted=True, version=AI_DATA_CONSENT_VERSION))
            profile = await enable(db, user)
            await db.commit()
            provider = SimpleNamespace(
                create_conversation=AsyncMock(return_value="conv_mock"),
                explain_course_intake=AsyncMock(return_value={"reply": "Это данные из вашей схемы."}),
            )
            request = dict(
                user=user, text="Что записано?", attachments=None, professor_client=provider, allow_commerce=False,
                companion_profile=profile, client_request_id="request-course-help", dialogue_protocol=2,
                course_help={"event_id": 57, "language": "ru", "intake": {"name": "Example", "amount": "1", "unit": "mg"}},
            )
            result = await chat_service.send_user_chat_message(db, **request)
            replay = await chat_service.send_user_chat_message(db, **request)
            assert len(replay.chat.messages) == 2
            assert result.chat.messages[-1].text == "Это данные из вашей схемы."
            assert all(message.is_sensitive for message in result.chat.messages)
            provider.explain_course_intake.assert_awaited_once()
            sent = provider.explain_course_intake.call_args.args[0]
            assert sent == {
                "language": request["course_help"]["language"],
                "question": request["text"],
                "intake": request["course_help"]["intake"],
            }
            assert not (await db.scalars(select(AICompanionEntry))).all()

    asyncio.run(run())
