import secrets

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette import status

from config import ufa_now
from src.app.modules.guest.schemas import (
    GuestBasketItemPayload,
    GuestBasketQuoteRead,
    GuestCdekDeliveryQuotePayload,
    GuestDeliveryAddressPayload,
    GuestOrderPayload,
)
from src.app.services.basket import _product_image_url, _variant_image_url
from src.app.services.catalog_access import purchase_category_scope
from src.app.services.platform_availability import is_ios_request
from src.app.services.catalog_merchandising import (
    catalog_unit_price,
    product_catalog_discount_percent,
)
from src.app.services.delivery_quotes import calculate_authoritative_cdek_quote
from src.app.services.free_delivery import free_delivery_applies
from src.app.services.orders.creation import (
    _build_checkout_snapshot,
    _build_selected_delivery_payload,
    _delivery_string,
    _generate_order_code,
)
from src.app.services.orders.automatic_checkout import commit_created_order
from src.app.services.orders.creation.quote import verify_checkout_total
from src.app.services.orders.crm import ensure_order_has_amocrm_lead
from src.integrations.moysklad.amgroup import uses_amgroup
from src.app.services.orders.fulfillment_payloads import normalize_address_for_cf
from src.app.services.recommendations import record_purchase
from src.app.services.security import hash_password
from src.app.services.stock_visibility import (
    StockVisibilityPolicy,
    get_stock_visibility_policy,
)
from src.database.crud import create_delivery_address, create_delivery_recipient, create_order, get_order_by_id
from src.database.crud import get_delivery_recipient_by_fields
from src.database.crud.auth.user import create_user, get_user_by_phone_number
from src.database.models import OrderItem, Product, ProductByCategory, User, Variant
from src.database.schemas import (
    BasketItemRead,
    BasketProductSummaryRead,
    BasketVariantSummaryRead,
    DeliveryAddressCreate,
    DeliveryRecipientCreate,
    OrderCreate,
    UserCreate,
)
from src.integrations.amocrm import get_amocrm_client
from src.integrations.delivery.cdek import CDEKCalculatedDelivery
from src.integrations.moysklad.order_sync import sync_order_to_moysklad_safe
from src.normalize import normalize_phone

amocrm_client = get_amocrm_client()


def _normalize_guest_items(items: list[GuestBasketItemPayload]) -> dict[int, int]:
    normalized: dict[int, int] = {}
    for item in items: normalized[item.variant_id] = normalized.get(item.variant_id, 0) + item.quantity
    if any(quantity > 100 for quantity in normalized.values()): raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Quantity is invalid")
    return normalized


async def _load_guest_variants(session: AsyncSession, items_by_variant_id: dict[int, int], *, lock: bool = False, client_platform: str | None = None) -> dict[int, Variant]:
    if not items_by_variant_id: return {}
    stmt = (
        select(Variant)
        .options(
            selectinload(Variant.product)
            .selectinload(Product.products_by_category)
            .selectinload(ProductByCategory.category),
        )
        .where(
            Variant.id.in_(items_by_variant_id.keys()),
            Variant.product.has(Product.is_visible_in_app.is_(True)),
            Variant.product.has(Product.archived.is_(False)),
        )
    )
    scope = purchase_category_scope(None, client_platform=client_platform)
    if scope is not None:
        stmt = stmt.where(Variant.product.has(Product.products_by_category.any(ProductByCategory.category_id.in_(scope))))
    if lock: stmt = stmt.with_for_update()
    variants = list((await session.execute(stmt)).scalars().all())
    return {variant.id: variant for variant in variants}


def _validate_guest_variants(
    items_by_variant_id: dict[int, int],
    variants_by_id: dict[int, Variant],
    stock_policy: StockVisibilityPolicy,
) -> None:
    if len(variants_by_id) != len(items_by_variant_id): raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Variant not found")
    for variant_id, quantity in items_by_variant_id.items():
        variant = variants_by_id[variant_id]
        visible_stock = stock_policy.visible_stock(variant.stock, variant.product)
        if variant.archived or variant.product.archived or visible_stock <= 0 or variant.price <= 0: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Basket contains unavailable items")
        if quantity > visible_stock: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Requested quantity exceeds available stock")


