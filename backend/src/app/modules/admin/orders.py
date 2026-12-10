from datetime import datetime, timezone
import re
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import String, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from starlette import status

from src.app.modules.admin.helpers import ensure_not_stale, serialize_admin_order, serialize_admin_order_detail
from config import (
    AMOCRM_BASE_URL,
    CDEK_ACCOUNT,
    CDEK_SECURE_PASSWORD,
    INTELLECTMONEY_BEARER_TOKEN,
    INTELLECTMONEY_SHOP_ID,
    MOY_SKLAD_TOKEN,
    YANDEX_DELIVERY_TOKEN,
)
from src.app.modules.admin.schemas import (
    AdminOrderDetail,
    AdminOrderListItem,
    AdminOrderOperationPayload,
    AdminOrderTransitionPayload,
    AdminPage,
    IntegrationRunRead,
)
from src.app.services.admin import (
    AdminContext,
    add_admin_audit,
    default_max_attempts,
    enqueue_integration_run,
    require_permission,
)
from src.app.services.admin.order_search import order_payment_status_clause, order_search_clause
from src.app.services.admin.order_transitions import ALLOWED_TRANSITIONS, transition_is_allowed, transition_status_id
from src.app.services.order_review_copy import display_review
from src.app.modules.admin.schemas.core.orders import AdminOrderReview, OrderReviewKind
from src.app.services.orders import manager_payment_reconciliation, manual_review
from src.app.services.orders.company_order_view import REVISION_REVIEW
from src.database import get_db
from src.database.models import AdminAlert, IntegrationRun, Order, User
from src.database.models.orders.history import OrderStatusCode, build_status_code_clause, get_order_status_code
from src.normalize import coerce_uuid
from src.integrations.amocrm.links import amocrm_record_url

admin_orders_router = APIRouter(prefix="/orders", tags=["admin_orders"])

AdminOrderOperation = Literal["payment_check", "moysklad_sync", "delivery_create"]
OrderReviewSort = Literal["priority", "newest", "oldest"]


def _order_options():
    return (
        selectinload(Order.user),
        selectinload(Order.items),
        selectinload(Order.recipient),
        selectinload(Order.delivery_address),
    )


async def _get_order(db: AsyncSession, order_id: int) -> Order:
    order = (await db.execute(select(Order).options(*_order_options()).where(Order.id == order_id).execution_options(populate_existing=True))).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return order


