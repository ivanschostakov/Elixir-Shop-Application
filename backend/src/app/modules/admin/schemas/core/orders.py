from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID
from pydantic import BaseModel, Field
from src.database.schemas.orders.order import OrderStatusCode
from .base import CustomerCompact


OrderReviewKind = Literal["identity", "payment", "crm", "checkout"]


class AdminOrderReview(BaseModel):
    id: int
    kind: OrderReviewKind
    order_id: int | None
    order_code: str | None
    moysklad_customerorder_number: str | None
    moysklad_customerorder_id: UUID | None
    customer_id: int | None
    customer_name: str | None
    counterparty_ids: list[UUID]
    amocrm_url: str | None
    payment_invoice_id: str | None
    is_paid: bool
    title_ru: str
    title_en: str
    message: str
    last_occurred_at: datetime


class AdminOrderListItem(BaseModel):
    id: int
    order_code: str
    moysklad_customerorder_number: str | None = None
    status: str
    status_code: OrderStatusCode
    customer: CustomerCompact
    items_count: int
    total_quantity: int
    grand_total: Decimal
    currency: str
    payment_method: str | None
    manager_handoff_reason: str | None = None
    payment_status: str
    delivery_service: str
    is_paid: bool
    is_canceled: bool
    amocrm_lead_id: int | None
    created_at: datetime
    updated_at: datetime


class AdminOrderItemRead(BaseModel):
    id: int
    product_id: int
    variant_id: int
    product_name: str
    product_sku: str
    variant_name: str
    variant_sku: str | None
    quantity: int
    unit_price: Decimal
    line_total: Decimal


class AdminOrderIntegrationLinks(BaseModel):
    amocrm: str | None = None
    moysklad: str | None = None
    delivery: str | None = None


class OrderDiscountRead(BaseModel):
    source_kind: str
    amount: Decimal
    code: str | None = None
    discount_percent: Decimal | None = None


class OrderBalanceBreakdownRead(BaseModel):
    status: Literal["pending", "confirmed", "released"]
    before_balance: Decimal | None = None
    amount: Decimal | None = None


class OrderPricingBreakdownRead(BaseModel):
    discounts: list[OrderDiscountRead] = Field(default_factory=list)
    balance: OrderBalanceBreakdownRead | None = None
    agreed_amount_due: Decimal | None = None


class AdminOrderDetail(AdminOrderListItem):
    basket_subtotal: Decimal
    delivery_total: Decimal
    comment: str | None
    delivery_string: str | None
    delivery_period_min: int | None
    delivery_period_max: int | None
    payment_provider: str | None
    payment_invoice_id: str | None
    payment_paid_at: datetime | None
    payment_error: str | None
    delivery_created_at: datetime | None
    delivery_provider_ref: str | None
    yandex_request_id: str | None
    moysklad_customerorder_id: str | None
    moysklad_invoiceout_id: str | None
    recipient: dict[str, Any]
    address: dict[str, Any]
    items: list[AdminOrderItemRead]
    benefits: dict[str, Any]
    pricing_breakdown: OrderPricingBreakdownRead = Field(default_factory=OrderPricingBreakdownRead)
    integration_links: AdminOrderIntegrationLinks = Field(default_factory=AdminOrderIntegrationLinks)


class AdminOrderTransitionPayload(BaseModel):
    status_code: OrderStatusCode
    expected_updated_at: datetime
    idempotency_key: str = Field(min_length=8, max_length=160)
    reason: str | None = Field(default=None, max_length=1000)


class AdminOrderOperationPayload(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=160)
    expected_updated_at: datetime
