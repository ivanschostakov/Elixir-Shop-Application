from datetime import datetime
from typing import Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.models import User
from src.integrations.moysklad.client import get_moysklad_client
from src.normalize import coerce_uuid, normalize_email, normalize_phone, optional_str

Match = Literal["email", "phone"]
RESULT_LIMIT = 12
UNAVAILABLE = "Не удалось получить данные из МойСклада. Повторите позже."
ALREADY_LINKED = "У клиента уже есть привязанный контрагент МойСклада."
OTHER_OWNER = "Этот контрагент уже привязан к другому клиенту приложения."


class CounterpartyCandidate(BaseModel):
    id: UUID
    name: str
    email: str | None
    phone: str | None
    url: str
    matched_by: list[Match]
    linked_to_another_customer: bool = False


class CounterpartySearchResult(BaseModel):
    candidates: list[CounterpartyCandidate]
    truncated: bool = False


class CounterpartyLinkPayload(BaseModel):
    counterparty_id: UUID
    expected_updated_at: datetime
    reason: str = Field(min_length=8, max_length=500)


class CounterpartyLinkResult(BaseModel):
    counterparty_id: UUID
    updated_at: datetime


def _reference_id(reference: str) -> UUID:
    if cid := coerce_uuid(reference):
        return cid
    try:
        link = urlsplit(reference.strip())
        page, _, query = link.fragment.partition("?")
        ids = parse_qs(query, keep_blank_values=True).get("id", [])
        if (link.scheme == "https" and link.netloc.lower() == "online.moysklad.ru"
                and link.path.rstrip("/") == "/app" and page == "company/edit"
                and len(ids) == 1 and (cid := coerce_uuid(ids[0]))):
            return cid
    except ValueError:
        pass
    raise HTTPException(422, "Введите UUID или ссылку на карточку контрагента МойСклада.")


def _client():
    client = get_moysklad_client()
    if not client.is_configured():
        raise HTTPException(503, UNAVAILABLE)
    return client


def _candidate(client, user: User, row: dict) -> CounterpartyCandidate:
    cid = coerce_uuid(row.get("id"))
    name = optional_str(row.get("name"))
    if cid is None or not name:
        raise HTTPException(503, UNAVAILABLE)
    matched_by: list[Match] = []
    if (email := normalize_email(user.email)) and client._counterparty_email_matches(row, email):
        matched_by.append("email")
    if (phone := normalize_phone(user.phone_number)) and client._counterparty_phone_matches(row, phone):
        matched_by.append("phone")
    return CounterpartyCandidate(
        id=cid, name=name, email=optional_str(row.get("email")), phone=optional_str(row.get("phone")),
        url=f"https://online.moysklad.ru/app/#company/edit?id={cid}", matched_by=matched_by,
    )


async def _get_card(client, cid: UUID) -> dict:
    try:
        row = await client.get_counterparty(cid)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        raise HTTPException(503, UNAVAILABLE) from exc
    if row is None:
        raise HTTPException(404, "Контрагент в МойСкладе не найден.")
    if not isinstance(row, dict) or coerce_uuid(row.get("id")) != cid:
        raise HTTPException(503, UNAVAILABLE)
    if row.get("archived"):
        raise HTTPException(409, "Контрагент в архиве. Выберите активную карточку.")
    return row


async def search_counterparties(
    db: AsyncSession, user: User, *, reference: str | None,
) -> CounterpartySearchResult:
    cid = _reference_id(reference) if reference is not None else None
    client = _client()
    candidates: dict[UUID, CounterpartyCandidate] = {}
    truncated = False
    if cid is not None:
        candidates[cid] = _candidate(client, user, await _get_card(client, cid))
    else:
        queries = (normalize_email(user.email), normalize_phone(user.phone_number))
        for query in dict.fromkeys(value for value in queries if value):
            try:
                page = await client.get_page("/entity/counterparty", limit=100, search=query, expand="contactpersons")
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                raise HTTPException(503, UNAVAILABLE) from exc
            if not isinstance(page, dict) or not isinstance(page.get("rows"), list):
                raise HTTPException(503, UNAVAILABLE)
            rows = page["rows"]
            meta = page.get("meta") or {}
            if not isinstance(meta, dict) or any(not isinstance(row, dict) for row in rows):
                raise HTTPException(503, UNAVAILABLE)
            size = meta.get("size", len(rows))
            if type(size) is not int or size < len(rows):
                raise HTTPException(503, UNAVAILABLE)
            truncated |= bool(meta.get("nextHref") or size > len(rows) or len(rows) >= 100)
            for row in rows:
                if row.get("archived"):
                    continue
                if not (queries[0] and client._counterparty_email_matches(row, queries[0])
                        or queries[1] and client._counterparty_phone_matches(row, queries[1])):
                    continue
                candidate = _candidate(client, user, row)
                candidates[candidate.id] = candidate

    results = sorted(candidates.values(), key=lambda c: (-len(c.matched_by), c.name.casefold(), c.id))[:RESULT_LIMIT]
    if results:
        occupied = set(await db.scalars(select(User.moysklad_counterparty_id).where(
            User.id != user.id, User.moysklad_counterparty_id.in_([c.id for c in results]),
        )))
        for candidate in results:
            candidate.linked_to_another_customer = candidate.id in occupied
    return CounterpartySearchResult(candidates=results, truncated=truncated or len(candidates) > RESULT_LIMIT)


async def stage_counterparty_link(db: AsyncSession, user: User, payload: CounterpartyLinkPayload) -> CounterpartyCandidate:
    if user.moysklad_counterparty_id is not None:
        raise HTTPException(409, ALREADY_LINKED)
    if len(payload.reason.strip()) < 8:
        raise HTTPException(422, "Укажите причину привязки.")
    client = _client()
    cid = payload.counterparty_id
    card = await _get_card(client, cid)

    # Serialize competing admin links before testing local ownership.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"admin:counterparty:{cid}", 0))))
    customer = await db.scalar(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True))
    if customer is None:
        raise HTTPException(404, "Customer not found")
    if customer.moysklad_counterparty_id is not None:
        raise HTTPException(409, ALREADY_LINKED)
    if customer.updated_at != payload.expected_updated_at:
        raise HTTPException(409, {"code": "stale_record", "message": "Карточка клиента изменилась. Обновите страницу."})
    owner = await db.scalar(select(User.id).where(User.id != customer.id, User.moysklad_counterparty_id == cid).limit(1))
    if owner is not None:
        raise HTTPException(409, OTHER_OWNER)

    candidate = _candidate(client, customer, card)
    customer.moysklad_counterparty_id = cid
    return candidate
