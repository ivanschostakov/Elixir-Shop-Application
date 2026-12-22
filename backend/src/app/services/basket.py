from decimal import Decimal
from types import SimpleNamespace
from fastapi import HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette import status

from src.app.services.recommendations import record_cart_add
from src.app.services.catalog_merchandising import (
    catalog_unit_price,
    product_catalog_discount_percent,
)
from src.app.services.stock_visibility import (
    StockVisibilityPolicy,
    get_stock_visibility_policy,
)
from src.app.services.delivery_quotes import calculate_authoritative_cdek_quote
from src.database.crud import (
    create_basket_item,
    create_delivery_address,
    get_basket_by_id,
    get_basket_by_user_id,
    get_delivery_address_by_fields,
    get_delivery_address_by_id,
    get_delivery_addresses,
    get_order_draft_by_id,
    update_basket,
)
from src.database.crud.basket.basket_item import get_basket_item_by_basket_and_variant
from src.database.models import Basket, BasketItem, Product, ProductByCategory, User, Variant
from src.database.schemas import (
    BasketCreate,
    BasketItemRead,
    BasketProductSummaryRead,
    BasketRead,
    BasketUpdate,
    BasketVariantSummaryRead,
    DeliveryAddressCreate,
    DeliveryAddressRead,
    DeliveryRecipientRead,
    OrderDraftCheckoutOptionsRead,
)
from src.product_media import build_products_media_url

from .orders.draft_normalization import _build_new_delivery_address_data
from .orders.recipients import get_checkout_recipients, resolve_checkout_recipient_selection, saved_checkout_recipient


def _product_image_url(request: Request, product) -> str: return build_products_media_url(str(request.base_url), product.image_path)
def _variant_image_url(request: Request, variant, *, product=None) -> str:
    image_path = variant.image_path or (product.image_path if product is not None else None)
    return build_products_media_url(str(request.base_url), image_path)
def _basket_conflict(detail: str) -> HTTPException: return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def serialize_basket(
    request: Request,
    basket: Basket,
    *,
    user: User,
    stock_policy: StockVisibilityPolicy | None = None,
) -> BasketRead:
    policy = stock_policy or StockVisibilityPolicy()
    items = []
    total_quantity = 0
    total_amount = Decimal("0.00")
    has_unavailable_items = False

    sorted_items = sorted(basket.items, key=lambda item: (item.created_at, item.id))
    for item in sorted_items:
        original_unit_price = item.variant.price
        discount_percent = product_catalog_discount_percent(item.product)
        unit_price = catalog_unit_price(original_unit_price, item.product)
        line_total = unit_price * item.quantity
        available_quantity = 0 if item.variant.archived else policy.visible_stock(item.variant.stock, item.product)
        is_available = available_quantity > 0 and item.quantity <= available_quantity
        has_unavailable_items = has_unavailable_items or not is_available
        total_quantity += item.quantity
        total_amount += line_total

        items.append(BasketItemRead(id=item.id, variant_id=item.variant_id, quantity=item.quantity, unit_price=unit_price, original_unit_price=original_unit_price, discount_percent=discount_percent, line_total=line_total, available_quantity=available_quantity, is_available=is_available, product=BasketProductSummaryRead(
            id=item.product.id,
            sku=item.product.sku,
            name=item.product.name,
            in_stock=item.product.in_stock,
            image_url=_product_image_url(request, item.product),
        ), variant=BasketVariantSummaryRead(
            id=item.variant.id,
            sku=item.variant.sku,
            name=item.variant.name,
            stock=available_quantity,
            price=unit_price,
            original_price=original_unit_price,
            discount_percent=discount_percent,
            image_url=_variant_image_url(request, item.variant, product=item.product),
        ), created_at=item.created_at, updated_at=item.updated_at))

    recipient = saved_checkout_recipient(basket.recipient, user)
    return BasketRead(
        id=basket.id,
        user_id=basket.user_id,
        items=items,
        delivery_address_id=basket.delivery_address_id,
        recipient_id=recipient.id if recipient is not None else None,
        delivery_address=DeliveryAddressRead.model_validate(basket.delivery_address) if basket.delivery_address is not None else None,
        recipient=DeliveryRecipientRead.model_validate(recipient) if recipient is not None else None,
        items_count=len(items),
        total_quantity=total_quantity,
        total_amount=total_amount,
        delivery_total=basket.delivery_total,
        grand_total=total_amount + basket.delivery_total,
        currency=basket.currency,
        delivery_period_min=basket.delivery_period_min,
        delivery_period_max=basket.delivery_period_max,
        has_unavailable_items=has_unavailable_items,
        created_at=basket.created_at,
        updated_at=basket.updated_at,
    )


