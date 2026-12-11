from pathlib import Path
from typing import Literal
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from src.app.modules.auth.dependencies import get_current_admin_user, get_optional_current_user
from src.app.services.cache import build_cache_key, get_cache_service
from src.app.services.content_moderation import analyze_review_submission
from src.app.services.promotion_catalog import parse_promotion_search, promotion_product_filter
from src.app.services.rate_limit import enforce_rate_limit
from src.app.services.review_attachments import (
    build_review_attachment_filename,
    remove_review_attachment_file,
    save_review_attachment_file,
    validate_review_attachment,
    validate_review_attachments_count,
    validate_review_attachments_total_size,
)
from src.app.services.stock_visibility import get_stock_visibility_policy
from src.app.services.benefits.loyalty import grant_review_bonus_safe
from src.database import get_db
from src.database.crud import (
    create_product,
    create_product_question,
    create_product_review,
    create_review_attachment,
    delete_product,
    get_product_by_id,
    get_product_question_count,
    get_product_questions,
    get_product_review_stats,
    get_product_reviews,
    get_products,
    get_review_by_id,
    get_similar_products,
    update_product,
)
from src.database.models import AdminIdentity, User
from src.database.search import normalize_search_text
from src.database.schemas import (
    ProductCreate,
    ProductQuestionCreate,
    ProductQuestionListRead,
    ProductQuestionRead,
    ProductUpdate,
    ProductWithVariantsRead,
    ReviewCreate,
    ReviewEligibilityRead,
    ReviewRead,
)
from src.integrations.website_reviews import push_review_to_website_safely

from .helpers import (
    get_user_product_price_discount_context,
    serialize_product_question,
    serialize_product_questions,
    serialize_product_with_variants,
    serialize_products_with_variants,
    serialize_review,
    serialize_reviews,
)
from .access import CatalogScope, get_catalog_scope, require_visible_product

products_router = APIRouter(prefix="/products", tags=["products"])
logger = logging.getLogger(__name__)
PRODUCT_DETAIL_CACHE_TTL_SECONDS = 180
PRODUCT_SIMILAR_CACHE_TTL_SECONDS = 180
PRODUCT_REVIEWS_CACHE_TTL_SECONDS = 90
PRODUCT_LIST_CACHE_TTL_SECONDS = 90


async def _bump_product_cache_namespaces(*, include_categories: bool = False) -> None:
    cache = get_cache_service()
    await cache.bump_namespace("catalog")
    await cache.bump_namespace("product")
    if include_categories:
        await cache.bump_namespace("categories")


async def _bump_review_cache_namespaces() -> None:
    cache = get_cache_service()
    await cache.bump_namespace("reviews")
    await cache.bump_namespace("product")
    await cache.bump_namespace("catalog")


@products_router.get("/{product_id}", response_model=ProductWithVariantsRead, dependencies=[Depends(require_visible_product)])
async def products_get_by_id(request: Request, product_id: int, db: AsyncSession = Depends(get_db), current_user: User | None = Depends(get_optional_current_user)):
    from src.app.services.checkout_promotions import mobile_promotions, product_promotion_description

    show_promotions = mobile_promotions(request.headers)
    cache = get_cache_service()
    base_key = build_cache_key(route="products:detail", params={"product_id": product_id, "base_url": str(request.base_url), "response_version": 2})
    cache_key = await cache.versioned_key("product", base_key)
    if current_user is None and not show_promotions:
        cached_item = await cache.get_json(cache_key, key_prefix="products:detail")
        if cached_item is not None: return ProductWithVariantsRead.model_validate(cached_item)

    product = await get_product_by_id(db, product_id)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    review_stats = await get_product_review_stats(db, product_ids=[product.id])
    discount_context = await get_user_product_price_discount_context(db, current_user)
    stock_policy = await get_stock_visibility_policy(db)
    payload = serialize_product_with_variants(
        request,
        product,
        review_stats_by_product_id=review_stats,
        discount_context=discount_context,
        stock_policy=stock_policy,
    )
    if show_promotions:
        payload.description = await product_promotion_description(db, product, payload.description)
    elif current_user is None:
        await cache.set_json(cache_key, payload.model_dump(mode="json"), ttl_seconds=PRODUCT_DETAIL_CACHE_TTL_SECONDS, key_prefix="products:detail")
    return payload


