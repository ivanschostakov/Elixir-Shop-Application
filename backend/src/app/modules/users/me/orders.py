from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import UUID4
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from src.app.modules.auth.dependencies import get_current_user
from src.app.modules.users.me.schemas import CreateOrderPayload
from src.app.services.app_integrity import require_app_integrity
from src.app.services.orders import (
    create_order_from_basket_for_user,
    create_order_from_draft_for_user,
    get_order_for_user,
    get_orders_history_for_user,
    repeat_order_as_draft_for_user,
    serialize_order,
    serialize_orders,
)
from src.app.services.orders.checkout_readiness import record_created_when_ready
from src.app.services.orders.draft_serialization import serialize_order_draft
from src.app.services.orders.request_recovery import checkout_request_session, recover_order
from src.database import get_db
from src.database.models import Order, User
from src.database.models.orders.order import OrderCheckoutRequest
from src.database.models.orders.history import OrderHistoryBucket, OrderStatusCode
from src.database.schemas import OrderDraftRead, OrderRead

my_orders_router = APIRouter(prefix="/orders", tags=["my_orders"])


@my_orders_router.post("", response_model=OrderRead, responses={
    202: {"model": OrderRead, "description": "Checkout is still being prepared"},
    409: {"description": "Checkout conflict; checkout_request_in_progress carries Retry-After"},
})
async def create_my_order(payload: CreateOrderPayload, request: Request, response: Response, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("orders:create"))) -> OrderRead:
    request.state.sbp_retry_supported = payload.sbp_retry_supported
    if payload.checkout_request_id is None:
        return await _create_or_replay(payload, request, response, db, current_user)
    user_id = current_user.id
    terms = {
        "payment_method": payload.payment_method, "draft_id": payload.draft_id, "code": payload.code,
        "expected_total_kopecks": payload.expected_total_kopecks, "automatic_checkout": payload.automatic_checkout,
        "reward_mode": payload.reward_mode, "use_bonus_rubles": payload.use_bonus_rubles,
        "bonus_rubles_to_use": None if payload.bonus_rubles_to_use is None else format(payload.bonus_rubles_to_use, ".2f"),
    }
    if payload.sbp_retry_supported:
        terms["sbp_retry_supported"] = True
    key = OrderCheckoutRequest(user_id=user_id, request_id=payload.checkout_request_id, terms=terms)
    async with checkout_request_session(db, key) as (checkout_db, order):
        user = await checkout_db.get(User, user_id)
        if user is None or not user.is_active:
            raise HTTPException(401, "Account is not active")
        return await _create_or_replay(payload, request, response, checkout_db, user, key=key, order=order)


async def _create_or_replay(payload: CreateOrderPayload, request: Request, response: Response,
                            db: AsyncSession, current_user: User, *, key: OrderCheckoutRequest | None = None,
                            order: Order | None = None) -> OrderRead:
    replay = order is not None
    if order is None:
        options = dict(request=request, user=current_user, payment_method=payload.payment_method,
                       automatic_checkout=payload.automatic_checkout, entered_code=payload.code,
                       expected_total_kopecks=payload.expected_total_kopecks,
                       bonus_rubles_to_use=payload.bonus_rubles_to_use, use_bonus_rubles=payload.use_bonus_rubles,
                       reward_mode=payload.reward_mode)
        if key is not None:
            options["recovery_key"] = key
        if payload.draft_id is None:
            order = await create_order_from_basket_for_user(db, **options)
        else:
            order = await create_order_from_draft_for_user(db, draft_id=payload.draft_id, **options)
    result = await serialize_order(request, db, order)
    if result.status_code in {"preparing", "processing"}:
        response.status_code = status.HTTP_202_ACCEPTED
    elif not replay and not payload.automatic_checkout:
        await record_created_when_ready(db, order)
    return result


@my_orders_router.get("", response_model=list[OrderRead])
async def list_my_orders(request: Request, limit: int = Query(default=20, ge=1, le=100), offset: int = Query(default=0, ge=0), history_bucket: OrderHistoryBucket | None = Query(default=None), status_code: OrderStatusCode | None = Query(default=None), created_from: datetime | None = Query(default=None), created_to: datetime | None = Query(default=None), db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("orders:list"))) -> list[OrderRead]:
    orders = await get_orders_history_for_user(db, user_id=current_user.id, history_bucket=history_bucket, status_code=status_code, created_from=created_from, created_to=created_to, limit=limit, offset=offset)
    return await serialize_orders(request, db, orders)


@my_orders_router.post("/{order_id}/repeat", response_model=OrderDraftRead, status_code=status.HTTP_201_CREATED)
async def repeat_my_order(order_id: int, request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("orders:repeat"))) -> OrderDraftRead:
    draft = await repeat_order_as_draft_for_user(db, user_id=current_user.id, order_id=order_id)
    if draft is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return await serialize_order_draft(request, db, draft, user=current_user)


@my_orders_router.get("/by-request/{request_id}", response_model=OrderRead, responses={
    404: {"description": "No committed order for this request and authenticated user"},
})
async def get_my_order_by_request(request_id: UUID4, request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("orders:read"))) -> OrderRead:
    order = await recover_order(db, current_user.id, request_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return await serialize_order(request, db, order)


@my_orders_router.get("/{order_id}", response_model=OrderRead)
async def get_my_order(order_id: int, request: Request, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user), _app_integrity: None = Depends(require_app_integrity("orders:read"))) -> OrderRead:
    order = await get_order_for_user(db, user_id=current_user.id, order_id=order_id)
    if order is None: raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    return await serialize_order(request, db, order)
