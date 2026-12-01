import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials

from config import ufa_now
from src.app.modules.app_integrity import browser_checkout as checkout
from src.app.services.app_integrity.service import verify_app_integrity_request
from src.app.services.security import create_access_token
from src.database.models import UserSession
from test_ai_companion_db import URL, database


def request(ticket=""):
    return Request({
        "type": "http", "scheme": "https", "server": ("example.test", 443), "headers": [],
        "path": f"/api/v1/app-integrity/browser-checkout/{ticket}",
    })


@pytest.mark.skipif(not URL, reason="Requires a disposable PostgreSQL database")
def test_browser_quiz_persists_per_session_and_cannot_authorize_native_order(monkeypatch):
    limiter = AsyncMock()
    monkeypatch.setattr(checkout, "enforce_rate_limit", limiter)

    async def run():
        async with database() as (db, user):
            def new_session():
                return UserSession(user_id=user.id, refresh_token_hash="test", expires_at=ufa_now() + timedelta(days=1))

            first, second = new_session(), new_session()
            db.add_all([first, second])
            await db.commit()

            async def start(session):
                credentials = HTTPAuthorizationCredentials(
                    scheme="Bearer", credentials=create_access_token(user_id=user.id, session_id=session.id),
                )
                return (await checkout.start_browser_checkout(request(), db, user, credentials)).ticket

            ticket = await start(first)
            assert ticket and await start(first) == ticket
            page = await checkout.browser_checkout_page(ticket, request(ticket), db)
            assert page.status_code == 200
            assert page.headers["cache-control"] == "no-store"
            assert b'name="answer"' in page.body
            assert ticket.encode() in page.body

            wrong = (checkout._quiz(ticket)[2] + 1) % 4
            response = await checkout.submit_browser_checkout(ticket, request(ticket), wrong, db)
            assert response.status_code == 422
            with pytest.raises(HTTPException) as expired:
                await checkout.browser_checkout_page(ticket, request(ticket), db)
            assert expired.value.status_code == 404
            new_ticket = await start(first)
            assert new_ticket and new_ticket != ticket
            answer = checkout._quiz(new_ticket)[2]
            redirect = await checkout.submit_browser_checkout(new_ticket, request(new_ticket), answer, db)
            assert redirect.status_code == 303
            assert redirect.headers["location"] == checkout.STORE_URL
            assert await start(first) is None
            assert await start(second)
            assert limiter.await_args_list[-3].kwargs["limit"] == 3

            with pytest.raises(HTTPException) as native_denied:
                await verify_app_integrity_request(request(), action="orders:create", db=db, current_user=user)
            assert native_denied.value.status_code == 403

            first.revoked_at = ufa_now()
            await db.commit()
            with pytest.raises(HTTPException) as revoked:
                await checkout.browser_checkout_page(new_ticket, request(new_ticket), db)
            assert revoked.value.status_code == 401

    asyncio.run(run())
