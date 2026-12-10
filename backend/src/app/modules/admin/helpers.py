import re
from decimal import Decimal

from fastapi import HTTPException, Request
from starlette import status

from config import AMOCRM_BASE_URL
from src.app.modules.admin.schemas import (
    AdminBannerRead,
    AdminBusinessContentRead,
    AdminBusinessContentVersionRead,
    AdminCategoryRead,
    AdminOrderDetail,
    AdminOrderItemRead,
    AdminOrderListItem,
    AdminProductRead,
    AdminProductQuestionRead,
    AdminReviewRead,
    AdminVariantRead,
    CustomerCompact,
)
from src.app.modules.admin.schemas.core.orders import AdminOrderIntegrationLinks
from src.app.modules.products.helpers import review_attachment_path
from src.app.services.stock_visibility import StockVisibilityPolicy
from src.app.services.catalog_merchandising import (
    product_catalog_discount_percent,
    product_is_new,
)
from src.app.services.review_attachments import build_review_attachment_url
from src.app.services.admin.order_pricing import order_pricing_breakdown
from src.app.services.orders import manager_delivery
from src.database.models import Banner, BusinessContentPage, BusinessContentVersion, Order, Product, ProductCategory, ProductQuestion, Review, ReviewModerationEvent
from src.database.models.orders.history import STATUS_LABELS_BY_CODE, get_order_status_code
from src.integrations.amocrm.links import amocrm_record_url
from src.product_media import build_products_media_url


def _admin_actor_name(admin) -> str | None:
    actor = admin.user if admin is not None else None
    if actor is None:
        return None
    full_name = " ".join(part for part in (getattr(actor, "name", None), getattr(actor, "surname", None)) if part).strip()
    return full_name or getattr(actor, "email", None)


def ensure_not_stale(*, actual, expected) -> None:
    if actual != expected:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "stale_record", "message": "Record was changed by another administrator"},
        )


def customer_compact(user) -> CustomerCompact:
    return CustomerCompact(
        id=user.id,
        username=user.username,
        name=user.name,
        surname=user.surname,
        email=user.email,
        phone_number=user.phone_number,
    )


