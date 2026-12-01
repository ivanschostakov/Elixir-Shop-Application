type PendingCaptcha = {
    sessionId: number
    result: Promise<boolean>
    resolve: (verified: boolean) => void
}

let pending: PendingCaptcha | undefined
let verifiedSession: number | undefined
const listeners = new Set<() => void>()

export function subscribeAppIntegrityCaptcha(listener: () => void) {
    listeners.add(listener)
    return () => { listeners.delete(listener) }
}

export function getPendingCaptchaSession() {
    return pending?.sessionId
}

export function hasVerifiedCaptcha(sessionId: number | undefined) {
    return sessionId !== undefined && sessionId === verifiedSession
}

export function finishAppIntegrityCaptcha(sessionId: number, verified: boolean) {
    if (verified) verifiedSession = sessionId
    else if (verifiedSession === sessionId) verifiedSession = undefined
    if (pending?.sessionId !== sessionId) return

    const { resolve } = pending
    pending = undefined
    resolve(verified)
    listeners.forEach(listener => listener())
}

export function waitForAppIntegrityCaptcha(sessionId: number): Promise<boolean> {
    if (hasVerifiedCaptcha(sessionId)) return Promise.resolve(true)
    if (pending?.sessionId === sessionId) return pending.result
    if (!listeners.size) return Promise.resolve(false)
    if (pending) finishAppIntegrityCaptcha(pending.sessionId, false)

    let resolve!: PendingCaptcha["resolve"]
    const result = new Promise<boolean>(done => { resolve = done })
    pending = { sessionId, result, resolve }
    listeners.forEach(listener => listener())
    return result
}
