import type { PaymentStatusRead } from "@/services/api/payments.types"
import type { ManagerHandoff, OrderRead } from "@/services/api/orders.types"

type PaymentMethod = "later" | "sbp"

const FINAL_STOP_STATUSES = new Set(["error", "canceled", "refunded", "hold", "partial"])

export function hasManagerSignal(state?: ManagerHandoff | null) {
    return Boolean(state?.manager_review || state?.manager_handoff_reason)
}

export function managerMessage(state?: ManagerHandoff | null) {
    switch (state?.manager_handoff_reason) {
        case "qr_timeout": return "payment.managerQrTimeout"
        case "payment_reconciliation": return "payment.managerPaymentReview"
        case "order_reconciliation": return "payment.managerOrderReview"
        case "selected_manager": return "payment.pendingLaterMessage"
        default: return state?.manager_review ? "payment.managerBalanceReview" : "payment.pendingLaterMessage"
    }
}

export function checkoutStatus(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    const current = !order || payment?.order_id === order.id ? payment : null
    const progress = current?.checkout_progress
    const code = current?.status_code
    const statusCode = code === "processing" || code === "preparing" || code === "checkout_failed" ? code
        : progress === "processing" || current?.status === "processing" || current?.status === "preparing" ? "processing"
        : progress === "needs_review" || current?.status === "needs_review" ? "checkout_failed"
        : current?.checkout_issue ? (current.checkout_issue.retrying ? "processing" : "checkout_failed")
        : code ?? order?.status_code
    const issue = current?.checkout_issue !== undefined ? current.checkout_issue
        : statusCode === order?.status_code ? order?.checkout_issue : null
    return { statusCode, issue }
}

export function managerHandoffInProgress(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    const current = !order || payment?.order_id === order.id ? payment : null
    const state = current ?? order
    const { statusCode } = checkoutStatus(order, current)
    return !state?.is_paid && !order?.is_canceled && (
        (state?.manager_handoff_confirmed === false && state.manager_handoff_reason === "payment_reconciliation")
        || (state?.manager_review === true && (statusCode === "processing" || statusCode === "preparing"))
    )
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
    if (order.company_order?.payment_revision_applied) {
        return (current?.payment_method === "later" ? current.invoice_ready : order.status_code === "invoice_sent")
            ? "ready" : "calculating"
    }
    if ((current ? current.ms_reservation_confirmed : order.ms_reservation_confirmed) !== true) return "reserving"
    const settlement = order.checkout_snapshot.settlement_payment as { status?: string } | undefined
    if (current ? current.awaiting_settlement || current.invoice_ready === false : settlement && settlement.status !== "confirmed") return "calculating"
    return "ready"
}

export function visibleOrderReference(order: OrderRead | null, payment: PaymentStatusRead | null) {
    const current = !order || payment?.order_id === order.id ? payment : null
    const systemCode = order?.order_code || current?.order_code || null
    // A payment response can still carry the fallback code after the order has synced.
    const number = [current?.order_number, order?.order_number].find(value => value && value !== systemCode) ?? null
    return { number, systemCode }
}

export function visibleOrderTotal(order: OrderRead | null, payment: PaymentStatusRead | null = null) {
    if (!order) return null
    if (order.company_order?.payment_revision_applied) return order.grand_total
    const current = payment?.order_id === order.id ? payment : null
    const state = laterCheckoutState(order, current)
    const { statusCode } = checkoutStatus(order, current)
    if (statusCode === "processing" || statusCode === "checkout_failed" || statusCode === "preparing") return null
    if (hasManagerSignal(current ?? order) && !(current ?? order).is_paid) {
        return (current ?? order).amount_rubles ?? null
    }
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
    if (!payment || qrBlocked(payment)) return { link: null, image: null }
    const expires = payment?.expires_at
    if (expires && !(Date.parse(expires) > Date.now())) return { link: null, image: null }
    const image = payment?.qr_image?.trim() ?? ""
    return {
        link: qrWebUrl(payment?.qr_url),
        image: qrWebUrl(image, true) ?? (/^data:image\/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*$/i.test(image) ? image : null),
    }
}

