from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.modules.auth.dependencies import get_current_user
from src.app.services.app_integrity import require_app_integrity
from src.app.services.app_integrity import captcha
from src.app.services.app_integrity.quiz_questions import QuizLanguage
from src.database import get_db

captcha_router = APIRouter(dependencies=[Depends(get_current_user)])
AnswerIndex = Annotated[int, Field(strict=True, ge=0, le=3)]


class CaptchaStatus(BaseModel):
    verified: bool


class CaptchaStart(BaseModel):
    language: QuizLanguage


class CaptchaChallenge(BaseModel):
    ticket: str | None
    questions: list[captcha.CaptchaQuestion]


class CaptchaSubmission(BaseModel):
    ticket: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    answers: list[AnswerIndex] = Field(min_length=captcha.QUESTION_COUNT, max_length=captcha.QUESTION_COUNT)


@captcha_router.post("/session/check", status_code=204, dependencies=[Depends(require_app_integrity("app:access"))])
async def check_session_access() -> None:
    pass


@captcha_router.get("/captcha/status", response_model=CaptchaStatus)
async def get_captcha_status(request: Request, db: AsyncSession = Depends(get_db)) -> CaptchaStatus:
    session, platform = captcha.captcha_context(request)
    return CaptchaStatus(verified=await captcha.captcha_verified(db, session, platform))


@captcha_router.post("/captcha", response_model=CaptchaChallenge)
async def get_captcha(payload: CaptchaStart, request: Request, db: AsyncSession = Depends(get_db)) -> CaptchaChallenge:
    session, platform = captcha.captcha_context(request)
    ticket = await captcha.start_captcha(request, db, session, platform)
    questions = captcha.quiz(ticket, payload.language)[0] if ticket else []
    return CaptchaChallenge(ticket=ticket, questions=questions)


@captcha_router.post("/captcha/verify", response_model=CaptchaStatus)
async def verify_captcha(payload: CaptchaSubmission, request: Request, db: AsyncSession = Depends(get_db)) -> CaptchaStatus:
    session, platform = captcha.captcha_context(request)
    verified = await captcha.submit_captcha(request, db, session, platform, payload.ticket, payload.answers)
    return CaptchaStatus(verified=verified)
