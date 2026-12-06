const assert = require("node:assert/strict")
const { setImmediate } = require("node:timers")
const test = require("node:test")
const load = require("./load-ts.cjs")

const noop = () => {}
const identity = value => value
const tick = () => new Promise(resolve => setImmediate(resolve))
function deferred() {
    let resolve
    const promise = new Promise(done => { resolve = done })
    return { promise, resolve }
}
const routes = { checkout: "/checkout", payment: "/payment", profileHistory: "/history", discover: "/shop" }
const routeParams = load("utils/route-params.ts")
const constants = load("screens/checkout/checkout-screen.constants.ts")
const utils = load("screens/checkout/checkout-screen.utils.ts", {
    "@/screens/checkout/checkout-screen.constants": constants,
    "@/services/api/delivery": {}, "@/utils/order-drafts": {}, "@/utils/errors": {},
    "@/utils/formatting": { formatMoney: String }, "@/utils/route-params": routeParams,
})
const basket = {
    id: 11, currency: "RUB", grand_total: "100", total_amount: "100", delivery_total: "0",
    items: [{ id: 3, variant_id: 4, quantity: 1, unit_price: "100", line_total: "100", product: { id: 5, name: "Item" }, variant: {} }],
    recipient: { id: 9, name: "Anna", surname: "Test", phone: "+79111111111", email: "recipient@example.test" },
    delivery_address: { id: 7, full_address: "Test address" },
}
const draft = utils.buildCheckoutDraftFromBasket(basket)
const paymentState = load("screens/payment/payment-state.ts")
const historyUtils = load("screens/profile/profile-history-screen.utils.ts")
class ApiError extends Error {}

// Run screen effects with persistent hook slots, without an Expo bridge or a live payments endpoint.
function screenHooks() {
    const slots = []
    let index, effects
    const same = (a, b) => a && b && a.length === b.length && a.every((v, i) => Object.is(v, b[i]))
    const hooks = {
        useState(initial) {
            const i = index++
            if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial
            return [slots[i], update => { slots[i] = typeof update === "function" ? update(slots[i]) : update }]
        },
        useRef(initial) { return slots[index++] ??= { current: initial } },
        useMemo(fn, deps) {
            const i = index++
            if (!same(slots[i]?.deps, deps)) slots[i] = { deps, value: fn() }
            return slots[i].value
        },
        useCallback(fn, deps) { return hooks.useMemo(() => fn, deps) },
        useEffect(fn, deps) {
            const i = index++
            if (!same(slots[i]?.deps, deps)) effects.push(() => {
                slots[i]?.cleanup?.()
                slots[i] = { deps, cleanup: fn() }
            })
        },
    }
    return { hooks, render(screen) {
        index = 0
        effects = []
        const view = screen()
        for (const run of effects) run()
        return view
    }, unmount() { for (const slot of slots) slot?.cleanup?.() } }
}

function nodes(root) {
    if (root == null || typeof root === "boolean") return []
    if (Array.isArray(root)) return root.flatMap(nodes)
    return [root, ...(root.props ? nodes(root.props.children) : [])]
}

