const assert = require("node:assert/strict")
const test = require("node:test")
const loadTs = require("./load-ts.cjs")

test("a confirmed revision displays current cash while an older QR response is cached", () => {
    const { laterCheckoutState, visibleOrderTotal } = loadTs("screens/payment/payment-state.ts")
    const order = { id: 42, payment_method: "later", payment_status: "pending", status_code: "invoice_sent",
        grand_total: "3157.62", checkout_snapshot: { ms_checkout_version: 2 }, ms_reservation_confirmed: false,
        company_order: { payment_revision_applied: true } }
    const oldQr = { order_id: 42, payment_method: "sbp", payment_status: "pending", amount_rubles: 4157.62 }
    assert.equal(visibleOrderTotal(order, oldQr), "3157.62")
    assert.equal(laterCheckoutState(order, oldQr), "ready")
    assert.equal(laterCheckoutState({ ...order, status_code: "created" }), "calculating")
})

const constants = loadTs("screens/checkout/checkout-screen.constants.ts")
const {
    buildAvailableRecipients, checkoutTotalKopecks, getProfileRecipientUpdate, getRecipientFormErrors,
    getRecipientPickerValue, getSelfRecipient, hasRecipientErrors,
    recipientPickerLabel, resolveRecipientPickerAction, updateSavedRecipientOptions,
} = loadTs("screens/checkout/checkout-screen.utils.ts", {
    "@/screens/checkout/checkout-screen.constants": constants,
    "@/services/api/delivery": {},
    "@/utils/order-drafts": {},
    "@/utils/formatting": {},
    "@/utils/route-params": {},
    "@/utils/errors": {},
})

test("checkout uses final cash or discounted goods plus delivery; missing amounts are never guessed", () => {
    const draft = { grand_total: "876.54", delivery_total: "23.46" }
    assert.equal(checkoutTotalKopecks(draft, false, null), 87654)
    assert.equal(checkoutTotalKopecks(draft, true, { cash_total: "0.00" }), 0)
    assert.equal(checkoutTotalKopecks(draft, true, { cash_total: "12.345", total_after_discounts: "123" }), 1235)
    assert.equal(checkoutTotalKopecks(draft, true, { total_after_discounts: "70.52" }), 9398)
    assert.equal(checkoutTotalKopecks(draft, true, null), undefined)
    for (const invalid of [null, undefined, "", "  ", "not money", "Infinity", "-1"]) {
        assert.equal(checkoutTotalKopecks({ ...draft, grand_total: invalid }, false, null), undefined)
        assert.equal(checkoutTotalKopecks({ ...draft, delivery_total: invalid }, true, { total_after_discounts: "20" }), undefined)
    }
})