async def _ensure_basket(db: AsyncSession, user_id: int):
    basket = await get_basket_by_user_id(db, user_id)
    if basket is None:
        basket = Basket(**BasketCreate(user_id=user_id).model_dump())
        db.add(basket)
        await db.commit()
        basket = await get_basket_by_user_id(db, user_id)
        if basket is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to create basket")

    return basket


async def _get_variant_for_update(db: AsyncSession, variant_id: int) -> Variant | None:
    stmt = select(Variant).where(Variant.id == variant_id).with_for_update().execution_options(populate_existing=True)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _get_product_for_pricing(db: AsyncSession, product_id: int) -> Product | None:
    stmt = (
        select(Product)
        .options(
            selectinload(Product.products_by_category).selectinload(ProductByCategory.category),
        )
        .where(Product.id == product_id)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _get_serialized_basket(request: Request, db: AsyncSession, user: User) -> BasketRead:
    basket = await _ensure_basket(db, user.id)
    return await _serialize_checkout_basket(
        request,
        db,
        basket,
        user=user,
        stock_policy=await get_stock_visibility_policy(db),
    )


async def _serialize_checkout_basket(request, db, basket, *, user, stock_policy):
    from src.app.services.checkout_promotions import calculate_promotions, mobile_promotions
    from src.app.services.free_delivery import free_delivery_applies

    view = serialize_basket(request, basket, user=user, stock_policy=stock_policy)
    plan = await calculate_promotions(db, basket.items, user=user, address=basket.delivery_address,
                                     currency=basket.currency, enabled=mobile_promotions(request.headers))
    if view.delivery_total and await free_delivery_applies(db, view.total_amount, basket.currency):
        view.delivery_total = Decimal("0.00")
    elif plan.applied:
        view.delivery_total = plan.delivery(view.delivery_total)
    else:
        return view
    view.grand_total = view.total_amount + view.delivery_total
    for entry, gift in zip((e for e in plan.applied if e.gift), plan.gift_snapshots(), strict=True):
        variant = entry.gift.variant
        product = variant.product
        view.items.append(BasketItemRead(id=-entry.id, variant_id=variant.id, quantity=gift.quantity,
            unit_price=0, original_unit_price=variant.price, discount_percent=100, line_total=0,
            available_quantity=gift.quantity, is_available=True,
            product=BasketProductSummaryRead(id=product.id, sku=product.sku, name=gift.product_name,
                in_stock=True, image_url=_product_image_url(request, product)),
            variant=BasketVariantSummaryRead(id=variant.id, sku=variant.sku, name=variant.name,
                stock=gift.quantity, price=0, original_price=variant.price, discount_percent=100,
                image_url=_variant_image_url(request, variant, product=product)),
            created_at=basket.created_at, updated_at=basket.updated_at))
        view.items_count += 1
        view.total_quantity += gift.quantity
    return view


async def get_basket_checkout_options_for_user(db: AsyncSession, *, user: User, limit: int = 20) -> OrderDraftCheckoutOptionsRead:
    basket = await _ensure_basket(db, user.id)
    addresses = await get_delivery_addresses(db, user_id=user.id, limit=limit)
    if basket.delivery_address is not None and not any(address.id == basket.delivery_address.id for address in addresses): addresses.insert(0, basket.delivery_address)

    return OrderDraftCheckoutOptionsRead(
        addresses=[DeliveryAddressRead.model_validate(address) for address in addresses],
        recipients=await get_checkout_recipients(db, user=user, selected=basket.recipient, limit=limit),
    )


async def _get_or_create_delivery_address(db: AsyncSession, *, data: DeliveryAddressCreate):
    address = await get_delivery_address_by_fields(
        db,
        user_id=data.user_id,
        mode=data.mode,
        provider=data.provider,
        country_code=data.country_code,
        full_address=data.full_address,
        details=data.details,
        city=data.city,
        postal_code=data.postal_code,
        provider_reference=data.provider_reference,
    )
    if address is not None: return address
    return await create_delivery_address(db, data, commit=False)


async def update_basket_checkout_for_user(request: Request, db: AsyncSession, *, user: User, payload) -> BasketRead:
    from src.app.services.checkout_promotions import calculate_promotions, mobile_promotions

    basket = await _ensure_basket(db, user.id)

    if payload.delivery_address_id is not None and payload.new_delivery_address is not None: raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose an existing address or create a new one")

    update_data: dict[str, Decimal | int | str | None] = {}

    if "recipient_id" in payload.model_fields_set or payload.new_recipient is not None:
        update_data["recipient_id"] = await resolve_checkout_recipient_selection(db, user=user, payload=payload)

    address_for_quote = None
    if payload.delivery_address_id is not None:
        address = await get_delivery_address_by_id(db, payload.delivery_address_id)
        if address is None or address.user_id != user.id: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery address not found")
        update_data["delivery_address_id"] = address.id
        address_for_quote = address

    if payload.new_delivery_address is not None:
        address = await _get_or_create_delivery_address(db, data=_build_new_delivery_address_data(
            SimpleNamespace(user_id=user.id, delivery_address=basket.delivery_address),
            payload.new_delivery_address,
        ))
        update_data["delivery_address_id"] = address.id
        address_for_quote = address
        if str(address.provider).upper() != "CDEK" and payload.new_delivery_address.delivery_calculation is not None:
            update_data["delivery_total"] = payload.new_delivery_address.delivery_calculation.delivery_sum
            update_data["currency"] = payload.new_delivery_address.delivery_calculation.currency
            update_data["delivery_period_min"] = payload.new_delivery_address.delivery_calculation.period_min
            update_data["delivery_period_max"] = payload.new_delivery_address.delivery_calculation.period_max

    if (
        address_for_quote is not None
        and str(address_for_quote.provider).upper() == "CDEK"
    ):
        plan = await calculate_promotions(db, basket.items, address=address_for_quote, user=user,
            currency=basket.currency, enabled=mobile_promotions(request.headers))
        authoritative_quote = await calculate_authoritative_cdek_quote(
            db,
            address=address_for_quote,
            items=plan.shipping_items(basket.items),
        )
        update_data["delivery_total"] = Decimal(str(authoritative_quote["delivery_sum"]))
        update_data["currency"] = str(authoritative_quote["currency"])
        update_data["delivery_period_min"] = int(authoritative_quote["period_min"])
        update_data["delivery_period_max"] = int(authoritative_quote["period_max"])

    await update_basket(db, basket, BasketUpdate(**update_data))
    updated_basket = await get_basket_by_id(db, basket.id)
    if updated_basket is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load basket")
    return await _serialize_checkout_basket(
        request,
        db,
        updated_basket,
        user=user,
        stock_policy=await get_stock_visibility_policy(db),
    )


async def _get_or_create_locked_basket(db: AsyncSession, user_id: int) -> Basket:
    stmt = select(Basket).where(Basket.user_id == user_id).with_for_update()
    basket = (await db.execute(stmt)).scalar_one_or_none()
    if basket is not None: return basket
    basket = Basket(user_id=user_id)
    db.add(basket)
    await db.flush()
    return basket


async def _lock_basket_items(db: AsyncSession, basket_id: int) -> None:
    stmt = select(BasketItem.id).where(BasketItem.basket_id == basket_id).with_for_update()
    await db.execute(stmt)


async def _get_locked_variants(db: AsyncSession, variant_ids: set[int]) -> dict[int, Variant]:
    if not variant_ids: return {}

    stmt = select(Variant).where(Variant.id.in_(variant_ids)).with_for_update()
    variants = list((await db.execute(stmt)).scalars().all())
    return {variant.id: variant for variant in variants}


async def add_variant_to_basket_for_user(db: AsyncSession, *, user_id: int, variant_id: int, quantity: int = 1, commit: bool = True) -> BasketItem:
    if quantity <= 0 or quantity > 100: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Quantity is invalid")

    basket = await _get_or_create_locked_basket(db, user_id)
    variant = await _get_variant_for_update(db, variant_id)
    if variant is None or variant.archived: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found")
    product = await _get_product_for_pricing(db, variant.product_id)
    if product is None or getattr(product, "is_visible_in_app", True) is False:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found")
    stock_policy = await get_stock_visibility_policy(db)

    existing_item = await get_basket_item_by_basket_and_variant(db, basket.id, variant.id, user_id=user_id)
    next_quantity = quantity if existing_item is None else existing_item.quantity + quantity
    if next_quantity > stock_policy.visible_stock(variant.stock, product):
        raise _basket_conflict("Requested quantity exceeds available stock")

    basket_item = await create_basket_item(
        db,
        basket_id=basket.id,
        user_id=user_id,
        product_id=variant.product_id,
        variant_id=variant.id,
        quantity=quantity,
        price=catalog_unit_price(variant.price, product),
        commit=False,
    )
    await record_cart_add(db, user_id=user_id, product_id=variant.product_id, quantity=quantity, commit=False)
    if commit: await db.commit()
    return basket_item


async def restore_order_draft_to_basket(request: Request, db: AsyncSession, *, user: User, draft_id: int) -> BasketRead:
    user_id = user.id
    draft = await get_order_draft_by_id(db, draft_id, user_id=user_id)
    if draft is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order draft not found")
    if not draft.items: raise _basket_conflict("Order draft is empty")

    basket = await _get_or_create_locked_basket(db, user_id)
    await _lock_basket_items(db, basket.id)

    variants_by_id = await _get_locked_variants(db, {item.variant_id for item in draft.items})
    product_rows = list(
        (
            await db.execute(
                select(Product)
                .options(
                    selectinload(Product.products_by_category).selectinload(ProductByCategory.category),
                )
                .where(Product.id.in_({item.product_id for item in draft.items}))
            )
        ).scalars().all()
    )
    products_by_id = {product.id: product for product in product_rows}
    stock_policy = await get_stock_visibility_policy(db)
    restored_items: list[BasketItem] = []

    for draft_item in draft.items:
        variant = variants_by_id.get(draft_item.variant_id)
        if variant is None: raise _basket_conflict("Order draft contains unavailable items")
        visible_stock = stock_policy.visible_stock(
            variant.stock,
            products_by_id.get(draft_item.product_id),
        )
        if variant.archived or visible_stock <= 0 or draft_item.quantity > visible_stock:
            raise _basket_conflict("Order draft contains unavailable items")

        restored_items.append(BasketItem(
            basket_id=basket.id,
            user_id=user_id,
            product_id=variant.product_id,
            variant_id=variant.id,
            quantity=draft_item.quantity,
            price=catalog_unit_price(variant.price, products_by_id.get(draft_item.product_id)),
        ))

    await db.execute(delete(BasketItem).where(BasketItem.basket_id == basket.id))
    db.add_all(restored_items)
    await db.flush()
    await db.commit()
    restored_basket = await get_basket_by_id(db, basket.id)
    if restored_basket is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load restored basket")
    return await _serialize_checkout_basket(
        request,
        db,
        restored_basket,
        user=user,
        stock_policy=stock_policy,
    )
