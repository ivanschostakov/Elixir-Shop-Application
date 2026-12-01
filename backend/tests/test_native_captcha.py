import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from config import ufa_now
from src.app.main import app
from src.app.services.app_integrity import captcha, service
from src.app.services.security import create_access_token
from src.database import get_db
from src.database.models import AppIntegrityChallenge, UserSession
from test_ai_companion_db import URL, database

pytestmark = pytest.mark.real_app_integrity
PATH = "/api/v1/app-integrity"


@pytest.mark.skipif(not URL, reason="Requires a disposable PostgreSQL database")
def test_native_captcha_unlocks_only_the_current_app_session(monkeypatch):
    ios_verifier = AsyncMock(return_value=(True, None))
    android_verifier = AsyncMock(return_value=(False, "android device integrity failed"))
    monkeypatch.setattr(service, "APP_INTEGRITY_IOS_TEAM_ID", "team")
    monkeypatch.setattr(service, "APP_INTEGRITY_IOS_BUNDLE_ID", "test.app")
    monkeypatch.setattr(service, "APP_INTEGRITY_ANDROID_PACKAGE_NAME", "test.app")
    monkeypatch.setattr(service, "_verify_ios_app_attest_assertion", ios_verifier)
    monkeypatch.setattr(service, "_verify_android_play_integrity", android_verifier)

    async def run():
        async with database() as (db, user):
            first = UserSession(user_id=user.id, refresh_token_hash="first")
            second = UserSession(user_id=user.id, refresh_token_hash="second")
            db.add_all([first, second])
            await db.commit()

            async def override_db():
                yield db

            def headers(session, platform="android", **extra):
                return {
                    "authorization": "Bearer " + create_access_token(user.id, session.id),
                    "x-app-platform": platform,
                    "x-app-integrity-platform": platform,
                    **extra,
                }

            android = headers(first)
            fallback = {**android, "x-app-integrity-captcha": "1"}
            proof = {"x-app-integrity-token": "native-proof", "x-app-integrity-request-hash": "hash", "x-app-integrity-action": "app:access"}
            app.dependency_overrides[get_db] = override_db
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.test") as client:
                assert (await client.post(f"{PATH}/captcha", json={"language": "ru"})).status_code == 401
                assert (await client.get(f"{PATH}/captcha/status", headers=headers(first, "web"))).status_code == 403
                assert (await client.post(f"{PATH}/session/check", headers={**headers(first, "ios"), **proof})).status_code == 204
                denied = await client.post(f"{PATH}/session/check", headers={**android, **proof})
                assert denied.json()["detail"]["code"] == "android_device_unverified"
                assert (await client.post(f"{PATH}/session/check", headers=fallback)).status_code == 403

                async def start():
                    response = await client.post(f"{PATH}/captcha", headers=android, json={"language": "en"})
                    assert response.status_code == 200, response.text
                    return response.json()

                async def submit(ticket, answers, session_headers=android):
                    return await client.post(f"{PATH}/captcha/verify", headers=session_headers, json={"ticket": ticket, "answers": answers})

                challenge = await start()
                ticket = challenge["ticket"]
                assert challenge == await start()
                assert len(challenge["questions"]) == 4
                assert all(set(question) == {"prompt", "choices"} and len(set(question["choices"])) == 4 for question in challenge["questions"])
                answers = captcha.quiz(ticket, "en")[1]
                assert answers == captcha.quiz(ticket, "ru")[1] == captcha.quiz(ticket, "kz")[1]
                assert (await submit(ticket, answers[:3])).status_code == 422
                assert (await submit(ticket, answers, headers(second))).status_code == 409
                wrong = [(answers[0] + 1) % 4, *answers[1:]]
                assert (await submit(ticket, wrong)).json() == {"verified": False}
                assert (await submit(ticket, answers)).status_code == 409
                assert (await client.get(f"{PATH}/captcha/status", headers=android)).json() == {"verified": False}

                expired_ticket = (await start())["ticket"]
                expired = await db.scalar(select(AppIntegrityChallenge).where(AppIntegrityChallenge.challenge == expired_ticket))
                expired.expires_at = ufa_now() - timedelta(seconds=1)
                await db.commit()
                assert (await submit(expired_ticket, captcha.quiz(expired_ticket, "en")[1])).status_code == 409

                ticket = (await start())["ticket"]
                answers = captcha.quiz(ticket, "ru")[1]
                assert (await submit(ticket, answers)).json() == {"verified": True}
                assert (await submit(ticket, answers)).json() == {"verified": True}
                assert await start() == {"ticket": None, "questions": []}
                assert (await client.get(f"{PATH}/captcha/status", headers=android)).json() == {"verified": True}
                assert (await client.get("/api/v1/users/me/ai-chat", headers=fallback)).status_code == 200
                assert (await client.post(f"{PATH}/session/check", headers={**headers(second), "x-app-integrity-captcha": "1"})).status_code == 403
                assert (await client.post(f"{PATH}/session/check", headers={**headers(first, "ios"), "x-app-integrity-captcha": "1"})).status_code == 403
                ios_verifier.assert_awaited_once()
                android_verifier.assert_awaited_once()

                # A refresh extends the same auth session past the original quiz row's expiry.
                verified = await db.scalar(select(AppIntegrityChallenge).where(AppIntegrityChallenge.challenge == ticket))
                verified.expires_at = ufa_now() - timedelta(seconds=1)
                await db.commit()
                assert (await client.post(f"{PATH}/session/check", headers=fallback)).status_code == 204

                first.revoked_at = ufa_now()
                await db.commit()
                assert (await client.post(f"{PATH}/session/check", headers=fallback)).status_code == 401

    asyncio.run(run())