function mount(t, page, { guest = false, platform = "ios", params = {}, status, createError, onPost, recoverOrder,
    orderFields, beforeCreate, readOrder, promoBinding, pricing, trackChrome, translate = identity } = {}) {
    const calls = [], pushes = [], links = [], alerts = [], budgets = []
    const { hooks, render, unmount } = screenHooks()
    const form = screenHooks()
    t.after(form.unmount)
    t.after(unmount)
    const appState = { currentState: "active" }
    const email = load("screens/checkout/guest-checkout-email.ts")
    const order = { ...draft, id: 42, order_number: "A42", checkout_snapshot: {}, payment_method: params.paymentMethod ?? "sbp", ...orderFields }
    const create = async (kind, body, timeoutMs) => {
        budgets.push(timeoutMs)
        calls.push([kind, body])
        const error = typeof createError === "function" ? createError() : createError
        if (error) throw error
        await beforeCreate
        const created = { ...order, payment_method: body.payment_method }
        return kind === "guest" ? { order: created } : created
    }
    const api = load("services/api/payments.ts", {
        "@/services/api/request-deadline": load("services/api/request-deadline.ts"),
        "@/services/api/constants": { ENDPOINTS: { PAYMENTS: "/payments" } },
        "@/services/api/client": {
            ApiError,
            apiGet: async (path, query, opts) => { budgets.push(opts.timeoutMs); calls.push([path, query]); return status() },
            apiPost: async (path, body) => { calls.push([path, body]); return onPost?.() },
        },
    })
    const native = Object.fromEntries(["ActivityIndicator", "Image", "Modal", "Pressable", "ScrollView", "Text", "TextInput", "View"].map(k => [k, k]))
    let footer, tree
    const navigation = { setParams: patch => Object.assign(params, patch) }
    const mocks = {
        react: hooks,
        "react-native": { ...native, FlatList: "FlatList", useWindowDimensions: () => ({ width: 390 }),
            AppState: appState, Platform: { OS: platform }, Keyboard: {}, StyleSheet: { create: identity },
            Alert: { alert: (...args) => alerts.push(args) },
            Linking: { openURL: async url => { links.push(url); throw new Error("No bank app") } },
            Animated: { Value: class { stopAnimation() {} setValue() {} interpolate() {} }, View: "AnimatedView", timing: () => ({ start: noop }) },
            Easing: { out: identity },
        },
        "expo-router": { useLocalSearchParams: () => params, useNavigation: () => navigation, useFocusEffect: fn => hooks.useEffect(fn, [fn]),
            router: { push: route => pushes.push(route), replace: route => pushes.push(route), setParams: patch => Object.assign(params, patch) } },
        "expo-clipboard": {}, "lottie-react-native": "Lottie",
        "@react-native-picker/picker": { Picker: { Item: "Item" } },
        "react-native-safe-area-context": { useSafeAreaInsets: () => ({ top: 0, bottom: 0 }) },
        "@/constants/routes": { ROUTES: routes }, "@/constants/stickers": { STICKERS: { cherryCongrats: {}, orderHistoryEmpty: {} } },
        "@/hooks/basket/use-basket": { useBasket: () => ({ basket: pricing?.basket ?? basket, reload: pricing?.reloadBasket }) },
        "@/hooks/basket/basket-store": { clearBasketSnapshot: noop },
        "@/hooks/order-draft/use-order-draft": { useOrderDraft: () => ({ orderDraft: draft, reload: pricing?.reloadDraft }) },
        "@/providers/auth-provider": { useAuth: () => ({ isReady: true, isAuthenticated: !guest, acceptSession: noop,
            user: recoverOrder && !guest ? { id: 98 } : undefined }) },
        "@/providers/language-provider": { useLanguage: () => ({ t: translate, language: "ru" }) },
        "@/providers/theme-provider": { useTheme: () => ({ palette: {} }) },
        "@/hooks/use-theme-styles": { useThemeStyles: () => ({}) },
        "@/components/templates/screen-template.hooks": { useApplyScreenTemplate: (_, chrome, enabled = true) => { if (enabled) footer = chrome?.slots?.footer } },
        "@/hooks/basket/use-basket-mutations": { useBasketMutations: () => ({}) },
        "@/hooks/basket/use-order-benefits": { useOrderBenefits: () => ({ data: guest ? null : { stacked_discount_options: [], ...pricing?.quote } }) },
        "@/hooks/products/use-infinite-product-catalog": { useInfiniteProductCatalog: () => ({ products: [] }) },
        "@/hooks/recommendations/use-recommendations": { useRecommendations: () => ({ products: [] }) },
        "@/hooks/shared/use-async-data": { useAsyncData: () => ({ data: null, reload: noop }) },
        "@/screens/checkout/checkout-screen.constants": constants, "@/screens/checkout/checkout-screen.utils": utils,
        "@/screens/checkout/guest-checkout-email": email,
        "@/screens/checkout/use-checkout-recipient-selection": { useCheckoutRecipientSelection: (_, recipient) => ({ recipient }) },
        "@/services/api/client": { ApiError }, "@/services/api/payments": api,
        "@/services/api/guest": { createGuestOrder: async (body, ms) => create("guest", body, ms), isGuestPhoneExistsError: () => false },
        "@/utils/uuid": load("utils/uuid.ts"),
        "@/screens/payment/payment-qr-svg": load("screens/payment/payment-qr-svg.ts", { "qrcode-generator": { default: require("qrcode-generator") } }),
        "react-native-svg": { SvgXml: "SvgXml" },
        "@/services/api/orders": { createOrder: async (body, ms) => create("member", body, ms), getOrder: async () => readOrder?.() ?? order,
            getOrderByRequest: async key => {
                calls.push(["recover", key])
                if (!recoverOrder) throw new Error("Not committed")
                return recoverOrder(key, order)
            } },
        "@/services/auth/session": { getAuthTokens: () => null },
        "@/services/guest-cart": { clearGuestCart: async () => {} },
        "@/services/notifications/startup-notices": { queueStartupNotice: noop },
        "@/screens/payment/payment-state": paymentState,
        "@/screens/profile/profile-history-screen.utils": historyUtils, "./profile-history-screen.utils": historyUtils,
        "./profile-history-screen.styles": {}, "react-native-calendars": { LocaleConfig: { locales: {} } },
        "@/hooks/shared/use-paginated-data": { usePaginatedData: () => ({ items: [order], reload: noop }) },
        "@/components/content/recent-order-drafts-rail.utils": { getModeBadgeStyle: noop },
        "@/utils/quoted-item-price": load("utils/quoted-item-price.ts"),
        "@/utils/discount-display": { confirmedBalanceAmount: () => null, orderDiscountRows: () => [] },
        "@/utils/errors": { getErrorMessage: e => e.message, showBackendErrorAlert: noop },
        "@/services/browser-checkout": { canOfferBrowserCheckout: () => false, openBrowserCheckout: noop },
        "@/utils/route-params": routeParams, "@/theme/spacing": { spacing: {} },
    }
    for (const path of [
        "components/content/content-rail", "components/content/content.styles", "components/footer/sticky-footer.styles",
        "components/platform/app-form-layout", "components/platform/app-picker", "hooks/basket/basket-draft-editing-store",
        "hooks/delivery/delivery-address-selection-store", "hooks/delivery/delivery-country-selection-store",
        "hooks/delivery/delivery-point-selection-store", "hooks/order-draft/order-draft-store",
        "screens/cart/cart-screen.utils", "screens/cart/order-promo", "screens/cart/confirm-promo-binding", "screens/checkout/checkout-address-picker",
        "screens/checkout/checkout-screen.styles", "screens/payment/payment-screen.styles", "components/platform/app-calendar",
        "components/content/content-tab-bar", "components/content/empty-state", "components/templates/catalog-template",
        "services/api/basket", "services/api/benefits", "services/api/order-drafts", "services/api/users", "services/notifications/order-status-notifications",
    ]) mocks["@/" + path] = {}
    if (promoBinding) {
        const getProfile = () => {}
        let profile = { reward_program: "bonus", referrer_promo_code: null }
        mocks["@/services/api/users"] = { getMyReferralProfile: getProfile,
            bindMyReferrerCode: async code => { calls.push(["bind", code]); return { referrer_promo_code: "Хрюн_Слим" } } }
        mocks["@/screens/cart/confirm-promo-binding"] = { confirmPromoBinding: async () => true }
        mocks["@/hooks/shared/use-async-data"] = { useAsyncData: ({ fetcher }) => fetcher === getProfile
            ? { data: profile, setData: update => { profile = update(profile) }, reload: noop }
            : { data: null, reload: noop } }
    }
    let chromeWrites = 0
    const chromeHooks = runtime => load("components/templates/screen-template.hooks.ts", {
        react: { ...runtime, useLayoutEffect: runtime.useEffect },
        "@/providers/screen-template-provider": { useScreenTemplate: () => ({ setScreenTemplate: noop }) },
        "@/providers/screen-chrome-template-provider": { useScreenChromeTemplate: () => ({ setScreenChromeTemplate: publish }) },
    })
    function publish(template) { chromeWrites++; footer = template?.slots?.footer }
    const formMocks = { ...mocks, react: form.hooks }
    if (trackChrome) {
        const styles = {}, benefits = { stacked_discount_options: [], cash_total: "59.75", welcome_balance_rubles: "100.00" }
        formMocks["@/hooks/basket/use-order-benefits"] = { useOrderBenefits: () => ({ data: benefits }) }
        formMocks["@/hooks/use-theme-styles"] = mocks["@/hooks/use-theme-styles"] = { useThemeStyles: () => styles }
        mocks["@/hooks/order-draft/use-order-draft"] = { useOrderDraft: () => ({ orderDraft: draft, reload: async () => draft }) }
        mocks["@/components/templates/screen-template.hooks"] = chromeHooks(hooks)
        formMocks["@/components/templates/screen-template.hooks"] = chromeHooks(form.hooks)
    }
    const CheckoutForm = page === "checkout" && load("screens/checkout/checkout-screen.tsx", formMocks).default
    const screen = load(page === "history" ? "screens/profile/profile-history-screen.tsx"
        : "screens/payment/payment-screen.tsx", mocks).default
    return {
        render() {
            tree = render(() => screen({ CheckoutForm }))
            const child = CheckoutForm && nodes(tree).find(n => n.type === CheckoutForm)
            if (child) tree = form.render(() => CheckoutForm(child.props))
        },
        chromeWrites: () => chromeWrites,
        elements: () => nodes(tree),
        historyCard() {
            const list = nodes(tree).find(n => n.type === "FlatList")
            const card = list.props.renderItem({ item: list.props.data[0] }).props.children
            return nodes(render(() => card.type(card.props)))
        },
        footer: () => nodes(footer),
        cta() {
            const buttons = nodes(footer).filter(n => n.props?.accessibilityRole === "button")
            assert.equal(buttons.length, 1, "one checkout footer action")
            return buttons[0].props
        },
        calls, pushes, links, alerts, email, appState, budgets,
    }
}