@products_router.get("/{product_id}/similar", response_model=list[ProductWithVariantsRead], dependencies=[Depends(require_visible_product)])
async def products_get_similar(request: Request, product_id: int, limit: int = Query(default=6, ge=1, le=20), offset: int = Query(default=0, ge=0), db: AsyncSession = Depends(get_db), current_user: User | None = Depends(get_optional_current_user), scope: CatalogScope = Depends(get_catalog_scope)):
    cache = get_cache_service()
    base_key = build_cache_key(route="products:similar", params={
        "response_version": 2,
        "product_id": product_id,
        "scope": scope,
        "limit": limit,
        "offset": offset,
        "base_url": str(request.base_url),
    })
    cache_key = await cache.versioned_key("product", base_key)
    if current_user is None:
        cached_items = await cache.get_json(cache_key, key_prefix="products:similar")
        if cached_items is not None: return [ProductWithVariantsRead.model_validate(item) for item in cached_items]

    product = await get_product_by_id(db, product_id)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    similar_products = await get_similar_products(db, product_id=product_id, offset=offset, limit=limit, allowed_category_ids=scope)
    review_stats = await get_product_review_stats(db, product_ids=[item.id for item in similar_products])
    discount_context = await get_user_product_price_discount_context(db, current_user)
    stock_policy = await get_stock_visibility_policy(db)
    payload = serialize_products_with_variants(
        request,
        similar_products,
        review_stats_by_product_id=review_stats,
        discount_context=discount_context,
        stock_policy=stock_policy,
    )
    if current_user is None: await cache.set_json(cache_key, [item.model_dump(mode="json") for item in payload], ttl_seconds=PRODUCT_SIMILAR_CACHE_TTL_SECONDS, key_prefix="products:similar")
    return payload


@products_router.get("/{product_id}/reviews", response_model=list[ReviewRead], dependencies=[Depends(require_visible_product)])
async def products_get_reviews(request: Request, product_id: int, limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0), db: AsyncSession = Depends(get_db)):
    cache = get_cache_service()
    base_key = build_cache_key(route="products:reviews", params={
        "product_id": product_id,
        "limit": limit,
        "offset": offset,
        "base_url": str(request.base_url),
    })
    cache_key = await cache.versioned_key("reviews", base_key)
    cached_items = await cache.get_json(cache_key, key_prefix="products:reviews")
    if cached_items is not None: return [ReviewRead.model_validate(item) for item in cached_items]

    product = await get_product_by_id(db, product_id)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    reviews = await get_product_reviews(db, product_id=product_id, offset=offset, limit=limit)
    payload = serialize_reviews(request, reviews)
    await cache.set_json(cache_key, [item.model_dump(mode="json") for item in payload], ttl_seconds=PRODUCT_REVIEWS_CACHE_TTL_SECONDS, key_prefix="products:reviews")
    return payload


@products_router.get("/{product_id}/reviews/eligibility", response_model=ReviewEligibilityRead, dependencies=[Depends(require_visible_product)])
async def products_get_review_eligibility(product_id: int, db: AsyncSession = Depends(get_db)):
    product = await get_product_by_id(db, product_id)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    return ReviewEligibilityRead(can_review=True)


