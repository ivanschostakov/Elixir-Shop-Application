from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from pydantic import ValidationError

from src.app.modules.auth.schemas.phone import PhoneAuthLoginPayload, PhoneAuthRegisterPayload, PhoneAuthStartPayload
from src.app.modules.auth.schemas.login import UserLoginPayload
from src.app.modules.auth.schemas.password_reset import UserPasswordResetNewPassword
from src.app.modules.auth.schemas.register import UserRegisterPayload
from src.app.modules.auth.schemas.telegram import TelegramAuthPayload
from src.app.services.auth.service import (
    _get_login_user,
    _link_moysklad_counterparty_by_email,
    link_telegram_contact_to_user,
    login_user_by_phone,
    login_user_by_telegram,
    register_user_by_phone,
    start_phone_auth,
)


class _DummyDbSession:
    def __init__(self):
        self.committed = False
        self.flushed = False
        self.refreshed_user = None
        self.rolled_back = False

    async def flush(self):
        self.flushed = True

    async def execute(self, _statement):
        return SimpleNamespace(scalar_one=lambda: self.locked_user)

    async def commit(self):
        self.committed = True

    async def refresh(self, user):
        self.refreshed_user = user

    async def rollback(self):
        self.rolled_back = True


def test_login_payload_accepts_username_and_normalizes_email():
    username_payload = UserLoginPayload(login=" urusy001 ", password="supersecret")
    email_payload = UserLoginPayload(login=" USER@Example.com ", password="supersecret")

    assert username_payload.login == "urusy001"
    assert email_payload.login == "user@example.com"


def test_short_password_compatibility_is_for_sign_in_only():
    for password in ("я", " x ", "a" * 200):
        assert PhoneAuthLoginPayload(phone_number="+79990000000", password=password).password == password
        assert UserLoginPayload(login="Клиент", password=password).password == password
    with pytest.raises(ValidationError):
        UserLoginPayload(login="Клиент@дом@", password="old-42")
    with pytest.raises(ValidationError):
        UserLoginPayload(login="customer", password="")
    with pytest.raises(ValidationError):
        UserRegisterPayload(email="test@example.com", name="Test", surname="User", password="old-42", phone_number="+79990000000")
    with pytest.raises(ValidationError):
        UserPasswordResetNewPassword(email="test@example.com", password="old-42")


@pytest.mark.parametrize("phone_number", ["", "123", "+7 999 abc 12-34"])
def test_email_registration_api_rejects_an_invalid_provided_phone(client, phone_number):
    response = client.post("/api/v1/auth/register", json={
        "email": "new@example.com", "password": "test-password", "name": "New", "surname": "Customer",
        "phone_number": phone_number,
    })
    assert response.status_code == 422, response.text
    assert any(item["loc"][-1] == "phone_number" for item in response.json()["detail"])


@pytest.mark.parametrize("platform", ["android", "ios"])
def test_legacy_app_registration_still_accepts_requests_without_phone(client, platform):
    from test_orders_api import _delete_user

    payload = {"email": f"legacy-{uuid4().hex}@example.com", "password": "test-password",
               "name": "Test", "surname": "Customer"}
    response = client.post("/api/v1/auth/register", json=payload, headers={"X-App-Platform": platform})
    assert response.status_code == 201, response.text
    try:
        verified = client.post("/api/v1/auth/register/verify", json={"email": payload["email"], "code": "123456"})
        assert verified.status_code == 200, verified.text
        assert verified.json()["user"]["phone_number"] is None
    finally:
        _delete_user(response.json()["user_id"])

@pytest.mark.parametrize("raw,canonical", [
    ("8 (999) 123-45-67", "+79991234567"), ("9991234567", "+79991234567"),
    ("+7 (7172) 12-34-56", "+77172123456"), ("+374 41 234 567", "+37441234567"),
])
def test_email_registration_normalizes_dialing_format(raw, canonical):
    payload = UserRegisterPayload(email="test@example.com", name="Test", surname="User", password="test-password",
                                  phone_number=raw)
    assert payload.phone_number == canonical