@admin_orders_router.get("", response_model=AdminPage[AdminOrderListItem])
async def list_orders(
    q: str | None = Query(default=None, max_length=100),
    status_code: OrderStatusCode | None = None,
    payment_status: str | None = Query(default=None, max_length=32),
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("orders.read")),
) -> AdminPage[AdminOrderListItem]:
    filters = []
    search = order_search_clause(q, include_customer=True)
    if search is not None:
        filters.append(search)
    if status_code:
        filters.append(build_status_code_clause(Order, status_code))
    if payment_status:
        filters.append(order_payment_status_clause(payment_status))
    if created_from:
        filters.append(Order.created_at >= created_from)
    if created_to:
        filters.append(Order.created_at <= created_to)

    base = select(Order).join(User, User.id == Order.user_id).where(*filters)
    total = int((await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one())
    rows = list((await db.execute(base.options(*_order_options()).order_by(Order.created_at.desc(), Order.id.desc()).offset(offset).limit(limit))).scalars().unique().all())
    return AdminPage(items=[serialize_admin_order(row) for row in rows], total=total, limit=limit, offset=offset)


@admin_orders_router.get("/reviews", response_model=AdminPage[AdminOrderReview])
async def list_order_reviews(
    kind: OrderReviewKind | None = None,
    q: str | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("orders.read")),
    sort: OrderReviewSort = "priority",
) -> AdminPage[AdminOrderReview]:
    identity = AdminAlert.code.in_((manual_review.IDENTITY, "counterparty_identity_review"))
    payment = or_(
        AdminAlert.code.in_((manual_review.PAYMENT, "sbp_archived_status", manager_payment_reconciliation.REVIEW, REVISION_REVIEW)),
        and_(AdminAlert.code == "integration_run_failed",
             AdminAlert.message.startswith(f"app.{manager_payment_reconciliation.OPERATION}:")),
    )
    crm = and_(AdminAlert.code == "integration_run_failed", or_(
        AdminAlert.message.startswith("amocrm.sync_amgroup_lead:"),
        AdminAlert.message.startswith("app.sync_amgroup_lead:"),
    ))
    checkout = and_(AdminAlert.code == "integration_run_failed", or_(
        AdminAlert.message.startswith("app.complete_mobile_checkout:"),
        AdminAlert.message.startswith("app.watch_sbp_checkout_deadline:"),
    ))
    category = case((identity, "identity"), (payment, "payment"), (crm, "crm"), else_="checkout")
    base = (select(AdminAlert, Order, User, category.label("kind"))
            .outerjoin(Order, and_(AdminAlert.entity_type == "order", AdminAlert.entity_id == cast(Order.id, String)))
            .outerjoin(User, or_(Order.user_id == User.id,
                       and_(AdminAlert.entity_type == "customer", AdminAlert.entity_id == cast(User.id, String))))
            .where(AdminAlert.resolved_at.is_(None), or_(
                and_(Order.id.is_not(None), or_(identity, payment, crm, checkout)),
                and_(AdminAlert.entity_type == "customer", identity, User.id.is_not(None),
                     User.moysklad_counterparty_id.is_(None)),
            )))
    if kind:
        base = base.where(category == kind)
    if term := (q or "").strip():
        search = order_search_clause(term, include_customer=True)
        if search is not None:
            base = base.where(or_(search, AdminAlert.entity_id == term))
    total = await db.scalar(select(func.count()).select_from(base.subquery()))
    if sort == "oldest":
        ordering = (AdminAlert.last_occurred_at.asc(), AdminAlert.id.asc())
    else:
        ordering = (AdminAlert.last_occurred_at.desc(), AdminAlert.id.desc())
        if sort == "priority":
            ordering = (case((AdminAlert.severity == "error", 0), else_=1), *ordering)
    rows = (await db.execute(base.order_by(*ordering).offset(offset).limit(limit))).all()
    items = []
    for alert, order, user, review_kind in rows:
        candidates = []
        candidate_count = 0
        if review_kind == "identity":
            candidates = [cid for raw in re.findall(r"[0-9a-fA-F-]{36}", alert.message) if (cid := coerce_uuid(raw))]
            candidate_count = len(set(candidates))
            if user and user.moysklad_counterparty_id:
                candidates.insert(0, user.moysklad_counterparty_id)
        title, message = display_review(alert, candidate_count)
        items.append(AdminOrderReview(
            id=alert.id, kind=review_kind, order_id=order.id if order else None,
            order_code=order.order_code if order else None,
            moysklad_customerorder_number=order.moysklad_customerorder_number if order else None,
            moysklad_customerorder_id=order.moysklad_customerorder_id if order else None,
            customer_id=user.id if user else None,
            customer_name=" ".join(part for part in (user.name, user.surname) if part) if user else None,
            counterparty_ids=list(dict.fromkeys(candidates)),
            amocrm_url=amocrm_record_url(AMOCRM_BASE_URL, "leads", order.amocrm_lead_id) if order else None,
            payment_invoice_id=order.payment_invoice_id if order else None, is_paid=bool(order and order.is_paid),
            title_ru=title, title_en=alert.title_en,
            message=message, last_occurred_at=alert.last_occurred_at,
        ))
    return AdminPage(items=items, total=total or 0, limit=limit, offset=offset)


@admin_orders_router.get("/{order_id}", response_model=AdminOrderDetail)
async def get_order_detail(
    order_id: int,
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("orders.read")),
) -> AdminOrderDetail:
    return serialize_admin_order_detail(await _get_order(db, order_id))


@admin_orders_router.get("/{order_id}/integration-runs", response_model=list[IntegrationRunRead])
async def get_order_integration_runs(
    order_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    _: AdminContext = Depends(require_permission("orders.read")),
) -> list[IntegrationRunRead]:
    await _get_order(db, order_id)
    rows = list((await db.execute(
        select(IntegrationRun)
        .where(IntegrationRun.target_type == "order", IntegrationRun.target_id == str(order_id))
        .order_by(IntegrationRun.started_at.desc(), IntegrationRun.id.desc())
        .limit(limit)
    )).scalars().all())
    return [IntegrationRunRead.model_validate(row) for row in rows]


def _operation_provider(order: Order, operation: AdminOrderOperation) -> tuple[str, str]:
    if operation == "payment_check":
        if not (INTELLECTMONEY_BEARER_TOKEN and INTELLECTMONEY_SHOP_ID):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="IntellectMoney is not configured")
        return "intellectmoney", "payment_check"
    if operation == "moysklad_sync":
        if not MOY_SKLAD_TOKEN:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="MoySklad is not configured")
        return "moysklad", "moysklad_order_sync"

    delivery_service = (order.selected_delivery_service or "").strip().upper()
    if delivery_service == "CDEK":
        if not (CDEK_ACCOUNT and CDEK_SECURE_PASSWORD):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="CDEK is not configured")
        return "cdek", "delivery_create"
    if delivery_service == "YANDEX":
        if not YANDEX_DELIVERY_TOKEN:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Yandex Delivery is not configured")
        return "yandex_delivery", "delivery_create"
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order has no supported delivery service")


