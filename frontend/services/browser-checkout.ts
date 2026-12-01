import { Linking } from "react-native"

import { ApiError, apiPost } from "@/services/api/client"
import { API_BASE_URL } from "@/services/api/constants"
import { AppIntegrityUnavailableError } from "@/services/app-integrity"

const STORE_URL = "https://elixirpeptide.ru/"
const path = "/v1/app-integrity/browser-checkout"
const androidUnavailable = new Set([
    "ERR_APP_INTEGRITY_PLAY_STORE_NOT_FOUND", "ERR_APP_INTEGRITY_PLAY_STORE_OUTDATED",
    "ERR_APP_INTEGRITY_PLAY_SERVICES_NOT_FOUND", "ERR_APP_INTEGRITY_PLAY_SERVICES_OUTDATED",
    "ERR_APP_INTEGRITY_GOOGLE_SERVER_UNAVAILABLE", "ERR_APP_INTEGRITY_TOO_MANY_REQUESTS",
])
const iosUnavailable = new Set(["ERR_APP_INTEGRITY_SERVER_UNAVAILABLE", "ERR_APP_INTEGRITY_SYSTEM_FAILURE"])

export function canOfferBrowserCheckout(error: unknown): boolean {
    if (error instanceof ApiError) {
        const code = (error.body as { detail?: { code?: string } } | null)?.detail?.code
        return (error.status === 403 && code === "android_app_unevaluated")
            || (error.status === 503 && code === "android_verifier_unavailable")
    }
    if (!(error instanceof AppIntegrityUnavailableError) || error.action !== "orders:create") return false
    if (error.platform === "android") return androidUnavailable.has(error.nativeCode ?? "")
    return error.platform === "ios" && (iosUnavailable.has(error.nativeCode ?? "") || error.reason === "Error: ios_app_attest_unsupported")
}

export async function openBrowserCheckout(): Promise<void> {
    const { ticket } = await apiPost<{ ticket: string | null }, Record<string, never>>(`${path}/start`, {})
    if (ticket === null) {
        await Linking.openURL(STORE_URL)
        return
    }
    if (typeof ticket !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(ticket)) throw new Error("Invalid checkout challenge")
    const url = new URL(`${API_BASE_URL.replace(/\/$/, "")}${path}/${ticket}`)
    if (url.protocol !== "https:" || url.username || url.password) throw new Error("Invalid browser checkout URL")
    await Linking.openURL(url.href)
}