def test_email_registration_preserves_phone_rejects_duplicates_and_still_verifies_email(client):
    from sqlalchemy.orm import Session
    from src.database.models import User
    from test_orders_api import _delete_user, sync_engine

    suffix = f"{uuid4().int % 10**7:07d}"
    canonical = f"+7999{suffix}"
    payload = {"email": f"phone-{uuid4().hex}@example.com", "password": "test-password",
               "name": "Test", "surname": "Customer", "phone_number": f"8 (999) {suffix}"}
    created = client.post("/api/v1/auth/register", json=payload)
    assert created.status_code == 201, created.text
    uid = created.json()["user_id"]
    try:
        with Session(sync_engine) as db:
            stored = db.get(User, uid)
            assert stored.phone_number == canonical
            assert not stored.is_verified and stored.telegram_phone_confirmed_at is None
            stored.phone_number = f"8 (999) {suffix}"
            db.commit()
        duplicate = client.post("/api/v1/auth/register", json={
            **payload, "email": f"other-{uuid4().hex}@example.com", "phone_number": canonical,
        })
        assert duplicate.status_code == 409, duplicate.text
        assert "телефон" in duplicate.json()["detail"]
        retry = client.post("/api/v1/auth/register", json={**payload, "phone_number": canonical})
        assert retry.status_code == 201 and retry.json()["user_id"] == uid
        legacy_retry = client.post("/api/v1/auth/register", json={**payload, "phone_number": None})
        assert legacy_retry.status_code == 201 and legacy_retry.json()["user_id"] == uid
        verified = client.post("/api/v1/auth/register/verify", json={"email": payload["email"], "code": "123456"})
        assert verified.status_code == 200, verified.text
        assert verified.json()["user"]["phone_number"] == canonical
        assert verified.json()["user"]["is_verified"] is True
    finally:
        _delete_user(uid)


@pytest.mark.anyio
@pytest.mark.parametrize(("username", "password"), [("urusy001", "supersecret"), ("Алёна", "old-42")])
async def test_website_username_login_creates_app_user_with_bitrix_login(monkeypatch: pytest.MonkeyPatch, username, password):
    payload = UserLoginPayload(login=username, password=password)
    captured: dict[str, object] = {}

    async def fake_get_user_by_username(_db, username):
        captured.setdefault("username_lookups", []).append(username)
        return None

    async def fake_get_user_by_email(_db, email):
        captured.setdefault("email_lookups", []).append(email)
        return None

    class FakeWebsiteIdentityClient:
        async def authenticate(self, *, login: str, password: str):
            captured["website_credentials"] = (login, password)
            return {
                "user": {
                    "id": 98,
                    "login": username,
                    "email": "urusy001@umn.edu",
                    "name": "Website",
                    "last_name": "Customer",
                },
                "discounts": {},
            }

    async def fake_create_user(_db, user_create, *, commit: bool):
        captured["user_create"] = user_create
        captured["commit"] = commit
        return SimpleNamespace(**user_create.model_dump())

    _patched_value_85 = fake_get_user_by_username
    for target in ('src.app.services.auth.service.login.get_user_by_username', 'src.app.services.auth.service.website.get_user_by_username',):
        monkeypatch.setattr(target, _patched_value_85)
    _patched_value_86 = fake_get_user_by_email
    for target in ('src.app.services.auth.service.email.get_user_by_email', 'src.app.services.auth.service.login.get_user_by_email', 'src.app.services.auth.service.phone.get_user_by_email', 'src.app.services.auth.service.website.get_user_by_email',):
        monkeypatch.setattr(target, _patched_value_86)
    monkeypatch.setattr('src.app.services.auth.service.login.website_identity_configured', lambda: True)
    monkeypatch.setattr('src.app.services.auth.service.login.WebsiteIdentityClient', FakeWebsiteIdentityClient)
    _patched_value_90 = lambda _password: "hashed-password"
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_90)
    _patched_value_91 = fake_create_user
    for target in ('src.app.services.auth.service.email.create_user', 'src.app.services.auth.service.phone.create_user', 'src.app.services.auth.service.telegram.create_user', 'src.app.services.auth.service.website.create_user',):
        monkeypatch.setattr(target, _patched_value_91)

    user = await _get_login_user(payload, object())

    assert captured["website_credentials"] == (username, password)
    assert captured["email_lookups"] == ["urusy001@umn.edu"]
    assert captured["commit"] is False
    assert user.username == username
    assert user.email == "urusy001@umn.edu"


