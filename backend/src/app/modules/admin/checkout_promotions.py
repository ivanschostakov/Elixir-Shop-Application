from datetime import datetime
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.modules.admin.helpers import ensure_not_stale
from src.app.services.admin import AdminContext, add_admin_audit, require_permission
from src.app.services.checkout_promotion_rules import Money, PromotionInput
from src.app.services.checkout_promotions import calculate_promotions
from src.app.services.free_delivery import FreeDeliverySettings, get_free_delivery_settings
from src.app.services.stock_visibility import CATALOG_SETTINGS_ID
from src.database import get_db
from src.database.models import CatalogSettings, CheckoutPromotion, Product, ProductCategory, User, Variant

router = APIRouter(prefix="/checkout-promotions", tags=["admin_checkout_promotions"])
read_access = require_permission("catalog.merchandise")
write_access = require_permission("catalog.merchandise", write=True)
models = {"variant": Variant, "product": Product, "category": ProductCategory}


class UpdatePromotion(PromotionInput):
    expected_updated_at: datetime


class PreviewItem(BaseModel):
    variant_id: int = Field(gt=0)
    quantity: int = Field(ge=1, le=100)


class Preview(BaseModel):
    promotion: PromotionInput
    items: list[PreviewItem] = Field(min_length=1, max_length=25)
    user_id: int | None = Field(default=None, gt=0)
    country_code: str = Field(default="RU", max_length=2)
    city: str = Field(default="", max_length=120)
    provider: Literal["CDEK", "YANDEX"] = "CDEK"
    mode: Literal["pickup", "door"] = "pickup"
    delivery: Money = 0


def read(row):
    return {"id": row.id, "updated_at": row.updated_at, "title": row.title, "public_text": row.public_text,
            "enabled": row.enabled, "priority": row.priority, "starts_at": row.starts_at,
            "ends_at": row.ends_at, "rules": row.rules}


async def validate_references(db, payload):
    ids = {kind: {target.id for target in payload.rules.targets if target.kind == kind} for kind in models}
    ids["product"].update(payload.rules.excluded_product_ids)
    ids["variant"].update(payload.rules.excluded_variant_ids)
    if payload.rules.gift:
        gift = payload.rules.gift
        if gift.product_id:
            ids["product"].add(gift.product_id)
        elif gift.variant_id:
            ids["variant"].add(gift.variant_id)
    for kind, wanted in ids.items():
        if wanted:
            model = models[kind]
            found = set((await db.scalars(select(model.id).where(model.id.in_(wanted), model.archived.is_(False)))).all())
            if wanted != found:
                raise HTTPException(422, "Товар, вариант или категория удалены из каталога.")


@router.get("")
async def list_promotions(db: AsyncSession = Depends(get_db), _: AdminContext = Depends(read_access)):
    rows = (await db.scalars(select(CheckoutPromotion).order_by(CheckoutPromotion.priority.desc(), CheckoutPromotion.id.desc()))).all()
    return [read(row) for row in rows]


@router.get("/options")
async def options(kind: Literal["variant", "product", "category"], q: str = Query(default="", max_length=120),
                  selected: list[Annotated[int, Field(gt=0)]] = Query(default=[], max_length=100),
                  db: AsyncSession = Depends(get_db), _: AdminContext = Depends(read_access)):
    model = models[kind]
    query = select(model.id, model.name).where(model.archived.is_(False))
    if kind == "variant":
        query = select(Variant.id, func.concat(Product.name, " / ", Variant.name, " · ", func.coalesce(Variant.sku, Product.sku))).join(Product).where(
            Variant.archived.is_(False), Product.archived.is_(False))
    rows = (await db.execute(query.where(model.id.in_(selected)))).all() if selected else []
    if q and kind == "variant":
        query = query.where(or_(Product.name.icontains(q, autoescape=True), Variant.sku.icontains(q, autoescape=True),
                                Variant.name.icontains(q, autoescape=True)))
    elif q:
        by_name = model.name.icontains(q, autoescape=True)
        query = query.where(or_(by_name, Product.sku.icontains(q, autoescape=True)) if kind == "product" else by_name)
    rows.extend((await db.execute(query.order_by(model.id.desc()).limit(35))).all())
    return [{"value": value, "label": label} for value, label in dict(rows).items()]