test("applying a code directly in checkout binds before choosing payment or creating an order", async t => {
    const app = mount(t, "checkout", { promoBinding: true })
    const field = () => app.elements().find(n => n.props?.placeholder === "checkout.promoCodePlaceholder")
    app.render()
    field().props.onChangeText("хрюн_слим")
    app.render()
    app.cta().onPress()
    await tick()
    app.render()
    assert.deepEqual(app.calls, [["bind", "хрюн_слим"]])
    assert.equal(field().props.editable, false)
    assert.equal(field().props.value, "Хрюн_Слим")
    assert.deepEqual(app.pushes, [])
})

test("native checkout waits for the method alert, can be cancelled, and submits the selected method only once", async t => {
    for (const platform of ["android", "ios"]) for (const guest of [true, false]) {
        const app = mount(t, "checkout", { guest, platform, status: () => ({ order_id: 42, checkout_progress: "processing" }) })
        app.render()
        assert.equal(app.elements().some(n => n.props?.accessibilityRole === "radio"), false)
        assert.deepEqual(app.pushes, [])
        assert.equal(app.cta().accessibilityLabel, "checkout.payCta")
        const input = app.elements().find(n => n.props?.accessibilityLabel === "payment.recoveryEmail")
        if (guest) {
            for (const invalid of ["", "buyer @example.test"]) {
                input.props.onChangeText(invalid)
                app.render()
                app.cta().onPress()
                app.render()
                assert.deepEqual(app.pushes, [])
                assert.ok(app.elements().includes("auth.error.invalidEmail"))
                assert.equal(app.email.getGuestCheckoutEmail(), "")
            }
            input.props.onChangeText(" buyer@example.test ")
            app.render()
        } else {
            assert.equal(input, undefined)
            app.email.setGuestCheckoutEmail("old@example.test")
        }
        assert.equal(app.alerts.length, 0)
        app.cta().onPress()
        app.cta().onPress()
        assert.equal(app.alerts.length, 1)
        assert.equal(app.alerts[0][0], "checkout.paymentMethodTitle")
        const buttons = app.alerts[0][2]
        assert.deepEqual(buttons.map(b => b.text), ["checkout.paymentMethodCancel", "payment.methodLaterTitle", "payment.methodSbpTitle"])
        buttons[0].onPress()
        app.cta().onPress()
        app.alerts[1][3].onDismiss()
        assert.deepEqual(app.pushes, [])
        assert.deepEqual(app.calls, [])
        const method = guest ? "later" : "sbp"
        app.cta().onPress()
        const button = app.alerts[2][2][guest ? 1 : 2]
        button.onPress()
        button.onPress()
        app.cta().onPress()
        await tick()
        app.render()
        assert.deepEqual(app.pushes, [])
        assert.deepEqual(app.calls.map(([path]) => path), [guest ? "guest" : "member", "/payments/status"])
        assert.equal(app.calls[0][1].payment_method, method)
        assert.equal(app.cta().disabled, true)
        assert.equal(app.footer().includes("payment.processingSbp"), method === "sbp")
        assert.ok(app.elements().includes("checkout.positionsTitle"))
    }
})

test("web checkout keeps an inline method selector", async t => {
    const app = mount(t, "checkout", { platform: "web", status: () => ({ order_id: 42, checkout_progress: "processing" }) })
    app.render()
    const radios = app.elements().filter(n => n.props?.accessibilityRole === "radio")
    assert.equal(radios.length, 2)
    radios[1].props.onPress()
    app.render()
    app.cta().onPress()
    await tick()
    app.render()
    assert.deepEqual(app.pushes, [])
    assert.equal(app.calls[0][1].payment_method, "later")
    assert.equal(app.cta().accessibilityLabel, "payment.processingOrder")
    assert.deepEqual(app.alerts, [])
})

test("new checkout schedules work on order creation; background/foreground recovery only reads that order", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    for (const [guest, method] of [[true, "later"], [false, "sbp"]]) {
        const state = { order_id: 42, payment_method: method, payment_status: "pending", checkout_progress: "processing" }
        let failRead = true
        const app = mount(t, "payment", { guest, params: { paymentMethod: method }, status: () => {
            if (failRead) { failRead = false; throw new TypeError("Lost connection") }
            return { ...state }
        } })
        app.email.setGuestCheckoutEmail("Buyer@example.test")
        app.render()
        await tick()
        app.render()
        assert.equal(app.calls[0][0], guest ? "guest" : "member")
        const body = app.calls[0][1]
        assert.equal(body.automatic_checkout, true)
        assert.ok(!Object.hasOwn(body, "expected_total_kopecks"), "legacy route has no displayed checkout quote")
        assert.equal(body.payment_method, method)
        if (guest) {
            assert.equal(body.buyer_email, "buyer@example.test")
            assert.equal(body.recipient.email, basket.recipient.email)
            assert.equal(app.email.getGuestCheckoutEmail(), "")
        }
        const query = { order_id: 42, automatic_checkout: true, accept_pending_amount: true }
        assert.deepEqual(app.calls.slice(1), [["/payments/status", query]])
        assert.equal(app.cta().accessibilityLabel, method === "sbp" ? "payment.processingSbp" : "payment.processingOrder")
        app.appState.currentState = "background"
        t.mock.timers.tick(4_000)
        await tick()
        assert.equal(app.calls.length, 2)
        app.appState.currentState = "active"
        t.mock.timers.tick(4_000)
        await tick()
        app.render()
        Object.assign(state, { checkout_progress: null, status_code: "created", ms_reservation_confirmed: true, invoice_id: method === "sbp" ? "ready" : null,
            qr_url: method === "sbp" ? "https://example.test/pay" : null })
        t.mock.timers.tick(4_000)
        await tick()
        app.render()
        assert.deepEqual(app.calls.slice(1), Array.from({ length: 3 }, () => ["/payments/status", query]))
        if (guest) {
            assert.ok(app.elements().includes("payment.pendingLaterMessage"))
            assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
        } else {
            assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
            assert.equal(app.cta().disabled, false)
            app.cta().onPress()
            await tick()
            assert.deepEqual(app.links, [state.qr_url])
            assert.ok(app.alerts.flat().includes("payment.linkOnlyFailed"))
        }
    }
})