@pytest.mark.anyio
async def test_local_login_refreshes_assigned_referrer_promo_from_website(monkeypatch: pytest.MonkeyPatch):
    payload = UserLoginPayload(login="customer@example.com", password="supersecret")
    db = _DummyDbSession()
    user = SimpleNamespace(
        username="customer",
        email="customer@example.com",
        password_hash="local-hash",
        app_password_reset_at=None,
        id=98,
        name="Customer",
        surname="User",
        is_active=True,
        is_verified=True,
        promo_code="OLD-CODE",
    )
    db.locked_user = user
    captured: dict[str, object] = {}

    async def fake_get_user_by_email(_db, _email):
        return user

    class FakeWebsiteIdentityClient:
        async def authenticate(self, *, login: str, password: str):
            captured["website_credentials"] = (login, password)
            return {
                "user": {
                    "id": 98,
                    "login": "customer",
                    "email": "customer@example.com",
                    "name": "Customer",
                    "last_name": "User",
                },
                "discounts": {
                    "referral_program": {
                        "promo_code": "OWN-CODE",
                        "referrer_promo_code": "CURRENT-REFERRER",
                    },
                },
            }

    _patched_value_140 = fake_get_user_by_email
    for target in ('src.app.services.auth.service.email.get_user_by_email', 'src.app.services.auth.service.login.get_user_by_email', 'src.app.services.auth.service.phone.get_user_by_email', 'src.app.services.auth.service.website.get_user_by_email',):
        monkeypatch.setattr(target, _patched_value_140)
    monkeypatch.setattr('src.app.services.auth.service.login.website_identity_configured', lambda: True)
    monkeypatch.setattr('src.app.services.auth.service.login.WebsiteIdentityClient', FakeWebsiteIdentityClient)
    _patched_value_144 = lambda _password, _hash: True
    for target in ('src.app.services.auth.service.login.verify_password', 'src.app.services.auth.service.phone.verify_password',):
        monkeypatch.setattr(target, _patched_value_144)
    _patched_value_145 = lambda _password: "refreshed-hash"
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_145)

    result = await _get_login_user(payload, db)

    assert result is user
    assert captured["website_credentials"] == ("customer@example.com", "supersecret")
    assert user.promo_code == "CURRENT-REFERRER"
    assert user.password_hash == "refreshed-hash"
    assert db.flushed is True


