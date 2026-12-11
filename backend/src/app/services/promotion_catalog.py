"""Public product selection for banner links, separate from checkout eligibility."""
import re
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import and_, false, or_

from src.database.models import CheckoutPromotion, Product, ProductByCategory, Variant

from .checkout_promotion_rules import PromotionRules
from .checkout_promotions import active_campaigns

SEARCH_PREFIX = "promotion_id:"
IDS_PATTERN = re.compile(r"[1-9][0-9]{0,15}(?:,[1-9][0-9]{0,15}){0,4}")


def _parse_ids(value: str) -> tuple[int, ...]:
    if not IDS_PATTERN.fullmatch(value):
        raise HTTPException(422, "Use one to five numeric promotion IDs separated by commas.")
    return tuple(sorted({int(part) for part in value.split(",")}))


def parse_promotion_search(promotion_id: str | None, query: str | None) -> tuple[tuple[int, ...], str | None]:
    ids = _parse_ids(promotion_id) if promotion_id is not None else ()
    if query and query.strip().lower().startswith(SEARCH_PREFIX):
        # Released clients forward q, but do not know the new link parameter.
        legacy_ids = _parse_ids(query.strip()[len(SEARCH_PREFIX):])
        if ids and ids != legacy_ids:
            raise HTTPException(422, "Conflicting promotion IDs.")
        return legacy_ids, None
    return ids, query


def _qualifying_product(rules: PromotionRules):
    variant_conditions = [Variant.archived.is_(False), Variant.price > 0]
    if rules.excluded_variant_ids:
        variant_conditions.append(Variant.id.not_in(rules.excluded_variant_ids))
    if rules.targets:
        products = [target.id for target in rules.targets if target.kind == "product"]
        variants = [target.id for target in rules.targets if target.kind == "variant"]
        categories = [target.id for target in rules.targets if target.kind == "category"]
        targets = []
        if products:
            targets.append(Product.id.in_(products))
        if variants:
            targets.append(Variant.id.in_(variants))
        if categories:
            targets.append(Product.products_by_category.any(ProductByCategory.category_id.in_(categories)))
        # A required bundle still lists its component products individually.
        variant_conditions.append(or_(*targets))
    eligible = Product.variants.any(and_(*variant_conditions))
    if rules.excluded_product_ids:
        eligible = and_(Product.id.not_in(rules.excluded_product_ids), eligible)
    return eligible


async def promotion_product_filter(db, ids):
    promos = (await db.scalars(active_campaigns(datetime.now(timezone.utc))
                              .where(CheckoutPromotion.id.in_(ids)))).all()
    if not promos:
        return false()
    return or_(*(_qualifying_product(PromotionRules.model_validate(promo.rules)) for promo in promos))