test("a fresh order is not submitted again even when the status read has no job marker yet", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    const app = mount(t, "payment", { params: { paymentMethod: "sbp" }, status: () => ({
        order_id: 42, payment_method: "sbp", payment_status: "draft", is_paid: false,
    }) })
    app.render()
    await tick()
    app.render()
    t.mock.timers.tick(4_000)
    await tick()
    app.render()
    assert.deepEqual(app.calls.map(([path]) => path), ["member", "/payments/status", "/payments/status"])
    assert.ok(app.calls.slice(1).every(([, query]) => query.order_id === 42))
})

test("unknown member create outcome checks the request without offering another submit", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    const app = mount(t, "payment", { params: { paymentMethod: "sbp" }, createError: new TypeError("Disconnected") })
    app.render()
    await tick()
    app.render()
    await tick()
    t.mock.timers.tick(60_000)
    app.render()
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.lostOrderReceipt"))
    assert.notEqual(app.cta().accessibilityLabel, "payment.retry")
    app.cta().onPress()
    await tick()
    app.render()
    assert.equal(app.calls[0][0], "member")
    assert.ok(app.calls.slice(1).length >= 2)
    assert.ok(app.calls.slice(1).every(c => c[0] === "recover" && c[1] === app.calls[0][1].checkout_request_id))
})

test("history adopts an old unscheduled draft once, but stored jobs, review and bank failures never auto-submit", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    for (const scenario of ["legacy", "job", "review", "retry", "legacy retry", "no retry"]) {
        const status = {
            order_id: 42, payment_method: "sbp",
            payment_status: scenario.includes("retry") ? "error" : "draft",
            checkout_progress: scenario === "job" ? "processing" : scenario === "review" ? "needs_review" : null,
            can_retry: scenario === "retry" || scenario === "legacy retry" || scenario === "review",
            ...(scenario === "retry" ? { sbp_retries_left: 2, invoice_id: "1234" } : {}),
        }
        const app = mount(t, "payment", { params: { orderId: "42" }, status: () => status,
            onPost: () => ({ ...status, checkout_progress: "processing" }) })
        app.render()
        await tick()
        app.render()
        await tick()
        app.render()
        const paths = () => app.calls.map(c => c[0])
        assert.deepEqual(paths(), scenario === "legacy" ? ["/payments/status", "/payments/create"] : ["/payments/status"])
        if (scenario === "review") assert.ok(app.elements().includes("payment.checkoutReview"))
        if (scenario === "retry") {
            assert.equal(app.cta().accessibilityLabel, "payment.retryWithCount")
            app.cta().onPress()
            app.cta().onPress()
            await tick()
        } else assert.notEqual(app.cta().accessibilityLabel, "payment.retry")
        const posts = app.calls.filter(([path]) => path === "/payments/create")
        assert.equal(posts.length, Number(scenario === "legacy" || scenario === "retry"))
        for (const [, body] of posts) assert.deepEqual(body, { order_id: 42, payment_method: "sbp", automatic_checkout: true,
            ...(scenario === "retry" ? { retry_sbp_invoice_id: "1234" } : {}) })
    }
})

test("all three checkout dictionaries have distinct recovery guidance and no manual invoice instructions", () => {
    const { translate } = load("i18n/translations.ts")
    for (const [index, lang] of ["ru", "en", "kz"].entries()) {
        assert.equal(translate("checkout.payCta", lang), ["Оформить", "Place order", "Тапсырыс беру"][index])
        for (const key of ["payment.checkoutReview", "payment.checkHistoryOnDisconnect", "payment.bankLinkFailed",
            "payment.checkoutUnconfirmed", "payment.qrLoadFailed", "payment.linkOnlyFailed",
            "payment.pendingLaterTitle", "payment.pendingLaterMessage", "payment.tapToPayPlaceholder",
            "payment.settlementWaitingTimeout", "payment.invoiceStillPreparing", "payment.checkInvoice", "checkout.automaticBalanceHint"]) {
            const value = translate(key, lang)
            assert.ok(value && value !== key, key)
            if (lang !== "ru") assert.notEqual(value, translate(key, "ru"), key + " must not fall back to Russian")
            assert.doesNotMatch(value, /invoice|(?<![а-яё])сч[её]т|шот/i)
        }
        assert.match(translate("payment.bankLinkFailed", lang), /QR/)
        assert.doesNotMatch(translate("payment.checkoutReview", lang), /поддержк|support|қолдау/i)
        assert.match(translate("payment.pendingLaterMessage", lang), /менеджер|manager/i)
        assert.match(translate("payment.pending", lang), /менеджер|manager/i)
        assert.match(translate("payment.checkHistoryOnDisconnect", lang), /истори|history|тарих/i)
    }
})

const { translate } = load("i18n/translations.ts")
const issue = {
    code: "MS_429", message: "МойСклад временно ограничил число запросов (429). Не удалось получить страну для заказа.",
    retrying: true, retry_until: "2026-11-28T14:37:00Z",
}
const reason = issue.code + ": " + issue.message

test("checkout keeps its form and one disabled indicator while create or status is outstanding", async t => {
    const receipt = deferred(), status = deferred()
    const app = mount(t, "checkout", {
        platform: "web", beforeCreate: receipt.promise, orderFields: { status_code: "processing" }, status: () => status.promise,
    })
    app.render()
    const place = app.cta().onPress
    place()
    place()
    app.render()
    assert.equal(app.cta().accessibilityLabel, "payment.processingSbp")
    assert.ok(app.footer().includes("payment.processingSbp"))
    assert.ok(app.footer().some(n => n.type === "ActivityIndicator"))
    assert.equal(app.cta().disabled, true)
    assert.ok(app.elements().includes("checkout.positionsTitle"))
    receipt.resolve()
    await tick()
    app.render()
    assert.ok(app.footer().includes("payment.processingSbp"))
    assert.ok(app.elements().includes("checkout.positionsTitle"))
    assert.ok(!app.elements().includes("profile.history.statusMessage.processing"))
    assert.deepEqual(app.pushes, [])
    status.resolve({ order_id: 42, status_code: "checkout_failed", checkout_issue: { ...issue, retrying: false } })
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.checkoutReview"))
    assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "/payments/status"])
})

