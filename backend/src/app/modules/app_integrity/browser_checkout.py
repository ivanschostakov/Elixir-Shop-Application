import hmac
import random
import re
import secrets
from datetime import timedelta
from html import escape
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import JWT_ACCESS_SECRET_KEY, ufa_now
from src.app.modules.auth.dependencies import bearer_scheme, get_current_user
from src.app.services.rate_limit import enforce_rate_limit
from src.app.services.security import decode_access_token
from src.database import get_db
from src.database.models import AppIntegrityChallenge, User, UserSession

browser_checkout_router = APIRouter(prefix="/browser-checkout")
STORE_URL = "https://elixirpeptide.ru/"
PURPOSE = "browser_checkout"
PLATFORM = "web"
TICKET = re.compile(r"[A-Za-z0-9_-]{43}")
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}

# AntiSpam's short quiz with shuffled choices. This does not attest the app or authorize an API call.
QUESTIONS = (
    ("Какого цвета небо днём?", ("Голубое", "Зелёное", "Красное", "Чёрное")),
    ("Какой звук издаёт кошка?", ("Мяу", "Гав", "Му", "Пи-пи")),
    ("Где живут рыбы?", ("В воде", "В небе", "В шкафу", "На дереве")),
    ("Сколько лап у кошки?", ("4", "2", "3", "6")),
    ("Что надевают на ноги?", ("Обувь", "Шапку", "Перчатки", "Очки")),
    ("Что из этого обычно пьют?", ("Воду", "Камень", "Подушку", "Ложку")),
    ("Чем человек слышит?", ("Ушами", "Глазами", "Ногами", "Руками")),
    ("Где растут яблоки?", ("На дереве", "Под водой", "В небе", "На камне")),
)


class BrowserCheckoutStart(BaseModel):
    ticket: str | None


def _quiz(ticket: str) -> tuple[str, tuple[str, ...], int]:
    seed = hmac.digest(JWT_ACCESS_SECRET_KEY.encode(), f"browser-checkout-quiz:{ticket}".encode(), "sha256")
    rng = random.Random(seed)
    question, answers = rng.choice(QUESTIONS)
    indices = list(range(len(answers)))
    rng.shuffle(indices)
    return question, tuple(answers[index] for index in indices), indices.index(0)


async def _session(db: AsyncSession, sid: int, user_id: int, *, lock: bool = False) -> UserSession:
    stmt = select(UserSession).join(User).where(
        UserSession.id == sid, UserSession.user_id == user_id, UserSession.purpose == "app",
        UserSession.revoked_at.is_(None), UserSession.expires_at > ufa_now(), User.is_active.is_(True),
    )
    # Serialize issue, consume, and repeat requests against the same authenticated session.
    row = await db.scalar(stmt.with_for_update(of=UserSession) if lock else stmt)
    if row is None:
        raise HTTPException(401, "Checkout session expired")
    return row


def _new_ticket(db: AsyncSession, session: UserSession) -> AppIntegrityChallenge:
    row = AppIntegrityChallenge(
        user_id=session.user_id, action=str(session.id), platform=PLATFORM, purpose=PURPOSE,
        challenge=secrets.token_urlsafe(32), expires_at=min(ufa_now() + timedelta(minutes=5), session.expires_at),
    )
    db.add(row)
    return row


