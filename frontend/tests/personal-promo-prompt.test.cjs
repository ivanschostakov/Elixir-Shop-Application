const assert = require("node:assert/strict")
const test = require("node:test")
const loadTs = require("./load-ts.cjs")

const tick = () => new Promise(resolve => setImmediate(resolve))

function setup(os, claim, androidPrompt) {
    const prompts = [], failures = [], calls = []
    const { choosePersonalPromoCode, hasNativePersonalPromoPrompt } = loadTs("services/personal-promo-prompt.ts", {
        expo: { requireOptionalNativeModule: () => androidPrompt },
        "react-native": { Platform: { OS: os }, Alert: { prompt: (...args) => prompts.push(args) } },
        "@/services/api/users": { claimMyPersonalPromoCode: code => { calls.push(code); return claim(code) } },
        "@/services/notifications/startup-notices": { presentStartupNotice: (_, message) => {
            failures.push(message)
            return Promise.resolve(1)
        } },
        "@/utils/errors": { getErrorMessage: error => error.message },
    })
    return { choosePersonalPromoCode, hasNativePersonalPromoPrompt, prompts, failures, calls }
}

test("iOS uses native text entry and allows another name when the server refuses a taken code", async () => {
    const h = setup("ios", async code => {
        if (code === "Taken") throw Error("Этот промокод уже занят.")
        return { own_promo_code: code }
    })
    let presented = 0
    const result = h.choosePersonalPromoCode(() => true, () => { presented++ })
    assert.equal(h.prompts[0][3], "plain-text")
    assert.equal(await h.choosePersonalPromoCode(() => true), null)
    h.prompts[0][2][1].onPress(" Taken ")
    await tick()
    assert.deepEqual(h.failures, ["Этот промокод уже занят."])
    assert.equal(h.prompts[1][4], "Taken")
    h.prompts[1][2][1].onPress("Мой-Код_1")
    assert.deepEqual(await result, { own_promo_code: "Мой-Код_1" })
    assert.deepEqual(h.calls, ["Taken", "Мой-Код_1"])
    assert.equal(presented, 1)
})

test("Android uses its native module; dismissal or an account change cannot create a code", async () => {
    let entering, active = true
    const h = setup("android", async code => ({ own_promo_code: code }), {
        prompt: () => new Promise(resolve => { entering = resolve }),
    })
    assert.equal(h.hasNativePersonalPromoPrompt(), true)
    const canceled = h.choosePersonalPromoCode(() => active)
    entering(null)
    assert.equal(await canceled, null)
    const stale = h.choosePersonalPromoCode(() => active)
    active = false
    entering("VALID")
    assert.equal(await stale, null)
    assert.deepEqual(h.calls, [])
    assert.deepEqual(h.prompts, [])
    assert.equal(setup("android", () => {}).hasNativePersonalPromoPrompt(), false)
})