test("history cards keep the number, untruncated reason and code together in every locale", t => {
    assert.ok(historyUtils.getStatusCodesForBucket("active").includes("processing"))
    assert.ok(historyUtils.getStatusCodesForBucket("active").includes("checkout_failed"))
    for (const lang of ["ru", "en", "kz"]) for (const code of ["processing", "checkout_failed"]) {
        const tr = key => translate(key, lang)
        const problem = { ...issue, retrying: code === "processing" }
        const app = mount(t, "history", { orderFields: { status_code: code, checkout_issue: problem }, translate: tr })
        app.render()
        const card = app.historyCard()
        assert.ok(card.includes("#A42"))
        const reasonText = card.find(n => n.type === "Text" && n.props.children === reason)
        assert.ok(reasonText)
        assert.equal(reasonText.props.numberOfLines, undefined)
        const button = card.find(n => n.props?.accessibilityRole === "button")
        assert.ok(button.props.accessibilityLabel.includes("#A42"))
        assert.ok(button.props.accessibilityLabel.includes(reason))
        for (const key of [historyUtils.ORDER_STATUS_LABEL_KEYS[code], historyUtils.ORDER_STATUS_MESSAGE_KEYS[code]]) {
            assert.ok(card.includes(tr(key)))
            if (lang !== "ru") assert.notEqual(tr(key), translate(key, "ru"))
        }
        assert.ok(!card.includes(tr("profile.history.status.created")))
        assert.equal(card.includes(historyUtils.checkoutRetryMessage(issue, tr)), problem.retrying)
        button.props.onPress()
        assert.deepEqual(app.pushes, [{ pathname: routes.payment, params: { orderId: "42" } }])
    }
})

test("history labels the EP code as a system code until MoySklad assigns a number", t => {
    const systemCode = "EP-TEST42"
    const app = mount(t, "history", { orderFields: { order_code: systemCode, order_number: systemCode }, translate: key => translate(key, "ru") })
    app.render()
    const card = app.historyCard()
    const label = translate("payment.systemOrderCode", "ru")
    assert.ok(card.includes(label))
    assert.ok(card.includes(systemCode))
    assert.ok(!card.includes(`#${systemCode}`))
    assert.ok(card.find(n => n.props?.accessibilityRole === "button").props.accessibilityLabel.includes(`${label}: ${systemCode}`))
})

test("reopened processing orders only read status: transient failures and retries never post and a terminal rejection stops polling", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    let read = 0
    const app = mount(t, "payment", {
        params: { orderId: "42" }, orderFields: { status_code: "processing", checkout_issue: issue },
        status: () => {
            if (++read === 1) throw new TypeError("lost connection")
            if (read === 2) return { order_id: 42, payment_status: "draft" }
            return { order_id: 42, payment_status: "error", can_retry: true, status_code: "checkout_failed",
                checkout_issue: { ...issue, retrying: false } }
        },
    })
    app.render()
    await tick()
    app.render()
    await tick()
    app.render()
    for (let i = 0; i < 2; i++) {
        assert.ok(!app.elements().includes(reason))
        assert.ok(!app.elements().includes("profile.history.statusMessage.processing"))
        assert.equal(app.cta().accessibilityLabel, "payment.processingSbp")
        assert.ok(app.footer().includes("payment.processingSbp"))
        t.mock.timers.tick(4_000)
        await tick()
        app.render()
    }
    assert.ok(!app.elements().includes(reason))
    assert.ok(app.elements().includes("payment.checkoutReview"))
    assert.ok(!app.elements().includes("profile.history.retryUntil"))
    assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
    t.mock.timers.tick(3_600_000)
    await tick()
    assert.deepEqual(app.calls.map(c => c[0]), Array(3).fill("/payments/status"))
})

test("a completed status replaces stale processing and clears the reason without resubmitting", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    for (const paymentHasStatusCode of [false, true]) {
        let state = "processing"
        const app = mount(t, "payment", {
            params: { orderId: "42" }, readOrder: () => ({ ...draft, id: 42, order_number: "A42", payment_method: "later",
                status_code: state, payment_provider: state === "created" ? "manager" : null, payment_status: "pending",
                checkout_issue: state === "processing" ? issue : null }),
            status: () => ({ order_id: 42, payment_method: "later", payment_status: "pending", can_retry: false,
                ms_reservation_confirmed: state === "created",
                ...(paymentHasStatusCode ? { status_code: state } : {}),
                checkout_progress: state === "processing" ? "processing" : null, checkout_issue: state === "processing" ? issue : null }),
        })
        app.render()
        await tick()
        app.render()
        await tick()
        app.render()
        assert.ok(!app.elements().includes(reason))
        state = "created"
        t.mock.timers.tick(4_000)
        await tick()
        app.render()
        assert.ok(app.elements().includes("profile.history.status.created"))
        assert.ok(app.elements().includes("payment.pendingLaterTitle"))
        assert.ok(!app.elements().includes(reason))
        assert.deepEqual(app.calls.map(c => c[0]), ["/payments/status", "/payments/status"])
    }
})

test("payment-only lifecycle markers prevent legacy adoption and bank retry, even with stale draft flags", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    for (const code of ["processing", "checkout_failed"]) {
        const app = mount(t, "payment", { params: { orderId: "42" }, orderFields: { status_code: "created" },
            status: () => ({ order_id: 42, status_code: code, payment_status: "draft", can_retry: true,
                checkout_issue: { ...issue, retrying: code === "processing" } }) })
        app.render()
        await tick()
        app.render()
        await tick()
        app.render()
        assert.ok(!app.elements().includes(reason))
        assert.ok(!app.elements().includes("profile.history.status.created"))
        assert.equal(app.cta().accessibilityLabel, code === "processing" ? "payment.processingSbp" : "route.profileHistory")
        assert.deepEqual(app.calls.map(c => c[0]), ["/payments/status"])
    }
})

test("retry guidance uses the supplied cutoff, falls back to one hour, and disappears when retries stop", () => {
    for (const lang of ["ru", "en", "kz"]) {
        const tr = key => translate(key, lang)
        const cutoff = historyUtils.checkoutRetryMessage(issue, tr)
        assert.match(cutoff, /\d{1,2}:\d{2}/)
        assert.ok(!cutoff.includes("{time}"))
        for (const retry_until of [null, "not a timestamp"]) {
            assert.equal(historyUtils.checkoutRetryMessage({ ...issue, retry_until }, tr), tr("profile.history.retryWindow"))
        }
        assert.equal(historyUtils.checkoutRetryMessage({ ...issue, retrying: false }, tr), null)
        assert.equal(historyUtils.checkoutRetryMessage(null, tr), null)
    }
})

test("a confirmed created order without an invoice is not adopted as an unscheduled draft", async t => {
    const app = mount(t, "payment", {
        params: { orderId: "42" }, orderFields: { status_code: "created", payment_method: "later" },
        status: () => ({ order_id: 42, status_code: "created", payment_method: "later", payment_status: "pending", ms_reservation_confirmed: true }),
    })
    app.render()
    await tick()
    app.render()
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.pendingLaterTitle"))
    assert.deepEqual(app.calls.map(c => c[0]), ["/payments/status"])
})