@admin_orders_router.post("/{order_id}/operations/{operation}", response_model=IntegrationRunRead, status_code=status.HTTP_202_ACCEPTED)
async def run_order_operation(
    order_id: int,
    operation: AdminOrderOperation,
    payload: AdminOrderOperationPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("orders.recover", write=True)),
) -> IntegrationRunRead:
    order = await _get_order(db, order_id)
    provider, internal_operation = _operation_provider(order, operation)
    existing = (await db.execute(
        select(IntegrationRun).where(IntegrationRun.idempotency_key == payload.idempotency_key)
    )).scalar_one_or_none()
    if existing is not None:
        if (
            existing.target_type != "order"
            or existing.target_id != str(order_id)
            or existing.provider != provider
            or existing.operation != internal_operation
        ):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency key belongs to another operation")
        return IntegrationRunRead.model_validate(existing)

    ensure_not_stale(actual=order.updated_at, expected=payload.expected_updated_at)
    run = IntegrationRun(
        provider=provider,
        operation=internal_operation,
        status="queued",
        requested_by_user_id=context.user.id,
        target_type="order",
        target_id=str(order.id),
        attempts=0,
        max_attempts=default_max_attempts(),
        idempotency_key=payload.idempotency_key,
    )
    db.add(run)
    await db.flush()
    await add_admin_audit(
        db,
        request,
        context,
        action="order.operation.queued",
        entity_type="order",
        entity_id=order.id,
        after={"run_id": run.id, "provider": provider, "operation": internal_operation},
    )
    await db.commit()
    await db.refresh(run)
    try:
        await enqueue_integration_run(run.id)
    except Exception as error:
        run.status = "error"
        run.error = f"Failed to enqueue admin job: {error}"[:8000]
        run.finished_at = datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Admin job queue is unavailable") from error
    return IntegrationRunRead.model_validate(run)


@admin_orders_router.post("/{order_id}/transition", response_model=IntegrationRunRead, status_code=status.HTTP_202_ACCEPTED)
async def transition_order(
    order_id: int,
    payload: AdminOrderTransitionPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    context: AdminContext = Depends(require_permission("orders.transition", write=True)),
) -> IntegrationRunRead:
    order = await _get_order(db, order_id)
    ensure_not_stale(actual=order.updated_at, expected=payload.expected_updated_at)
    current_code = get_order_status_code(order)
    if current_code == payload.status_code:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order already has this status")
    if not transition_is_allowed(current_code, payload.status_code):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_transition", "from": current_code, "to": payload.status_code},
        )
    if payload.status_code == "canceled" and not (payload.reason or "").strip():
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Cancellation reason is required")
    if not order.amocrm_lead_id:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order is not linked to amoCRM")

    before = serialize_admin_order_detail(order).model_dump(mode="json")
    existing = (await db.execute(
        select(IntegrationRun).where(IntegrationRun.idempotency_key == payload.idempotency_key)
    )).scalar_one_or_none()
    if existing is not None:
        if (
            existing.target_type != "order"
            or existing.target_id != str(order_id)
            or existing.provider != "amocrm"
            or existing.operation != "status_transition"
        ):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency key belongs to another operation")
        return IntegrationRunRead.model_validate(existing)

    run = IntegrationRun(
        provider="amocrm",
        operation="status_transition",
        status="queued",
        requested_by_user_id=context.user.id,
        target_type="order",
        target_id=str(order.id),
        attempts=0,
        max_attempts=default_max_attempts(),
        idempotency_key=payload.idempotency_key,
        input_json={
            "from_status_code": current_code,
            "to_status_code": payload.status_code,
            "target_status_id": transition_status_id(payload.status_code),
            "reason": (payload.reason or "").strip() or None,
        },
    )
    db.add(run)
    await db.flush()
    await add_admin_audit(
        db,
        request,
        context,
        action="order.transition.queued",
        entity_type="order",
        entity_id=order.id,
        before=before,
        after={"run_id": run.id, "provider": run.provider, "operation": run.operation, "target_status_code": payload.status_code},
        details={"from_status_code": current_code, "to_status_code": payload.status_code, "reason": (payload.reason or "").strip() or None},
    )
    await db.commit()
    await db.refresh(run)
    try:
        await enqueue_integration_run(run.id)
    except Exception as error:
        run.status = "error"
        run.error = f"Failed to enqueue admin job: {error}"[:8000]
        run.finished_at = datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Admin job queue is unavailable") from error
    return IntegrationRunRead.model_validate(run)
