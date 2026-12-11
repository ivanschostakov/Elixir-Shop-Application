import re
from collections.abc import Sequence
from html import unescape
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.app.services.catalog_merchandising import catalog_unit_price
from src.app.services.stock_visibility import get_stock_visibility_policy
from src.database.models import Product, ProductByCategory, Variant
from src.database.product_text import strip_product_code


def course_product_evidence(description: str | None) -> str:
    markup = strip_product_code(unescape(description or ""))
    plain = re.sub(r"</?(?:p|div|li|h[1-6]|ul|ol|br)\b[^>]*>", " ", markup, flags=re.I)
    plain = re.sub(r"<[a-zA-Z/!][^>]*>", "", plain)
    text = " ".join(plain.split())
    if len(text) <= 1200:
        return text
    return text[:1200].rsplit(" ", 1)[0]


async def available_course_products(db: AsyncSession, *, ids: Sequence[int] | None = None, include_prices: bool = False) -> list[Product]:
    if ids is not None and not ids:
        return []
    query = select(Product).options(selectinload(Product.variants)).where(
        Product.archived.is_(False),
        Product.is_visible_in_app.is_(True), Product.in_stock.is_(True),
    ).order_by(Product.priority.desc(), Product.id)
    if include_prices:
        query = query.options(selectinload(Product.products_by_category).selectinload(ProductByCategory.category))
    if ids is not None:
        query = query.where(Product.id.in_(ids))
    stock = await get_stock_visibility_policy(db)
    rows = (await db.scalars(query)).all()
    available = {product.id: product for product in rows if any(
        not variant.archived and stock.visible_stock(variant.stock, product) > 0 for variant in product.variants
    )}
    if ids is not None:
        return [available[product_id] for product_id in ids if product_id in available]
    return list(available.values())


async def course_product_prices(db: AsyncSession, products: Sequence[Product]) -> dict[int, Decimal | None]:
    stock = await get_stock_visibility_policy(db)
    return {
        product.id: min(
            (catalog_unit_price(variant.price, product) for variant in product.variants
             if not variant.archived and stock.visible_stock(variant.stock, product) > 0),
            default=None,
        )
        for product in products
    }


async def course_product_links(db: AsyncSession, items: list[dict]) -> dict[int, int]:
    ids = {item["variant_id"] for item in items if item.get("variant_id")}
    if not ids:
        return {}
    return dict((await db.execute(select(Variant.id, Variant.product_id).where(Variant.id.in_(ids)))).all())


async def saved_course_products(db: AsyncSession, product_ids: list[int]) -> list[dict]:
    if not product_ids:
        return []
    rows = (await db.scalars(select(Product).where(Product.id.in_(product_ids)))).all()
    return [{"id": row.id, "name": row.name, "image_url": row.image_url,
             "can_open": row.is_visible_in_app and not row.archived} for row in rows]