@products_router.get("/{product_id}/questions", response_model=ProductQuestionListRead, dependencies=[Depends(require_visible_product)])
async def products_get_questions(
    product_id: int,
    limit: int = Query(default=100, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    product = await get_product_by_id(db, product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    questions = await get_product_questions(
        db,
        product_id=product_id,
        offset=offset,
        limit=limit,
    )
    return ProductQuestionListRead(
        items=serialize_product_questions(questions),
        total=await get_product_question_count(db, product_id=product_id),
    )


@products_router.post(
    "/{product_id}/questions",
    response_model=ProductQuestionRead,
    dependencies=[Depends(require_visible_product)],
    status_code=status.HTTP_201_CREATED,
)
async def products_create_question(
    request: Request,
    product_id: int,
    data: ProductQuestionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_current_user),
):
    await enforce_rate_limit(
        request,
        scope="product-questions:create",
        limit=10,
        window_seconds=3600,
    )
    product = await get_product_by_id(db, product_id)
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    question = await create_product_question(
        db,
        user_id=current_user.id if current_user else None,
        product_id=product_id,
        data=data,
        guest_name="Гость" if current_user is None else None,
    )
    return serialize_product_question(question)


@products_router.post("/{product_id}/reviews", response_model=ReviewRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_visible_product)])
async def products_create_review(request: Request, product_id: int, value: int = Form(..., ge=0, le=5), text: str | None = Form(default=None), guest_name: str | None = Form(default=None, max_length=120), guest_email: str | None = Form(default=None, max_length=320), hide_sender_name: bool = Form(default=False), attachments: list[UploadFile] | None = File(default=None), db: AsyncSession = Depends(get_db), current_user: User | None = Depends(get_optional_current_user)):
    await enforce_rate_limit(request, scope="reviews:create", limit=5, window_seconds=3600)
    product = await get_product_by_id(db, product_id)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")

    data = ReviewCreate(
        value=value,
        text=text.strip() if text else None,
        guest_name=guest_name.strip() if guest_name else ("Гость" if current_user is None else None),
        guest_email=guest_email.strip().lower() if guest_email else None,
        hide_sender_name=hide_sender_name,
    )
    uploaded_attachments = attachments or []
    validate_review_attachments_count(len(uploaded_attachments))

    created_file_paths: list[Path] = []
    total_size_bytes = 0

    try:
        moderation_analysis = await analyze_review_submission(
            db,
            request=request,
            product_id=product_id,
            user_id=current_user.id if current_user else None,
            guest_email=str(data.guest_email) if data.guest_email else None,
            text=data.text,
        )
        review = await create_product_review(db, user_id=current_user.id if current_user else None, product_id=product_id, data=data, commit=False)
        for field, value in moderation_analysis.items():
            setattr(review, field, value)
        for attachment in uploaded_attachments:
            content = await attachment.read()
            mime_type = validate_review_attachment(content, mime_type=attachment.content_type)
            total_size_bytes += len(content)
            validate_review_attachments_total_size(total_size_bytes)

            filename = build_review_attachment_filename(mime_type)
            await create_review_attachment(db, review_id=review.id, filename=filename, mime_type=mime_type, commit=False)
            saved_path = await save_review_attachment_file(review.id, filename=filename, content=content)
            created_file_paths.append(saved_path)

        await db.commit()
        await push_review_to_website_safely(db, review_id=review.id)
        await _bump_review_cache_namespaces()

    except Exception:
        await db.rollback()
        for file_path in created_file_paths: remove_review_attachment_file(file_path)
        raise

    if current_user is not None:
        try:
            await grant_review_bonus_safe(db, review=review, user=current_user)
        except Exception:
            await db.rollback()
            logger.exception("Could not grant review bonus review_id=%s", review.id)

    created_review = await get_review_by_id(db, review_id=review.id)
    if created_review is None: raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to load created review")
    return serialize_review(request, created_review)


