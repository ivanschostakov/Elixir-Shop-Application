from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

import src.app.modules.app_integrity.router as app_integrity_router_module
import src.app.modules.auth.dependencies as auth_dependencies
import src.app.modules.users.me.ai_chat as ai_chat_router_module
import src.app.services.app_integrity.service as app_integrity
from src.app.main import app
from src.database import get_db
from src.database.models import User
from src.integrations.ai import get_professor_client

pytestmark = pytest.mark.real_app_integrity


def _fake_user() -> User:
    return User(
        id=123,
        email="integrity-user@example.com",
        password_hash="hash",
        name="Integrity",
        surname="User",
        is_active=True,
    )


def _integrity_headers(*, action: str, token: str = "signed-assertion") -> dict[str, str]:
    return {
        app_integrity.APP_INTEGRITY_ACTION_HEADER: action,
        app_integrity.APP_INTEGRITY_PLATFORM_HEADER: "ios",
        app_integrity.APP_INTEGRITY_REQUEST_HASH_HEADER: "test-request-hash",
        app_integrity.APP_INTEGRITY_TOKEN_HEADER: token,
    }


class _FakeDb:
    def __init__(self):
        self.added = []

    def add(self, value):
        self.added.append(value)

    async def commit(self):
        return None

    async def refresh(self, value):
        if getattr(value, "id", None) is None:
            value.id = 1


@pytest.fixture(autouse=True)
def enforce_app_integrity(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(app_integrity, "APP_INTEGRITY_IOS_TEAM_ID", "TEAMID1234")
    monkeypatch.setattr(app_integrity, "APP_INTEGRITY_IOS_BUNDLE_ID", "com.example.app")
    monkeypatch.setattr(app_integrity, "_verify_ios_app_attest_assertion", AsyncMock(return_value=(True, None)))
    monkeypatch.setattr(app_integrity, "APP_INTEGRITY_VERIFIER_URL", None)


@pytest.fixture()
def guarded_app_overrides():
    async def fake_get_db():
        yield _FakeDb()

    async def fake_get_current_user():
        return _fake_user()

    app.dependency_overrides[get_db] = fake_get_db
    app.dependency_overrides[auth_dependencies.get_current_user] = fake_get_current_user
    app.dependency_overrides[get_professor_client] = lambda: SimpleNamespace()

    try:
        yield
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(auth_dependencies.get_current_user, None)
        app.dependency_overrides.pop(get_professor_client, None)


def test_orders_route_rejects_missing_app_integrity(guarded_app_overrides):
    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/v1/users/me/orders",
            json={"draft_id": 1, "payment_method": "later"},
        )

    assert response.status_code == 403
    assert response.json()["detail"] == "App integrity check failed"


def test_checkout_recovery_requires_read_proof_before_lookup(guarded_app_overrides):
    path = "/api/v1/users/me/orders/by-request/78ff482c-c0fe-4819-929d-3146a5457820"
    with TestClient(app) as test_client:
        assert test_client.get(path).status_code == 403
        assert test_client.get(path, headers=_integrity_headers(action="orders:create")).status_code == 403


def test_app_integrity_config_is_public(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        app_integrity_router_module,
        "APP_INTEGRITY_ANDROID_CLOUD_PROJECT_NUMBER",
        "740198387474",
    )

    with TestClient(app) as test_client:
        response = test_client.get("/api/v1/app-integrity/config")

    assert response.status_code == 200
    assert response.json() == {"android_cloud_project_number": "740198387474"}


def test_payments_route_rejects_missing_app_integrity(guarded_app_overrides):
    with TestClient(app) as test_client:
        response = test_client.post("/api/v1/payments/create", json={"order_id": 1})

    assert response.status_code == 403
    assert response.json()["detail"] == "App integrity check failed"


@pytest.mark.parametrize("recognition,code", [
    ("UNRECOGNIZED_VERSION", "android_app_unrecognized"), ("UNEVALUATED", "android_app_unevaluated")
])
def test_android_payment_is_blocked_before_order_lookup(guarded_app_overrides, monkeypatch, recognition, code):
    import time
    import src.app.modules.payments.router as payments
    lookup = AsyncMock()
    monkeypatch.setattr(payments, "get_order_for_user", lookup)
    monkeypatch.setattr(app_integrity, "APP_INTEGRITY_ANDROID_PACKAGE_NAME", "com.example.app")
    monkeypatch.setattr(app_integrity, "_decode_android_integrity_token", AsyncMock(return_value={
        "tokenPayloadExternal": {"requestDetails": {"requestPackageName": "com.example.app",
            "timestampMillis": str(int(time.time() * 1000)), "requestHash": "test-request-hash"},
            "appIntegrity": {"appRecognitionVerdict": recognition}}}))
    headers = _integrity_headers(action="payments:create")
    headers[app_integrity.APP_INTEGRITY_PLATFORM_HEADER] = "android"
    with TestClient(app) as test_client:
        response = test_client.post("/api/v1/payments/create", json={"order_id": 1}, headers=headers)
    assert response.status_code == 403 and response.json()["detail"]["code"] == code
    lookup.assert_not_awaited()