@pytest.mark.anyio
async def test_local_login_clears_referrer_promo_removed_on_website(monkeypatch: pytest.MonkeyPatch):
    payload = UserLoginPayload(login="customer@example.com", password="supersecret")
    db = _DummyDbSession()
    user = SimpleNamespace(
        username="customer",
        email="customer@example.com",
        password_hash="local-hash",
        app_password_reset_at=None,
        id=98,
        name="Customer",
        surname="User",
        is_active=True,
        is_verified=True,
        promo_code="STALE-REFERRER",
    )
    db.locked_user = user

    async def fake_get_user_by_email(_db, _email):
        return user

    class FakeWebsiteIdentityClient:
        async def authenticate(self, *, login: str, password: str):
            return {
                "user": {
                    "id": 98,
                    "login": "customer",
                    "email": "customer@example.com",
                    "name": "Customer",
                    "last_name": "User",
                },
                "discounts": {
                    "referral_program": {
                        "promo_code": "OWN-CODE",
                        "referrer_promo_code": None,
                    },
                },
            }

    _patched_value_192 = fake_get_user_by_email
    for target in ('src.app.services.auth.service.email.get_user_by_email', 'src.app.services.auth.service.login.get_user_by_email', 'src.app.services.auth.service.phone.get_user_by_email', 'src.app.services.auth.service.website.get_user_by_email',):
        monkeypatch.setattr(target, _patched_value_192)
    monkeypatch.setattr('src.app.services.auth.service.login.website_identity_configured', lambda: True)
    monkeypatch.setattr('src.app.services.auth.service.login.WebsiteIdentityClient', FakeWebsiteIdentityClient)
    _patched_value_196 = lambda _password, _hash: True
    for target in ('src.app.services.auth.service.login.verify_password', 'src.app.services.auth.service.phone.verify_password',):
        monkeypatch.setattr(target, _patched_value_196)
    _patched_value_197 = lambda _password: "refreshed-hash"
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_197)

    result = await _get_login_user(payload, db)

    assert result is user
    assert user.promo_code is None
    assert db.flushed is True


@pytest.mark.anyio
async def test_auth_links_moysklad_counterparty_by_email(monkeypatch: pytest.MonkeyPatch):
    db = _DummyDbSession()
    counterparty_id = uuid4()
    user = SimpleNamespace(
        id=17,
        email=" Customer@Example.com ",
        moysklad_counterparty_id=None,
    )
    captured: dict[str, object] = {}

    class FakeMoySkladClient:
        def is_configured(self) -> bool:
            return True

        async def get_counterparty_by_email(self, email: str):
            captured["email"] = email
            return {"id": str(counterparty_id)}

    monkeypatch.setattr('src.app.services.auth.service.counterparty.get_moysklad_client', lambda: FakeMoySkladClient())

    await _link_moysklad_counterparty_by_email(user, db)

    assert captured["email"] == "customer@example.com"
    assert user.moysklad_counterparty_id == counterparty_id
    assert db.committed is True
    assert db.refreshed_user is user


@pytest.mark.anyio
async def test_auth_email_link_failure_does_not_block_authentication(monkeypatch: pytest.MonkeyPatch):
    db = _DummyDbSession()
    user = SimpleNamespace(
        id=17,
        email="customer@example.com",
        moysklad_counterparty_id=None,
    )

    class FailingMoySkladClient:
        def is_configured(self) -> bool:
            return True

        async def get_counterparty_by_email(self, _email: str):
            raise RuntimeError("MoySklad unavailable")

    monkeypatch.setattr('src.app.services.auth.service.counterparty.get_moysklad_client', lambda: FailingMoySkladClient())

    await _link_moysklad_counterparty_by_email(user, db)

    assert user.moysklad_counterparty_id is None
    assert db.rolled_back is False


def test_phone_auth_start_payload_normalizes_phone():
    payload = PhoneAuthStartPayload(phone_number=" +7 (999) 000-11-22 ")

    assert payload.phone_number == "+79990001122"


def test_phone_auth_register_payload_allows_missing_email():
    payload = PhoneAuthRegisterPayload(
        phone_number=" +7 (999) 000-11-22 ",
        name=" Phone ",
        surname=" User ",
        password="supersecret",
    )

    assert payload.phone_number == "+79990001122"
    assert payload.name == "Phone"
    assert payload.surname == "User"
    assert payload.email is None