def _guest_basket_item_read(
    request: Request,
    *,
    variant: Variant,
    quantity: int,
    now: datetime,
    stock_policy: StockVisibilityPolicy,
) -> BasketItemRead:
    product = variant.product
    if product is None: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Basket contains unavailable items")
    discount_percent = product_catalog_discount_percent(product)
    unit_price = catalog_unit_price(variant.price, product)
    line_total = unit_price * quantity
    visible_stock = stock_policy.visible_stock(variant.stock, product)
    return BasketItemRead(id=variant.id, variant_id=variant.id, quantity=quantity, unit_price=unit_price, original_unit_price=variant.price, discount_percent=discount_percent, line_total=line_total, available_quantity=visible_stock, is_available=visible_stock > 0 and quantity <= visible_stock, product=BasketProductSummaryRead(
        id=product.id,
        sku=product.sku,
        name=product.name,
        in_stock=product.in_stock,
        image_url=_product_image_url(request, product),
    ), variant=BasketVariantSummaryRead(
        id=variant.id,
        sku=variant.sku,
        name=variant.name,
        stock=visible_stock,
        price=unit_price,
        original_price=variant.price,
        discount_percent=discount_percent,
        image_url=_variant_image_url(request, variant, product=product),
    ), created_at=now, updated_at=now)


async def quote_guest_basket(session: AsyncSession, request: Request, payload: list[GuestBasketItemPayload]) -> GuestBasketQuoteRead:
    now = ufa_now()
    items_by_variant_id = _normalize_guest_items(payload)
    variants_by_id = await _load_guest_variants(session, items_by_variant_id,
                                              client_platform="ios" if is_ios_request(request.headers) else None)
    stock_policy = await get_stock_visibility_policy(session)
    _validate_guest_variants(items_by_variant_id, variants_by_id, stock_policy)

    items: list[BasketItemRead] = []
    total_quantity = 0
    total_amount = Decimal("0.00")
    for variant_id in sorted(items_by_variant_id.keys()):
        quantity = items_by_variant_id[variant_id]
        variant = variants_by_id[variant_id]
        item = _guest_basket_item_read(
            request,
            variant=variant,
            quantity=quantity,
            now=now,
            stock_policy=stock_policy,
        )
        items.append(item)
        total_quantity += quantity
        total_amount += item.line_total

    return GuestBasketQuoteRead(
        id=-1,
        user_id=0,
        items=items,
        delivery_address_id=None,
        recipient_id=None,
        delivery_address=None,
        recipient=None,
        items_count=len(items),
        total_quantity=total_quantity,
        total_amount=total_amount,
        free_delivery_eligible=await free_delivery_applies(session, total_amount, "RUB"),
        delivery_total=Decimal("0.00"),
        grand_total=total_amount,
        currency="RUB",
        delivery_period_min=None,
        delivery_period_max=None,
        has_unavailable_items=False,
        created_at=now,
        updated_at=now,
    )


async def quote_guest_cdek_delivery(
    session: AsyncSession, request: Request, payload: GuestCdekDeliveryQuotePayload,
) -> CDEKCalculatedDelivery:
    items_by_variant_id = _normalize_guest_items(payload.items)
    variants_by_id = await _load_guest_variants(
        session, items_by_variant_id, client_platform="ios" if is_ios_request(request.headers) else None,
    )
    _validate_guest_variants(items_by_variant_id, variants_by_id, await get_stock_visibility_policy(session))
    result = await calculate_authoritative_cdek_quote(
        session,
        address={
            "provider": "CDEK",
            "mode": payload.mode,
            "country_code": payload.country_code,
            "postal_code": payload.postal_code,
            "full_address": payload.address,
            "city": payload.city,
            "latitude": payload.latitude,
            "longitude": payload.longitude,
            "provider_reference": payload.delivery_point_code,
        },
        items=[
            {"variant_id": variant_id, "quantity": quantity}
            for variant_id, quantity in items_by_variant_id.items()
        ],
    )
    return CDEKCalculatedDelivery.model_validate(result)


def generate_guest_password() -> str: return secrets.token_urlsafe(12)


def _delivery_address_create(user_id: int, payload: GuestDeliveryAddressPayload) -> DeliveryAddressCreate:
    return DeliveryAddressCreate(
        user_id=user_id,
        mode=payload.mode,
        provider=payload.provider,
        country_code=payload.country_code,
        name=payload.name,
        full_address=payload.full_address,
        details=payload.details,
        city=payload.city,
        postal_code=payload.postal_code,
        latitude=payload.latitude,
        longitude=payload.longitude,
        provider_reference=payload.provider_reference,
    )


