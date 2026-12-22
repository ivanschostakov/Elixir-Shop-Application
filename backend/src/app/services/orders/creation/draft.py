from src.database.models.orders.order import OrderCheckoutRequest
from src.app.services.orders.request_recovery import bind_checkout_request
from decimal import Decimal
from types import SimpleNamespace
from src.app.services.catalog_access import require_catalog_products
from src.app.services.checkout_promotions import calculate_promotions, lock_promotion_use
from src.app.services.free_delivery import free_delivery_applies
from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette import status
from src.app.services.benefits.money import quantize_money
from src.app.services.benefits.redemption import redeem_order_bonus_safe
from src.app.services.discounts import discountable_subtotal_for_lines
from src.app.services.delivery_quotes import calculate_authoritative_cdek_quote
from src.app.services.recommendations import record_purchase
from src.app.services.stock_visibility import get_stock_visibility_policy
from src.database.crud import create_order, delete_order_draft, get_order_by_draft_id, get_order_by_id, get_order_draft_by_id
from src.database.models import Order, User, Variant
from src.integrations.moysklad.order_sync import sync_order_to_moysklad_safe
from src.app.services.orders.common import _delivery_string, validate_checkout_recipient
from src.app.services.orders.recipients import is_profile_recipient
from src.app.services.orders.automatic_checkout import commit_created_order
from src.app.services.orders.manual_review import flag_identity
from src.app.services.orders.creation.quote import verify_checkout_total
from src.app.services.orders.crm import ensure_order_has_amocrm_lead
from src.integrations.moysklad.amgroup import uses_amgroup
from src.app.services.orders.fulfillment_payloads import normalize_address_for_cf
from src.app.services.orders.settlement_payment import serialized_settlement_checkout
from .helpers import _clear_order_draft_references, _generate_order_code, _get_or_create_self_recipient
from .delivery import _build_selected_delivery_payload
from .snapshots import _build_checkout_snapshot
from .benefits import _persist_order_benefit_applications, resolve_or_review_identity
from .payloads import _build_order_create_data, _build_order_item_from_draft_item