@pytest.mark.anyio
@pytest.mark.parametrize("verified", [True, False])
async def test_phone_lookup_outage_only_allows_existing_verified_identity(monkeypatch, verified):
    from src.app.services.auth.service import counterparty
    user = SimpleNamespace(id=1, is_active=True, is_verified=verified)
    monkeypatch.setattr(counterparty, "get_user_by_phone_number", AsyncMock(return_value=user))
    ms = SimpleNamespace(is_configured=lambda: True, get_counterparty_by_phone=AsyncMock(side_effect=TimeoutError))
    if verified:
        assert await counterparty._resolve_user_for_phone(object(), "+79990001122", ms) == (user, None)
    else:
        with pytest.raises(TimeoutError):
            await counterparty._resolve_user_for_phone(object(), "+79990001122", ms)


def _signed_telegram_init_data(bot_token: str, user: dict) -> str:
    values = {
        "auth_date": str(int(time.time())),
        "query_id": "AAE-test",
        "user": json.dumps(user, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode(values)


@pytest.mark.anyio
async def test_register_user_by_phone_without_email_creates_verified_user_and_returns_tokens(monkeypatch: pytest.MonkeyPatch):
    payload = PhoneAuthRegisterPayload(
        phone_number="+79990001122",
        name="Phone",
        surname="User",
        email=None,
        password="supersecret",
    )
    db = _DummyDbSession()
    request = SimpleNamespace(headers={"x-app-platform": "android"})
    created_user = SimpleNamespace(
        id=17,
        email=None,
        phone_number=payload.phone_number,
        is_verified=True,
    )
    captured: dict[str, object] = {}

    async def fake_apply_auth_rate_limit(request_arg, *, scope: str, principal: str | None = None, verify: bool = False):
        captured["rate_limit"] = {
            "request": request_arg,
            "scope": scope,
            "principal": principal,
            "verify": verify,
        }

    async def fake_get_user_by_phone_number(*_args, **_kwargs):
        return None

    async def fake_get_counterparty_for_phone(*_args, **_kwargs):
        return None

    def fake_hash_password(password: str) -> str:
        captured["password"] = password
        return "hashed-password"

    async def fake_create_user(db_arg, user_create, commit: bool = False):
        captured["db"] = db_arg
        captured["user_create"] = user_create
        captured["commit"] = commit
        return created_user

    async def fake_build_auth_tokens_response(user_arg, db_arg, *, registration):
        assert registration
        assert user_arg is created_user
        assert db_arg is db
        return "tokens"

    _patched_value_345 = fake_apply_auth_rate_limit
    for target in ('src.app.services.auth.service.email._apply_auth_rate_limit', 'src.app.services.auth.service.phone._apply_auth_rate_limit', 'src.app.services.auth.service.rate_limits._apply_auth_rate_limit', 'src.app.services.auth.service.sessions._apply_auth_rate_limit', 'src.app.services.auth.service.telegram._apply_auth_rate_limit',):
        monkeypatch.setattr(target, _patched_value_345)
    _patched_value_346 = fake_get_user_by_phone_number
    for target in ('src.app.services.auth.service.counterparty.get_user_by_phone_number', 'src.app.services.auth.service.phone.get_user_by_phone_number', 'src.app.services.auth.service.telegram.get_user_by_phone_number',):
        monkeypatch.setattr(target, _patched_value_346)
    _patched_value_347 = fake_get_counterparty_for_phone
    for target in ('src.app.services.auth.service.counterparty._get_counterparty_for_phone', 'src.app.services.auth.service.phone._get_counterparty_for_phone', 'src.app.services.auth.service.telegram._get_counterparty_for_phone',):
        monkeypatch.setattr(target, _patched_value_347)
    _patched_value_348 = fake_hash_password
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_348)
    _patched_value_349 = fake_create_user
    for target in ('src.app.services.auth.service.email.create_user', 'src.app.services.auth.service.phone.create_user', 'src.app.services.auth.service.telegram.create_user', 'src.app.services.auth.service.website.create_user',):
        monkeypatch.setattr(target, _patched_value_349)
    _patched_value_350 = fake_build_auth_tokens_response
    for target in ('src.app.services.auth.service.email._build_auth_tokens_response', 'src.app.services.auth.service.phone._build_auth_tokens_response', 'src.app.services.auth.service.sessions._build_auth_tokens_response', 'src.app.services.auth.service.telegram._build_auth_tokens_response',):
        monkeypatch.setattr(target, _patched_value_350)

    queue = AsyncMock()
    monkeypatch.setattr("src.app.services.auth.service.phone.queue_registration_bonus", queue)
    response = await register_user_by_phone(request, payload, db, SimpleNamespace())
    queue.assert_awaited_once_with(db, user=created_user)

    user_create = captured["user_create"]
    assert captured["rate_limit"] == {
        "request": request,
        "scope": "auth:phone_register",
        "principal": payload.phone_number,
        "verify": False,
    }
    assert captured["password"] == payload.password
    assert captured["db"] is db
    assert captured["commit"] is False
    assert user_create.phone_number == payload.phone_number
    assert user_create.email is None
    assert user_create.is_verified is True
    assert db.committed is True
    assert db.refreshed_user is created_user
    assert response == "tokens"


@pytest.mark.anyio
async def test_start_phone_auth_returns_claim_step_for_counterparty_without_local_user(monkeypatch: pytest.MonkeyPatch):
    payload = PhoneAuthStartPayload(phone_number="+79990001122")

    async def fake_apply_auth_rate_limit(*_args, **_kwargs):
        return None

    async def fake_resolve_user_for_phone(*_args, **_kwargs):
        return None, {"id": str(uuid4()), "email": "counterparty@example.com"}

    _patched_value_382 = fake_apply_auth_rate_limit
    for target in ('src.app.services.auth.service.email._apply_auth_rate_limit', 'src.app.services.auth.service.phone._apply_auth_rate_limit', 'src.app.services.auth.service.rate_limits._apply_auth_rate_limit', 'src.app.services.auth.service.sessions._apply_auth_rate_limit', 'src.app.services.auth.service.telegram._apply_auth_rate_limit',):
        monkeypatch.setattr(target, _patched_value_382)
    _patched_value_383 = fake_resolve_user_for_phone
    for target in ('src.app.services.auth.service.counterparty._resolve_user_for_phone', 'src.app.services.auth.service.phone._resolve_user_for_phone',):
        monkeypatch.setattr(target, _patched_value_383)

    response = await start_phone_auth(object(), payload, object(), SimpleNamespace())

    assert response.next_step == "claim"
    assert response.email_required is False
    assert response.email_hint == "co**********@example.com"


@pytest.mark.anyio
async def test_login_user_by_phone_updates_phone_identity_from_counterparty(monkeypatch: pytest.MonkeyPatch):
    payload = SimpleNamespace(phone_number="+79990001122", password="supersecret")
    db = _DummyDbSession()
    user = SimpleNamespace(
        id=17,
        is_active=True,
        password_hash="hashed-password",
        phone_number=None,
        moysklad_counterparty_id=None,
    )
    counterparty_id = uuid4()

    async def fake_apply_auth_rate_limit(*_args, **_kwargs):
        return None

    async def fake_resolve_user_for_phone(*_args, **_kwargs):
        return user, {"id": str(counterparty_id), "email": "counterparty@example.com"}

    async def fake_build_auth_tokens_response(user_arg, db_arg):
        assert user_arg is user
        assert db_arg is db
        return "tokens"

    _patched_value_416 = fake_apply_auth_rate_limit
    for target in ('src.app.services.auth.service.email._apply_auth_rate_limit', 'src.app.services.auth.service.phone._apply_auth_rate_limit', 'src.app.services.auth.service.rate_limits._apply_auth_rate_limit', 'src.app.services.auth.service.sessions._apply_auth_rate_limit', 'src.app.services.auth.service.telegram._apply_auth_rate_limit',):
        monkeypatch.setattr(target, _patched_value_416)
    _patched_value_417 = fake_resolve_user_for_phone
    for target in ('src.app.services.auth.service.counterparty._resolve_user_for_phone', 'src.app.services.auth.service.phone._resolve_user_for_phone',):
        monkeypatch.setattr(target, _patched_value_417)
    _patched_value_418 = lambda provided, stored: provided == payload.password and stored == user.password_hash
    for target in ('src.app.services.auth.service.login.verify_password', 'src.app.services.auth.service.phone.verify_password',):
        monkeypatch.setattr(target, _patched_value_418)
    _patched_value_419 = fake_build_auth_tokens_response
    for target in ('src.app.services.auth.service.email._build_auth_tokens_response', 'src.app.services.auth.service.phone._build_auth_tokens_response', 'src.app.services.auth.service.sessions._build_auth_tokens_response', 'src.app.services.auth.service.telegram._build_auth_tokens_response',):
        monkeypatch.setattr(target, _patched_value_419)

    response = await login_user_by_phone(object(), payload, db, SimpleNamespace())

    assert response == "tokens"
    assert user.phone_number == payload.phone_number
    assert user.moysklad_counterparty_id == counterparty_id
    assert db.committed is True
    assert db.refreshed_user is user


@pytest.mark.anyio
async def test_telegram_session_requires_contact_before_phone_is_linked(monkeypatch: pytest.MonkeyPatch):
    bot_token = "123456:test-token"
    init_data = _signed_telegram_init_data(
        bot_token,
        {"id": 901, "first_name": "Telegram", "last_name": "Buyer", "username": "buyer"},
    )

    async def fake_apply_auth_rate_limit(*_args, **_kwargs):
        return None

    async def fake_get_user_by_telegram_user_id(*_args, **_kwargs):
        return None

    monkeypatch.setattr('src.app.services.auth.service.telegram_identity.TELEGRAM_BOT_TOKEN', bot_token)
    _patched_value_445 = fake_apply_auth_rate_limit
    for target in ('src.app.services.auth.service.email._apply_auth_rate_limit', 'src.app.services.auth.service.phone._apply_auth_rate_limit', 'src.app.services.auth.service.rate_limits._apply_auth_rate_limit', 'src.app.services.auth.service.sessions._apply_auth_rate_limit', 'src.app.services.auth.service.telegram._apply_auth_rate_limit',):
        monkeypatch.setattr(target, _patched_value_445)
    monkeypatch.setattr('src.app.services.auth.service.telegram.get_user_by_telegram_user_id', fake_get_user_by_telegram_user_id)

    response = await login_user_by_telegram(object(), TelegramAuthPayload(init_data=init_data), object())

    assert response.contact_required is True
    assert response.telegram_user_id == 901


@pytest.mark.anyio
async def test_link_telegram_contact_to_user_creates_verified_phone_user(monkeypatch: pytest.MonkeyPatch):
    db = _DummyDbSession()
    captured: dict[str, object] = {}
    created_user = SimpleNamespace(id=44)

    async def fake_get_user_by_telegram_user_id(*_args, **_kwargs):
        return None

    async def fake_get_user_by_phone_number(*_args, **_kwargs):
        return None

    async def fake_create_user(db_arg, user_create, commit: bool = False):
        captured["db"] = db_arg
        captured["user_create"] = user_create
        captured["commit"] = commit
        return created_user

    monkeypatch.setattr('src.app.services.auth.service.telegram.get_user_by_telegram_user_id', fake_get_user_by_telegram_user_id)
    _patched_value_473 = fake_get_user_by_phone_number
    for target in ('src.app.services.auth.service.counterparty.get_user_by_phone_number', 'src.app.services.auth.service.phone.get_user_by_phone_number', 'src.app.services.auth.service.telegram.get_user_by_phone_number',):
        monkeypatch.setattr(target, _patched_value_473)
    _patched_value_474 = fake_create_user
    for target in ('src.app.services.auth.service.email.create_user', 'src.app.services.auth.service.phone.create_user', 'src.app.services.auth.service.telegram.create_user', 'src.app.services.auth.service.website.create_user',):
        monkeypatch.setattr(target, _patched_value_474)
    _patched_value_475 = lambda _password: "hashed-random-password"
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_475)

    user, reason = await link_telegram_contact_to_user(
        db,
        telegram_user_id=901,
        phone_number="79990001122",
        first_name="Telegram",
        last_name="Buyer",
        username="buyer",
    )

    user_create = captured["user_create"]
    assert user is created_user
    assert reason is None
    assert captured["db"] is db
    assert captured["commit"] is False
    assert user_create.phone_number == "+79990001122"
    assert user_create.password_hash == "hashed-random-password"
    assert user_create.is_verified is True
    assert user_create.moysklad_counterparty_id is None
    assert user_create.telegram_user_id == 901
    assert user_create.telegram_username == "buyer"
    assert user_create.telegram_phone_confirmed_at is not None
    assert db.committed is True
    assert db.refreshed_user is created_user


