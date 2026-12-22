import type { ComponentType } from "react"
import type { CheckoutFormProps, CheckoutSelection } from "@/screens/checkout/checkout-screen"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
    ActivityIndicator,
    AppState,
    Alert,
    Animated,
    Easing,
    Image,
    LayoutChangeEvent,
    Linking,
    Pressable,
    ScrollView,
    Text,
    View,
} from "react-native"
import * as Clipboard from "expo-clipboard"
import { SvgXml } from "react-native-svg"
import { router, useLocalSearchParams, useNavigation } from "expo-router"
import LottieView from "lottie-react-native"

import { createStickyFooterStyles } from "@/components/footer/sticky-footer.styles"
import { useApplyScreenTemplate } from "@/components/templates/screen-template.hooks"
import { ROUTES } from "@/constants/routes"
import { STICKERS } from "@/constants/stickers"
import { clearBasketSnapshot } from "@/hooks/basket/basket-store"
import { useBasket } from "@/hooks/basket/use-basket"
import { setOrderDraftSnapshot } from "@/hooks/order-draft/order-draft-store"
import { useOrderDraft } from "@/hooks/order-draft/use-order-draft"
import { useAuth } from "@/providers/auth-provider"
import { useLanguage } from "@/providers/language-provider"
import {
    buildCheckoutDraftFromBasket,
    formatMoney,
    formatRecipientName,
    getDraftRecipient,
    getSelfRecipient,
    parseDraftId,
} from "@/screens/checkout/checkout-screen.utils"
import { createPaymentScreenStyles } from "@/screens/payment/payment-screen.styles"
import { checkoutStatus, confirmedPaidOrderId, hasManagerSignal, managerHandoffConfirmed, managerHandoffInProgress, managerMessage, mergePaymentState, paymentQr, resolvePaymentPhase, safeSbpRetryInvoice, visibleOrderReference, visibleOrderTotal } from "@/screens/payment/payment-state"
import { useThemeStyles } from "@/hooks/use-theme-styles"
import { createGuestOrder, isGuestPhoneExistsError } from "@/services/api/guest"
import { ApiError } from "@/services/api/client"
import type { GuestOrderPayload } from "@/services/api/guest.types"
import { createOrder, getOrder, getOrderByRequest, repeatOrder } from "@/services/api/orders"
import type { OrderItemRead, OrderRead } from "@/services/api/orders.types"
import { readSubmittedOrder, submitCheckout } from "@/services/api/payments"
import { getGuestCheckoutEmail, setGuestCheckoutEmail } from "@/screens/checkout/guest-checkout-email"
import type { PaymentStatusRead } from "@/services/api/payments.types"
import { clearGuestCart } from "@/services/guest-cart"
import { syncOrderStatusNotifications } from "@/services/notifications/order-status-notifications"
import { queueStartupNotice } from "@/services/notifications/startup-notices"
import { getAuthTokens } from "@/services/auth/session"
import { canOfferBrowserCheckout, openBrowserCheckout } from "@/services/browser-checkout"
import type { OrderDraftItemRead, OrderDraftRead } from "@/services/api/order-drafts.types"
import { ORDER_STATUS_LABEL_KEYS } from "@/screens/profile/profile-history-screen.utils"
import { getErrorMessage, showBackendErrorAlert } from "@/utils/errors"
import { confirmedBalanceAmount, formatAppliedDiscount, orderDiscountRows } from "@/utils/discount-display"
import { parsePositiveRouteId } from "@/utils/route-params"
import { createUuid } from "@/utils/uuid"
import { bankLinkQrSvg } from "@/screens/payment/payment-qr-svg"

type PaymentMethod = "later" | "sbp"
type RewardMode = "cashback" | "promo"
type PaymentPhase = "select" | "review" | "processing" | "waiting" | "sbp" | "pending" | "success" | "failure" | "timeout"
type SummarySection = "contact" | "items"

const CHECKOUT_WAIT_MS = 60_000
const QR_IMAGE_LOAD_MS = 20_000
const PAYMENT_CHROME_TEMPLATE = { footer: "none" } as const
const CONFETTI_COLORS = ["#E94E77", "#F6C85F", "#3CAEA3", "#20639B", "#F17300", "#7B61FF"] as const
const CONFETTI_PIECES = Array.from({ length: 64 }, (_, index) => ({
    color: CONFETTI_COLORS[index % CONFETTI_COLORS.length],
    delay: (index % 8) * 18,
    drift: ((index % 9) - 4) * 16,
    left: 5 + ((index * 31) % 90),
    rotation: index % 2 === 0 ? "210deg" : "-180deg",
    size: 7 + (index % 6),
    top: -24 - (index % 7) * 12,
    travel: 320 + (index % 8) * 34,
}))

function getPaymentStateError(payment: PaymentStatusRead | null, fallback: string) {
    if (!payment?.payment_status) {
        return fallback
    }

    switch (payment.payment_status) {
        case "canceled":
            return "Платеж был отменен."
        case "refunded":
            return "Платеж был возвращен."
        case "error":
            return "Не удалось завершить оплату."
        case "hold":
            return "Платеж ожидает подтверждения. Мы обновим статус сразу после ответа IntellectMoney."
        case "partial":
            return "Платеж прошел частично. Пожалуйста, свяжитесь с менеджером."
        default:
            return fallback
    }
}

function isTemporaryStatusError(error: unknown) {
    if (error instanceof ApiError) {
        const code = (error.body as { detail?: { code?: string } } | null)?.detail?.code
        return (error.status === 409 && (code === "settlement_pending" || code === "checkout_request_in_progress")) || error.status === 0 ||
            error.status === 408 || error.status === 429 || error.status >= 500
    }
    return error instanceof TypeError
}

function parsePaymentMethod(value: string | string[] | undefined): PaymentMethod | null {
    const rawValue = Array.isArray(value) ? value[0] : value
    if (rawValue === "later" || rawValue === "sbp") {
        return rawValue
    }
    return null
}

function resolvePaymentMethod(value: string | null | undefined): PaymentMethod | null {
    return value === "later" || value === "sbp" ? value : null
}

function parseRouteString(value: string | string[] | undefined) {
    const rawValue = Array.isArray(value) ? value[0] : value
    const trimmedValue = rawValue?.trim()
    return trimmedValue || null
}

function buildGuestOrderPayload(orderDraft: OrderDraftRead, paymentMethod: PaymentMethod, buyerEmail: string, expectedTotalKopecks?: number): GuestOrderPayload {
    const deliveryAddress = orderDraft.delivery_address
    const recipient = getDraftRecipient(orderDraft)

    if (!deliveryAddress || !recipient) {
        throw new Error("Guest order requires delivery and recipient data")
    }

    return {
        automatic_checkout: true,
        ...(paymentMethod === "sbp" ? { sbp_retry_supported: true } : {}),
        ...(expectedTotalKopecks === undefined ? {} : { expected_total_kopecks: expectedTotalKopecks }),
        buyer_email: buyerEmail.trim().toLowerCase(),
        items: orderDraft.items.map((item) => ({
            variant_id: item.variant_id,
            quantity: item.quantity,
        })),
        delivery_address: {
            mode: deliveryAddress.mode,
            provider: deliveryAddress.provider,
            country_code: deliveryAddress.country_code,
            name: deliveryAddress.name,
            full_address: deliveryAddress.full_address,
            details: deliveryAddress.details,
            city: deliveryAddress.city,
            postal_code: deliveryAddress.postal_code,
            latitude: deliveryAddress.latitude,
            longitude: deliveryAddress.longitude,
            provider_reference: deliveryAddress.provider_reference,
            ...(deliveryAddress.provider === "YANDEX"
                ? {
                      delivery_calculation: {
                          delivery_sum: Number(orderDraft.delivery_total),
                          period_min: orderDraft.delivery_period_min ?? 0,
                          period_max: orderDraft.delivery_period_max ?? 0,
                          currency: orderDraft.currency,
                      },
                  }
                : {}),
        },
        recipient: {
            name: recipient.name,
            surname: recipient.surname,
            phone: recipient.phone,
            email: recipient.email,
        },
        payment_method: paymentMethod,
    }
}

