from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.app.services.stock_visibility import get_stock_visibility_policy
from src.database.models import Product, Variant


async def available_course_products(db: AsyncSession, *, ids: Sequence[int] | None = None) -> list[Product]:
    if ids is not None and not ids:
        return []
    query = select(Product).options(selectinload(Product.variants)).where(
        Product.archived.is_(False),
        Product.is_visible_in_app.is_(True), Product.in_stock.is_(True),
    ).order_by(Product.priority.desc(), Product.id)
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
