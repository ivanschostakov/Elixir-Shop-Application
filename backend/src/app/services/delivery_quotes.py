from __future__ import annotations

import logging
from typing import Any, Iterable

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from config import (
    CDEK_PRICING_DEFAULT_WEIGHT_GRAMS,
    CDEK_PRICING_PACKAGE_HEIGHT_CM,
    CDEK_PRICING_PACKAGE_LENGTH_CM,
    CDEK_PRICING_PACKAGE_WIDTH_CM,
)
from src.database.models import Variant
from src.integrations.delivery.cdek import get_cdek_client
from src.integrations.delivery.cdek.client import AsyncCDEKClient
from src.integrations.delivery.cdek.pricing import (
    TEMPORARY_DELIVERY_ERROR,
    allowed_cdek_tariffs,
    quote_cdek_tariff,
)


logger = logging.getLogger(__name__)


def _address_value(address: Any, name: str) -> Any:
    if isinstance(address, dict):
        return address.get(name)
    return getattr(address, name, None)


def _checkout_quantities(items: Iterable[Any]) -> list[tuple[int, int]]:
    normalized = [
        (int(_address_value(item, "variant_id") or 0), int(_address_value(item, "quantity") or 0))
        for item in items
    ]
    if not normalized or any(variant_id <= 0 or quantity <= 0 for variant_id, quantity in normalized):
        raise HTTPException(status_code=409, detail="Корзина пуста или содержит некорректные товары.")
    return normalized


async def build_bitrix_promo_items(session: AsyncSession, items: Iterable[Any]) -> list[dict[str, Any]]:
    normalized = _checkout_quantities(items)
    variant_ids = {variant_id for variant_id, _quantity in normalized}
    stmt = (
        select(Variant)
        .options(selectinload(Variant.product))
        .where(Variant.id.in_(variant_ids))
    )
    variants = list((await session.execute(stmt)).scalars().all())
    variants_by_id = {variant.id: variant for variant in variants}
    if len(variants_by_id) != len(variant_ids):
        raise HTTPException(status_code=409, detail="Часть товаров корзины больше недоступна.")

    return [
        {
            "variant_system_id": str(variants_by_id[variant_id].system_id),
            "product_system_id": str(variants_by_id[variant_id].product.system_id),
            "quantity": quantity,
        }
        for variant_id, quantity in normalized
    ]


async def calculate_authoritative_cdek_quote(
    session: AsyncSession,
    *,
    address: Any,
    items: Iterable[Any],
    cdek: AsyncCDEKClient | None = None,
) -> dict[str, str | float | int]:
    provider = str(_address_value(address, "provider") or "").upper()
    if provider != "CDEK":
        raise ValueError("CDEK pricing requires a CDEK delivery address")

    latitude = _address_value(address, "latitude")
    longitude = _address_value(address, "longitude")
    if latitude is None or longitude is None:
        raise HTTPException(status_code=422, detail="Для расчёта доставки не хватает координат адреса.")

    mode = str(_address_value(address, "mode") or "").lower()
    tariff_codes = allowed_cdek_tariffs(mode)
    variant_ids = {variant_id for variant_id, _quantity in _checkout_quantities(items)}
    existing_ids = set(await session.scalars(select(Variant.id).where(Variant.id.in_(variant_ids))))
    if existing_ids != variant_ids:
        raise HTTPException(409, "Часть товаров корзины больше недоступна.")

    cdek_client = cdek or get_cdek_client()
    delivery_point_code = str(_address_value(address, "provider_reference") or "").strip()
    try:
        if mode in {"pickup", "office"} and delivery_point_code:
            city_code = await cdek_client.get_delivery_point_city_code(
                delivery_point_code,
                country_code=_address_value(address, "country_code"),
            )
        else:
            city_code = await cdek_client.resolve_city_code(
                latitude=float(latitude),
                longitude=float(longitude),
                city=_address_value(address, "city"),
                postal_code=_address_value(address, "postal_code"),
                country_code=_address_value(address, "country_code"),
            )
    except (httpx.HTTPError, HTTPException, ValueError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code < 500:
            raise
        logger.warning("CDEK delivery city lookup failed mode=%s error=%s", mode, type(exc).__name__)
        raise HTTPException(503, TEMPORARY_DELIVERY_ERROR) from exc

    # Storefront shipping prices use the standard parcel for the whole basket.
    # Fulfillment data carries the actual item weights separately.
    package = {
        "weight": CDEK_PRICING_DEFAULT_WEIGHT_GRAMS,
        "length": CDEK_PRICING_PACKAGE_LENGTH_CM,
        "width": CDEK_PRICING_PACKAGE_WIDTH_CM,
        "height": CDEK_PRICING_PACKAGE_HEIGHT_CM,
    }
    return await quote_cdek_tariff(destination_city_code=city_code, tariff_codes=tariff_codes, package=package)