@browser_checkout_router.post("/start", response_model=BrowserCheckoutStart)
async def start_browser_checkout(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> BrowserCheckoutStart:
    claims = decode_access_token(credentials.credentials) if credentials else None
    try:
        sid = int(claims["sid"])
    except (TypeError, KeyError, ValueError):
        raise HTTPException(401, "Checkout session required") from None
    await enforce_rate_limit(request, scope=PURPOSE + ":start", limit=12, window_seconds=300, key=str(current_user.id))
    session = await _session(db, sid, current_user.id, lock=True)
    row = await db.scalar(select(AppIntegrityChallenge).where(
        AppIntegrityChallenge.user_id == current_user.id, AppIntegrityChallenge.action == str(sid),
        AppIntegrityChallenge.platform == PLATFORM, AppIntegrityChallenge.purpose == PURPOSE,
        AppIntegrityChallenge.expires_at > ufa_now(),
    ).order_by(AppIntegrityChallenge.consumed_at.desc().nulls_last(), AppIntegrityChallenge.id.desc()).limit(1))
    if row is not None:
        return BrowserCheckoutStart(ticket=None if row.consumed_at else row.challenge)
    ticket = _new_ticket(db, session).challenge
    await db.commit()
    return BrowserCheckoutStart(ticket=ticket)


async def _read_ticket(db: AsyncSession, ticket: str, *, refresh: bool = False) -> AppIntegrityChallenge:
    if not TICKET.fullmatch(ticket):
        raise HTTPException(404, "Checkout challenge not found")
    row = await db.scalar(select(AppIntegrityChallenge).where(
        AppIntegrityChallenge.challenge == ticket, AppIntegrityChallenge.platform == PLATFORM,
        AppIntegrityChallenge.purpose == PURPOSE, AppIntegrityChallenge.expires_at > ufa_now(),
    ).execution_options(populate_existing=refresh))
    if row is None or not row.action:
        raise HTTPException(404, "Checkout challenge expired")
    return row


def _redirect() -> RedirectResponse:
    return RedirectResponse(STORE_URL, status_code=303, headers=HEADERS)


def _form(request: Request, ticket: str, *, retry: bool = False) -> HTMLResponse:
    question, choices, _ = _quiz(ticket)
    target = escape(request.url.path.rsplit("/", 1)[0] + "/" + ticket, quote=True)
    buttons = "".join(
        f'<button type="submit" name="answer" value="{index}">{escape(choice)}</button>'
        for index, choice in enumerate(choices)
    )
    notice = '<p role="alert">Ответ не подошёл. Попробуйте ещё раз.</p>' if retry else ""
    return HTMLResponse(f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Проверка перед покупкой</title><style>
body {{font:16px system-ui;color:#182638;background:#fff;margin:auto;padding:2rem 1rem;max-width:28rem}}
h1 {{font-size:1.4rem}} fieldset {{border:0;padding:0;margin:1.4rem 0}}
legend {{font-weight:600;margin-bottom:.6rem}} button {{display:block;width:100%;font:inherit;text-align:left;
background:#f4f8fc;color:inherit;border:1px solid #bacbdb;border-radius:6px;padding:.8rem;margin:.55rem 0}}
button:focus-visible {{outline:2px solid #0865ab;outline-offset:2px}}
</style><main><h1>Проверка перед покупкой</h1>{notice}
<form method="post" action="{target}"><fieldset><legend>{escape(question)}</legend>{buttons}</fieldset></form></main></html>""",
        status_code=422 if retry else 200, headers=HEADERS,
    )


@browser_checkout_router.get("/{ticket}", response_class=HTMLResponse)
async def browser_checkout_page(ticket: str, request: Request, db: AsyncSession = Depends(get_db)):
    row = await _read_ticket(db, ticket)
    await _session(db, int(row.action), row.user_id)
    return _redirect() if row.consumed_at else _form(request, ticket)


@browser_checkout_router.post("/{ticket}", response_class=HTMLResponse)
async def submit_browser_checkout(
    ticket: str, request: Request, answer: Annotated[int, Form(ge=0, le=3)], db: AsyncSession = Depends(get_db),
):
    row = await _read_ticket(db, ticket)
    sid = int(row.action)
    session = await _session(db, sid, row.user_id, lock=True)
    row = await _read_ticket(db, ticket, refresh=True)
    if row.consumed_at:
        return _redirect()
    await enforce_rate_limit(request, scope=PURPOSE + ":answer", limit=3, window_seconds=300, key=str(row.user_id))
    if answer == _quiz(ticket)[2]:
        row.consumed_at = ufa_now()
        row.expires_at = session.expires_at
        await db.commit()
        return _redirect()
    row.expires_at = ufa_now()
    new_ticket = _new_ticket(db, session).challenge
    await db.commit()
    return _form(request, new_ticket, retry=True)