def test_ai_chat_route_rejects_missing_app_integrity(guarded_app_overrides):
    with TestClient(app) as test_client:
        response = test_client.post("/api/v1/users/me/ai-chat", data={"text": "hello"})

    assert response.status_code == 403
    assert response.json()["detail"] == "App integrity check failed"


def test_ai_chat_route_accepts_matching_app_integrity(monkeypatch: pytest.MonkeyPatch, guarded_app_overrides):
    async def fake_get_ai_chat_by_user_id(*_args, **_kwargs):
        return {
            "id": 77,
            "user_id": 123,
            "conversation_id": "conv_123",
            "current_tokens": 10,
            "total_tokens": 42,
            "messages": [],
            "created_at": "2026-05-01T00:00:00Z",
            "updated_at": "2026-05-01T00:00:00Z",
        }

    monkeypatch.setattr(ai_chat_router_module, "get_ai_chat_by_user_id", fake_get_ai_chat_by_user_id)

    with TestClient(app) as test_client:
        response = test_client.get(
            "/api/v1/users/me/ai-chat",
            headers=_integrity_headers(action="ai-chat:read"),
        )

    assert response.status_code == 200, response.text
    assert response.json()["chat"]["id"] == 77


def test_ios_assertion_challenge_requires_action(guarded_app_overrides):
    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/v1/app-integrity/ios/challenge",
            json={"purpose": "assertion"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == "action is required for assertion challenges"


def test_ios_attestation_challenge_returns_one_time_challenge(monkeypatch: pytest.MonkeyPatch, guarded_app_overrides):
    monkeypatch.setattr(app_integrity.secrets, "token_urlsafe", lambda _length: "server-challenge")

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/v1/app-integrity/ios/challenge",
            json={"purpose": "attestation"},
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"challenge": "server-challenge"}


def test_ios_register_route_returns_registered_key(monkeypatch: pytest.MonkeyPatch, guarded_app_overrides):
    async def fake_register_ios_app_attest_key_service(*_args, **_kwargs):
        return SimpleNamespace(key_id="key-id", environment="production")

    monkeypatch.setattr(
        app_integrity_router_module,
        "register_ios_app_attest_key_service",
        fake_register_ios_app_attest_key_service,
    )

    with TestClient(app) as test_client:
        response = test_client.post(
            "/api/v1/app-integrity/ios/register",
            json={
                "key_id": "key-id",
                "challenge": "server-challenge",
                "attestation_object": "attestation-object",
            },
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"key_id": "key-id", "environment": "production"}


def test_ios_preverify_route_returns_a_user_bound_grant(monkeypatch, guarded_app_overrides):
    verify = AsyncMock(return_value=SimpleNamespace(challenge="one-use-grant"))
    monkeypatch.setattr(app_integrity_router_module, "preverify_ios_app_attest_assertion", verify)
    with TestClient(app) as client:
        response = client.post("/api/v1/app-integrity/ios/verify", json={
            "key_id": "key-id", "challenge": "server-challenge", "assertion": "signed-assertion", "action": "ai-companion",
        })
    assert response.status_code == 200
    assert response.json() == {"grant": "one-use-grant"}
    assert verify.call_args.kwargs["user_id"] == 123
    assert verify.call_args.kwargs["action"] == "ai-companion"


def test_clients_cannot_issue_verified_grants_themselves(guarded_app_overrides):
    with TestClient(app) as client:
        response = client.post("/api/v1/app-integrity/ios/challenge", json={"purpose": "ios_verified:forged", "action": "ai-companion"})
    assert response.status_code == 422


def test_ios_preverification_requires_authentication():
    with TestClient(app) as client:
        response = client.post("/api/v1/app-integrity/ios/verify", json={
            "key_id": "key-id", "challenge": "server-challenge", "assertion": "signed-assertion", "action": "ai-companion",
        })
    assert response.status_code == 401
