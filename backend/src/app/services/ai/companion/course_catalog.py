import re
from collections import defaultdict
from collections.abc import Sequence
from html import unescape

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.app.services.catalog_merchandising import catalog_unit_price
from src.app.services.stock_visibility import get_stock_visibility_policy
from src.database.models import Product, ProductByCategory, Variant
from src.database.product_text import strip_product_code


def course_product_evidence(description: str | None) -> str:
    markup = strip_product_code(unescape(description or ""))
    plain = re.sub(r"</?(?:p|div|li|h[1-6]|ul|ol|br|tr|td|th|section)\b[^>]*>", " ", markup, flags=re.I)
    plain = re.sub(r"<[a-zA-Z/!][^>]*>", "", plain)
    return " ".join(plain.split())


async def available_course_products(db: AsyncSession, *, ids: Sequence[int] | None = None, include_details: bool = False) -> list[Product]:
    if ids is not None and not ids:
        return []
    query = select(Product).options(selectinload(Product.variants)).where(
        Product.archived.is_(False),
        Product.is_visible_in_app.is_(True), Product.in_stock.is_(True),
    ).order_by(Product.priority.desc(), Product.id)
    if include_details:
        query = query.options(selectinload(Product.products_by_category).selectinload(ProductByCategory.category),
                              selectinload(Product.certificates))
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


def course_product_categories(product):
    return [
        {"id": link.category.id, "name": link.category.name, "description": course_product_evidence(link.category.description)}
        for link in product.products_by_category if not link.category.archived and link.category.is_visible_in_app
    ]


def course_category_index(products):
    categories = {}
    members = defaultdict(set)
    for product in products:
        visible = course_product_categories(product)
        for category in visible or [{"id": 0, "name": "Без категории", "description": ""}]:
            key = category["id"]
            categories.setdefault(key, category)
            members[key].add(product.id)
    return [{**categories[key], "product_count": len(members[key])} for key in sorted(categories)], members


async def course_product_cards(db: AsyncSession, products: Sequence[Product]) -> dict[int, dict]:
    if not products:
        return {}
    stock = await get_stock_visibility_policy(db)
    cards = {}
    for product in products:
        variants = []
        available_prices = []
        for variant in product.variants:
            if variant.archived:
                continue
            price = catalog_unit_price(variant.price, product)
            available = stock.visible_stock(variant.stock, product) > 0
            if available:
                available_prices.append(price)
            variants.append({
                "id": variant.id, "sku": variant.sku, "name": variant.name, "price": str(price),
                "original_price": str(variant.price), "available": available, "image_url": variant.image_url,
            })
        cards[product.id] = {
            "id": product.id, "sku": product.sku, "name": product.name, "image_url": product.image_url,
            "description": course_product_evidence(product.description), "usage": course_product_evidence(product.usage),
            "expiration": course_product_evidence(product.expiration), "categories": course_product_categories(product),
            "variants": variants,
            "certificates": [{"title": certificate.title, "url": certificate.url} for certificate in product.certificates],
            "price_from": str(min(available_prices)) if available_prices else None,
        }
    return cards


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