async def create_guest_order(session: AsyncSession, request: Request, payload: GuestOrderPayload) -> tuple[User, Any]:
    normalized_phone = normalize_phone(payload.recipient.phone)
    normalized_email = str(payload.recipient.email).strip().lower()
    recovery_email = str(payload.buyer_email).strip().lower()
    from src.database.crud.auth.user import get_user_by_email
    if await get_user_by_email(session, recovery_email) is not None:
        raise HTTPException(409, detail={"code": "email_exists", "message": "Этот email уже используется. Войдите или восстановите пароль."})
    if not normalized_phone:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Phone must be in format +79991234567")
    existing_user = await get_user_by_phone_number(session, normalized_phone)
    if existing_user is not None and existing_user.is_active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "phone_exists", "message": "User with this phone already exists"})

    items_by_variant_id = _normalize_guest_items(payload.items)
    variants_by_id = await _load_guest_variants(session, items_by_variant_id, lock=True,
                                              client_platform="ios" if is_ios_request(request.headers) else None)
    stock_policy = await get_stock_visibility_policy(session)
    _validate_guest_variants(items_by_variant_id, variants_by_id, stock_policy)

    user = await create_user(session, UserCreate(
        email=recovery_email,
        name=payload.recipient.name,
        surname=payload.recipient.surname,
        phone_number=normalized_phone,
        password_hash=hash_password(generate_guest_password()),
        is_verified=False,
    ), commit=False)

    delivery_address = await create_delivery_address(session, _delivery_address_create(user.id, payload.delivery_address), commit=False)
    recipient_data = DeliveryRecipientCreate(user_id=user.id, name=payload.recipient.name, surname=payload.recipient.surname, phone=payload.recipient.phone, email=normalized_email)
    recipient = await get_delivery_recipient_by_fields(session, user_id=recipient_data.user_id, name=recipient_data.name, surname=recipient_data.surname, phone=recipient_data.phone, email=recipient_data.email)
    if recipient is None: recipient = await create_delivery_recipient(session, recipient_data, commit=False)

    basket_subtotal = Decimal("0.00")
    total_quantity = 0
    checkout_items = []
    order_items: list[OrderItem] = []

    for variant_id in sorted(items_by_variant_id.keys()):
        quantity = items_by_variant_id[variant_id]
        variant = variants_by_id[variant_id]
        product: Product | None = variant.product
        if product is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Basket contains unavailable items")
        unit_price = catalog_unit_price(variant.price, product)
        line_total = unit_price * quantity
        basket_subtotal += line_total
        total_quantity += quantity
        checkout_items.append(
            SimpleNamespace(
                product_id=product.id,
                variant_id=variant.id,
                product_name=product.name,
                product_sku=product.sku,
                variant_name=variant.name,
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
        )

    client_calculation = payload.delivery_address.delivery_calculation
    authoritative_quote = None
    if str(delivery_address.provider).upper() == "CDEK":
        authoritative_quote = await calculate_authoritative_cdek_quote(
            session,
            address=delivery_address,
            items=[
                SimpleNamespace(variant_id=variant_id, quantity=quantity)
                for variant_id, quantity in items_by_variant_id.items()
            ],
        )
        delivery_total = Decimal(str(authoritative_quote["delivery_sum"]))
        delivery_currency = str(authoritative_quote["currency"])
        delivery_period_min = int(authoritative_quote["period_min"])
        delivery_period_max = int(authoritative_quote["period_max"])
    elif client_calculation is not None:
        delivery_total = client_calculation.delivery_sum
        delivery_currency = client_calculation.currency
        delivery_period_min = client_calculation.period_min
        delivery_period_max = client_calculation.period_max
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Для выбранного способа доставки не хватает расчёта стоимости.",
        )

    carrier_delivery = delivery_total
    free_delivery = bool(carrier_delivery) and await free_delivery_applies(session, basket_subtotal, delivery_currency)
    expected_total = payload.expected_total_kopecks
    if free_delivery:
        delivery_total = Decimal("0.00")
        # Older guest clients show the carrier tariff. Honor only that exact quote with the fee removed.
        if expected_total == (basket_subtotal + carrier_delivery) * 100:
            expected_total = int(basket_subtotal * 100)
    verify_checkout_total(basket_subtotal + delivery_total, expected_total)
    checkout_source = SimpleNamespace(
        delivery_address=delivery_address,
        delivery_address_id=delivery_address.id,
        recipient=recipient,
        recipient_id=recipient.id,
        items=checkout_items,
        basket_subtotal=basket_subtotal,
        delivery_total=delivery_total,
        grand_total=basket_subtotal + delivery_total,
        currency=delivery_currency,
        delivery_period_min=delivery_period_min,
        delivery_period_max=delivery_period_max,
        comment=None,
    )
    selected_delivery_service, selected_delivery_payload = await _build_selected_delivery_payload(checkout_source, cdek_quote=authoritative_quote)
    checkout_snapshot = _build_checkout_snapshot(
        checkout_source,
        payment_method=payload.payment_method,
        selected_delivery_service=selected_delivery_service,
        selected_delivery_payload=selected_delivery_payload,
        resolved_benefits=None,
        catalog_sources={vid: (v.price, v.product) for vid, v in variants_by_id.items()},
        client_platform="ios" if is_ios_request(request.headers) else request.headers.get("X-App-Platform"),
        automatic_checkout=payload.automatic_checkout,
    )
    if free_delivery:
        checkout_snapshot["checkout_promotions"] = {"carrier_delivery_rubles": str(carrier_delivery), "applications": []}
    delivery_string = _delivery_string(selected_delivery_service, normalize_address_for_cf(selected_delivery_payload.get("address")))
    order_code = await _generate_order_code(session)
    order = await create_order(
        session,
        OrderCreate(
            draft_id=None,
            user_id=user.id,
            delivery_address_id=delivery_address.id,
            recipient_id=recipient.id,
            order_code=order_code,
            status=amocrm_client.STATUS_WORDS.get(amocrm_client.STATUS_IDS["main"], "Создан"),
            items_count=len(checkout_items),
            total_quantity=total_quantity,
            basket_subtotal=basket_subtotal,
            delivery_total=checkout_source.delivery_total,
            grand_total=checkout_source.grand_total,
            currency=checkout_source.currency,
            delivery_period_min=checkout_source.delivery_period_min,
            delivery_period_max=checkout_source.delivery_period_max,
            comment=None,
            delivery_string=delivery_string,
            selected_delivery_service=selected_delivery_service,
            selected_delivery_payload=selected_delivery_payload,
            checkout_snapshot=checkout_snapshot,
            payment_method=payload.payment_method,
            payment_provider=None,
            payment_status="draft",
            payment_invoice_id=None,
            payment_paid_at=None,
            payment_error=None,
            amocrm_lead_id=None,
            delivery_created_at=None,
            delivery_provider_ref=None,
            yandex_request_id=None,
            is_active=True,
            is_paid=False,
            is_canceled=False,
            is_shipped=False,
        ),
        commit=False,
    )

    for variant_id in sorted(items_by_variant_id.keys()):
        quantity = items_by_variant_id[variant_id]
        variant = variants_by_id[variant_id]
        product = variant.product
        if product is None: continue
        unit_price = catalog_unit_price(variant.price, product)
        line_total = unit_price * quantity
        order_items.append(OrderItem(
            user_id=user.id,
            order_id=order.id,
            product_id=product.id,
            variant_id=variant.id,
            product_name=product.name,
            product_sku=product.sku,
            variant_name=variant.name,
            variant_sku=variant.sku,
            quantity=quantity,
            unit_price=unit_price,
            line_total=line_total,
        ))
    session.add_all(order_items)
    await session.flush()
    from src.app.services.orders.stock_reservations import reserve_order_stock
    await reserve_order_stock(session, order)
    for order_item in order_items: await record_purchase(session, user_id=user.id, product_id=order_item.product_id, quantity=order_item.quantity, commit=False)
    if not payload.automatic_checkout and not uses_amgroup(order):
        await ensure_order_has_amocrm_lead(session, order, user=user)
    if request is not None:
        request.state.sbp_retry_supported = payload.sbp_retry_supported
    await commit_created_order(session, order, request if payload.automatic_checkout else None)
    await session.refresh(user)
    created_order = await get_order_by_id(session, order.id, user_id=user.id)
    if created_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load created order")
    if not payload.automatic_checkout:
        await sync_order_to_moysklad_safe(session, order=created_order, user=user)
    return user, created_order