test("recovering a legacy status read can adopt once; losing the POST response never replays it", async t => {
    t.mock.timers.enable({ apis: ["setTimeout"] })
    let reads = 0
    const app = mount(t, "payment", {
        params: { orderId: "42" },
        status: () => {
            if (++reads === 1) throw Object.assign(new ApiError("Offline"), { status: 0 })
            if (reads === 2) throw Object.assign(new ApiError("Not ready"), {
                status: 409, body: { detail: { code: "settlement_pending" } },
            })
            return { order_id: 42, payment_status: "draft", payment_method: "sbp" }
        },
        onPost: () => { throw Object.assign(new ApiError("Gateway timeout"), { status: 504 }) },
    })
    app.render()
    await tick()
    app.render()
    await tick()
    app.render()
    for (const delay of [3_000, 6_000, 7_000]) {
        t.mock.timers.tick(delay)
        await tick()
        app.render()
    }
    assert.deepEqual(app.calls.map(c => c[0]), ["/payments/status", "/payments/status", "/payments/create",
        "/payments/status", "/payments/status"])
    assert.deepEqual(app.calls[2][1], { order_id: 42, payment_method: "sbp", automatic_checkout: true })
    assert.equal(app.cta().accessibilityLabel, "payment.processingSbp")
})

test("Android checkout with delivery, recipient and welcome settles chrome context renders before and after submit", async t => {
    const first = deferred()
    const app = mount(t, "checkout", { trackChrome: true, platform: "android", status: () => first.promise })
    function settleChrome() {
        // Publishing a footer rerenders both context consumers, just as the provider does.
        for (let render = 0; render < 8; render++) {
            const before = app.chromeWrites()
            app.render()
            if (before === app.chromeWrites()) return
        }
        assert.fail("checkout continuously republishes its own chrome")
    }
    settleChrome()
    assert.equal(app.cta().accessibilityLabel, "checkout.payCta")
    app.cta().onPress()
    app.alerts[0][2][2].onPress()
    await tick()
    settleChrome()
    assert.equal(app.cta().disabled, true)
    first.resolve({ order_id: 42, payment_method: "sbp", qr_url: "https://qr.nspk.ru/test" })
    await tick()
    settleChrome()
    assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
    app.cta().onPress()
    await tick()
    assert.deepEqual(app.links, ["https://qr.nspk.ru/test"])
})

test("native confirmation pins precisely the displayed quote even if prices change while the alert is open", async t => {
    const pricing = { quote: { cash_total: "93.47" } }
    const app = mount(t, "checkout", { pricing, status: () => ({ order_id: 42, checkout_progress: "processing" }) })
    app.render()
    app.cta().onPress()
    assert.equal(app.alerts[0][1], "93.47\n\npayment.methodSbpDescription")
    pricing.quote.cash_total = "101.10"
    app.render()
    app.alerts[0][2][2].onPress()
    await tick()
    assert.equal(app.calls[0][1].expected_total_kopecks, 9347)
})

test("a changed total refreshes the correct source; only a new confirmation submits the new price", async t => {
    for (const source of ["guest", "basket", "draft"]) {
        const guest = source === "guest"
        let rejected = false, refreshes = 0
        const pricing = { quote: { cash_total: "99.05" }, basket: { ...basket, grand_total: "99.05" } }
        pricing[source === "draft" ? "reloadDraft" : "reloadBasket"] = async () => {
            refreshes++
            pricing.quote = { cash_total: "103.52" }
            pricing.basket = { ...pricing.basket, grand_total: "103.52" }
            return source === "draft" ? draft : pricing.basket
        }
        const app = mount(t, "checkout", { guest, platform: "web", pricing,
            params: source === "draft" ? { draftId: "11" } : {},
            createError: () => {
                if (rejected) return null
                rejected = true
                return Object.assign(new ApiError("changed"), { status: 409, body: { detail: { code: "checkout_total_changed" } } })
            },
            status: () => ({ order_id: 42, checkout_progress: "processing" }),
        })
        app.render()
        if (guest) {
            app.elements().find(n => n.props?.accessibilityLabel === "payment.recoveryEmail").props.onChangeText("buyer@example.test")
            app.render()
        }
        app.cta().onPress()
        app.render()
        await tick()
        app.render()
        assert.equal(refreshes, 1)
        assert.deepEqual(app.calls.map(c => c[0]), [guest ? "guest" : "member"])
        assert.equal(app.calls[0][1].expected_total_kopecks, 9905)
        assert.ok(app.footer().includes("checkout.reviewChangedTotal"))
        assert.ok(app.footer().includes("103.52"))
        assert.equal(app.cta().disabled, false)
        app.cta().onPress()
        await tick()
        app.render()
        assert.deepEqual(app.calls.map(c => c[0]), [guest ? "guest" : "member", guest ? "guest" : "member", "/payments/status"])
        assert.equal(app.calls[1][1].expected_total_kopecks, 10352)
    }
})

test("an authoritative conflict total can be confirmed even before the delivery preview catches up", async t => {
    let attempts = 0
    const app = mount(t, "checkout", { platform: "web",
        pricing: { quote: { cash_total: "120.50" }, reloadBasket: async () => basket },
        createError: () => ++attempts === 1 ? Object.assign(new ApiError("changed"), {
            status: 409, body: { detail: { code: "checkout_total_changed", total_kopecks: 12575 } },
        }) : null,
        status: () => ({ order_id: 42, checkout_progress: "processing" }),
    })
    app.render()
    app.cta().onPress()
    await tick()
    app.render()
    assert.deepEqual(app.calls.map(c => c[0]), ["member"])
    assert.ok(app.footer().includes("125.75"))
    assert.ok(!app.footer().includes("checkout.deliveryCostLabel"))
    app.cta().onPress()
    await tick()
    assert.deepEqual(app.calls.filter(c => c[0] === "member").map(c => c[1].expected_total_kopecks), [12050, 12575])
})

test("after a price conflict a stale or failed refresh can only refresh, never submit", async t => {
    let reloads = 0
    const app = mount(t, "checkout", { platform: "web", pricing: {
        quote: { cash_total: "0.00" }, reloadBasket: async () => ++reloads === 1 ? null : basket,
    }, createError: Object.assign(new ApiError("changed"), { status: 409, body: { detail: { code: "checkout_total_changed" } } }) })
    app.render()
    app.cta().onPress()
    app.render()
    await tick()
    app.render()
    assert.equal(app.calls[0][1].expected_total_kopecks, 0)
    for (let i = 0; i < 2; i++) {
        assert.equal(app.cta().accessibilityLabel, "checkout.refreshTotal")
        app.cta().onPress()
        await tick()
        app.render()
    }
    assert.equal(reloads, 3)
    assert.deepEqual(app.calls.map(c => c[0]), ["member"])
})