export default function PaymentScreen({ CheckoutForm }: { CheckoutForm?: ComponentType<CheckoutFormProps> } = {}) {
    const stickyFooterStyles = useThemeStyles(createStickyFooterStyles)
    const paymentScreenStyles = useThemeStyles(createPaymentScreenStyles)
    const { acceptSession, isAuthenticated, user, milestones } = useAuth()
    const { t } = useLanguage()
    const params = useLocalSearchParams<{
        code?: string | string[]
        draftId?: string | string[]
        paymentMethod?: string | string[]
        orderId?: string | string[]
        submitted?: string
        requestId?: string
        rewardMode?: string | string[]
    }>()
    const navigation = useNavigation<{ setParams: (patch: { orderId?: string; paymentMethod?: PaymentMethod; submitted?: string; requestId?: string }) => void }>()
    const requestKey = isAuthenticated && params.submitted === "1" && typeof params.requestId === "string"
        && /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/i.test(params.requestId) ? params.requestId : null
    const draftId = parseDraftId(params.draftId)
    const routePaymentMethod = parsePaymentMethod(params.paymentMethod)
    const routeOrderId = parsePositiveRouteId(params.orderId)
    const routePromoCode = parseRouteString(params.code)
    const rewardMode: RewardMode = parseRouteString(params.rewardMode) === "promo" ? "promo" : "cashback"
    const isBasketCheckout = draftId === null
    const basketSource = useBasket()
    const draftSource = useOrderDraft(draftId)
    const { basket, loading: basketLoading } = basketSource
    const { orderDraft: savedOrderDraft, error: savedDraftError, loading: savedDraftLoading, reload: reloadDraft } = draftSource
    const [selection, setSelection] = useState<CheckoutSelection | null>(null)
    const currentDraft = useMemo(
        () => (isBasketCheckout && basket ? buildCheckoutDraftFromBasket(basket) : savedOrderDraft),
        [basket, isBasketCheckout, savedOrderDraft],
    )
    const orderDraft = selection?.draft ?? currentDraft
    const error = isBasketCheckout ? null : savedDraftError
    const [selectedMethod, setSelectedMethod] = useState<PaymentMethod>(routePaymentMethod ?? "sbp")
    const [order, setOrder] = useState<OrderRead | null>(null)
    const loading = !order && !routeOrderId && (isBasketCheckout ? basketLoading : savedDraftLoading)
    const [payment, setPayment] = useState<PaymentStatusRead | null>(null)
    const [submitting, setSubmitting] = useState(false)
    const [isRepeating, setIsRepeating] = useState(false)
    const [phase, setPhase] = useState<PaymentPhase>("select")
    const paidOrderId = confirmedPaidOrderId(user?.id, order, payment)
    const checkMilestones = milestones?.check
    useEffect(() => {
        if (paidOrderId) void checkMilestones?.("paid")
    }, [paidOrderId, checkMilestones])
    const [errorMessage, setErrorMessage] = useState<string | null>(null)
    const [browserCheckoutOffered, setBrowserCheckoutOffered] = useState(false)
    const [openingBrowserCheckout, setOpeningBrowserCheckout] = useState(false)
    const latestPayment = useRef<PaymentStatusRead | null>(null)
    const mounted = useRef(true)
    const hasAutoStartedRef = useRef(false)
    const [loadingOrder, setLoadingOrder] = useState(false)
    const [orderLoadError, setOrderLoadError] = useState<string | null>(null)
    const [isQrVisualReady, setIsQrVisualReady] = useState(false)
    const [isQrImageFailed, setIsQrImageFailed] = useState(false)
    const [isContactExpanded, setIsContactExpanded] = useState(true)
    const [isItemsExpanded, setIsItemsExpanded] = useState(true)
    const scrollRef = useRef<ScrollView>(null)
    const confettiProgress = useRef(new Animated.Value(0)).current
    const paymentStatusRequestIdRef = useRef(0)
    const startingPaymentRef = useRef(false)
    const deadline = useRef<number | null>(null)
    const remaining = useCallback(() => deadline.current === null ? undefined : Math.max(1, deadline.current - Date.now()), [])
    const withinDeadline = () => deadline.current === null || Date.now() < deadline.current
    const readOnlyResume = useRef(false)
    const [readingAttempt, setReadingAttempt] = useState(false)
    const recoveryInFlight = useRef(false)
    const currentRequestKey = useRef(requestKey)
    currentRequestKey.current = requestKey
    const lastAutoRecovery = useRef<string | null>(null)
    const legacyResumeId = useRef<number | null>(null)
    const sectionPositionsRef = useRef<Record<SummarySection, number>>({
        contact: 0,
        items: 0,
    })

    const openDiscover = useCallback(() => {
        router.replace(ROUTES.discover)
    }, [])

    const openCheckout = useCallback(() => {
        if (!order) {
            router.replace(
                draftId
                    ? { pathname: ROUTES.checkout, params: { draftId: String(draftId) } }
                    : ROUTES.checkout,
            )
            return
        }

        openDiscover()
    }, [draftId, openDiscover, order])

    useEffect(() => {
        if (routePaymentMethod) {
            setSelectedMethod(routePaymentMethod)
        }
    }, [routePaymentMethod])

    useEffect(() => {
        mounted.current = true
        return () => {
            mounted.current = false
            paymentStatusRequestIdRef.current += 1
        }
    }, [])

    useEffect(() => {
        if (!routeOrderId || order || phase !== "select") {
            return
        }

        setLoadingOrder(true)
        setOrderLoadError(null)

        let isActive = true
        void (async () => {
            try {
                deadline.current ??= Date.now() + CHECKOUT_WAIT_MS
                const nextOrder = await getOrder(routeOrderId, remaining())
                if (!isActive) {
                    return
                }
                if (nextOrder.id !== routeOrderId) throw new Error(t("payment.orderMissingMessage"))
                setOrder(nextOrder)
                if (!routePaymentMethod && (nextOrder.payment_method === "later" || nextOrder.payment_method === "sbp")) {
                    setSelectedMethod(nextOrder.payment_method)
                }
            } catch (loadError) {
                if (!isActive) {
                    return
                }
                if (isTemporaryStatusError(loadError)) {
                    setPhase("timeout")
                    return
                }
                const message = getErrorMessage(loadError, t("payment.orderMissingMessage"))
                setPhase("failure")
                setErrorMessage(message)
                setOrderLoadError(message)
                showBackendErrorAlert(loadError, message)
            } finally {
                if (isActive) {
                    setLoadingOrder(false)
                }
            }
        })()

        return () => {
            isActive = false
        }
    }, [order, phase, remaining, routeOrderId, routePaymentMethod, t])

    const resolvedRecipient = order?.recipient ?? getDraftRecipient(orderDraft) ?? getSelfRecipient(user)
    const companyOrder = order?.company_order
    const orderPayment = payment?.order_id === order?.id ? payment : null
    const receiptUnderReview = !orderPayment?.is_paid && !order?.is_paid && !order?.is_canceled
        && (order?.checkout_issue?.code === "manager_payment_waiting_qr_close"
            || orderPayment?.checkout_issue?.code === "manager_payment_waiting_qr_close")
    const revisedAmount = !orderPayment?.is_paid && !order?.is_paid && !order?.is_canceled
        && (order?.checkout_issue?.code === "company_order_revision"
            || orderPayment?.checkout_issue?.code === "company_order_revision")
    const resolvedItemsCount = companyOrder?.items.length ?? order?.items.length ?? orderDraft?.items.length ?? 0
    const { number: orderNumber, systemCode } = visibleOrderReference(order, payment)
    const resolvedOrderNumber = orderNumber ?? systemCode
    const resolvedAddress = companyOrder?.delivery_address ?? order?.delivery_address?.full_address
        ?? orderDraft?.delivery_address?.full_address ?? "—"
    const resolvedItems = useMemo<(OrderItemRead | OrderDraftItemRead)[]>(
        () => order?.items ?? orderDraft?.items ?? [],
        [order?.items, orderDraft?.items],
    )
    const resolvedPaymentMethod = companyOrder?.payment_revision_applied ? "later"
        : resolvePaymentMethod(payment?.payment_method)
        ?? resolvePaymentMethod(order?.payment_method)
        ?? selectedMethod
    const totalLabel = useMemo(() => {
        const total = companyOrder?.payment_revision_pending ? companyOrder.total_rubles : visibleOrderTotal(order, payment)
        const currency = order?.currency ?? orderDraft?.currency
        if (total == null || !currency) {
            return null
        }
        return formatMoney(Number(total), currency)
    }, [companyOrder, payment, order, orderDraft?.currency])
    const basketSubtotalLabel = useMemo(() => {
        const subtotal = companyOrder ? Number(companyOrder.total_rubles) - Number(companyOrder.delivery_rubles)
            : order?.basket_subtotal ?? orderDraft?.basket_subtotal
        const currency = order?.currency ?? orderDraft?.currency
        if (!subtotal || !currency) {
            return null
        }
        return formatMoney(Number(subtotal), currency)
    }, [companyOrder, order?.basket_subtotal, order?.currency, orderDraft?.basket_subtotal, orderDraft?.currency])
    const deliveryTotalLabel = useMemo(() => {
        const deliveryTotal = companyOrder?.delivery_rubles ?? order?.delivery_total ?? orderDraft?.delivery_total
        const currency = order?.currency ?? orderDraft?.currency
        if (!deliveryTotal || !currency) {
            return null
        }
        return formatMoney(Number(deliveryTotal), currency)
    }, [companyOrder?.delivery_rubles, order?.currency, order?.delivery_total, orderDraft?.currency, orderDraft?.delivery_total])
    const { image: qrSourceUri, link: qrLinkTarget } = paymentQr(revisedAmount || receiptUnderReview ? null : payment)
    const qrImageSource = useMemo(() => qrSourceUri ? { uri: qrSourceUri } : null, [qrSourceUri])
    const shouldRenderQrImage = Boolean(qrImageSource && !isQrImageFailed)
    const localQr = useMemo(() => phase === "sbp" && !shouldRenderQrImage
        ? bankLinkQrSvg(qrLinkTarget) : null, [phase, shouldRenderQrImage, qrLinkTarget])
    const hasResolvedOrderInfo = Boolean(
        (order?.delivery_address ?? orderDraft?.delivery_address)
        && resolvedRecipient
        && resolvedItemsCount > 0,
    )
    const { statusCode, issue } = checkoutStatus(order, payment)
    const transferring = managerHandoffInProgress(order, payment ?? latestPayment.current)
        && (phase === "select" || phase === "processing" || phase === "waiting" || phase === "timeout")
    const checkoutFailed = statusCode === "checkout_failed"
    const preparingQr = resolvedPaymentMethod === "sbp" && (phase === "processing" || phase === "waiting")
        && !hasManagerSignal(payment ?? order) && !checkoutFailed && !order?.is_paid && !order?.is_canceled
    const resolvedOrderStatusLabel = statusCode
        ? t(ORDER_STATUS_LABEL_KEYS[statusCode] ?? "profile.history.status.unknown")
        : null
    const canContinue = hasResolvedOrderInfo && !submitting
    const retryableInvoice = payment?.order_id === order?.id && order && !order.is_canceled && !order.is_paid
        && !hasManagerSignal(order) && resolvedPaymentMethod === "sbp" && !issue && !checkoutFailed
        && statusCode !== "processing" && statusCode !== "preparing" ? safeSbpRetryInvoice(payment) : null
    const canRetry = Boolean(retryableInvoice)
    const missingStateMessage = orderLoadError ?? t("payment.orderMissingMessage")
    const shouldShowFooter = Boolean(routeOrderId) || hasResolvedOrderInfo || loading || loadingOrder || phase !== "select" || submitting
    const isRepeatableOrder = order?.history_bucket === "completed"
    const recipientLabel = companyOrder?.recipient_name ?? formatRecipientName(resolvedRecipient)
    const deliveryLabel = [
        order?.selected_delivery_service ?? orderDraft?.delivery_address?.provider,
        resolvedAddress,
    ].filter(Boolean).join(" • ") || "—"

    const handleCopyOrderNumber = useCallback(async () => {
        if (!resolvedOrderNumber) {
            return
        }

        const copiedNumber = resolvedOrderNumber.startsWith("#") ? resolvedOrderNumber : `#${resolvedOrderNumber}`
        await Clipboard.setStringAsync(copiedNumber)
        Alert.alert(t(orderNumber ? "payment.orderCopiedTitle" : "payment.systemOrderCode"), copiedNumber)
    }, [orderNumber, resolvedOrderNumber, t])

    const handleRepeatOrder = useCallback(async () => {
        if (!order?.id || isRepeating || !isRepeatableOrder) {
            return
        }

        setIsRepeating(true)

        try {
            const repeatedDraft = await repeatOrder(order.id)
            setOrderDraftSnapshot(repeatedDraft)
            router.push({ pathname: ROUTES.checkout, params: { draftId: String(repeatedDraft.id) } })
        } catch (repeatError) {
            showBackendErrorAlert(repeatError, t("payment.repeatFailedMessage"))
            Alert.alert(
                t("payment.repeatFailedTitle"),
                getErrorMessage(repeatError, t("payment.repeatFailedMessage")),
            )
        } finally {
            setIsRepeating(false)
        }
    }, [isRepeatableOrder, isRepeating, order?.id, t])

    const recoverSubmission = useCallback(async () => {
        if (!requestKey || order || routeOrderId || recoveryInFlight.current) return
        const session = getAuthTokens()?.sessionId
        recoveryInFlight.current = true
        setReadingAttempt(true)
        try {
            const found = await getOrderByRequest(requestKey, Math.min(4000, remaining() ?? 4000))
            if (!mounted.current || currentRequestKey.current !== requestKey || !user?.id
                || getAuthTokens()?.sessionId !== session || found.user_id !== user.id) return
            readOnlyResume.current = true
            legacyResumeId.current = null
            if (isBasketCheckout) clearBasketSnapshot()
            setOrder(found)
            navigation.setParams({ orderId: String(found.id) })
            setPhase("select")
        } catch (lookupError) {
            // A missing result may be an uncommitted POST. Never infer that it is safe to resend.
            return (lookupError instanceof ApiError && lookupError.status === 404) || isTemporaryStatusError(lookupError)
        } finally {
            recoveryInFlight.current = false
            if (mounted.current) setReadingAttempt(false)
        }
    }, [isBasketCheckout, navigation, order, remaining, requestKey, routeOrderId, user?.id])

    useEffect(() => {
        if (phase !== "waiting" || !requestKey || order || routeOrderId) return
        let active = true
        let delay = 750
        let timer: ReturnType<typeof setTimeout> | undefined
        const lookup = async () => {
            if (!active || !withinDeadline()) return
            const retry = await recoverSubmission()
            if (active && retry && withinDeadline()) {
                timer = setTimeout(lookup, Math.min(delay, remaining() ?? delay))
                delay = Math.min(delay * 2, 3000)
            }
        }
        void lookup()
        return () => { active = false; clearTimeout(timer) }
    }, [phase, requestKey, order, routeOrderId, remaining, recoverSubmission])

    useEffect(() => {
        if (phase === "timeout" && requestKey && !routeOrderId && !order && lastAutoRecovery.current !== requestKey) {
            lastAutoRecovery.current = requestKey
            void recoverSubmission()
        }
    }, [phase, order, routeOrderId, requestKey, recoverSubmission])

    const openQrLink = useCallback(() => {
        if (!qrLinkTarget || paymentQr(latestPayment.current).link !== qrLinkTarget) return

        void Linking.openURL(qrLinkTarget).catch(() => Alert.alert(t("payment.title"), t(shouldRenderQrImage ? "payment.bankLinkFailed" : "payment.linkOnlyFailed")))
    }, [qrLinkTarget, shouldRenderQrImage, t])

    const handleSectionLayout = useCallback(
        (section: SummarySection) =>
        (event: LayoutChangeEvent) => {
            sectionPositionsRef.current[section] = event.nativeEvent.layout.y
        },
        [],
    )

    const scrollToSection = useCallback((section: SummarySection) => {
        requestAnimationFrame(() => {
            scrollRef.current?.scrollTo({
                y: Math.max(sectionPositionsRef.current[section] - 12, 0),
                animated: true,
            })
        })
    }, [])

    const handleToggleSection = useCallback((section: SummarySection) => {
        if (section === "contact") {
            const willExpand = !isContactExpanded
            setIsContactExpanded(willExpand)
            if (willExpand) {
                scrollToSection(section)
            }
            return
        }

        const willExpand = !isItemsExpanded
        setIsItemsExpanded(willExpand)
        if (willExpand) {
            scrollToSection(section)
        }
    }, [isContactExpanded, isItemsExpanded, scrollToSection])

    const applyPaymentStatus = useCallback(async (
        next: PaymentStatusRead, orderAtRead: OrderRead, method: PaymentMethod, active: () => boolean, afterDeadline = false,
    ) => {
        if (!active()) return
        if (next.order_id !== orderAtRead.id) throw new Error(t("payment.statusCheckFailed"))
        let snapshot = orderAtRead
        const current = mergePaymentState(latestPayment.current, next)
        // Revoke old bank actions before any compatibility read can stall.
        if (latestPayment.current && !paymentQr(current).link && !paymentQr(current).image) {
            latestPayment.current = current
            setPayment(current)
        }
        // Older status endpoints can clear checkout_progress without returning the final order status.
        if (!next.checkout_progress && !next.checkout_issue && (
            (!next.status_code && ["processing", "checkout_failed", "preparing"].includes(snapshot.status_code)) ||
            (!next.status_code && next.payment_method === "later" && next.payment_status === "pending" && !managerHandoffConfirmed(snapshot, next))
        )) {
            snapshot = await getOrder(snapshot.id, remaining())
            if (!active()) return
        }
        if (typeof next.amount_rubles === "number" && Number.isFinite(next.amount_rubles)
            && snapshot.grand_total !== String(next.amount_rubles)) {
            snapshot = { ...snapshot, grand_total: String(next.amount_rubles) }
        }
        if (snapshot !== orderAtRead) setOrder(snapshot)
        latestPayment.current = current
        setPayment(current)
        const resolved = resolvePaymentPhase(current, method, snapshot)
        const nextPhase = afterDeadline && resolved === "waiting" ? "timeout" : resolved
        setPhase(nextPhase)
        if (nextPhase === "failure") setErrorMessage(
            next.sbp_retry_after ? t("payment.retryPreviousInvoiceClosing")
                : checkoutStatus(snapshot, next).statusCode === "checkout_failed" ? t("payment.checkoutReview")
                    : getPaymentStateError(next, t("payment.statusCheckFailed")))
        return nextPhase
    }, [remaining, t])

    const readOrResume = useCallback(async (id: number, method: PaymentMethod, active: () => boolean) => {
        if (legacyResumeId.current !== id) return readSubmittedOrder(id, remaining())
        // A failed read can be retried. Once a POST might have reached the server, only read.
        return submitCheckout({ order_id: id, payment_method: method }, active, {
            remaining,
            onResumeRead: () => {
                legacyResumeId.current = null
                navigation.setParams({ submitted: "1" })
            },
        })
    }, [navigation, remaining])

    const handleStartPayment = useCallback(async (methodOverride?: PaymentMethod, input?: CheckoutSelection, retryInvoice?: string) => {
        const effectiveMethod = methodOverride ?? selectedMethod
        const draft = input?.draft ?? orderDraft
        const code = input ? input.code : routePromoCode
        if (startingPaymentRef.current || (!draft && !order) || (!order && (routeOrderId || params.submitted))) {
            return
        }

        startingPaymentRef.current = true
        const checkoutRequestId = !order && isAuthenticated ? createUuid() : undefined
        if (!order) {
            hasAutoStartedRef.current = true
            if (input) setSelection(input)
            setSelectedMethod(effectiveMethod)
            // A reload before the POST returns must not replay an ambiguous submission.
            navigation.setParams({ submitted: "1", requestId: checkoutRequestId })
        }
        const requestId = ++paymentStatusRequestIdRef.current
        deadline.current = Date.now() + CHECKOUT_WAIT_MS
        const isActive = () => paymentStatusRequestIdRef.current === requestId && withinDeadline()
        latestPayment.current = null
        setPayment(null)
        setSubmitting(true)
        setPhase("processing")
        setErrorMessage(null)
        setBrowserCheckoutOffered(false)
        let nextOrder = order

        try {
            if (!nextOrder) {
                if (!draft) {
                    throw new Error(t("payment.orderMissingMessage"))
                }

                if (isBasketCheckout && !isAuthenticated) {
                    const recoveryEmail = getGuestCheckoutEmail()
                    if (!/^[^@\s]+@[^@]+\.[^@]+$/.test(recoveryEmail)) throw new Error(t("auth.error.invalidEmail"))
                    const guestSession = getAuthTokens()?.sessionId
                    const guestOrderResponse = await createGuestOrder(buildGuestOrderPayload(draft, effectiveMethod, recoveryEmail, input?.expectedTotalKopecks), remaining())
                    if (getAuthTokens()?.sessionId !== guestSession) return
                    setGuestCheckoutEmail("")
                    acceptSession(guestOrderResponse)
                    nextOrder = guestOrderResponse.order
                    clearBasketSnapshot()
                    void clearGuestCart({ updateSnapshot: false }).catch(() => undefined)
                } else {
                    nextOrder = await createOrder({
                        automatic_checkout: true,
                        ...(effectiveMethod === "sbp" ? { sbp_retry_supported: true } : {}),
                        checkout_request_id: checkoutRequestId,
                        ...(input?.expectedTotalKopecks === undefined ? {} : { expected_total_kopecks: input.expectedTotalKopecks }),
                        ...(isBasketCheckout ? {} : { draft_id: draft.id }),
                        ...(code ? { code } : {}),
                        reward_mode: code ? "order_referral" : input?.rewardMode ?? rewardMode,
                        payment_method: effectiveMethod,
                    }, remaining())
                    if (isBasketCheckout) {
                        clearBasketSnapshot()
                    }
                }
                if (!mounted.current) return
                setOrder(nextOrder)
                navigation.setParams({ orderId: String(nextOrder.id), paymentMethod: effectiveMethod })
                if (!isActive()) return
                const orderSession = getAuthTokens()?.sessionId
                void queueStartupNotice(async () => {
                    if (orderSession != null && orderSession === getAuthTokens()?.sessionId) {
                        await syncOrderStatusNotifications()
                    }
                })
            }

            const nextPayment = order
                ? await submitCheckout({ order_id: nextOrder.id, payment_method: effectiveMethod,
                    ...(retryInvoice ? { retry_sbp_invoice_id: retryInvoice } : {}) }, isActive, { remaining })
                : await readSubmittedOrder(nextOrder.id, remaining())
            if (nextPayment) await applyPaymentStatus(nextPayment, nextOrder, effectiveMethod, isActive)
        } catch (paymentError) {
            if (!isActive()) return
            if (!nextOrder && isAuthenticated && canOfferBrowserCheckout(paymentError)) {
                // The integrity rejection happened before order creation. Never offer a second
                // checkout when the original order or payment could already have been submitted.
                navigation.setParams({ submitted: undefined, requestId: undefined })
                setErrorMessage(t("payment.browserCheckoutMessage"))
                setBrowserCheckoutOffered(true)
                setPhase("failure")
                return
            }
            if (!nextOrder && paymentError instanceof ApiError && paymentError.status === 409 &&
                (paymentError.body as { detail?: { code?: string } } | null)?.detail?.code === "checkout_total_changed") {
                // This rejection did not consume the basket or create an order. Never replay the POST.
                navigation.setParams({ submitted: undefined })
                if (!CheckoutForm) {
                    openCheckout()
                    return
                }
                setSelection(null)
                setPhase("review")
                const total = (paymentError.body as { detail: { total_kopecks?: unknown } }).detail.total_kopecks
                return { totalKopecks: typeof total === "number" && Number.isSafeInteger(total) && total >= 0 ? total : undefined }
            }
            if (paymentError instanceof ApiError && (paymentError.body as { detail?: { code?: string } })?.detail?.code === "draft_repriced") {
                await reloadDraft()
                if (!isActive()) return
                Alert.alert(t("payment.title"), paymentError.message)
                if (CheckoutForm) {
                    navigation.setParams({ submitted: undefined })
                    setSelection(null)
                    setPhase("select")
                } else openCheckout()
                return
            }
            if (isTemporaryStatusError(paymentError)) {
                if (nextOrder) {
                    // The saved order owns its server job. Recover by reading it, never by resubmitting it.
                    setPhase("waiting")
                } else if (checkoutRequestId) {
                    setPhase("waiting")
                } else {
                    setErrorMessage(t("payment.checkHistoryOnDisconnect"))
                    setPhase("failure")
                }
                return
            }
            const fallback = nextOrder ? t("payment.paymentCreateFailed") : t("payment.orderCreateFailed")
            const message = getErrorMessage(paymentError, fallback)

            if (isGuestPhoneExistsError(paymentError)) {
                setErrorMessage(t("checkout.existingPhoneMessage"))
                Alert.alert(
                    t("checkout.existingPhoneTitle"),
                    t("checkout.existingPhoneMessage"),
                    [
                        {
                            text: t("payment.backToCheckout"),
                            style: "cancel",
                            onPress: () => {
                                router.replace(ROUTES.checkout)
                            },
                        },
                        {
                            text: t("auth.entry.login"),
                            onPress: () => {
                                router.replace(ROUTES.login)
                            },
                        },
                    ],
                )
                setPhase("failure")
                return
            }

            setErrorMessage(message)
            showBackendErrorAlert(paymentError, message)
            setPhase("failure")
        } finally {
            startingPaymentRef.current = false
            if (isActive()) {
                setSubmitting(false)
            }
        }
    }, [CheckoutForm, navigation, remaining, applyPaymentStatus, openCheckout, reloadDraft, acceptSession, isAuthenticated, isBasketCheckout, order, orderDraft, rewardMode, routeOrderId, params.submitted, routePromoCode, selectedMethod, t])

    const handleRetryPayment = useCallback(() => {
        if (retryableInvoice && safeSbpRetryInvoice(latestPayment.current) === retryableInvoice) {
            void handleStartPayment("sbp", undefined, retryableInvoice)
        }
    }, [handleStartPayment, retryableInvoice])

    const footerCtaState = useMemo(() => {
        if (phase === "failure" && browserCheckoutOffered) return {
            busy: false, disabled: false, label: t("payment.backToCheckout"), onPress: openCheckout,
        }
        if (phase === "timeout" && requestKey && !routeOrderId && !order) return {
            busy: readingAttempt, disabled: readingAttempt, label: t("payment.checkInvoice"),
            onPress: () => void recoverSubmission(),
        }
        if (phase === "timeout" && (order || routeOrderId)) return {
            busy: false, disabled: false, label: t("payment.checkInvoice"),
            onPress: () => {
                readOnlyResume.current = true
                if (!hasManagerSignal(latestPayment.current)) latestPayment.current = null
                setPayment(null)
                setPhase("select")
            },
        }
        if (phase === "timeout" || (phase === "failure" && !canRetry) || phase === "pending") {
            return {
                busy: false, disabled: false, label: t("route.profileHistory"),
                onPress: () => router.replace(ROUTES.profileHistory),
            }
        }
        if (loading || loadingOrder || submitting || phase === "processing" || phase === "waiting" || (routeOrderId && phase === "select")) {
            return {
                busy: true,
                disabled: true,
                label: t(transferring ? "payment.managerTransferring" : preparingQr ? "payment.processingSbp" : "payment.processingOrder"),
                onPress: null as (() => void) | null,
            }
        }

        if (phase === "sbp") {
            if (qrLinkTarget) return {
                busy: false, disabled: false, label: t("payment.tapToPayPlaceholder"), onPress: openQrLink,
            }
            return {
                busy: false,
                disabled: true,
                label: t("payment.awaitingPayment"),
                onPress: null as (() => void) | null,
            }
        }

        if (phase === "success" && isRepeatableOrder) {
            return {
                busy: isRepeating,
                disabled: isRepeating,
                label: isRepeating ? t("payment.repeatLoading") : t("payment.repeatOrder"),
                onPress: () => {
                    void handleRepeatOrder()
                },
            }
        }

        if (phase === "success") {
            return {
                busy: false,
                disabled: false,
                label: t("payment.goHome"),
                onPress: openDiscover,
            }
        }

        if (phase === "failure" && canRetry) {
            return {
                busy: false,
                disabled: false,
                label: typeof payment?.sbp_retries_left === "number"
                    ? t("payment.retryWithCount").replace("{count}", String(payment.sbp_retries_left))
                    : t("payment.retry"),
                onPress: handleRetryPayment,
            }
        }

        return {
            busy: true,
            disabled: true,
            label: t("payment.loading"),
            onPress: null as (() => void) | null,
        }
    }, [
        browserCheckoutOffered,
        openCheckout,
        canRetry,
        transferring,
        readingAttempt,
        requestKey,
        recoverSubmission,
        handleRepeatOrder,
        handleRetryPayment,
        isRepeatableOrder,
        isRepeating,
        loading,
        loadingOrder,
        openDiscover,
        order,
        payment?.sbp_retries_left,
        phase,
        preparingQr,
        routeOrderId,
        qrLinkTarget,
        openQrLink,
        submitting,
        t,
    ])

    const headerTitle = orderNumber ? `#${orderNumber}`
        : systemCode ? `${t("payment.systemOrderCode")}: ${systemCode}` : t("payment.title")
    const headerCenterSlot = useMemo(() => {
        if (!resolvedOrderNumber) {
            return null
        }

        return (
            <Pressable
                accessibilityLabel={orderNumber ? t("payment.copyOrderNumber") : headerTitle}
                accessibilityRole="button"
                onPress={() => {
                    void handleCopyOrderNumber()
                }}
                style={({ pressed }) => [
                    paymentScreenStyles.headerTitleButton,
                    pressed && paymentScreenStyles.headerTitleButtonPressed,
                ]}
            >
                <Text numberOfLines={1} style={paymentScreenStyles.headerTitleText}>{headerTitle}</Text>
            </Pressable>
        )
    }, [handleCopyOrderNumber, headerTitle, orderNumber, paymentScreenStyles, resolvedOrderNumber, t])

    const footerPress = useRef(footerCtaState.onPress)
    footerPress.current = footerCtaState.onPress
    const paymentChromeTemplate = useMemo(() => {
        const headerSlots = headerCenterSlot ? { headerCenter: headerCenterSlot } : undefined

        if (!shouldShowFooter) {
            return {
                ...PAYMENT_CHROME_TEMPLATE,
                title: headerCenterSlot ? null : headerTitle,
                slots: headerSlots,
            }
        }

        return {
            footer: "nav+customAction" as const,
            title: headerCenterSlot ? null : headerTitle,
            slots: {
                ...headerSlots,
                footer: (
                    <View style={paymentScreenStyles.footerActionStack}>
                        <Pressable
                            accessibilityLabel={footerCtaState.label}
                            accessibilityRole="button"
                            disabled={footerCtaState.disabled}
                            onPress={() => footerPress.current?.()}
                            style={({ pressed }) => [
                                stickyFooterStyles.actionButton,
                                footerCtaState.disabled && stickyFooterStyles.actionButtonDisabled,
                                pressed && !footerCtaState.disabled && stickyFooterStyles.actionButtonPressed,
                            ]}
                        >
                            <View style={paymentScreenStyles.footerCtaContent}>
                                {footerCtaState.busy ? <ActivityIndicator color="#FFFFFF" size="small" /> : null}
                                <Text style={stickyFooterStyles.actionButtonText}>{footerCtaState.label}</Text>
                            </View>
                        </Pressable>
                    </View>
                ),
            },
        }
    }, [
        footerCtaState.busy,
        footerCtaState.disabled,
        footerCtaState.label,
        headerCenterSlot,
        headerTitle,
        paymentScreenStyles,
        shouldShowFooter,
        stickyFooterStyles,
    ])

    const awaiting = phase === "processing" || phase === "waiting" || (phase === "select" && Boolean(routeOrderId))
    const showForm = Boolean(!transferring && CheckoutForm && (phase === "review" || (selection ? awaiting : phase === "select" && !params.orderId && !params.submitted)))
    useApplyScreenTemplate("feed", paymentChromeTemplate, !showForm)

    // One budget for create, status, legacy adoption and all backoffs, including a stalled fetch.
    useEffect(() => {
        if (!awaiting) return
        deadline.current ??= Date.now() + CHECKOUT_WAIT_MS
        const timer = setTimeout(() => {
            paymentStatusRequestIdRef.current += 1
            legacyResumeId.current = null
            readOnlyResume.current = true
            setSubmitting(false)
            setLoadingOrder(false)
            setPhase("timeout")
        }, Math.max(0, deadline.current - Date.now()))
        return () => { clearTimeout(timer); deadline.current = null }
    }, [awaiting])

    useEffect(() => {
        if (routeOrderId || order || hasAutoStartedRef.current || phase !== "select") return
        if (params.submitted && !params.orderId) {
            setPhase("timeout")
            return
        }
        if (CheckoutForm && params.orderId == null) return
        if (params.orderId != null || !routePaymentMethod) {
            hasAutoStartedRef.current = true
            router.replace(params.orderId != null ? ROUTES.profileHistory : ROUTES.checkout)
            return
        }
        if (loading || loadingOrder || !canContinue) return
        hasAutoStartedRef.current = true
        void handleStartPayment(routePaymentMethod)
    }, [CheckoutForm, params.submitted, canContinue, handleStartPayment, loading, loadingOrder, order, params.orderId, phase, routeOrderId, routePaymentMethod])

    useEffect(() => {
        if (!order?.id || payment || submitting || phase !== "select") {
            return
        }

        const method = resolvePaymentMethod(order.payment_method)
        const readOnly = readOnlyResume.current || params.submitted === "1"
            || hasManagerSignal(order) || order.status_code === "preparing"
            || Boolean(order.payment_provider) || order.is_canceled || order.status_code === "processing" || order.status_code === "checkout_failed" || Boolean(order.checkout_issue)
            || order.is_paid || order.is_shipped || Boolean(order.payment_invoice_id) || order.history_bucket === "completed"
        if (!readOnly && !method) {
            setPhase("failure")
            setErrorMessage(t("payment.failureMessage"))
            return
        }
        const requestId = ++paymentStatusRequestIdRef.current
        const active = () => paymentStatusRequestIdRef.current === requestId && withinDeadline()
        legacyResumeId.current = readOnly ? null : order.id
        setPhase("processing")
        void (async () => {
            try {
                const next = await readOrResume(order.id, method ?? selectedMethod, active)
                if (next) await applyPaymentStatus(next, order, method ?? selectedMethod, active)
            } catch (error) {
                if (!active()) return
                if (isTemporaryStatusError(error)) {
                    setPhase("waiting")
                    return
                }
                setErrorMessage(getErrorMessage(error, t("payment.statusCheckFailed")))
                setPhase("failure")
            }
        })()
    }, [applyPaymentStatus, order, payment, phase, params.submitted, readOrResume, selectedMethod, submitting, t])

    useEffect(() => {
        const orderId = payment?.order_id ?? order?.id
        if (!order || !orderId || (phase !== "waiting" && phase !== "sbp" && phase !== "timeout")) return
        let active = true
        const generation = paymentStatusRequestIdRef.current
        const current = () => active && generation === paymentStatusRequestIdRef.current && withinDeadline()
        const afterDeadline = phase === "timeout"
        let delay = afterDeadline ? 5000 : 3000
        let timer: ReturnType<typeof setTimeout>
        const poll = async () => {
            if (!current()) return
            if (AppState.currentState === "background") {
                timer = setTimeout(poll, delay)
                return
            }
            try {
                const next = afterDeadline ? await readSubmittedOrder(orderId, 8000)
                    : await readOrResume(orderId, resolvedPaymentMethod, current)
                if (!current() || !next) return
                const nextPhase = await applyPaymentStatus(next, order, resolvedPaymentMethod, current, afterDeadline)
                if (nextPhase !== phase) return
                delay = Math.min(15000, delay + 1000)
            } catch (error) {
                if (!current()) return
                if (error instanceof ApiError && error.status >= 400 && error.status < 500 && !isTemporaryStatusError(error)) {
                    setErrorMessage(getErrorMessage(error, t("payment.statusCheckFailed")))
                    setPhase("failure")
                    return
                }
                delay = Math.min(30000, delay * 2)
            }
            if (active) timer = setTimeout(poll, delay)
        }
        timer = setTimeout(poll, delay)
        return () => { active = false; clearTimeout(timer) }
    }, [applyPaymentStatus, order, payment?.order_id, phase, readOrResume, resolvedPaymentMethod, t])

    useEffect(() => {
        if (phase !== "sbp" || !payment?.expires_at) return
        const remaining = Date.parse(payment.expires_at) - Date.now()
        // A long-lived QR is also checked by each status read.
        if (remaining > 2_147_483_647) return
        const timer = setTimeout(() => setPhase("waiting"), Math.max(0, remaining))
        return () => clearTimeout(timer)
    }, [payment?.expires_at, phase])

    useEffect(() => {
        setIsQrVisualReady(false)
        setIsQrImageFailed(false)
    }, [phase, qrSourceUri])

    useEffect(() => {
        if (phase !== "sbp" || qrLinkTarget || isQrVisualReady) return
        const timer = setTimeout(() => {
            setPhase("timeout")
        }, QR_IMAGE_LOAD_MS)
        return () => clearTimeout(timer)
    }, [phase, qrLinkTarget, qrSourceUri, isQrVisualReady])

    const managerChecking = payment?.manager_handoff_reason === "payment_reconciliation" || payment?.manager_handoff_reason === "order_reconciliation"
    const managerPaymentAccepted = payment?.manager_handoff_reason === "payment_reconciliation"
        && payment.manager_handoff_confirmed === true
    useEffect(() => {
        const shouldPlayCelebrate = phase === "success" || (phase === "pending" && !managerChecking)
        if (!shouldPlayCelebrate) {
            confettiProgress.stopAnimation()
            confettiProgress.setValue(0)
            return
        }

        confettiProgress.setValue(0)
        Animated.timing(confettiProgress, {
            toValue: 1,
            duration: 1500,
            easing: Easing.out(Easing.cubic),
            useNativeDriver: true,
        }).start()

    }, [confettiProgress, managerChecking, phase])

    const renderConfettiOverlay = () => (
        <View pointerEvents="none" style={paymentScreenStyles.confettiLayer}>
            {CONFETTI_PIECES.map((piece, index) => {
                const inputStart = Math.max(0.001, piece.delay / 1500)
                const inputMid = Math.min(inputStart + 0.2, 0.85)
                const translateY = confettiProgress.interpolate({
                    inputRange: [0, inputStart, 1],
                    outputRange: [0, 0, piece.travel],
                })
                const translateX = confettiProgress.interpolate({
                    inputRange: [0, 1],
                    outputRange: [0, piece.drift],
                })
                const rotate = confettiProgress.interpolate({
                    inputRange: [0, 1],
                    outputRange: ["0deg", piece.rotation],
                })
                const opacity = confettiProgress.interpolate({
                    inputRange: [0, inputStart, inputMid, 1],
                    outputRange: [0, 0, 1, 0],
                })

                return (
                    <Animated.View
                        key={`${piece.left}-${index}`}
                        style={[
                            paymentScreenStyles.confettiPiece,
                            {
                                backgroundColor: piece.color,
                                height: piece.size * 1.6,
                                left: `${piece.left}%`,
                                opacity,
                                top: piece.top,
                                transform: [{ translateX }, { translateY }, { rotate }],
                                width: piece.size,
                            },
                        ]}
                    />
                )
            })}
        </View>
    )

    const renderVisualCard = () => {
        if (receiptUnderReview) return (
            <View style={paymentScreenStyles.visualCard} accessibilityLiveRegion="polite">
                <View style={paymentScreenStyles.failureVisualBody}>
                    <Text accessibilityRole="header" style={paymentScreenStyles.sectionTitle}>{t("payment.managerReceiptTitle")}</Text>
                    <Text style={paymentScreenStyles.stateText}>{t("payment.managerPaymentReview")}</Text>
                </View>
            </View>
        )
        if (revisedAmount) return (
            <View style={paymentScreenStyles.visualCard} accessibilityLiveRegion="polite">
                <View style={paymentScreenStyles.failureVisualBody}>
                    <Text accessibilityRole="header" style={paymentScreenStyles.sectionTitle}>{t("payment.checkoutUnconfirmed")}</Text>
                    <Text style={paymentScreenStyles.stateText}>{t("payment.managerOrderReview")}</Text>
                </View>
            </View>
        )
        if (transferring) return (
            <View style={paymentScreenStyles.visualCard} accessibilityLiveRegion="polite">
                <View style={paymentScreenStyles.failureVisualBody}>
                    <Text accessibilityRole="header" style={paymentScreenStyles.sectionTitle}>{t("payment.managerTransferring")}</Text>
                    <Text style={paymentScreenStyles.stateText}>{t("payment.managerTransferWait")}</Text>
                </View>
            </View>
        )
        if (phase === "sbp" && (qrLinkTarget || shouldRenderQrImage)) {
            return (
                <View style={[paymentScreenStyles.visualCard, paymentScreenStyles.visualCardQROnly]}>
                    <View style={[paymentScreenStyles.visualWrap, paymentScreenStyles.visualWrapQROnly]}>
                        <Pressable
                            accessibilityRole={qrLinkTarget ? "link" : "image"}
                            accessibilityLabel={qrLinkTarget ? t("payment.tapToPayPlaceholder") : undefined}
                            disabled={!qrLinkTarget}
                            onPress={openQrLink}
                            style={({ pressed }) => [
                                paymentScreenStyles.qrFrame,
                                paymentScreenStyles.qrFrameQROnly,
                                pressed && qrLinkTarget && paymentScreenStyles.qrFramePressed,
                            ]}
                        >
                            {shouldRenderQrImage ? (
                                <Image
                                    key={qrSourceUri}
                                    resizeMode="contain"
                                    source={qrImageSource!}
                                    style={paymentScreenStyles.qrImage}
                                    onError={() => {
                                        setIsQrImageFailed(true)
                                        if (!qrLinkTarget) {
                                            setErrorMessage(t("payment.qrLoadFailed"))
                                            setPhase("failure")
                                        }
                                        setIsQrVisualReady(true)
                                    }}
                                    onLoad={() => {
                                        setIsQrImageFailed(false)
                                        setIsQrVisualReady(true)
                                    }}
                                />
                            ) : localQr ? (
                                <View style={paymentScreenStyles.qrImage} testID="sbp-local-qr">
                                    <SvgXml xml={localQr} width="100%" height="100%" />
                                </View>
                            ) : (
                                <View style={paymentScreenStyles.qrPlaceholder}>
                                    <Text style={paymentScreenStyles.qrPlaceholderText}>
                                        {t("payment.tapToPayPlaceholder")}
                                    </Text>
                                </View>
                            )}
                        </Pressable>
                    </View>
                </View>
            )
        }

        if (phase === "success") {
            const successMessage = resolvedPaymentMethod === "later"
                ? t("payment.successLaterMessage")
                : t("payment.successPaidMessage")

            return (
                <View style={paymentScreenStyles.visualCard}>
                    {renderConfettiOverlay()}
                    <View style={[paymentScreenStyles.visualWrap, paymentScreenStyles.successVisualWrap]}>
                        {STICKERS.cherryCongrats.kind === "lottie" ? (
                            <LottieView
                                autoPlay
                                loop
                                source={STICKERS.cherryCongrats.source}
                                style={paymentScreenStyles.successAnimation}
                            />
                        ) : (
                            <View style={paymentScreenStyles.visualPlaceholder} />
                        )}
                        <View style={paymentScreenStyles.successCopy}>
                            <Text style={paymentScreenStyles.successBadge}>
                                {resolvedOrderStatusLabel ?? t("payment.successEyebrow")}
                            </Text>
                            <Text style={paymentScreenStyles.successTitle}>{t("payment.successTitle")}</Text>
                            <Text style={paymentScreenStyles.successMessage}>{successMessage}</Text>
                        </View>
                    </View>
                </View>
            )
        }

        if (phase === "pending") {
            if (managerChecking && !managerPaymentAccepted) return (
                <View style={paymentScreenStyles.visualCard}>
                    <View style={paymentScreenStyles.failureVisualBody}>
                        <Text style={paymentScreenStyles.sectionTitle}>{t("payment.managerCheckingTitle")}</Text>
                        <Text style={paymentScreenStyles.stateText}>{t(managerMessage(payment))}</Text>
                    </View>
                </View>
            )
            return (
                <View style={paymentScreenStyles.visualCard}>
                    {renderConfettiOverlay()}
                    <View style={[paymentScreenStyles.visualWrap, paymentScreenStyles.successVisualWrap]}>
                        {STICKERS.cherryCongrats.kind === "lottie" ? (
                            <LottieView
                                autoPlay
                                loop
                                source={STICKERS.cherryCongrats.source}
                                style={paymentScreenStyles.successAnimation}
                            />
                        ) : (
                            <View style={paymentScreenStyles.visualPlaceholder} />
                        )}
                        <View style={paymentScreenStyles.successCopy}>
                            <Text style={paymentScreenStyles.successBadge}>
                                {resolvedOrderStatusLabel ?? t("payment.pending")}
                            </Text>
                            <Text style={paymentScreenStyles.successTitle}>
                                {t(managerPaymentAccepted ? "payment.managerPaymentTransferredTitle" : "payment.pendingLaterTitle")}
                            </Text>
                            <Text style={paymentScreenStyles.successMessage}>
                                {t(managerPaymentAccepted ? "payment.managerPaymentTransferredMessage" : managerMessage(payment))}
                            </Text>
                        </View>
                    </View>
                </View>
            )
        }

        if (phase === "failure" || phase === "timeout") {
            return (
                <View style={paymentScreenStyles.visualCard}>
                    <View style={paymentScreenStyles.failureVisualBody}>
                        <Text style={paymentScreenStyles.sectionTitle}>
                            {phase === "timeout" || checkoutFailed ? t("payment.checkoutUnconfirmed") : t("payment.failureTitle")}
                        </Text>
                        <Text style={paymentScreenStyles.stateText}>{phase === "timeout"
                            ? t(order || routeOrderId ? "payment.settlementWaitingTimeout" : requestKey ? "payment.lostOrderReceipt" : "payment.checkHistoryOnDisconnect")
                            : errorMessage ?? t("payment.checkoutReview")}</Text>
                        {browserCheckoutOffered && !order ? (
                            <Pressable
                                accessibilityRole="button"
                                disabled={openingBrowserCheckout}
                                style={paymentScreenStyles.primaryButton}
                                onPress={() => {
                                    setOpeningBrowserCheckout(true)
                                    void openBrowserCheckout()
                                        .catch(() => Alert.alert(t("payment.title"), t("payment.browserCheckoutFailed")))
                                        .finally(() => setOpeningBrowserCheckout(false))
                                }}
                            >
                                <Text style={paymentScreenStyles.primaryButtonText}>{t("payment.browserCheckout")}</Text>
                            </Pressable>
                        ) : null}
                    </View>
                </View>
            )
        }

        return null
    }

    const renderSummaryCard = () => {
        if (!hasResolvedOrderInfo) {
            return null
        }

        const renderSectionHeader = (title: string, expanded: boolean, onPress: () => void) => (
            <Pressable
                accessibilityRole="button"
                onPress={onPress}
                style={({ pressed }) => [
                    paymentScreenStyles.sectionToggle,
                    pressed && paymentScreenStyles.sectionTogglePressed,
                ]}
            >
                <Text style={paymentScreenStyles.sectionToggleTitle}>{title}</Text>
                <Text
                    style={[
                        paymentScreenStyles.sectionToggleArrow,
                        expanded && paymentScreenStyles.sectionToggleArrowExpanded,
                    ]}
                >
                    ⌄
                </Text>
            </Pressable>
        )

        const balance = companyOrder?.payment_revision_pending ? null : confirmedBalanceAmount(order, payment)
        const discounts = companyOrder ? [] : orderDiscountRows(order?.checkout_snapshot)
        const positions = companyOrder
            ? companyOrder.items.map(item => ({
                key: item.line_id, quantity: item.quantity, name: item.name, total: item.line_rubles, image: null,
            }))
            : resolvedItems.map(item => ({
                key: `${item.id}-${item.variant_id}`, quantity: item.quantity, name: item.product_name,
                total: item.line_total, image: item.image_url,
            }))
        const renderPriceSummary = (withDivider = true) => {
            if (!basketSubtotalLabel && !deliveryTotalLabel && !totalLabel) {
                return null
            }

            return (
                <>
                    {withDivider ? <View style={paymentScreenStyles.footerDivider} /> : null}
                    <View style={paymentScreenStyles.footerPriceColumn}>
                        {basketSubtotalLabel ? (
                            <View style={paymentScreenStyles.footerPriceRow}>
                                <Text style={paymentScreenStyles.footerPriceLabel}>{t("checkout.basketSubtotalLabel")}</Text>
                                <Text style={paymentScreenStyles.footerPriceValue}>{basketSubtotalLabel}</Text>
                            </View>
                        ) : null}
                        {deliveryTotalLabel ? (
                            <View style={paymentScreenStyles.footerPriceRow}>
                                <Text style={paymentScreenStyles.footerPriceLabel}>{t("checkout.deliveryCostLabel")}</Text>
                                <Text style={paymentScreenStyles.footerPriceValue}>{deliveryTotalLabel}</Text>
                            </View>
                        ) : null}
                        {discounts.map((discount, i) => <View key={i} style={paymentScreenStyles.footerPriceRow}>
                            <Text style={paymentScreenStyles.footerPriceLabel}>{formatAppliedDiscount(discount, t)}</Text>
                            <Text style={paymentScreenStyles.footerPriceValue}>−{formatMoney(discount.amount, order?.currency)}</Text>
                        </View>)}
                        {balance !== null ? <View style={paymentScreenStyles.footerPriceRow}>
                            <Text style={paymentScreenStyles.footerPriceLabel}>{t("checkout.invoiceBalance")}</Text>
                            <Text style={paymentScreenStyles.footerPriceValue}>−{formatMoney(balance, order?.currency)}</Text>
                        </View> : null}
                        {totalLabel ? (
                            <View style={[paymentScreenStyles.footerPriceRow, paymentScreenStyles.footerPriceRowTotal]}>
                                <Text style={paymentScreenStyles.footerPriceLabelStrong}>{t("checkout.grandTotalLabel")}</Text>
                                <Text style={paymentScreenStyles.footerPriceValueStrong}>{totalLabel}</Text>
                            </View>
                        ) : null}
                    </View>
                </>
            )
        }

        return (
            <View style={paymentScreenStyles.summaryCard}>
                <View onLayout={handleSectionLayout("items")} style={paymentScreenStyles.summarySectionCard}>
                    {renderSectionHeader(t("payment.positionsTitle"), isItemsExpanded, () => {
                        handleToggleSection("items")
                    })}
                    {isItemsExpanded ? (
                        <View style={paymentScreenStyles.sectionBody}>
                            <View style={paymentScreenStyles.footerCompositionSection}>
                                <View style={paymentScreenStyles.footerCompositionList}>
                                    {positions.map((item) => {
                                        const lineTotalLabel = formatMoney(
                                            Number(item.total),
                                            order?.currency ?? orderDraft?.currency ?? "RUB",
                                        )

                                        return (
                                            <View key={item.key} style={paymentScreenStyles.footerCompositionRow}>
                                                {item.image ? <Image
                                                    resizeMode="cover"
                                                    source={{ uri: item.image }}
                                                    style={paymentScreenStyles.footerCompositionImage}
                                                /> : null}
                                                <View style={paymentScreenStyles.footerCompositionBody}>
                                                    <Text numberOfLines={1} style={paymentScreenStyles.footerCompositionTitle}>
                                                        {item.name}
                                                    </Text>
                                                </View>
                                                <Text style={paymentScreenStyles.footerCompositionMeta}>
                                                    {item.quantity}x
                                                </Text>
                                                <Text style={paymentScreenStyles.footerCompositionPrice}>{lineTotalLabel ?? "—"}</Text>
                                            </View>
                                        )
                                    })}
                                </View>
                                {renderPriceSummary()}
                            </View>
                        </View>
                    ) : (
                        <View style={paymentScreenStyles.sectionBody}>
                            {renderPriceSummary(false)}
                        </View>
                    )}
                </View>

                <View onLayout={handleSectionLayout("contact")} style={paymentScreenStyles.summarySectionCard}>
                    {renderSectionHeader(t("payment.contactInfoTitle"), isContactExpanded, () => {
                        handleToggleSection("contact")
                    })}
                    {isContactExpanded ? (
                        <View style={paymentScreenStyles.sectionBody}>
                            <View style={paymentScreenStyles.footerInfoCard}>
                                <View style={paymentScreenStyles.footerInfoColumn}>
                                    <View style={paymentScreenStyles.footerInfoSectionSlim}>
                                        <Text numberOfLines={1} style={paymentScreenStyles.footerPrimaryLine}>
                                            {recipientLabel}
                                        </Text>
                                        <Text numberOfLines={3} style={paymentScreenStyles.footerSecondaryLine}>
                                            {deliveryLabel}
                                        </Text>
                                        {companyOrder?.recipient_phone ? <Text style={paymentScreenStyles.footerSecondaryLine}>
                                            {companyOrder.recipient_phone}
                                        </Text> : null}
                                        {companyOrder?.tracking_number ? <Text style={paymentScreenStyles.footerSecondaryLine}>
                                            {t("payment.trackingLabel")}: {companyOrder.tracking_number}
                                        </Text> : null}
                                        {companyOrder?.fulfillment && companyOrder.fulfillment.returns_count > 0 ? <Text style={paymentScreenStyles.footerSecondaryLine}>
                                            {t("payment.goodsReturnLabel")}: {formatMoney(Number(companyOrder.fulfillment.goods_return_rubles), companyOrder.currency)}
                                        </Text> : null}
                                        {companyOrder?.fulfillment && Number(companyOrder.fulfillment.refunded_rubles) > 0 ? <Text style={paymentScreenStyles.footerSecondaryLine}>
                                            {t("payment.refundRecordedLabel")}: {formatMoney(Number(companyOrder.fulfillment.refunded_rubles), companyOrder.currency)}
                                        </Text> : null}
                                    </View>
                                </View>
                            </View>
                        </View>
                    ) : null}
                </View>
            </View>
        )
    }

    const renderMissingState = () => (
        <View style={paymentScreenStyles.card}>
            <Text style={paymentScreenStyles.sectionTitle}>{t("payment.orderMissingTitle")}</Text>
            <Text style={paymentScreenStyles.stateText}>{missingStateMessage}</Text>
            <Pressable
                accessibilityRole="button"
                onPress={openCheckout}
                style={({ pressed }) => [
                    paymentScreenStyles.primaryButton,
                    pressed && paymentScreenStyles.primaryButtonPressed,
                ]}
            >
                <Text style={paymentScreenStyles.primaryButtonText}>{t("payment.backToCheckout")}</Text>
            </Pressable>
        </View>
    )

    if (showForm && CheckoutForm) return (
        <View style={paymentScreenStyles.container} pointerEvents={awaiting ? "none" : "auto"}>
            <CheckoutForm busy={awaiting} preparingQr={preparingQr} orderDraft={orderDraft} basketSource={basketSource} draftSource={draftSource}
                onSubmit={input => handleStartPayment(input.method, input)} />
        </View>
    )

    return (
        <View style={paymentScreenStyles.container}>
            <ScrollView
                contentContainerStyle={[
                    paymentScreenStyles.content,
                    phase === "sbp" ? paymentScreenStyles.contentQROnly : null,
                ]}
                ref={scrollRef}
                style={paymentScreenStyles.scrollView}
            >
                {phase === "select" && (error || orderLoadError) && !loading && !loadingOrder && !orderDraft && !order ? (
                    renderMissingState()
                ) : !routeOrderId && !loading && !loadingOrder && !hasResolvedOrderInfo && phase === "select" ? (
                    renderMissingState()
                ) : (
                    <>
                        {renderVisualCard()}
                        {!awaiting && !transferring && order ? renderSummaryCard() : null}
                    </>
                )}
            </ScrollView>
        </View>
    )
}
