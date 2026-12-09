from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, UUID4
from src.database.schemas.orders.order import CheckoutIssue
from src.database.models.orders.history import OrderStatusCode

from src.database.limits import EXTERNAL_ID_MAX_LENGTH, ORDER_CODE_MAX_LENGTH, PAYMENT_METHOD_MAX_LENGTH, PAYMENT_STATUS_MAX_LENGTH, PROMO_CODE_MAX_LENGTH

PaymentMethod = Literal["later", "sbp"]


class CreateOrderPayload(BaseModel):
    checkout_request_id: UUID4 | None = None
    automatic_checkout: bool = False
    sbp_retry_supported: bool = False
    expected_total_kopecks: int | None = Field(default=None, strict=True, ge=0, le=999_999_999_999)
    draft_id: int | None = Field(default=None, ge=1)
    payment_method: PaymentMethod
    code: str | None = Field(default=None, max_length=PROMO_CODE_MAX_LENGTH)
    use_bonus_rubles: bool = False
    bonus_rubles_to_use: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    reward_mode: Literal["cashback", "promo", "order_referral"] | None = None


class CreatePaymentPayload(BaseModel):
    automatic_checkout: bool = False
    order_id: int = Field(ge=1)
    retry_export: bool = False
    retry_sbp_invoice_id: str | None = Field(default=None, pattern=r"^\d{1,24}$")
    payment_method: PaymentMethod | None = None
    accept_pending_amount: bool = False


class PaymentStatusRead(BaseModel):
    status_code: OrderStatusCode | None = None
    checkout_issue: CheckoutIssue | None = None
    checkout_progress: Literal["processing", "needs_review"] | None = None
    status: str = "success"
    order_id: int = Field(ge=1)
    order_code: str = Field(min_length=1, max_length=ORDER_CODE_MAX_LENGTH)
    order_number: str = Field(min_length=1)
    payment_method: str | None = Field(default=None, max_length=PAYMENT_METHOD_MAX_LENGTH)
    payment_status: str | None = Field(default=None, max_length=PAYMENT_STATUS_MAX_LENGTH)
    payment_step: str | None = None
    invoice_id: str | None = Field(default=None, max_length=EXTERNAL_ID_MAX_LENGTH)
    amount_rubles: float | None = Field(default=None, ge=0)
    qr_url: str | None = None
    qr_image: str | None = None
    expires_at: datetime | str | None = None
    is_paid: bool
    can_retry: bool
    sbp_retries_left: int | None = Field(default=None, ge=0, le=5)
    sbp_retry_after: datetime | None = None
    awaiting_settlement: bool = False
    manager_review: bool = False
    manager_handoff_reason: Literal["selected_manager", "qr_timeout", "payment_reconciliation", "order_reconciliation"] | None = None
    manager_handoff_confirmed: bool | None = None
    ms_reservation_confirmed: bool = False
    invoice_ready: bool | None = None
    export_retry_available: bool = False
