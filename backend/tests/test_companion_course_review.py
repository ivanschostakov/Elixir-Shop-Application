import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.app.modules.users.me.companion import course_review, service
from src.app.services import rate_limit
from src.app.services.ai.companion.schemas import Action, CourseReviewRequest
from src.integrations import ai


def questionnaire(**changes):
    values = {"profile_id": 9, "sex": "male", "answers": {
        "goal": "Set a goal", "restrictions": "yes", "pregnancy": "yes", "topics": ["wellbeing"],
    }, "medical": {"doctor_restrictions": "Discuss with doctor"}}
    return CourseReviewRequest.model_validate({**values, **changes})


@pytest.mark.parametrize("note", ["", "   "])
def test_course_requires_doctor_note_before_review_and_before_save(note):
    with pytest.raises(ValidationError, match="Опишите ограничения врача"):
        questionnaire(medical={"doctor_restrictions": note})

    async def run():
        db = SimpleNamespace(flush=AsyncMock())
        profile = SimpleNamespace(version=1, data={"sex": "male"}, settings={})
        action = Action(kind="course_program", request_key="course-review-test", expected_version=1,
            course_profile={}, course_program={"title": "Course goal", "answers": {"goal": "Goal", "restrictions": "yes", "topics": ["wellbeing"]}})
        with pytest.raises(HTTPException, match="Опишите ограничения врача"):
            await service.apply_payload(db, 1, profile, action)
        db.flush.assert_not_awaited()
    asyncio.run(run())


def test_course_review_needs_recorded_consent_and_sends_only_questionnaire(monkeypatch):
    model = SimpleNamespace(review_course_questionnaire=AsyncMock(return_value={"focus": "wellbeing"}))
    monkeypatch.setattr(ai, "get_professor_client", lambda: model)
    require = AsyncMock(side_effect=HTTPException(403, "Consent required"))
    monkeypatch.setattr(service, "require_mentor_ai_consent", require)
    monkeypatch.setattr(service, "profile_for", AsyncMock(return_value=SimpleNamespace(
        id=9, enabled=True, data={"sex": "male", "preferences": "not part of questionnaire"},
    )))
    monkeypatch.setattr(rate_limit, "enforce_rate_limit", AsyncMock())

    async def run():
        db = SimpleNamespace(commit=AsyncMock())
        with pytest.raises(HTTPException, match="Consent required"):
            await course_review(questionnaire(), SimpleNamespace(), SimpleNamespace(id=1), db)
        model.review_course_questionnaire.assert_not_awaited()
        require.side_effect = None
        result = await course_review(questionnaire(), SimpleNamespace(), SimpleNamespace(id=1), db)
        sent = model.review_course_questionnaire.call_args.args[0]
        assert sent["medical"] == {"doctor_restrictions": "Discuss with doctor"}
        assert sent["answers"]["pregnancy"] == "skip"
        assert "not part of questionnaire" not in str(sent)
        assert result.focus == "doctor"
    asyncio.run(run())
