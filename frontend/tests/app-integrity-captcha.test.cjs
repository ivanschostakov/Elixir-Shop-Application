const assert = require("node:assert/strict")
const test = require("node:test")
const loadTs = require("./load-ts.cjs")

class IntegrityError extends Error {}

function setup(platform, nativeProof, respond) {
    const captcha = loadTs("services/api/app-integrity-captcha.ts")
    const deadlines = loadTs("services/api/request-deadline.ts")
    const requests = []
    let sessionId = 1
    const api = loadTs("services/api/client.ts", {
        "react-native": { Platform: { OS: platform } },
        "@/services/api/constants": { API_BASE_URL: "https://example.test" },
        "@/services/api/app-integrity-captcha": captcha,
        "@/services/auth/session": { getAuthTokens: () => ({ sessionId, accessToken: `token-${sessionId}` }) },
        "@/screens/chat/companion-timezones": { deviceCompanionTimezone: () => "UTC" },
        "@/services/app-integrity": {
            AppIntegrityUnavailableError: IntegrityError,
            getAppIntegrityHeaders: nativeProof,
        },
        "@/services/api/request-deadline": {
            ...deadlines,
            fetchTextWithDeadline: async (url, init) => {
                requests.push({ url, init })
                const response = respond(url, init)
                return { response, text: await response.text() }
            },
        },
    })
    return { api, captcha, requests, setSession: id => { sessionId = id } }
}

const options = { appIntegrityAction: "orders:create" }
const fallbackHeader = "X-App-Integrity-Captcha"
const nextTick = () => new Promise(resolve => setImmediate(resolve))

test("one captcha handles parallel iOS attestation failures and authorizes later operations in the same session", async () => {
    let proofs = 0
    const { api, requests, captcha, setSession } = setup("ios", async () => {
        proofs++
        throw new IntegrityError("App Attest is unsupported")
    }, () => Response.json({ ok: true }))

    const changes = []
    const unsubscribe = captcha.subscribeAppIntegrityCaptcha(() => changes.push(captcha.getPendingCaptchaSession()))
    try {
        const order = api.apiPost("/orders", { draft_id: 1 }, options)
        const chat = api.apiGet("/mentor", undefined, { appIntegrityAction: "ai-companion" })
        await nextTick()
        assert.deepEqual(changes, [1])
        assert.equal(requests.length, 0)

        captcha.finishAppIntegrityCaptcha(1, true)
        assert.deepEqual(await Promise.all([order, chat]), [{ ok: true }, { ok: true }])
        await api.apiPost("/orders", { draft_id: 2 }, options)
        assert.equal(proofs, 2)
        assert.ok(requests.every(({ init }) => init.headers.get(fallbackHeader) === "1"))
        assert.equal(requests[0].init.body, JSON.stringify({ draft_id: 1 }))

        setSession(2)
        const next = assert.rejects(api.apiPost("/orders", { draft_id: 3 }, options), IntegrityError)
        await nextTick()
        assert.equal(captcha.getPendingCaptchaSession(), 2)
        captcha.finishAppIntegrityCaptcha(2, false)
        await next
        assert.equal(requests.length, 3)
    } finally {
        unsubscribe()
    }
})

test("Android retries a verifier refusal after the captcha and keeps other HTTP failures out of the captcha", async () => {
    const { api, captcha, requests } = setup("android", async () => ({ "X-App-Integrity-Token": "proof" }), (url, init) => {
        if (url.endsWith("/unavailable")) return Response.json({ detail: "Orders are unavailable" }, { status: 503 })
        if (init.headers.has(fallbackHeader)) return Response.json({ ok: true })
        return Response.json({ detail: { code: "android_verifier_unavailable" } }, { status: 503 })
    })
    const unsubscribe = captcha.subscribeAppIntegrityCaptcha(() => undefined)
    try {
        await assert.rejects(api.apiPost("/unavailable", {}, options), { status: 503 })
        assert.equal(captcha.getPendingCaptchaSession(), undefined)
        const payment = api.apiPost("/payments", {}, options)
        await nextTick()
        assert.equal(captcha.getPendingCaptchaSession(), 1)
        captcha.finishAppIntegrityCaptcha(1, true)
        assert.deepEqual(await payment, { ok: true })
        assert.equal(requests.at(-1).init.headers.has("X-App-Integrity-Token"), false)
    } finally {
        unsubscribe()
    }
})

test("finishing a captcha after an order deadline does not issue a late order", async t => {
    let now = Date.now()
    t.mock.method(Date, "now", () => now)
    const { api, requests, captcha } = setup("ios", async () => { throw new IntegrityError("Failed") }, () => Response.json({}))
    const unsubscribe = captcha.subscribeAppIntegrityCaptcha(() => undefined)
    try {
        const order = assert.rejects(api.apiPost("/orders", {}, { ...options, timeoutMs: 5000 }), IntegrityError)
        await nextTick()
        now += 5000
        captcha.finishAppIntegrityCaptcha(1, true)
        await order
        assert.deepEqual(requests, [])
    } finally {
        unsubscribe()
    }
})