test("checkout leaves its form only for a bank link or a verified manager handoff", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    for (const method of ["sbp", "later"]) {
        let ready = false
        const app = mount(t, "checkout", { platform: "web", status: () => ({
            order_id: 42, payment_status: "pending", payment_method: method,
            invoice_id: method === "sbp" ? "bank" : null, ms_reservation_confirmed: true,
            status_code: ready ? "created" : undefined, amount_rubles: null,
            qr_url: ready && method === "sbp" ? "https://qr.nspk.ru/test" : null,
        }) })
        app.render()
        app.elements().filter(n => n.props?.accessibilityRole === "radio")[Number(method === "later")].props.onPress()
        app.render()
        app.cta().onPress()
        await tick()
        app.render()
        assert.equal(app.cta().disabled, true)
        assert.ok(app.elements().includes("checkout.positionsTitle"))
        assert.ok(!app.elements().includes("payment.pendingLaterTitle"))
        ready = true
        t.mock.timers.tick(3_000)
        await tick()
        app.render()
        assert.equal(app.cta().accessibilityLabel, method === "sbp" ? "payment.tapToPayPlaceholder" : "route.profileHistory")
        assert.equal(app.elements().includes("payment.pendingLaterTitle"), method === "later")
        assert.ok(!app.elements().includes("checkout.grandTotalLabel"))
        assert.deepEqual(app.calls.map(c => c[0]), ["member", "/payments/status", "/payments/status"])
    }
})

test("an SBP checkout handed to a manager ends without a QR, payable amount or second checkout", async t => {
    const app = mount(t, "checkout", { platform: "web", status: () => ({
        order_id: 42, payment_status: "pending", payment_method: "later", manager_review: true,
        ms_reservation_confirmed: true, status_code: "created", amount_rubles: null, invoice_id: null,
    }) })
    app.render()
    app.elements().filter(n => n.props?.accessibilityRole === "radio")[0].props.onPress()
    app.render()
    app.cta().onPress()
    await tick()
    app.render()
    assert.equal(app.calls[0][1].payment_method, "sbp")
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "/payments/status"])
    assert.ok(app.elements().includes("payment.managerBalanceReview"))
    assert.ok(!app.elements().includes("checkout.grandTotalLabel"))
    assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
})

test("one minute ends the blocking wait, not the order: only a confirmed status announces handoff", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    let routed = false
    let confirmed = false
    const app = mount(t, "checkout", { platform: "web", status: () => ({
        order_id: 42, manager_review: routed, manager_handoff_reason: confirmed ? "qr_timeout" : null,
        payment_method: confirmed ? "later" : "sbp", checkout_progress: confirmed ? null : "processing",
        payment_status: "pending", status_code: confirmed ? "created" : undefined,
        amount_rubles: null, ms_reservation_confirmed: false,
    }) })
    app.render()
    app.cta().onPress()
    app.render()
    await tick()
    app.render()
    t.mock.timers.tick(59_999)
    await tick()
    app.render()
    assert.equal(app.cta().accessibilityLabel, "payment.processingSbp")
    t.mock.timers.tick(1)
    app.render()
    assert.equal(app.cta().accessibilityLabel, "payment.checkInvoice")
    assert.ok(!app.footer().includes("payment.processingSbp"))
    assert.ok(!app.elements().includes("payment.pendingLaterTitle"))
    assert.ok(!app.elements().includes("payment.managerTransferring"))
    routed = true
    t.mock.timers.tick(5_000)
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.managerTransferring"))
    assert.ok(app.elements().includes("payment.managerTransferWait"))
    assert.ok(!app.elements().includes("payment.managerQrTimeout"))
    assert.ok(!app.elements().includes("checkout.grandTotalLabel"))
    confirmed = true
    t.mock.timers.tick(6_000)
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.managerQrTimeout"))
    assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
    assert.ok(!app.elements().includes("checkout.grandTotalLabel"))
    assert.equal(app.calls[0][0], "member")
    assert.ok(app.calls.slice(1).every(([path, query]) => path === "/payments/status" && query.order_id === 42))
})

test("bank review revokes the displayed QR and even a captured pay action for the same invoice", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    const state = { order_id: 42, payment_status: "pending", payment_method: "sbp", status_code: "invoice_sent",
        invoice_id: "same-bank-invoice", qr_url: "https://example.test/pay", qr_image: "https://example.test/qr.png" }
    const app = mount(t, "payment", { params: { orderId: "42", submitted: "1" }, status: () => ({ ...state }) })
    for (let i = 0; i < 3; i++) { app.render(); await tick() }
    app.render()
    const oldPay = app.cta().onPress
    assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
    Object.assign(state, { manager_review: true, manager_handoff_reason: "payment_reconciliation",
        status_code: "processing", can_retry: true, payment_method: "later", amount_rubles: null })
    t.mock.timers.tick(3_000)
    await tick()
    oldPay()
    app.render()
    assert.deepEqual(app.links, [])
    assert.ok(!app.elements().some(n => n.props?.source?.uri === state.qr_image))
    assert.ok(app.elements().includes("payment.managerTransferring"))
    assert.ok(!app.elements().includes("payment.managerPaymentReview"))
    state.status_code = "waiting_response"
    t.mock.timers.tick(3_000)
    await tick()
    app.render()
    assert.ok(app.elements().includes("payment.managerPaymentReview"))
    assert.equal(app.cta().accessibilityLabel, "route.profileHistory")
    assert.ok(app.calls.every(([path, query]) => path === "/payments/status" && query.order_id === 42))
})

test("history distinguishes confirmed manager reasons from preparation without guessing a total", t => {
    for (const [reason, key] of Object.entries({ qr_timeout: "payment.managerQrTimeout",
        payment_reconciliation: "payment.managerPaymentReview", order_reconciliation: "payment.managerOrderReview",
        selected_manager: "payment.pendingLaterMessage" })) {
        for (const ready of [false, true]) {
            const app = mount(t, "history", { orderFields: { payment_method: "later", payment_status: "pending",
                status_code: ready ? "created" : "preparing", manager_review: true, manager_handoff_reason: reason,
                grand_total: "123", amount_rubles: null } })
            app.render()
            assert.equal(app.historyCard().includes(key), ready)
            assert.equal(app.historyCard().includes("payment.managerTransferring"), !ready)
            assert.ok(!app.historyCard().includes("checkout.grandTotalLabel"))
        }
    }
})

