import asyncio
import logging
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from typing import Literal

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from config import (
    CDEK_API_URL,
    CDEK_PRICING_ACCOUNT,
    CDEK_PRICING_DOOR_TARIFF_CODES,
    CDEK_PRICING_MARKUP_PERCENT,
    CDEK_PRICING_PICKUP_TARIFF_CODES,
    CDEK_PRICING_SECURE_PASSWORD,
    CDEK_PRICING_SENDER_CITY_CODE,
)
from src.app.services.cache import build_cache_key, get_cache_service

from .client import AsyncCDEKClient


logger = logging.getLogger(__name__)
TEMPORARY_DELIVERY_ERROR = "Сервис СДЭК временно недоступен. Повторите расчёт доставки позже."
_pricing_client: AsyncCDEKClient | None = None


class TariffPrice(BaseModel):
    total_sum: Decimal = Field(ge=0, allow_inf_nan=False)
    period_min: int = Field(ge=0)
    period_max: int = Field(ge=0)
    currency: Literal["RUB"] = "RUB"


def cdek_pricing_configured() -> bool:
    return bool(CDEK_API_URL and CDEK_PRICING_ACCOUNT and CDEK_PRICING_SECURE_PASSWORD)


def get_cdek_pricing_client() -> AsyncCDEKClient:
    global _pricing_client
    if not cdek_pricing_configured():
        logger.error("CDEK pricing contract is not configured")
        raise HTTPException(503, TEMPORARY_DELIVERY_ERROR)
    if _pricing_client is None or _pricing_client._httpx_client.is_closed:
        _pricing_client = AsyncCDEKClient(account=CDEK_PRICING_ACCOUNT, secure_password=CDEK_PRICING_SECURE_PASSWORD)
    return _pricing_client


async def close_cdek_pricing_client() -> None:
    global _pricing_client
    if _pricing_client is not None:
        await _pricing_client.aclose()
        _pricing_client = None


def allowed_cdek_tariffs(mode: str) -> tuple[int, ...]:
    if mode in {"pickup", "office"}:
        codes = CDEK_PRICING_PICKUP_TARIFF_CODES
    elif mode == "door":
        codes = CDEK_PRICING_DOOR_TARIFF_CODES
    else:
        raise HTTPException(422, "Некорректный способ доставки СДЭК.")
    if not codes:
        raise HTTPException(422, "Выбранный способ доставки СДЭК сейчас недоступен.")
    return codes


async def quote_cdek_tariff(
    *, destination_city_code: int, tariff_codes: tuple[int, ...], package: dict[str, int],
) -> dict[str, str | float | int]:
    client = get_cdek_pricing_client()
    request = {
        "type": 1,
        "currency": 1,
        "from_location": {"code": str(CDEK_PRICING_SENDER_CITY_CODE)},
        "to_location": {"code": str(destination_city_code)},
        "packages": [package],
    }
    cache = get_cache_service()
    cache_key = build_cache_key(route="cdek:direct_quote", params={
        "request": request, "tariffs": tariff_codes, "markup": CDEK_PRICING_MARKUP_PERCENT,
        "contract": sha256((CDEK_PRICING_ACCOUNT or "").encode()).hexdigest(), "endpoint": CDEK_API_URL,
    })
    if cached_quote := await cache.get_json(cache_key, key_prefix="cdek:direct_quote"):
        return cached_quote

    try:
        response = await client._request("POST", "/v2/calculator/tarifflist", json=request)
        if not isinstance(response, dict) or response.get("errors") or not isinstance(response.get("tariff_codes"), list):
            raise ValueError("Incomplete CDEK tariff response")
        eligible = dict.fromkeys(
            code for row in response["tariff_codes"]
            if isinstance(row, dict) and not row.get("errors")
            and (code := int(row["tariff_code"])) in tariff_codes
        )
        if eligible:
            # The list contains public rates. Individual quotes contain the contract total.
            responses = await _quote_individual_tariffs(client, request, tuple(eligible))
            code, price = min(zip(eligible, responses), key=lambda entry: (entry[1].total_sum, entry[1].period_max))
            markup = Decimal(CDEK_PRICING_MARKUP_PERCENT or "20")
            if not markup.is_finite() or markup < 0:
                raise ValueError("Invalid CDEK pricing markup")
            total = (price.total_sum + price.total_sum * markup / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            result = {
                "tariff_code": code,
                "delivery_sum": float(total),
                "period_min": price.period_min,
                "period_max": max(price.period_min, price.period_max),
                "currency": price.currency,
                "weight_calc": package["weight"],
            }
            await cache.set_json(cache_key, result, ttl_seconds=60, key_prefix="cdek:direct_quote")
            return result
    except (httpx.HTTPError, HTTPException, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        logger.warning("CDEK tariff quote failed city_code=%s error=%s", destination_city_code, type(exc).__name__)
        raise HTTPException(503, TEMPORARY_DELIVERY_ERROR) from exc

    raise HTTPException(422, "Для этого адреса нет подходящего тарифа СДЭК. Выберите другой пункт выдачи или способ доставки.")


async def _quote_individual_tariffs(
    client: AsyncCDEKClient, request: dict, tariff_codes: tuple[int, ...],
) -> list[TariffPrice]:
    concurrency = asyncio.Semaphore(6)

    async def quote(code: int) -> TariffPrice:
        async with concurrency:
            response = await client._request("POST", "/v2/calculator/tariff", json={**request, "tariff_code": code})
            if not isinstance(response, dict) or response.get("errors"):
                raise ValueError("Incomplete CDEK contract tariff")
            return TariffPrice.model_validate(response)

    results = await asyncio.gather(*(quote(code) for code in tariff_codes), return_exceptions=True)
    prices: list[TariffPrice] = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        prices.append(result)
    return prices