@pytest.mark.anyio
async def test_link_telegram_contact_to_user_saves_moysklad_counterparty_id(monkeypatch: pytest.MonkeyPatch):
    db = _DummyDbSession()
    counterparty_id = uuid4()
    captured: dict[str, object] = {}
    created_user = SimpleNamespace(id=45, moysklad_counterparty_id=counterparty_id)

    class FakeMoySkladClient:
        def is_configured(self) -> bool:
            return True

        async def get_counterparty_by_phone(self, phone_number: str):
            captured["counterparty_phone"] = phone_number
            return {"id": str(counterparty_id)}

    async def fake_get_user_by_telegram_user_id(*_args, **_kwargs):
        return None

    async def fake_get_user_by_phone_number(*_args, **_kwargs):
        return None

    async def fake_create_user(db_arg, user_create, commit: bool = False):
        captured["db"] = db_arg
        captured["user_create"] = user_create
        captured["commit"] = commit
        return created_user

    monkeypatch.setattr('src.app.services.auth.service.telegram.get_user_by_telegram_user_id', fake_get_user_by_telegram_user_id)
    _patched_value_530 = fake_get_user_by_phone_number
    for target in ('src.app.services.auth.service.counterparty.get_user_by_phone_number', 'src.app.services.auth.service.phone.get_user_by_phone_number', 'src.app.services.auth.service.telegram.get_user_by_phone_number',):
        monkeypatch.setattr(target, _patched_value_530)
    _patched_value_531 = fake_create_user
    for target in ('src.app.services.auth.service.email.create_user', 'src.app.services.auth.service.phone.create_user', 'src.app.services.auth.service.telegram.create_user', 'src.app.services.auth.service.website.create_user',):
        monkeypatch.setattr(target, _patched_value_531)
    _patched_value_532 = lambda _password: "hashed-random-password"
    for target in ('src.app.services.auth.service.email.hash_password', 'src.app.services.auth.service.phone.hash_password', 'src.app.services.auth.service.telegram.hash_password', 'src.app.services.auth.service.website.hash_password',):
        monkeypatch.setattr(target, _patched_value_532)

    user, reason = await link_telegram_contact_to_user(
        db,
        telegram_user_id=902,
        phone_number="79990001123",
        first_name="Telegram",
        last_name="Buyer",
        username="buyer2",
        moysklad_client=FakeMoySkladClient(),
    )

    user_create = captured["user_create"]
    assert user is created_user
    assert reason is None
    assert captured["counterparty_phone"] == "+79990001123"
    assert captured["db"] is db
    assert captured["commit"] is False
    assert user_create.phone_number == "+79990001123"
    assert user_create.moysklad_counterparty_id == counterparty_id
    assert user_create.telegram_user_id == 902
    assert db.committed is True
    assert db.refreshed_user is created_user
