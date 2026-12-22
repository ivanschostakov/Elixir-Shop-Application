import type { DeliveryAddressRead, DeliveryRecipientRead } from "@/services/api/order-drafts.types"

export type OrderHistoryBucket = "active" | "completed"
export type ManagerHandoff = {
    manager_review?: boolean
    manager_handoff_reason?: "selected_manager" | "qr_timeout" | "payment_reconciliation" | "order_reconciliation" | null
    manager_handoff_confirmed?: boolean | null
}
export type OrderStatusCode =
    | "processing"
    | "checkout_failed"
    | "created"
    | "invoice_sent"
    | "paid"
    | "waiting_response"
    | "packaged"
    | "sent"
    | "delivered"
    | "canceled"
    | "completed"
    | "refund_declined"

export type CheckoutIssue = {
    code: string
    message: string
    retrying: boolean
    retry_until: string | null
}

export type OrderItemRead = {
    id: number
    user_id: number
    order_id: number
    product_id: number
    variant_id: number
    product_name: string
    product_sku: string
    variant_name: string
    variant_sku: string | null
    quantity: number
    unit_price: string
    line_total: string
    image_url: string
    created_at: string
    updated_at: string
}

export type CompanyOrderView = {
    source: "moysklad"
    order_number: string | null
    source_updated_at: string
    recipient_name?: string | null
    recipient_phone?: string | null
    fulfillment?: {
        shipments_count: number
        returns_count: number
        goods_return_rubles: string
        refunded_rubles: string
    } | null
    currency: string
    items: {
        line_id: string
        assortment_id: string
        name: string
        quantity: number
        catalog_unit_rubles: string
        discount_percent: string
        line_rubles: string
    }[]
    total_rubles: string
    delivery_rubles: string
    recorded_cash_rubles: string
    delivery_address: string | null
    tracking_number: string | null
    payment_revision_pending: boolean
    payment_revision_applied?: boolean
}

export type OrderRead = ManagerHandoff & {
    id: number
    order_code: string
    order_number: string
    draft_id: number | null
    user_id: number
    delivery_address_id: number
    recipient_id: number
    status: string
    status_code: OrderStatusCode | "preparing"
    checkout_issue?: CheckoutIssue | null
    company_order?: CompanyOrderView | null
    history_bucket: OrderHistoryBucket
    items_count: number
    total_quantity: number
    basket_subtotal: string
    delivery_total: string
    grand_total: string
    amount_rubles?: number | null
    currency: string
    delivery_period_min: number | null
    delivery_period_max: number | null
    comment: string | null
    delivery_string: string | null
    selected_delivery_service: string
    selected_delivery_payload: Record<string, unknown>
    checkout_snapshot: Record<string, unknown>
    ms_reservation_confirmed?: boolean
    payment_method: string | null
    payment_provider: string | null
    payment_status: string
    payment_invoice_id: string | null
    payment_paid_at: string | null
    payment_error: string | null
    amocrm_lead_id: number | null
    delivery_created_at: string | null
    delivery_provider_ref: string | null
    yandex_request_id: string | null
    is_active: boolean
    is_paid: boolean
    is_canceled: boolean
    is_shipped: boolean
    delivery_address: DeliveryAddressRead
    recipient: DeliveryRecipientRead
    items: OrderItemRead[]
    created_at: string
    updated_at: string
}

export type CreateOrderPayload = {
    checkout_request_id?: string
    expected_total_kopecks?: number
    automatic_checkout?: boolean
    sbp_retry_supported?: boolean
    draft_id?: number | null
    payment_method: "later" | "sbp"
    code?: string | null
    use_bonus_rubles?: boolean
    bonus_rubles_to_use?: string
    reward_mode?: "cashback" | "promo" | "order_referral"
}

export type GetOrdersQuery = {
    limit?: number
    offset?: number
    history_bucket?: OrderHistoryBucket
    status_code?: OrderStatusCode | null
    created_from?: string | null
    created_to?: string | null
}
