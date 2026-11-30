import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import UUID

import httpx
from fastapi import HTTPException
from pydantic import BaseModel

from src.app.services.benefits.settlement import get_account_settlement
from src.app.services.benefits.settlement_schemas import SettlementRead
from src.integrations.amocrm import get_amocrm_client
from src.integrations.amocrm.links import amocrm_record_url
from src.normalize import ms_referrer_code, optional_str

logger = logging.getLogger(__name__)

_AMO_CONTACT_FIELDS = {
    "balance": 755057,
    "sales_total": 755061,
    "bonus_points": 755069,
    "referrer_promo_code": 755117,
    "own_promo_code": 755119,
    "loyalty_program": 755947,
}


class CustomerMoySkladFinance(BaseModel):
    counterparty_url: str | None = None
    account: SettlementRead


class CustomerAmoCRMFinance(BaseModel):
    status: Literal["fresh", "unavailable", "unlinked"]
    contact_url: str | None = None
    updated_at: datetime | None = None
    balance: Decimal | None = None
    sales_total: Decimal | None = None
    bonus_points: Decimal | None = None
    loyalty_program: str | None = None
    own_promo_code: str | None = None
    referrer_promo_code: str | None = None


async def get_customer_moysklad_finance(counterparty_id: UUID | None) -> CustomerMoySkladFinance:
    account = await get_account_settlement(counterparty_id)
    link = f"https://online.moysklad.ru/app/#company/edit?id={counterparty_id}" if counterparty_id else None
    return CustomerMoySkladFinance(counterparty_url=link, account=account)


def _field_values(contact: dict) -> dict[int, object]:
    by_id: dict[int, object] = {}
    for field in contact.get("custom_fields_values") or []:
        if not isinstance(field, dict):
            continue
        field_id = field.get("field_id")
        values = field.get("values") or []
        if type(field_id) is int and isinstance(values, list) and values and isinstance(values[0], dict):
            by_id[field_id] = values[0].get("value")
    return by_id


def _number(value: object) -> Decimal | None:
    if type(value) not in (int, float, str, Decimal):
        return None
    try:
        result = Decimal(str(value).replace(" ", "").replace("\u00a0", "").replace(",", "."))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _updated_at(value: object) -> datetime | None:
    if type(value) is not int or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


async def get_customer_amocrm_finance(contact_id: int | None) -> CustomerAmoCRMFinance:
    if contact_id is None or contact_id <= 0:
        return CustomerAmoCRMFinance(status="unlinked")
    amo = get_amocrm_client()
    link = amocrm_record_url(amo.transport.base_url, "contacts", contact_id)
    try:
        contact = await asyncio.wait_for(amo.get_contact(contact_id), timeout=8)
    except (HTTPException, httpx.HTTPError, TimeoutError, ValueError) as exc:
        logger.warning("Admin customer amoCRM read unavailable: %s", type(exc).__name__)
        return CustomerAmoCRMFinance(status="unavailable", contact_url=link)
    if not isinstance(contact, dict) or contact.get("id") != contact_id or contact.get("is_deleted"):
        return CustomerAmoCRMFinance(status="unavailable")
    fields = _field_values(contact)
    cf = _AMO_CONTACT_FIELDS
    program = fields.get(cf["loyalty_program"])
    return CustomerAmoCRMFinance(
        status="fresh",
        contact_url=link,
        updated_at=_updated_at(contact.get("updated_at")),
        balance=_number(fields.get(cf["balance"])),
        sales_total=_number(fields.get(cf["sales_total"])),
        bonus_points=_number(fields.get(cf["bonus_points"])),
        loyalty_program=optional_str(program) if isinstance(program, str) else None,
        own_promo_code=ms_referrer_code(fields.get(cf["own_promo_code"])),
        referrer_promo_code=ms_referrer_code(fields.get(cf["referrer_promo_code"])),
    )