@serialized_settlement_checkout
async def create_order_from_draft_for_user(session: AsyncSession, *, user: User, draft_id: int, payment_method: str, checkout_request: Request | None = None, expected_total_kopecks: int | None = None, entered_code: str | None = None, use_bonus_rubles: bool = False, bonus_rubles_to_use: Decimal | None = None, reward_mode: str | None = None, client_platform: str | None = None, mobile_welcome: bool = False, recovery_key: OrderCheckoutRequest | None = None, pending_identity_error=None) -> Order:
    user_id = int(user.__dict__.get("id") or user.id)
    draft = await get_order_draft_by_id(session, draft_id, user_id=user_id, lock=True)
    if draft is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order draft not found")
    await require_catalog_products(session, (item.product_id for item in draft.items),
                                   user_id=user_id, client_platform=client_platform)

    existing_order = await get_order_by_draft_id(session, draft.id, user_id=user_id)
    if existing_order is not None:
        if recovery_key is not None:
            raise HTTPException(409, "Draft already has an order with different checkout terms")
        await _clear_order_draft_references(session, draft_id=draft.id)
        await delete_order_draft(session, draft, commit=False)
        await session.commit()

        refreshed_order = await get_order_by_id(session, existing_order.id, user_id=user_id)
        if refreshed_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load existing order")
        return refreshed_order

    if draft.recipient is None or is_profile_recipient(draft.recipient, user):
        recipient = await _get_or_create_self_recipient(session, user=user)
        draft.recipient_id = recipient.id
        draft.recipient = recipient
        await session.flush()

    if draft.delivery_address is None: raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Delivery address is required")
    if not draft.items: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order draft is empty")
    validate_checkout_recipient(draft.recipient)
    from src.database.models import Product, ProductByCategory
    current_variants = list((await session.execute(select(Variant).options(selectinload(Variant.product).selectinload(Product.products_by_category).selectinload(ProductByCategory.category)).where(Variant.id.in_([item.variant_id for item in draft.items])).order_by(Variant.id).with_for_update().execution_options(populate_existing=True))).scalars().all())
    variants_by_id = {variant.id: variant for variant in current_variants}
    from src.app.services.catalog_merchandising import catalog_unit_price
    changed_price = False
    stock_policy = await get_stock_visibility_policy(session)
    for item in draft.items:
        variant = variants_by_id.get(item.variant_id)
        if variant is None: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order draft contains unavailable items")
        visible_stock = stock_policy.visible_stock(variant.stock, variant.product)
        if variant.archived or variant.product.archived or variant.price <= 0 or visible_stock <= 0 or item.quantity > visible_stock: raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order draft contains unavailable items")
        current_price = catalog_unit_price(variant.price, variant.product)
        if item.unit_price != current_price:
            item.unit_price = current_price
            item.line_total = current_price * item.quantity
            changed_price = True

    if changed_price:
        draft.basket_subtotal = sum((item.line_total for item in draft.items), Decimal("0.00"))
        draft.grand_total = draft.basket_subtotal + draft.delivery_total
        await session.commit()
        raise HTTPException(409, {"code": "draft_repriced", "message": "Цена товаров изменилась. Проверьте новый итог и подтвердите заказ ещё раз."})

    authoritative_quote = None
    promotion = await calculate_promotions(session, draft.items, address=draft.delivery_address, user=user,
        currency=draft.currency, enabled=client_platform in {"ios", "android"})
    if str(draft.delivery_address.provider).upper() == "CDEK":
        authoritative_quote = await calculate_authoritative_cdek_quote(session, address=draft.delivery_address, items=promotion.shipping_items(draft.items))
        draft.delivery_total = Decimal(str(authoritative_quote["delivery_sum"]))
        draft.currency = str(authoritative_quote["currency"])
        draft.delivery_period_min = int(authoritative_quote["period_min"])
        draft.delivery_period_max = int(authoritative_quote["period_max"])
        draft.grand_total = draft.basket_subtotal + draft.delivery_total
        await session.flush()

    carrier_delivery = draft.delivery_total
    free_delivery = bool(carrier_delivery) and await free_delivery_applies(session, draft.basket_subtotal, draft.currency)
    delivery_total = Decimal("0.00") if free_delivery else promotion.delivery(carrier_delivery) if promotion.applied else carrier_delivery
    checkout_source = SimpleNamespace(recipient=draft.recipient, delivery_address=draft.delivery_address, delivery_total=delivery_total,
        items=[*draft.items, *promotion.gift_snapshots()], basket_subtotal=draft.basket_subtotal, currency=draft.currency, comment=draft.comment)
    selected_delivery_service, selected_delivery_payload = await _build_selected_delivery_payload(checkout_source, cdek_quote=authoritative_quote)
    discountable_subtotal = await discountable_subtotal_for_lines(session, ((item.product_id, item.line_total) for item in draft.items),)
    resolved_benefits, identity_error = await resolve_or_review_identity(
        session,
        pending_identity_error=pending_identity_error,
        user=user,
        subtotal=draft.basket_subtotal,
        discountable_subtotal=discountable_subtotal,
        delivery_total=delivery_total,
        currency=draft.currency,
        entered_code=entered_code,
        quote_items=[
            {
                "variant_system_id": str(variants_by_id[item.variant_id].system_id),
                "product_system_id": str(variants_by_id[item.variant_id].product.system_id),
                "sku": variants_by_id[item.variant_id].sku or variants_by_id[item.variant_id].product.sku,
                "quantity": item.quantity,
            }
            for item in draft.items
        ],
        use_bonus_rubles=use_bonus_rubles, bonus_rubles_to_use=bonus_rubles_to_use,
        reward_mode=reward_mode,
        mobile_welcome=mobile_welcome,
        promotion_plan=promotion,
    )
    if promotion.applied and identity_error:
        raise HTTPException(409, "Для оформления заказа по акции нужно сверить карточку покупателя. Обратитесь в поддержку.")
    grand_total = draft.basket_subtotal + delivery_total
    if identity_error is None:
        grand_total = (quantize_money(resolved_benefits["cash_total"]) if resolved_benefits.get("cash_total") is not None else (quantize_money(resolved_benefits["total_after_discounts"]) or Decimal("0.00")) + delivery_total)
        verify_checkout_total(grand_total, expected_total_kopecks)
    from src.app.services.discounts import get_non_discountable_product_ids
    resolved_benefits["discount_excluded_product_ids"] = sorted(await get_non_discountable_product_ids(session, [item.product_id for item in draft.items]))
    checkout_snapshot = _build_checkout_snapshot(checkout_source, client_platform=client_platform, payment_method=payment_method, selected_delivery_service=selected_delivery_service, selected_delivery_payload=selected_delivery_payload, resolved_benefits=None if identity_error else resolved_benefits, linked_buyer_id=user.moysklad_counterparty_id, catalog_sources=promotion.catalog_sources({vid: (v.price, v.product) for vid, v in variants_by_id.items()}),
                                             automatic_checkout=checkout_request is not None)
    if promotion.applied:
        await lock_promotion_use(session, promotion, draft.items, address=draft.delivery_address, user=user,
                                 currency=draft.currency, carrier_delivery=carrier_delivery)
    if promotion.applied or free_delivery:
        checkout_snapshot["checkout_promotions"] = promotion.snapshot(carrier_delivery)
    delivery_string = _delivery_string(selected_delivery_service, normalize_address_for_cf(selected_delivery_payload.get("address")))

    order_code = await _generate_order_code(session)
    order_create = _build_order_create_data(user_id=user_id, delivery_address_id=draft.delivery_address_id, recipient_id=draft.recipient_id, order_code=order_code, items_count=len(checkout_source.items), total_quantity=sum(item.quantity for item in checkout_source.items), basket_subtotal=draft.basket_subtotal, delivery_total=delivery_total, grand_total=grand_total, currency=draft.currency, delivery_period_min=draft.delivery_period_min, delivery_period_max=draft.delivery_period_max, comment=draft.comment, delivery_string=delivery_string, selected_delivery_service=selected_delivery_service, selected_delivery_payload=selected_delivery_payload, checkout_snapshot=checkout_snapshot, payment_method=payment_method,)
    order = await create_order(session, order_create, commit=False)
    await bind_checkout_request(session, order, recovery_key)
    order_items = [_build_order_item_from_draft_item(user_id=user_id, order_id=order.id, item=item) for item in draft.items]
    order_items.extend(promotion.gift_order_items(user_id=user_id, order_id=order.id))
    promotion.record_use(session, order.id, resolved_benefits, cash_goods=max(Decimal(0), grand_total - delivery_total))
    session.add_all(order_items)
    await session.flush()
    if identity_error:
        await flag_identity(session, order, identity_error, mobile_welcome=mobile_welcome)
    else:
        await _persist_order_benefit_applications(session, order=order, user=user, resolved_benefits=resolved_benefits)
        from src.app.services.orders.stock_reservations import reserve_order_stock
        await reserve_order_stock(session, order)
        for item in draft.items: await record_purchase(session, user_id=user_id, product_id=item.product_id, quantity=item.quantity, commit=False)
        if checkout_request is None and recovery_key is None and not uses_amgroup(order):
            await ensure_order_has_amocrm_lead(session, order, user=user)
    await _clear_order_draft_references(session, draft_id=draft.id)
    await delete_order_draft(session, draft, commit=False)
    await commit_created_order(session, order, None if identity_error else checkout_request)

    created_order = await get_order_by_id(session, order.id, user_id=user_id)
    if created_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load created order")
    if checkout_request is not None or identity_error:
        return created_order
    if recovery_key is not None and not uses_amgroup(created_order):
        # Commit identity before the first irreversible external operation.
        await ensure_order_has_amocrm_lead(session, created_order, user=user)
        await session.commit()
    created_order_id = int(order.__dict__.get("id") or created_order.__dict__.get("id") or created_order.id)
    await redeem_order_bonus_safe(session, order=created_order, user=user)
    created_order = await get_order_by_id(session, created_order_id, user_id=user_id)
    if created_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to reload created order")
    await sync_order_to_moysklad_safe(session, order=created_order, user=user)
    reloaded_order = await get_order_by_id(session, created_order_id, user_id=user_id)
    if reloaded_order is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load created order")
    return reloaded_order
