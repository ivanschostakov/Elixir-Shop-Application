import type { PaymentStatusRead } from "@/services/api/payments.types"
import type { OrderRead } from "@/services/api/orders.types"

type PaymentMethod = "later" | "sbp"

const FINAL_STOP_STATUSES = new Set(["error", "canceled", "refunded", "hold", "partial"])

export function checkoutStatus(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    const current = !order || payment?.order_id === order.id ? payment : null
    const progress = current?.checkout_progress
    const code = current?.status_code
    const statusCode = code === "processing" || code === "checkout_failed" ? code
        : progress === "processing" ? "processing"
        : progress === "needs_review" ? "checkout_failed"
        : current?.checkout_issue ? (current.checkout_issue.retrying ? "processing" : "checkout_failed")
        : code ?? order?.status_code
    const issue = current?.checkout_issue !== undefined ? current.checkout_issue
        : statusCode === order?.status_code ? order?.checkout_issue : null
    return { statusCode, issue }
}

export function confirmedPaidOrderId(userId: number | undefined, order: OrderRead | null, payment: PaymentStatusRead | null) {
    if (!order || userId !== order.user_id || (payment && payment.order_id !== order.id)) return null
    const status = payment ?? order
    const { statusCode } = checkoutStatus(order, payment)
    if (statusCode === "processing" || statusCode === "checkout_failed") return null
    if (FINAL_STOP_STATUSES.has(status.payment_status ?? "")) return null
    return status.is_paid || status.payment_status === "paid" ? order.id : null
}

export function laterCheckoutState(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    if (!order || order.checkout_snapshot?.ms_checkout_version !== 2 || order.payment_method !== "later"
        || order.is_canceled || order.is_paid || !["draft", "pending"].includes(order.payment_status)) return null
    const current = payment?.order_id === order.id ? payment : null
    if (current?.is_paid || (current?.payment_status && FINAL_STOP_STATUSES.has(current.payment_status))) return null
    if ((current ? current.ms_reservation_confirmed : order.ms_reservation_confirmed) !== true) return "reserving"
    const settlement = order.checkout_snapshot.settlement_payment as { status?: string } | undefined
    if (current ? current.awaiting_settlement || current.invoice_ready === false : settlement && settlement.status !== "confirmed") return "calculating"
    return "ready"
}

export function visibleOrderTotal(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    if (!order) return null
    const current = payment?.order_id === order.id ? payment : null
    const state = laterCheckoutState(order, current)
    const { statusCode } = checkoutStatus(order, current)
    if (statusCode === "processing" || statusCode === "checkout_failed" || statusCode === "preparing") return null
    if (current?.invoice_ready === false || current?.checkout_progress || state === "reserving" || state === "calculating" || current?.awaiting_settlement) return null
    const settlement = order.checkout_snapshot?.settlement_payment as { status?: string } | undefined
    if (settlement && settlement.status !== "confirmed" && current?.amount_rubles == null) return null
    return current?.amount_rubles === undefined ? order.grand_total : current.amount_rubles
}

function qrWebUrl(value: string | null | undefined, allowHttp = false) {
    const candidate = value?.trim()
    if (!candidate) return null
    try {
        const url = new URL(candidate)
        return url.hostname && !url.username && !url.password &&
            (url.protocol === "https:" || (allowHttp && url.protocol === "http:")) ? candidate : null
    } catch {
        return null
    }
}

export function paymentQr(payment: PaymentStatusRead | null) {
    const expires = payment?.expires_at
    if (expires && !(Date.parse(expires) > Date.now())) return { link: null, image: null }
    const image = payment?.qr_image?.trim() ?? ""
    return {
        link: qrWebUrl(payment?.qr_url),
        image: qrWebUrl(image, true) ?? (/^data:image\/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*$/i.test(image) ? image : null),
    }
}

export function managerHandoffConfirmed(order: OrderRead | null, payment: PaymentStatusRead) {
    if (payment.payment_status !== "pending" || (payment.payment_method ?? order?.payment_method) !== "later") return false
    const reserved = (payment.ms_reservation_confirmed ?? order?.ms_reservation_confirmed) === true
    // The automatic status endpoint includes the final order code on a verified handoff.
    if (reserved && payment.status_code && !["processing", "preparing", "checkout_failed", "canceled"].includes(payment.status_code)) return true
    // Older endpoints could synthesize pending from a reservation. Read the persisted handoff instead.
    return order?.payment_method === "later" && order.payment_provider === "manager" && order.payment_status === "pending"
        && (order.checkout_snapshot?.ms_checkout_version !== 2 || (reserved && Boolean(order.amocrm_lead_id)))
}

export function resolvePaymentPhase(payment: PaymentStatusRead, requestedMethod: PaymentMethod, order: OrderRead | null = null) {
    const { statusCode, issue } = checkoutStatus(order, payment)
    if (order && payment.order_id !== order.id) return "failure"
    if (order?.is_canceled || statusCode === "canceled" || FINAL_STOP_STATUSES.has(payment.payment_status ?? "")) return "failure"
    if (statusCode === "checkout_failed" || payment.checkout_progress === "needs_review") return "failure"
    if (statusCode === "processing" || statusCode === "preparing" || issue?.retrying) return "waiting"
    if (payment.is_paid || payment.payment_status === "paid") return "success"

    const method = payment.payment_method ?? order?.payment_method ?? requestedMethod
    if (method === "later") {
        return managerHandoffConfirmed(order, payment) ? "pending" : "waiting"
    }
    const qr = paymentQr(payment)
    return method === "sbp" && (qr.link || qr.image) ? "sbp" : "waiting"
}

export function mergePaymentState(previous: PaymentStatusRead | null, next: PaymentStatusRead) {
    if (!previous || !next.invoice_id || previous.order_id !== next.order_id || previous.invoice_id !== next.invoice_id) {
        return next
    }
    return {
        ...next,
        qr_url: next.qr_url ?? previous.qr_url,
        qr_image: next.qr_image ?? previous.qr_image,
        expires_at: next.expires_at ?? previous.expires_at,
    }
}
