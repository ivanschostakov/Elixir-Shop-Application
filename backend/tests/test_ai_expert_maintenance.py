from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import config
from src.app.modules.auth.dependencies import get_current_user
from src.app.modules.users.me import ai_chat, companion
from src.app.modules.users.me.ai_maintenance import NOTICE, maintenance_chat
from src.database import get_db


@pytest.fixture
def chat_client(monkeypatch):
    monkeypatch.setattr(config, "AI_EXPERT_MAINTENANCE", True)
    app = FastAPI()
    app.include_router(ai_chat.ai_chat_router)
    app.include_router(companion.companion_router)
    user = SimpleNamespace(id=123)
    db = object()
    app.dependency_overrides.update({
        get_db: lambda: db,
        get_current_user: lambda: user,
        companion.native_access: lambda: user,
        ai_chat.get_professor_client: lambda: object(),
    })
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize(("suffix", "scope"), [("", "ordinary"), ("/companion/messages", "mentor")])
def test_notice_read_and_send_use_existing_client_contract(chat_client, monkeypatch, suffix, scope):
    blocked = AsyncMock(side_effect=AssertionError("Chat data, consent or provider accessed"))
    monkeypatch.setattr(ai_chat, "get_ai_chat_by_user_id", blocked)
    monkeypatch.setattr(ai_chat, "require_ai_data_consent", blocked)
    monkeypatch.setattr(ai_chat, "send_user_chat_message", blocked)
    monkeypatch.setattr(companion.service, "profile_for", blocked)
    monkeypatch.setattr(companion, "_message", blocked)
    url = "/ai-chat" + suffix
    for response in (chat_client.get(url), chat_client.post(url, data={
        "text": "not forwarded", "client_request_id": "client-key-test", "dialogue_protocol": "2",
    }, files={"attachments": ("test.txt", b"not forwarded", "text/plain")})):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["maintenance"] is True and body["last_turn"] is None
        assert body["chat"]["scope"] == scope
        assert [m["sender"] for m in body["chat"]["messages"]] == ["ai"]
        assert body["chat"]["messages"][0]["text"] == NOTICE
        assert NOTICE.count("https://") == 5
    blocked.assert_not_awaited()


@pytest.mark.parametrize("path", [
    "course-goal", "course-review", "course-draft", "workout-draft", "meal-estimate", "nutrition-help",
])
def test_mentor_generation_is_paused(chat_client, path):
    response = chat_client.post(f"/ai-chat/companion/{path}")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ai_maintenance"


def test_transcription_is_paused(chat_client):
    response = chat_client.post("/ai-chat/transcribe", files={"audio": ("voice.m4a", b"voice", "audio/m4a")})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ai_maintenance"


def test_disabled_flag_returns_control_to_normal_chat(monkeypatch):
    monkeypatch.setattr(config, "AI_EXPERT_MAINTENANCE", False)
    assert maintenance_chat(123, "ordinary") is None
    assert maintenance_chat(123, "mentor") is None
