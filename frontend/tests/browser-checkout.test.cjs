const { test } = require("node:test")
const assert = require("node:assert/strict")
const load = require("./load-ts.cjs")

class ApiError extends Error {
    constructor(status, code) {
        super(code)
        Object.assign(this, { status, body: { detail: { code } } })
    }
}

class AppIntegrityUnavailableError extends Error {
    constructor(action, platform, nativeCode, reason = "") {
        super(reason)
        Object.assign(this, { action, platform, nativeCode, reason })
    }
}

function loadCheckout(ticket, opened = [], calls = []) {
    return load("services/browser-checkout.ts", {
        "react-native": { Linking: { openURL: async url => opened.push(url) } },
        "@/services/api/client": { ApiError, apiPost: async (...args) => { calls.push(args); return { ticket } } },
        "@/services/api/constants": { API_BASE_URL: "https://example.test/api" },
        "@/services/app-integrity": { AppIntegrityUnavailableError },
    })
}

test("only unavailable or inconclusive checks offer browser checkout", () => {
    const { canOfferBrowserCheckout: eligible } = loadCheckout(null)
    const native = (platform, code, action = "orders:create", reason) =>
        new AppIntegrityUnavailableError(action, platform, code, reason)
    assert.equal(eligible(new ApiError(403, "android_app_unevaluated")), true)
    assert.equal(eligible(new ApiError(503, "android_verifier_unavailable")), true)
    assert.equal(eligible(native("android", "ERR_APP_INTEGRITY_PLAY_SERVICES_NOT_FOUND")), true)
    assert.equal(eligible(native("ios", "ERR_APP_INTEGRITY_SERVER_UNAVAILABLE")), true)
    assert.equal(eligible(native("ios", undefined, "orders:create", "Error: ios_app_attest_unsupported")), true)
    assert.equal(eligible(native("android", "ERR_APP_INTEGRITY_PLAY_SERVICES_NOT_FOUND", "payments:status")), false)
    for (const code of ["android_signing_mismatch", "android_app_unrecognized", "android_device_unverified", "android_proof_invalid"]) {
        assert.equal(eligible(new ApiError(403, code)), false)
    }
    assert.equal(eligible(new ApiError(503, "other_failure")), false)
    assert.equal(eligible(native("ios", undefined, "orders:create", "api_403: App integrity check failed")), false)
})

test("checkout opens only the signed-in session's challenge or the fixed storefront URL", async () => {
    const calls = [], opened = [], ticket = "A".repeat(43)
    await loadCheckout(ticket, opened, calls).openBrowserCheckout()
    await loadCheckout(null, opened, calls).openBrowserCheckout()
    await assert.rejects(loadCheckout("https://example.invalid/", opened, calls).openBrowserCheckout())
    assert.deepEqual(opened, [
        `https://example.test/api/v1/app-integrity/browser-checkout/${ticket}`,
        "https://elixirpeptide.ru/",
    ])
    assert.deepEqual(calls[0], ["/v1/app-integrity/browser-checkout/start", {}])
})