test("saved recipients with the same name have distinct labels, even with identical contacts", () => {
    const a = { id: 1, name: "Anna", surname: "Tester", phone: "+70000000001", email: "a@example.com" }
    const b = { ...a, id: 2, phone: "+70000000002", email: "b@example.com" }
    assert.equal(recipientPickerLabel(a, [a]), "Anna Tester")
    assert.match(recipientPickerLabel(a, [a, b]), /000000001$/)
    assert.match(recipientPickerLabel(a, [a, { ...b, phone: a.phone }]), /a@example\.com$/)
    assert.match(recipientPickerLabel(a, [a, { ...a, id: 2 }]), /#1$/)
})

test("checks all required fields of the selected recipient", () => {
    const valid = { firstName: "Anna", lastName: "Tester", phone: "+7 (913) 537-23-98", email: "anna@example.com" }
    const t = (key) => key
    assert.equal(hasRecipientErrors(getRecipientFormErrors(valid, t)), false)
    for (const field of Object.keys(valid)) {
        assert.ok(getRecipientFormErrors({ ...valid, [field]: " " }, t)[field])
    }
    assert.equal(getRecipientFormErrors({ ...valid, email: "invalid" }, t).email, "checkout.recipientEmailInvalid")
})

test("for myself uses current profile and submits only the missing profile fields", () => {
    const profile = { id: 7, name: "Anna", surname: "Tester", phoneNumber: null, email: "anna@example.com" }
    assert.deepEqual(
        getProfileRecipientUpdate(
            { firstName: "Anna", lastName: "Tester", phone: "+7 (913) 537-23-98", email: "anna@example.com" },
            { phone: "required" },
        ),
        { phone_number: "+79135372398" },
    )
    assert.equal(getSelfRecipient(profile).phone, "")
    assert.equal(getSelfRecipient({ ...profile, phoneNumber: "+79135372398" }).phone, "+79135372398")
    assert.deepEqual(
        getProfileRecipientUpdate({ firstName: " Anna ", lastName: "Tester", phone: "", email: " A@EXAMPLE.COM " }, { firstName: "required", email: "required" }),
        { name: "Anna", email: "a@example.com" },
    )
})

test("only real saved selections can enter the recipient selector", () => {
    const saved = { id: 23, name: "Anna" }
    assert.deepEqual(buildAvailableRecipients(null, { recipients: [saved] }), [saved])
    assert.deepEqual(buildAvailableRecipients(saved, { recipients: [saved] }), [saved])
    assert.deepEqual(buildAvailableRecipients({ id: -1 }, { recipients: [saved] }), [saved])
    assert.deepEqual(buildAvailableRecipients(saved, null), [saved])
})

test("the native selector opens add for guests and customers without changing the saved selection", () => {
    const { ADD_NEW_RECIPIENT_VALUE, NO_RECIPIENT_VALUE, SELF_RECIPIENT_VALUE } = constants
    const saved = { id: 23, name: "Anna" }
    assert.equal(getRecipientPickerValue(null, false), NO_RECIPIENT_VALUE)
    assert.equal(getRecipientPickerValue(null, true), SELF_RECIPIENT_VALUE)
    assert.equal(getRecipientPickerValue(saved, true), 23)
    for (const [selected, authenticated] of [[NO_RECIPIENT_VALUE, false], [SELF_RECIPIENT_VALUE, true], [23, true]]) {
        assert.deepEqual(resolveRecipientPickerAction(ADD_NEW_RECIPIENT_VALUE, selected, [saved], authenticated), { type: "add" })
    }
    assert.deepEqual(resolveRecipientPickerAction("23", SELF_RECIPIENT_VALUE, [saved], true), { type: "select", recipient: saved })
    assert.deepEqual(resolveRecipientPickerAction(SELF_RECIPIENT_VALUE, 23, [saved], true), { type: "select", recipient: null })
    assert.equal(resolveRecipientPickerAction("23", 23, [saved], true), null)
})

test("merges the saved server response immediately without an options reload or duplicate", () => {
    const saved = { id: 23, name: "Anna" }
    const prior = { id: 25, name: "Maria" }
    const options = { recipients: [prior, { id: 23, name: "Old name" }], addresses: [{ id: 8 }] }
    const merged = updateSavedRecipientOptions(options, saved)
    assert.deepEqual(merged, { recipients: [saved, prior], addresses: options.addresses })
    assert.equal(getRecipientPickerValue(saved, true), 23)
    assert.equal(updateSavedRecipientOptions(merged, null), merged)
    assert.equal(updateSavedRecipientOptions(merged, { id: -1 }), merged)
})

class ApiError extends Error {
    constructor(status, body) {
        super("API error")
        this.status = status
        this.body = body
    }
}

function loadPayments(apiPost, apiGet) {
    return loadTs("services/api/payments.ts", {
        "@/services/api/request-deadline": loadTs("services/api/request-deadline.ts"),
        "@/services/api/client": { apiPost, apiGet, ApiError },
        "@/services/api/constants": { ENDPOINTS: { PAYMENTS: "/payments" } },
    })
}

const pending = () => new ApiError(409, { detail: { code: "settlement_pending" } })

const options = { isActive: () => true, onPending: () => {}, timeoutMessage: "Still preparing" }
const payload = { order_id: 42, payment_method: "sbp" }

test("invoice check and payment creation share two minutes, including manual export retry", async (t) => {
    t.mock.timers.enable({ apis: ["Date"] })
    for (const retryExport of [false, true]) {
        for (const elapsed of [90_000, 120_000]) {
            const posts = []
            const api = loadPayments(async (_, body, opts) => {
                posts.push([body, opts.timeoutMs])
                return { invoice_id: "invoice" }
            }, async (_, __, opts) => {
                assert.equal(opts.timeoutMs, 120_000)
                t.mock.timers.tick(elapsed)
                return { invoice_ready: !retryExport, export_retry_available: retryExport }
            })
            const attempt = api.createPaymentWhenReady(payload, { ...options, checkFirst: true, retryExport })
            if (elapsed === 120_000 || retryExport) await assert.rejects(attempt, api.PaymentPreparationPendingError)
            else assert.equal((await attempt).invoice_id, "invoice")
            const body = retryExport ? { ...payload, retry_export: true } : payload
            assert.deepEqual(posts, elapsed === 120_000 ? [] : [[body, 30_000]])
        }
    }
})

test("pending invoice shows waiting immediately without scheduling a second POST", async (t) => {
    t.mock.timers.enable({ apis: ["setTimeout", "Date"] })
    let posts = 0, waiting = 0
    const api = loadPayments(async () => { posts++; throw pending() })
    await assert.rejects(api.createPaymentWhenReady(payload, { ...options, onPending: () => { waiting++ } }),
        api.PaymentPreparationPendingError)
    t.mock.timers.tick(180_000)
    assert.equal(waiting, 1)
    assert.equal(posts, 1)
})

test("does not retry mismatches or ambiguous gateway errors", async () => {
    for (const error of [new ApiError(409, { detail: "invoice mismatch" }), new ApiError(503, null)]) {
        let calls = 0
        const { createPaymentWhenReady } = loadPayments(async () => { calls++; throw error })
        await assert.rejects(createPaymentWhenReady({ order_id: 42 }, {
            isActive: () => true, onPending: () => assert.fail("unexpected retry"), timeoutMessage: "not ready",
        }), (actual) => actual === error)
        assert.equal(calls, 1)
    }
})

test("checking a still missing invoice and returning from history only read status (SBP and manager)", async () => {
    for (const method of ["sbp", "later"]) {
        let gets = 0
        const api = loadPayments(() => assert.fail("must not create payment"), async (path, params) => {
            assert.equal(path, "/payments/status")
            assert.deepEqual(params, { order_id: 42, check_invoice: true, ...(method === "later" ? { accept_pending_amount: true } : {}) })
            gets++
            return { payment_status: method === "sbp" ? "draft" : "pending", invoice_ready: false }
        })
        for (let i = 0; i < 2; i++) await assert.rejects(
            api.createPaymentWhenReady({ ...payload, payment_method: method }, { ...options, checkFirst: true }),
            api.PaymentPreparationPendingError)
        assert.equal(gets, 2)
    }
})

test("after a read confirms readiness a single POST uses the same order", async () => {
    const calls = []
    const api = loadPayments(async (path, body) => { calls.push(path); assert.deepEqual(body, payload); return { invoice_id: "invoice" } },
        async path => { calls.push(path); return { payment_status: "draft", invoice_ready: true } })
    assert.equal((await api.createPaymentWhenReady(payload, { ...options, checkFirst: true })).invoice_id, "invoice")
    assert.deepEqual(calls, ["/payments/status", "/payments/create"])
})

test("already paid, existing QR, canceled, and completed manager orders never start payment again", async () => {
    for (const state of [{ is_paid: true }, { invoice_id: "qr" }, { payment_status: "canceled" },
        { payment_status: "refunded" }, { payment_status: "pending", payment_method: "later" }]) {
        const api = loadPayments(() => assert.fail("duplicate"), async () => state)
        assert.equal(await api.createPaymentWhenReady(payload, { ...options, checkFirst: true }), state)
    }
})

test("a late readiness response after leaving checkout cannot start payment", async () => {
    let active = true
    const api = loadPayments(() => assert.fail("stale request"), async () => { active = false; return { invoice_ready: true } })
    assert.equal(await api.createPaymentWhenReady(payload, { ...options, checkFirst: true, isActive: () => active }), null)
})

const { laterCheckoutState, managerHandoffInProgress, mergePaymentState, resolvePaymentPhase, safeSbpRetryInvoice, visibleOrderReference, visibleOrderTotal } = loadTs("screens/payment/payment-state.ts")

test("a pending or unverified SBP attempt never authorizes a replacement", () => {
    const failed = { order_id: 42, payment_method: "sbp", invoice_id: "1234", payment_status: "error",
        can_retry: true, sbp_retries_left: 2 }
    assert.equal(safeSbpRetryInvoice(failed), "1234")
    assert.equal(safeSbpRetryInvoice({ ...failed, sbp_retries_left: null }), null)
    assert.equal(safeSbpRetryInvoice({ ...failed, invoice_id: null }), null)
    assert.equal(safeSbpRetryInvoice({ ...failed, payment_status: "pending" }), null)
    assert.equal(safeSbpRetryInvoice({ ...failed, manager_review: true }), null)
    const checking = { ...failed, checkout_progress: "processing" }
    assert.equal(safeSbpRetryInvoice(checking), null)
    assert.equal(resolvePaymentPhase(checking, "sbp"), "waiting")
})

test("the MoySklad order number wins over a stale payment response with the EP code", () => {
    const order = { id: 5, order_code: "EP-EXAMPLE", order_number: "01-P58DS8" }
    const pending = { order_id: 5, order_code: order.order_code, order_number: order.order_code }
    const ready = { ...pending, order_number: order.order_number }
    const synced = { number: order.order_number, systemCode: order.order_code }
    assert.deepEqual(visibleOrderReference(order, pending), synced)
    assert.deepEqual(visibleOrderReference({ ...order, order_number: order.order_code }, ready), synced)
    assert.deepEqual(visibleOrderReference(null, ready), synced)
    assert.deepEqual(visibleOrderReference(order, { ...ready, order_id: 6, order_number: "02-OTHER" }), synced)
    assert.deepEqual(visibleOrderReference(null, pending), { number: null, systemCode: order.order_code })
    assert.deepEqual(visibleOrderReference(null, null), { number: null, systemCode: null })
})

test("only the new later client opts in to an unknown total", async () => {
    const calls = []
    const { createPayment } = loadPayments(async (_path, body) => { calls.push(body) })
    await createPayment({ order_id: 5, payment_method: "later" })
    await createPayment({ order_id: 5, payment_method: "sbp" })
    assert.deepEqual(calls, [{ order_id: 5, payment_method: "later", accept_pending_amount: true },
        { order_id: 5, payment_method: "sbp" }])
})

test("history and reopened checkout distinguish reservation, calculation and a final zero", () => {
    const order = { id: 5, payment_method: "later", payment_status: "pending", grand_total: "123.45",
        checkout_snapshot: { ms_checkout_version: 2, settlement_payment: { status: "awaiting_invoice" } } }
    const pending = { order_id: 5, payment_method: "later", payment_status: "pending" }
    assert.equal(laterCheckoutState(order), "reserving")
    assert.equal(resolvePaymentPhase(pending, "later", order), "waiting")
    assert.equal(visibleOrderTotal(order), null)
    order.ms_reservation_confirmed = true
    const accepted = { ...pending, status_code: "created", ms_reservation_confirmed: true, awaiting_settlement: true, amount_rubles: null }
    assert.equal(laterCheckoutState(order), "calculating")
    assert.equal(laterCheckoutState(order, accepted), "calculating")
    assert.equal(resolvePaymentPhase(accepted, "later", order), "pending")
    assert.equal(resolvePaymentPhase({ ...accepted, invoice_ready: false }, "later", order), "pending")
    assert.equal(visibleOrderTotal(order, accepted), null)
    const ready = { ...accepted, awaiting_settlement: false, amount_rubles: 0 }
    assert.equal(visibleOrderTotal(order, ready), 0)
    assert.equal(visibleOrderTotal(order, { ...ready, invoice_ready: false }), null)
    assert.equal(laterCheckoutState(order, ready), "ready")
    assert.equal(visibleOrderTotal(order, { ...ready, order_id: 6 }), null)
    assert.equal(resolvePaymentPhase(accepted, "later", { ...order, is_canceled: true }), "failure")
    assert.equal(laterCheckoutState({ ...order, is_canceled: true }), null)
})

test("a legacy manager reservation can be checked without polling or repeating the POST", async () => {
    let posts = 0, reads = 0
    const state = { payment_method: "later", payment_status: "pending", ms_reservation_confirmed: true,
        awaiting_settlement: true, amount_rubles: null, is_paid: false }
    const api = loadPayments(async (_, body) => {
        posts++
        assert.equal(body.accept_pending_amount, true)
        throw pending()
    }, async (_, params) => {
        reads++
        assert.equal(params.accept_pending_amount, true)
        return state
    })
    await assert.rejects(api.createPaymentWhenReady({ ...payload, payment_method: "later" }, options),
        api.PaymentPreparationPendingError)
    assert.deepEqual([posts, reads], [1, 0])
    assert.equal(await api.getPaymentStatus(payload.order_id), state)
    assert.equal(resolvePaymentPhase(state, "later"), "waiting")
    assert.equal(resolvePaymentPhase({ ...state, order_id: 42 }, "later", {
        id: 42, payment_method: "later", payment_status: "pending", payment_provider: "manager",
    }), "pending")
    assert.equal(resolvePaymentPhase({ ...state, ms_reservation_confirmed: false }, "later"), "waiting")
    assert.equal(resolvePaymentPhase({ ...state, payment_status: "canceled" }, "later"), "failure")
    assert.deepEqual([posts, reads], [1, 1])
})

test("only an explicit retry resumes the same exhausted export", async () => {
    const posts = []
    const api = loadPayments(async (_, body) => { posts.push(body); throw pending() },
        async () => ({ payment_status: "draft", invoice_ready: false, export_retry_available: true }))
    for (const retryExport of [false, true]) {
        await assert.rejects(api.createPaymentWhenReady(payload, { ...options, checkFirst: true, retryExport }),
            api.PaymentPreparationPendingError)
    }
    assert.deepEqual(posts, [{ ...payload, retry_export: true }])
    assert.equal(resolvePaymentPhase({ payment_status: "draft", payment_method: "later" }, "later"), "waiting")
    assert.equal(resolvePaymentPhase({ payment_status: "pending", invoice_ready: false }, "later"), "waiting")
})

test("only usable, unexpired SBP artifacts for this order unlock payment", () => {
    const order = { id: 42, payment_method: "sbp" }
    const paid = { order_id: 42, payment_method: "sbp", invoice_id: "bank", payment_status: "pending" }
    for (const fields of [{ qr_url: "  " }, { qr_url: "javascript:alert(1)" }, { qr_image: "invalid" },
        { qr_image: "https://example.test/qr.png", expires_at: "2000-01-01T00:00:00Z" }]) {
        assert.equal(resolvePaymentPhase({ ...paid, ...fields }, "sbp", order), "waiting")
    }
    for (const fields of [{ qr_url: "https://qr.nspk.ru/test" }, { qr_image: "data:image/png;base64,QUJD" }]) {
        const state = { ...paid, ...fields }
        assert.equal(resolvePaymentPhase(state, "sbp", order), "sbp")
        assert.equal(resolvePaymentPhase({ ...state, order_id: 43 }, "sbp", order), "failure")
        assert.equal(resolvePaymentPhase({ ...state, checkout_progress: "needs_review" }, "sbp", order), "failure")
        assert.equal(resolvePaymentPhase({ ...state, checkout_progress: "processing", payment_status: "canceled" }, "sbp", order), "failure")
    }
})

test("a reserved draft is not acceptance; a persisted legacy manager handoff is", () => {
    const order = { id: 42, status_code: "created", payment_status: "pending", payment_method: "later" }
    const status = { order_id: 42, payment_method: "later", payment_status: "pending" }
    assert.equal(resolvePaymentPhase(status, "later", order), "waiting")
    assert.equal(resolvePaymentPhase({ ...status, ms_reservation_confirmed: true }, "later", order), "waiting")
    assert.equal(resolvePaymentPhase({ ...status, payment_status: "draft", ms_reservation_confirmed: true }, "later", order), "waiting")
    assert.equal(resolvePaymentPhase(status, "later", { ...order, payment_provider: "manager" }), "pending")
    assert.equal(resolvePaymentPhase({ ...status, checkout_progress: "processing", ms_reservation_confirmed: true }, "later", order), "waiting")
    assert.equal(resolvePaymentPhase({ ...status, ms_reservation_confirmed: false }, "later", {
        ...order, ms_reservation_confirmed: true, payment_provider: "manager", checkout_snapshot: { ms_checkout_version: 2 },
    }), "waiting")
})

test("an invoice is not a QR and pending alone is not a manager acknowledgement", () => {
    const pendingSbp = { order_id: 42, invoice_id: "first", payment_method: "sbp", payment_status: "pending",
        is_paid: false, qr_url: null, qr_image: null, expires_at: null }
    assert.equal(resolvePaymentPhase(pendingSbp, "sbp"), "waiting")
    assert.equal(resolvePaymentPhase({ ...pendingSbp, payment_method: "later" }, "sbp"), "waiting")
    const qr = mergePaymentState(pendingSbp, { ...pendingSbp, qr_url: "https://example.test/pay" })
    assert.equal(resolvePaymentPhase(qr, "sbp"), "sbp")
    assert.equal(qr.qr_url, "https://example.test/pay")
    assert.equal(mergePaymentState(qr, pendingSbp).qr_url, qr.qr_url)
    assert.equal(mergePaymentState(qr, { ...pendingSbp, invoice_id: "second" }).qr_url, null)
    assert.equal(resolvePaymentPhase({ ...pendingSbp, is_paid: true }, "sbp"), "success")
    assert.equal(resolvePaymentPhase({ ...pendingSbp, payment_status: "canceled" }, "sbp"), "failure")
})

test("bank reconciliation needs an acknowledgment, not a successful GET or a cached bank link", () => {
    const review = { order_id: 42, payment_method: "later", payment_status: "pending", status: "success",
        manager_handoff_reason: "payment_reconciliation", manager_review: true, invoice_id: "bank" }
    assert.equal(resolvePaymentPhase(review, "sbp"), "waiting")
    assert.equal(resolvePaymentPhase({ ...review, status: "acknowledged" }, "sbp"), "pending")
    assert.equal(resolvePaymentPhase({ ...review, status_code: "preparing", payment_status: "error" }, "sbp"), "waiting")
    const stale = { ...review, payment_method: "sbp", manager_review: false, manager_handoff_reason: null, qr_url: "https://example.test/pay" }
    assert.equal(resolvePaymentPhase(mergePaymentState(review, stale), "sbp"), "waiting")
    assert.equal(resolvePaymentPhase(mergePaymentState(review, { ...stale, payment_method: null }), "sbp"), "waiting")
    assert.equal(resolvePaymentPhase(mergePaymentState(review, { ...stale, is_paid: true }), "sbp"), "success")
})

test("the manager payment receipt, not the review flag, unlocks the accepted screen", () => {
    const transfer = { order_id: 42, payment_method: "later", payment_status: "pending",
        manager_handoff_reason: "payment_reconciliation", manager_review: true,
        status_code: "waiting_response", manager_handoff_confirmed: false }
    assert.equal(resolvePaymentPhase(transfer, "sbp"), "waiting")
    assert.equal(managerHandoffInProgress(null, transfer), true)
    const accepted = { ...transfer, manager_handoff_confirmed: true }
    assert.equal(resolvePaymentPhase(accepted, "sbp"), "pending")
    assert.equal(managerHandoffInProgress(null, accepted), false)
    assert.equal(mergePaymentState(accepted, transfer), accepted)
    assert.equal(safeSbpRetryInvoice(accepted), null)
    assert.equal(resolvePaymentPhase({ ...accepted, payment_status: "paid", is_paid: true }, "sbp"), "success")
})