@products_router.get("", response_model=list[ProductWithVariantsRead])
async def products_get(
    request: Request,
    q: str | None = Query(default=None, min_length=1, max_length=100),
    promotion_id: str | None = Query(default=None, max_length=100),
    sku: str | None = Query(default=None, min_length=1, max_length=100),
    min_priority: int | None = Query(default=None, ge=0),
    category_id: int | None = Query(default=None, ge=1),
    new_only: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    sort: Literal["newest", "name_asc", "name_desc", "price_asc", "price_desc"] | None = Query(default=None),
    current_user: User | None = Depends(get_optional_current_user),
    scope: CatalogScope = Depends(get_catalog_scope),
):
    promotion_ids, search_query = parse_promotion_search(promotion_id, q)
    normalized_q = normalize_search_text(search_query, strip_punctuation=False) if search_query is not None else None
    normalized_sku = sku.strip() if sku is not None else None
    cache = get_cache_service()
    base_key = build_cache_key(route="products:list", params={
        "response_version": 3,
        "q": normalized_q,
        "sku": normalized_sku,
        "min_priority": min_priority,
        "category_id": category_id,
        "scope": scope,
        "new_only": new_only,
        "limit": limit,
        "offset": offset,
        "sort": sort,
        "base_url": str(request.base_url),
    })
    # Promotion dates and edits take effect immediately, independent of the catalog cache.
    cache_key = await cache.versioned_key("catalog", base_key) if current_user is None and not promotion_ids else None
    if cache_key is not None:
        cached_items = await cache.get_json(cache_key, key_prefix="products:list")
        if cached_items is not None: return [ProductWithVariantsRead.model_validate(item) for item in cached_items]

    discount_context = await get_user_product_price_discount_context(db, current_user)
    stock_policy = await get_stock_visibility_policy(db)
    products = await get_products(
        db,
        q=normalized_q,
        sku=normalized_sku,
        min_priority=min_priority,
        category_id=category_id,
        new_only=new_only,
        offset=offset,
        limit=limit,
        sort=sort,
        allowed_category_ids=scope,
        personal_discount_percent=discount_context.app_referral_percent,
        stock_reduction=stock_policy.global_reduction,
        stock_reduction_enabled=stock_policy.enabled,
        **({"product_filter": await promotion_product_filter(db, promotion_ids)} if promotion_ids else {}),
    )
    review_stats = await get_product_review_stats(db, product_ids=[product.id for product in products])
    payload = serialize_products_with_variants(
        request,
        products,
        review_stats_by_product_id=review_stats,
        discount_context=discount_context,
        stock_policy=stock_policy,
    )
    if cache_key is not None: await cache.set_json(cache_key, [item.model_dump(mode="json") for item in payload], ttl_seconds=PRODUCT_LIST_CACHE_TTL_SECONDS, key_prefix="products:list")
    return payload


@products_router.post("", response_model=ProductWithVariantsRead, status_code=status.HTTP_201_CREATED)
async def products_create(request: Request, data: ProductCreate, db: AsyncSession = Depends(get_db), _: AdminIdentity = Depends(get_current_admin_user)):
    try:
        product = await create_product(db, data)
        product = await get_product_by_id(db, product.id, include_out_of_stock=True, include_archived=True, include_hidden=True)
        review_stats = await get_product_review_stats(db, product_ids=[product.id])
        await _bump_product_cache_namespaces()
        return serialize_product_with_variants(
            request,
            product,
            review_stats_by_product_id=review_stats,
            include_archived_variants=True,
        )

    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Product with this sku or name already exists")


@products_router.patch("/{product_id}", response_model=ProductWithVariantsRead)
async def products_patch(request: Request, product_id: int, data: ProductUpdate, db: AsyncSession = Depends(get_db), _: AdminIdentity = Depends(get_current_admin_user)):
    product = await get_product_by_id(db, product_id, include_out_of_stock=True, include_archived=True, include_hidden=True)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    try:
        updated_product = await update_product(db, product, data)
        updated_product = await get_product_by_id(db, updated_product.id, include_out_of_stock=True, include_archived=True, include_hidden=True)
        review_stats = await get_product_review_stats(db, product_ids=[updated_product.id])
        await _bump_product_cache_namespaces()
        return serialize_product_with_variants(
            request,
            updated_product,
            review_stats_by_product_id=review_stats,
            include_archived_variants=True,
        )

    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Product with this sku or name already exists")


@products_router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
async def products_delete(product_id: int, db: AsyncSession = Depends(get_db), _: AdminIdentity = Depends(get_current_admin_user)):
    product = await get_product_by_id(db, product_id, include_out_of_stock=True, include_archived=True, include_hidden=True)
    if product is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Product not found")
    await delete_product(db, product)
    await _bump_product_cache_namespaces()