@router.post("/preview")
async def preview(payload: Preview, db: AsyncSession = Depends(get_db), _: AdminContext = Depends(read_access)):
    await validate_references(db, payload.promotion)
    user = await db.get(User, payload.user_id) if payload.user_id else None
    if payload.user_id and not user:
        raise HTTPException(404, "Покупатель не найден.")
    if not user and payload.promotion.rules.program is not None:
        raise HTTPException(422, "Для проверки программы укажите ID покупателя.")
    plan = await calculate_promotions(db, payload.items, address=payload, user=user,
        preview=SimpleNamespace(id=0, title=payload.promotion.title, rules=payload.promotion.rules.model_dump(mode="json")))
    if not plan.lines:
        raise HTTPException(422, "Укажите доступные варианты товаров.")
    totals = {key: line.subtotal for key, line in plan.lines.items()}
    net, _ = plan.merchandise_discounts(totals)
    return {"applies": bool(plan.applied), "discount": str(sum(totals.values()) - sum(net.values())),
            "delivery": str(plan.delivery(payload.delivery)), "total": str(sum(net.values()) + plan.delivery(payload.delivery)),
            "gifts": [{"name": g.variant.product.name, "quantity": g.quantity} for g in plan.gifts]}


@router.get("/free-delivery", response_model=FreeDeliverySettings)
async def get_free_delivery(db: AsyncSession = Depends(get_db), _: AdminContext = Depends(read_access)):
    return await get_free_delivery_settings(db)


@router.put("/free-delivery", response_model=FreeDeliverySettings)
async def set_free_delivery(payload: FreeDeliverySettings, request: Request, db: AsyncSession = Depends(get_db),
                            context: AdminContext = Depends(write_access)):
    await db.execute(insert(CatalogSettings).values(id=CATALOG_SETTINGS_ID).on_conflict_do_nothing())
    row = await db.get(CatalogSettings, CATALOG_SETTINGS_ID, with_for_update=True, populate_existing=True)
    before = FreeDeliverySettings.from_row(row).model_dump(mode="json")
    row.free_delivery_enabled = payload.enabled
    row.free_delivery_minimum = payload.minimum_subtotal
    await add_admin_audit(db, request, context, action="checkout.free_delivery.update", entity_type="catalog_settings",
        entity_id=CATALOG_SETTINGS_ID, before=before, after=payload.model_dump(mode="json"))
    await db.commit()
    return payload


@router.post("", status_code=201)
async def create(payload: PromotionInput, request: Request, db: AsyncSession = Depends(get_db), context: AdminContext = Depends(write_access)):
    await validate_references(db, payload)
    row = CheckoutPromotion(**payload.model_dump(exclude={"rules"}), rules=payload.rules.model_dump(mode="json"))
    db.add(row)
    await db.flush()
    result = read(row)
    await add_admin_audit(db, request, context, action="checkout_promotion.create", entity_type="checkout_promotion", entity_id=row.id, after=result)
    await db.commit()
    return result


@router.put("/{promotion_id}")
async def update(promotion_id: int, payload: UpdatePromotion, request: Request,
                 db: AsyncSession = Depends(get_db), context: AdminContext = Depends(write_access)):
    row = await db.get(CheckoutPromotion, promotion_id, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Акция не найдена.")
    ensure_not_stale(actual=row.updated_at, expected=payload.expected_updated_at)
    await validate_references(db, payload)
    before = read(row)
    for key, value in payload.model_dump(exclude={"expected_updated_at", "rules"}).items():
        setattr(row, key, value)
    row.rules = payload.rules.model_dump(mode="json")
    await db.flush()
    await db.refresh(row)
    result = read(row)
    await add_admin_audit(db, request, context, action="checkout_promotion.update", entity_type="checkout_promotion", entity_id=row.id, before=before, after=result)
    await db.commit()
    return result
