from src.database.models.orders.order import OrderCheckoutRequest
from decimal import Decimal
from datetime import datetime

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from src.database.models import Order, User
from src.app.services.platform_availability import is_ios_request, mobile_shop_request
from src.database.models.orders.history import OrderHistoryBucket, OrderStatusCode
from src.integrations.amocrm import get_amocrm_client

from . import creation as _order_creation
from .creation import basket as _basket_creation, draft as _draft_creation, payloads as _creation_payloads
from . import crm as _order_crm
from . import payments as _order_payments
from .common import _delivery_string, _normalize_phone
from .crm import _amocrm_payment_label, _order_has_state_patch, _order_state_patch_for_amocrm_status
from .fulfillment import create_delivery_for_order
from .payments import FINAL_PAYMENT_STATUSES, PAYMENT_STATUS_BY_CODE, PENDING_PAYMENT_STEPS
from .serialization import serialize_order, serialize_orders

_resolve_payment_qr_image = _order_payments._resolve_payment_qr_image
intellectmoney = _order_payments.intellectmoney


def _sync_runtime_dependencies() -> None:
    amocrm_client = get_amocrm_client()
    _order_crm.amocrm_client = amocrm_client
    _order_crm.create_delivery_for_order = create_delivery_for_order
    _creation_payloads.amocrm_client = amocrm_client
    _basket_creation.ensure_order_has_amocrm_lead = ensure_order_has_amocrm_lead
    _draft_creation.ensure_order_has_amocrm_lead = ensure_order_has_amocrm_lead
    _order_payments.intellectmoney = intellectmoney
    _order_payments._resolve_payment_qr_image = _resolve_payment_qr_image


async def ensure_order_has_amocrm_lead(session: AsyncSession, order: Order, *, user: User) -> int:
    _sync_runtime_dependencies()
    return await _order_crm.ensure_order_has_amocrm_lead(session, order, user=user)


async def create_order_from_draft_for_user(session: AsyncSession, *, request: Request, user: User, draft_id: int, payment_method: str, automatic_checkout: bool = False, expected_total_kopecks: int | None = None, entered_code: str | None = None, use_bonus_rubles: bool = False, bonus_rubles_to_use: Decimal | None = None, reward_mode: str | None = None, recovery_key: OrderCheckoutRequest | None = None) -> Order:
    _sync_runtime_dependencies()
    return await _order_creation.create_order_from_draft_for_user(
        session,
        user=user,
        recovery_key=recovery_key,
        expected_total_kopecks=expected_total_kopecks,
        checkout_request=request if automatic_checkout else None,
        draft_id=draft_id,
        client_platform="ios" if is_ios_request(request.headers) else request.headers.get("X-App-Platform", request.headers.get("X-App-Integrity-Platform", "")).lower(),
        mobile_welcome=mobile_shop_request(request.headers),
        payment_method=payment_method,
        entered_code=entered_code,
        use_bonus_rubles=use_bonus_rubles, bonus_rubles_to_use=bonus_rubles_to_use,
        reward_mode=reward_mode,
    )


async def create_order_from_basket_for_user(session: AsyncSession, *, request: Request, user: User, payment_method: str, automatic_checkout: bool = False, expected_total_kopecks: int | None = None, entered_code: str | None = None, use_bonus_rubles: bool = False, bonus_rubles_to_use: Decimal | None = None, reward_mode: str | None = None, recovery_key: OrderCheckoutRequest | None = None) -> Order:
    _sync_runtime_dependencies()
    return await _order_creation.create_order_from_basket_for_user(
        session,
        user=user,
        recovery_key=recovery_key,
        expected_total_kopecks=expected_total_kopecks,
        checkout_request=request if automatic_checkout else None,
        client_platform="ios" if is_ios_request(request.headers) else request.headers.get("X-App-Platform", request.headers.get("X-App-Integrity-Platform", "")).lower(),
        mobile_welcome=mobile_shop_request(request.headers),
        payment_method=payment_method,
        entered_code=entered_code,
        use_bonus_rubles=use_bonus_rubles, bonus_rubles_to_use=bonus_rubles_to_use,
        reward_mode=reward_mode,
    )


async def get_order_for_user(session: AsyncSession, *, user_id: int, order_id: int) -> Order | None:
    return await _order_creation.get_order_for_user(session, user_id=user_id, order_id=order_id)


async def get_orders_history_for_user(session: AsyncSession, *, user_id: int, history_bucket: OrderHistoryBucket | None = None, status_code: OrderStatusCode | None = None, created_from: datetime | None = None, created_to: datetime | None = None, limit: int = 20, offset: int = 0) -> list[Order]:
    return await _order_creation.get_orders_history_for_user(session, user_id=user_id, history_bucket=history_bucket, status_code=status_code, created_from=created_from, created_to=created_to, limit=limit, offset=offset)


async def repeat_order_as_draft_for_user(session: AsyncSession, *, user_id: int, order_id: int):
    return await _order_creation.repeat_order_as_draft_for_user(session, user_id=user_id, order_id=order_id)


async def reconcile_sbp_payment(
    session: AsyncSession,
    order: Order,
    *,
    payment_step: str | None = None,
    payment_status_code: int | None = None,
    payment_data: str | None = None,
    invoice_id: str | None = None,
    signed_invoice_event: bool = False,
) -> Order:
    _sync_runtime_dependencies()
    return await _order_payments.reconcile_sbp_payment(
        session, order, payment_step=payment_step, payment_status_code=payment_status_code,
        payment_data=payment_data, invoice_id=invoice_id, signed_invoice_event=signed_invoice_event,
    )


async def create_payment_for_order(
    session: AsyncSession,
    *,
    request: Request,
    order: Order,
    payment_method: str | None = None,
    accept_pending_amount: bool = False,
) -> dict:
    _sync_runtime_dependencies()
    return await _order_payments.create_payment_for_order(
        session,
        request=request,
        order=order,
        payment_method=payment_method,
        accept_pending_amount=accept_pending_amount,
    )


async def get_payment_status_for_order(session: AsyncSession, *, request: Request, order: Order, accept_pending_amount: bool = False, check_invoice: bool = False) -> dict:
    _sync_runtime_dependencies()
    return await _order_payments.get_payment_status_for_order(session, request=request, order=order, accept_pending_amount=accept_pending_amount, check_invoice=check_invoice)


async def recheck_payment_status_for_admin(session: AsyncSession, *, order: Order) -> dict:
    _sync_runtime_dependencies()
    return await _order_payments.recheck_payment_status_for_admin(session, order=order)


async def apply_amocrm_status_update(session: AsyncSession, *, order: Order, status_id: int) -> Order:
    _sync_runtime_dependencies()
    return await _order_crm.apply_amocrm_status_update(session, order=order, status_id=status_id)


__all__ = [
    "FINAL_PAYMENT_STATUSES",
    "PAYMENT_STATUS_BY_CODE",
    "PENDING_PAYMENT_STEPS",
    "apply_amocrm_status_update",
    "create_delivery_for_order",
    "recheck_payment_status_for_admin",
    "create_order_from_basket_for_user",
    "create_order_from_draft_for_user",
    "create_payment_for_order",
    "ensure_order_has_amocrm_lead",
    "get_order_for_user",
    "get_orders_history_for_user",
    "get_payment_status_for_order",
    "intellectmoney",
    "reconcile_sbp_payment",
    "repeat_order_as_draft_for_user",
    "serialize_order",
    "serialize_orders",
]