function qrBlocked(state: PaymentStatusRead) {
    const { statusCode } = checkoutStatus(null, state)
    return state.payment_method === "later" || hasManagerSignal(state) || state.is_paid || state.payment_status === "paid"
        || FINAL_STOP_STATUSES.has(state.payment_status ?? "") || Boolean(state.checkout_issue || state.checkout_progress)
        || statusCode === "processing" || statusCode === "preparing" || statusCode === "checkout_failed" || statusCode === "canceled"
}

export function managerHandoffConfirmed(order: OrderRead | null, payment: PaymentStatusRead) {
    if (payment.payment_status !== "pending" || (payment.payment_method ?? order?.payment_method) !== "later") return false
    const { statusCode, issue } = checkoutStatus(order, payment)
    if (issue || ["processing", "preparing", "checkout_failed", "canceled"].includes(statusCode ?? "")) return false
    if (payment.manager_handoff_confirmed != null) return payment.manager_handoff_confirmed
    if (payment.manager_handoff_reason) {
        // A reconciliation handoff need not have a stock reservation or a final amount.
        const persisted = order?.manager_handoff_reason === payment.manager_handoff_reason
            && order.payment_method === "later" && order.payment_status === "pending" && order.payment_provider === "manager"
            && Boolean(order.status_code)
        return payment.payment_method === "later" && Boolean(payment.status_code || payment.status === "acknowledged" || persisted)
    }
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
    if (order?.is_canceled || statusCode === "canceled") return "failure"
    if (FINAL_STOP_STATUSES.has(payment.payment_status ?? "") && payment.payment_status !== "error") return "failure"
    if (statusCode === "checkout_failed" || payment.checkout_progress === "needs_review") return "failure"
    if (statusCode === "processing" || statusCode === "preparing" || issue?.retrying) return "waiting"
    if (payment.is_paid || payment.payment_status === "paid") return "success"
    if (FINAL_STOP_STATUSES.has(payment.payment_status ?? "")) return "failure"

    const method = payment.payment_method ?? order?.payment_method ?? requestedMethod
    if (method === "later" || hasManagerSignal(payment) || hasManagerSignal(order)) {
        return managerHandoffConfirmed(order, payment) ? "pending" : "waiting"
    }
    const qr = paymentQr(payment)
    return method === "sbp" && (qr.link || qr.image) ? "sbp" : "waiting"
}

export function safeSbpRetryInvoice(payment: PaymentStatusRead | null) {
    if (!payment || hasManagerSignal(payment) || payment.payment_method !== "sbp" || !payment.can_retry
        || payment.sbp_retries_left == null || payment.sbp_retries_left < 1 || !payment.invoice_id
        || payment.checkout_progress || payment.checkout_issue || payment.payment_status !== "error") return null
    return payment.invoice_id
}

export function mergePaymentState(previous: PaymentStatusRead | null, next: PaymentStatusRead) {
    if (previous?.order_id === next.order_id && previous.manager_handoff_confirmed === true
        && next.manager_handoff_confirmed === false && hasManagerSignal(next) && !next.is_paid
        && !["paid", "canceled", "refunded"].includes(next.payment_status ?? "")) return previous
    // A lagging bank read cannot reopen collection after this order entered manager review.
    if (previous?.order_id === next.order_id && hasManagerSignal(previous) && next.payment_method !== "later"
        && !hasManagerSignal(next) && !next.is_paid && next.status_code !== "canceled"
        && !["paid", "canceled", "refunded"].includes(next.payment_status ?? "")) {
        return previous
    }
    if (qrBlocked(next)) return { ...next, qr_url: null, qr_image: null, expires_at: null }
    if (!previous || qrBlocked(previous) || !next.invoice_id || previous.order_id !== next.order_id || previous.invoice_id !== next.invoice_id) {
        return next
    }
    return {
        ...next,
        qr_url: next.qr_url ?? previous.qr_url,
        qr_image: next.qr_image ?? previous.qr_image,
        expires_at: next.expires_at ?? previous.expires_at,
    }
}
