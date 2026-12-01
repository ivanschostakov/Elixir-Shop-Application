import hmac
import random
import secrets
from datetime import timedelta
from typing import TypedDict

from fastapi import HTTPException, Request
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import JWT_ACCESS_SECRET_KEY, ufa_now
from src.app.modules.auth.dependencies import unauthorized_exception
from src.app.services.rate_limit import enforce_rate_limit
from src.database.models import AppIntegrityChallenge, UserSession

from .quiz_questions import QUIZ_QUESTIONS, QuizLanguage

PURPOSE = "native_captcha"
QUESTION_COUNT = 4
NATIVE_PLATFORMS = {"ios", "android"}


class CaptchaQuestion(TypedDict):
    prompt: str
    choices: list[str]


def quiz(ticket: str, language: QuizLanguage) -> tuple[list[CaptchaQuestion], list[int]]:
    seed = hmac.digest(JWT_ACCESS_SECRET_KEY.encode(), f"{PURPOSE}:{ticket}".encode(), "sha256")
    rng = random.Random(seed)
    questions = []
    answers = []
    for prompt, choices in rng.sample(QUIZ_QUESTIONS[language], QUESTION_COUNT):
        positions = rng.sample(range(len(choices)), len(choices))
        questions.append(CaptchaQuestion(prompt=prompt, choices=[choices[index] for index in positions]))
        answers.append(positions.index(0))
    return questions, answers


def native_platform(request: Request) -> str:
    return request.headers.get("x-app-platform", "").strip().lower()


def captcha_context(request: Request) -> tuple[UserSession, str]:
    platform = native_platform(request)
    if platform not in NATIVE_PLATFORMS:
        raise HTTPException(403, "Captcha is available in the mobile app")
    session = getattr(request.state, "user_session", None)
    if session is None:
        raise unauthorized_exception()
    return session, platform


def _active_challenges(session: UserSession, platform: str):
    return select(AppIntegrityChallenge).where(
        AppIntegrityChallenge.user_id == session.user_id,
        AppIntegrityChallenge.action == str(session.id),
        AppIntegrityChallenge.platform == platform,
        AppIntegrityChallenge.purpose == PURPOSE,
        # The authenticated session can be extended by a refresh after the quiz is solved.
        or_(AppIntegrityChallenge.consumed_at.is_not(None), AppIntegrityChallenge.expires_at > ufa_now()),
    )


async def captcha_verified(db: AsyncSession, session: UserSession, platform: str) -> bool:
    query = _active_challenges(session, platform).where(AppIntegrityChallenge.consumed_at.is_not(None))
    return await db.scalar(query.with_only_columns(AppIntegrityChallenge.id).limit(1)) is not None


async def _lock_live_session(db: AsyncSession, session: UserSession) -> UserSession:
    locked = await db.get(UserSession, session.id, populate_existing=True, with_for_update=True)
    if locked is None or locked.revoked_at is not None or locked.expires_at <= ufa_now():
        raise unauthorized_exception("Session has expired")
    return locked


async def start_captcha(request: Request, db: AsyncSession, session: UserSession, platform: str) -> str | None:
    await enforce_rate_limit(request, scope=f"{PURPOSE}:start", limit=12, window_seconds=300, key=str(session.user_id))
    session = await _lock_live_session(db, session)
    challenge = await db.scalar(_active_challenges(session, platform).order_by(
        AppIntegrityChallenge.consumed_at.desc().nulls_last(), AppIntegrityChallenge.id.desc(),
    ).limit(1))
    if challenge is not None:
        return None if challenge.consumed_at is not None else challenge.challenge
    ticket = secrets.token_urlsafe(32)
    db.add(AppIntegrityChallenge(
        user_id=session.user_id, action=str(session.id), platform=platform, purpose=PURPOSE,
        challenge=ticket, expires_at=min(ufa_now() + timedelta(minutes=5), session.expires_at),
    ))
    await db.commit()
    return ticket


async def submit_captcha(
    request: Request, db: AsyncSession, session: UserSession, platform: str, ticket: str, answers: list[int],
) -> bool:
    session = await _lock_live_session(db, session)
    challenge = await db.scalar(_active_challenges(session, platform).where(AppIntegrityChallenge.challenge == ticket))
    if challenge is None:
        raise HTTPException(409, "Captcha has expired")
    if challenge.consumed_at is not None:
        return True
    await enforce_rate_limit(request, scope=f"{PURPOSE}:verify", limit=5, window_seconds=300, key=str(session.user_id))
    correct = answers == quiz(ticket, "ru")[1]
    now = ufa_now()
    challenge.consumed_at = now
    challenge.expires_at = session.expires_at if correct else now
    if not correct:
        challenge.purpose = "native_captcha_failed"
    await db.commit()
    return correct