test("one deadline includes creation and a stalled status read; checking again recovers only the saved order", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    const receipt = deferred(), firstRead = deferred()
    const params = {}
    let reads = 0
    const app = mount(t, "checkout", { platform: "web", params, beforeCreate: receipt.promise,
        status: () => ++reads === 1 ? firstRead.promise : {
            order_id: 42, payment_method: "sbp", invoice_id: "bank", qr_url: "https://example.test/pay",
        } })
    app.render()
    app.cta().onPress()
    app.render()
    t.mock.timers.tick(12_000)
    receipt.resolve()
    await tick()
    app.render()
    assert.equal(params.orderId, "42")
    assert.deepEqual(app.budgets, [60_000, 48_000])
    t.mock.timers.tick(48_000)
    app.render()
    assert.ok(app.elements().includes("payment.settlementWaitingTimeout"))
    assert.equal(app.cta().accessibilityLabel, "payment.checkInvoice")
    firstRead.resolve({ order_id: 42, is_paid: true })
    await tick()
    app.render()
    assert.ok(!app.elements().includes("payment.successTitle"))
    assert.equal(reads, 1)
    app.cta().onPress()
    app.render()
    await tick()
    app.render()
    assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "/payments/status", "/payments/status"])
})

test("lost member receipt resolves the original order by request ID, without another create", async t => {
    const params = {}
    const app = mount(t, "checkout", { platform: "web", params, createError: new TypeError("Offline"),
        recoverOrder: (key, stored) => {
            assert.equal(key, app.calls[0][1].checkout_request_id)
            return { ...stored, user_id: 98 }
        },
        status: () => ({ order_id: 42, is_paid: false, payment_method: "sbp", payment_status: "pending",
            invoice_id: "bank", qr_url: "https://example.test/pay", status_code: "invoice_sent" }),
    })
    app.render()
    app.cta().onPress()
    for (let i = 0; i < 6; i++) { await tick(); app.render() }
    assert.equal(params.orderId, "42")
    assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
    assert.ok(app.elements().some(n => n.props?.testID === "sbp-local-qr"))
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "recover", "/payments/status"])
})

test("an order still committing after a disconnect is recovered automatically with reads only", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    const params = {}
    let lookups = 0
    const app = mount(t, "checkout", { platform: "web", params, createError: new TypeError("offline"),
        recoverOrder: (_, stored) => {
            if (++lookups === 1) throw Object.assign(new ApiError("not committed yet"), { status: 404 })
            return { ...stored, user_id: 98 }
        },
        status: () => ({ order_id: 42, payment_method: "sbp", invoice_id: "bank", payment_status: "pending",
            qr_url: "https://example.test/pay", status_code: "invoice_sent" }),
    })
    app.render()
    app.cta().onPress()
    for (let i = 0; i < 3; i++) { await tick(); app.render() }
    assert.ok(app.elements().includes("checkout.positionsTitle"))
    assert.equal(lookups, 1)
    t.mock.timers.tick(750)
    for (let i = 0; i < 6; i++) { await tick(); app.render() }
    assert.equal(params.orderId, "42")
    assert.equal(app.cta().accessibilityLabel, "payment.tapToPayPlaceholder")
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "recover", "recover", "/payments/status"])
})

test("request lookup neither recovers another user's order nor grants guest access", async t => {
    const key = "23124fd4-1ed7-4631-9739-14fd58b2c73b"
    for (const guest of [false, true]) {
        const params = { requestId: key, submitted: "1" }
        const app = mount(t, "checkout", { guest, params, recoverOrder: (_, stored) => ({ ...stored, user_id: 99 }) })
        for (let i = 0; i < 4; i++) { app.render(); await tick() }
        assert.equal(params.orderId, undefined)
        assert.deepEqual(app.calls, guest ? [] : [["recover", key]])
    }
})

test("unknown creation times out without replay, including on reload; a late receipt is recoverable", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    const receipt = deferred(), params = {}
    const app = mount(t, "checkout", { platform: "web", params, beforeCreate: receipt.promise,
        status: () => assert.fail("no status read after timeout") })
    app.render()
    app.cta().onPress()
    app.render()
    t.mock.timers.tick(60_000)
    app.render()
    assert.ok(app.elements().includes("payment.lostOrderReceipt"))
    const reopened = mount(t, "checkout", { params: { ...params } })
    reopened.render()
    reopened.render()
    assert.ok(reopened.elements().includes("payment.lostOrderReceipt"))
    assert.deepEqual(reopened.calls, [["recover", params.requestId]])
    receipt.resolve()
    await tick()
    app.render()
    assert.equal(params.orderId, "42")
    assert.equal(app.cta().accessibilityLabel, "payment.checkInvoice")
    assert.deepEqual(app.calls.map(c => c[0]), ["member", "recover"])

    const saved = mount(t, "checkout", { params: { ...params }, status: () => ({
        order_id: 42, payment_status: "draft", payment_method: "sbp",
    }) })
    saved.render()
    await tick()
    saved.render()
    await tick()
    saved.render()
    assert.deepEqual(saved.calls.map(c => c[0]), ["/payments/status"])
    t.mock.timers.tick(60_000)
    await tick()
    saved.render()
    assert.ok(saved.elements().includes("payment.settlementWaitingTimeout"))
    assert.ok(saved.calls.every(([path, query]) => path === "/payments/status" && query.order_id === 42))
})

test("a broken image without a payment link gives a failure, and an expired QR stops being payable", async t => {
    t.mock.timers.enable({ apis: ["Date", "setTimeout"] })
    for (const broken of [true, false]) {
        const app = mount(t, "payment", { params: { orderId: "42", submitted: "1" }, status: () => ({
            order_id: 42, payment_method: "sbp", payment_status: "pending", invoice_id: "bank",
            expires_at: new Date(Date.now() + 1_000).toISOString(),
            qr_image: "https://example.test/media/qr.png", qr_url: broken ? null : "https://example.test/pay",
        }) })
        app.render()
        await tick()
        app.render()
        await tick()
        app.render()
        const image = app.elements().find(n => n.type === "Image" && n.props.onError)
        assert.ok(image)
        if (broken) {
            image.props.onError()
            app.render()
            assert.ok(app.elements().includes("payment.qrLoadFailed"))
        } else {
            const open = app.cta().onPress
            t.mock.timers.tick(1_000)
            open()
            app.render()
            assert.deepEqual(app.links, [])
            assert.ok(!app.elements().some(n => n.props?.source?.uri === "https://example.test/media/qr.png"))
        }
        assert.deepEqual(app.calls.map(c => c[0]), ["/payments/status"])
    }
})

test("legacy preparing is localized in history without displaying an unconfirmed total", t => {
    for (const lang of ["ru", "en", "kz"]) {
        const tr = key => translate(key, lang)
        const app = mount(t, "history", { orderFields: { status_code: "preparing", grand_total: "123.45" }, translate: tr })
        app.render()
        const card = app.historyCard()
        assert.ok(card.includes(tr("payment.preparingOrder")))
        assert.ok(!card.includes(tr("checkout.grandTotalLabel")))
    }
})