def serialize_admin_order(order: Order) -> AdminOrderListItem:
    handoff = manager_delivery.receipt(order) if manager_delivery.accepted(order) else {}
    status_code = get_order_status_code(order)
    return AdminOrderListItem(
        id=order.id,
        order_code=order.order_code,
        moysklad_customerorder_number=order.moysklad_customerorder_number,
        status=STATUS_LABELS_BY_CODE["canceled"][0] if status_code == "canceled" else order.status,
        status_code=status_code,
        customer=customer_compact(order.user),
        items_count=order.items_count,
        total_quantity=order.total_quantity,
        grand_total=order.grand_total,
        currency=order.currency,
        payment_method=order.payment_method,
        manager_handoff_reason=handoff.get("reason"),
        payment_status=order.payment_status,
        delivery_service=order.selected_delivery_service,
        is_paid=order.is_paid,
        is_canceled=order.is_canceled,
        amocrm_lead_id=order.amocrm_lead_id,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


def _order_integration_links(order: Order) -> AdminOrderIntegrationLinks:
    links = AdminOrderIntegrationLinks(amocrm=amocrm_record_url(AMOCRM_BASE_URL, "leads", order.amocrm_lead_id))
    if order.moysklad_customerorder_id:
        links.moysklad = f"https://online.moysklad.ru/app/#customerorder/edit?id={order.moysklad_customerorder_id}"
    ref = (order.delivery_provider_ref or "").strip()
    if order.selected_delivery_service.strip().upper() == "CDEK" and re.fullmatch(r"[0-9]+", ref):
        links.delivery = f"https://www.cdek.ru/ru/tracking/?order_id={ref}"
    return links


def serialize_admin_order_detail(order: Order) -> AdminOrderDetail:
    base = serialize_admin_order(order).model_dump()
    recipient = order.recipient
    address = order.delivery_address
    benefits = (order.checkout_snapshot or {}).get("benefits") or {}
    return AdminOrderDetail(
        **base,
        basket_subtotal=order.basket_subtotal,
        delivery_total=order.delivery_total,
        pricing_breakdown=order_pricing_breakdown(
            order.checkout_snapshot,
            manager_order_total=order.grand_total if base["manager_handoff_reason"] else None,
        ),
        comment=order.comment,
        delivery_string=order.delivery_string,
        delivery_period_min=order.delivery_period_min,
        delivery_period_max=order.delivery_period_max,
        payment_provider=order.payment_provider,
        payment_invoice_id=order.payment_invoice_id,
        payment_paid_at=order.payment_paid_at,
        payment_error=order.payment_error,
        delivery_created_at=order.delivery_created_at,
        delivery_provider_ref=order.delivery_provider_ref,
        yandex_request_id=order.yandex_request_id,
        moysklad_customerorder_id=str(order.moysklad_customerorder_id) if order.moysklad_customerorder_id else None,
        moysklad_invoiceout_id=str(order.moysklad_invoiceout_id) if order.moysklad_invoiceout_id else None,
        recipient={
            "name": recipient.name,
            "surname": recipient.surname,
            "phone": recipient.phone,
            "email": recipient.email,
        } if recipient else {},
        address={
            "name": address.name,
            "full_address": address.full_address,
            "details": address.details,
            "city": address.city,
            "postal_code": address.postal_code,
            "country_code": address.country_code,
            "provider": address.provider,
        } if address else {},
        items=[AdminOrderItemRead(
            id=item.id,
            product_id=item.product_id,
            variant_id=item.variant_id,
            product_name=item.product_name,
            product_sku=item.product_sku,
            variant_name=item.variant_name,
            variant_sku=item.variant_sku,
            quantity=item.quantity,
            unit_price=item.unit_price,
            line_total=item.line_total,
        ) for item in order.items],
        benefits=benefits if isinstance(benefits, dict) else {},
        integration_links=_order_integration_links(order),
    )


def serialize_admin_product(
    request: Request,
    product: Product,
    *,
    stock_policy: StockVisibilityPolicy | None = None,
) -> AdminProductRead:
    policy = stock_policy or StockVisibilityPolicy()
    return AdminProductRead(
        id=product.id,
        system_id=str(product.system_id),
        sku=product.sku,
        name=product.name,
        description=product.description,
        usage=product.usage,
        expiration=product.expiration,
        in_stock=product.in_stock,
        archived=product.archived,
        is_visible_in_app=product.is_visible_in_app,
        priority=product.priority,
        is_new_manual=product.is_new_manual,
        is_new=product_is_new(product),
        discount_percent=product.discount_percent,
        effective_discount_percent=product_catalog_discount_percent(product),
        stock_reduction_override=product.stock_reduction_override,
        effective_stock_reduction=policy.reduction_for(product),
        image_url=build_products_media_url(str(request.base_url), product.image_path),
        category_ids=sorted(link.category_id for link in product.products_by_category),
        variants=[AdminVariantRead(
            id=variant.id,
            system_id=str(variant.system_id),
            sku=variant.sku,
            name=variant.name,
            stock=variant.stock,
            display_stock=policy.visible_stock(variant.stock, product),
            price=variant.price,
            archived=variant.archived,
            image_url=build_products_media_url(str(request.base_url), variant.image_path),
        ) for variant in product.variants],
        created_at=product.created_at,
        updated_at=product.updated_at,
    )


def serialize_admin_review(request: Request, review: Review, *, product_name: str) -> AdminReviewRead:
    if review.rejected_at is not None:
        review_status = "rejected"
    elif review.moderated:
        review_status = "published"
    else:
        review_status = "pending"
    if review.user is not None:
        author_name = " ".join(part for part in (review.user.name, review.user.surname) if part).strip()
        author_email = review.user.email
    else:
        author_name = review.guest_name or "Гость"
        author_email = review.guest_email
    attachment_items = [{
        "id": attachment.id,
        "url": build_review_attachment_url(request, review_attachment_path(attachment.review_id, attachment.filename)),
        "mime_type": attachment.mime_type,
        "moderation_status": attachment.moderation_status,
        "created_at": attachment.created_at,
    } for attachment in review.attachments]
    return AdminReviewRead(
        id=review.id,
        product_id=review.product_id,
        product_name=product_name,
        user_id=review.user_id,
        author_name=author_name,
        author_email=author_email,
        hide_sender_name=review.hide_sender_name,
        value=review.value,
        text=review.text,
        answer=review.answer,
        status=review_status,
        attachments=[item["url"] for item in attachment_items if item["moderation_status"] != "rejected"],
        attachment_items=attachment_items,
        spam_score=review.spam_score,
        profanity_flag=review.profanity_flag,
        duplicate_flag=review.duplicate_flag,
        suspicious_ip_flag=review.suspicious_ip_flag,
        moderation_flags=review.moderation_flags or {},
        internal_moderation_comment=review.internal_moderation_comment,
        submitter_ip=review.submitter_ip,
        appeal_status=review.appeal_status,
        moderated_at=review.moderated_at,
        restored_at=review.restored_at,
        customer_notified_at=review.customer_notified_at,
        created_at=review.created_at,
        updated_at=review.updated_at,
    )


def serialize_admin_product_question(
    question: ProductQuestion,
    *,
    product_name: str,
) -> AdminProductQuestionRead:
    if question.rejected_at is not None:
        question_status = "rejected"
    elif question.moderated:
        question_status = "published"
    else:
        question_status = "pending"
    if question.user is not None:
        author_name = " ".join(
            part for part in (question.user.name, question.user.surname) if part
        ).strip() or question.user.email or "Гость"
        author_email = question.user.email
    else:
        author_name = question.guest_name or "Гость"
        author_email = None
    return AdminProductQuestionRead(
        id=question.id,
        product_id=question.product_id,
        product_name=product_name,
        user_id=question.user_id,
        author_name=author_name or "Гость",
        author_email=author_email,
        text=question.text,
        answer=question.answer,
        status=question_status,
        internal_moderation_comment=question.internal_moderation_comment,
        moderated_at=question.moderated_at,
        created_at=question.created_at,
        updated_at=question.updated_at,
    )


def serialize_category(category: ProductCategory) -> AdminCategoryRead:
    return AdminCategoryRead(
        id=category.id,
        name=category.name,
        description=category.description,
        archived=category.archived,
        is_visible_in_app=category.is_visible_in_app,
        app_display_order=category.app_display_order,
        discount_percent=category.discount_percent,
        created_at=category.created_at,
        updated_at=category.updated_at,
    )


def serialize_banner(banner: Banner) -> AdminBannerRead:
    return AdminBannerRead(
        id=banner.id,
        image_path=banner.image_path,
        desktop_image_path=banner.desktop_image_path,
        mobile_image_path=banner.mobile_image_path,
        title=banner.title,
        inner_link=banner.inner_link,
        outer_link=banner.outer_link,
        priority=banner.priority,
        archived=banner.archived,
        status=banner.status,
        starts_at=banner.starts_at,
        ends_at=banner.ends_at,
        audience_json=banner.audience_json or {},
        click_count=banner.click_count,
        impression_count=banner.impression_count,
        created_at=banner.created_at,
        updated_at=banner.updated_at,
    )


def serialize_review_moderation_event(event: ReviewModerationEvent) -> dict:
    metadata = event.metadata_json or {}
    return {
        "id": event.id,
        "action": event.action,
        "actor_name": _admin_actor_name(event.actor) or (
            "Bitrix" if metadata.get("source") == "bitrix" else None
        ),
        "comment": event.comment,
        "before_json": event.before_json,
        "after_json": event.after_json,
        "metadata_json": metadata,
        "created_at": event.created_at,
    }


def serialize_business_content(page: BusinessContentPage) -> AdminBusinessContentRead:
    return AdminBusinessContentRead(
        id=page.id,
        code=page.code,
        title_ru=page.title_ru,
        title_en=page.title_en,
        body_ru=page.body_ru,
        body_en=page.body_en,
        link_url=page.link_url,
        status=page.status,
        metadata_json=page.metadata_json or {},
        version=page.version,
        updated_by_name=_admin_actor_name(page.updated_by),
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


def serialize_business_content_version(version: BusinessContentVersion) -> AdminBusinessContentVersionRead:
    return AdminBusinessContentVersionRead(
        id=version.id,
        version=version.version,
        actor_name=_admin_actor_name(version.actor),
        snapshot_json=version.snapshot_json or {},
        created_at=version.created_at,
    )
