import { API_BASE_URL } from "@/services/api/constants"
import type { QueryParams, RequestOptions } from "@/services/api/client.types"
import { AppIntegrityUnavailableError, getAppIntegrityHeaders, resetAppIntegrityState } from "@/services/app-integrity"
import { getAuthTokens, refreshAuthTokens } from "@/services/auth/session"
import { Platform } from "react-native"
import { fetchTextWithDeadline, RequestDeadlineError, REQUEST_TIMEOUT_MS } from "@/services/api/request-deadline"
import { deviceCompanionTimezone } from "@/screens/chat/companion-timezones"
import { finishAppIntegrityCaptcha, hasVerifiedCaptcha, waitForAppIntegrityCaptcha } from "@/services/api/app-integrity-captcha"

export class ApiError extends Error {
    status: number
    body: unknown

    constructor(status: number, message: string, body: unknown = null) {
        super(message)
        this.name = "ApiError"
        this.status = status
        this.body = body
    }
}

const SERVICE_UNAVAILABLE_MESSAGE = "Service is temporarily unavailable. Please try again later."
const INVALID_RESPONSE_MESSAGE = "Unexpected response from server."
const REQUEST_TIMEOUT_MESSAGE = "The request timed out. Please try again."
const NATIVE_PROOF_TIMEOUT_MS = 20_000
let androidVerifyAfter = 0
const native = Platform.OS === "ios" || Platform.OS === "android"
const androidIntegrityDenials = new Set([
    "android_app_unrecognized", "android_app_unevaluated", "android_device_unverified",
    "android_signing_mismatch", "android_proof_invalid",
])

function isLikelyHtmlResponse(payload: string) {
    const trimmedPayload = payload.trim().toLowerCase()

    return trimmedPayload.startsWith("<!doctype html") || trimmedPayload.startsWith("<html")
}

function buildUrl(baseUrl: string, path: string, query?: QueryParams): string {
    const normalizedBaseUrl = baseUrl.trim()
    if (!normalizedBaseUrl) {
        throw new ApiError(503, SERVICE_UNAVAILABLE_MESSAGE, "Missing API base URL")
    }

    let url: URL
    try {
        url = new URL(`${normalizedBaseUrl}${path}`)
    } catch {
        throw new ApiError(503, SERVICE_UNAVAILABLE_MESSAGE, "Invalid API base URL")
    }

    if (query) {
        for (const [key, value] of Object.entries(query)) {
            if (value === undefined || value === null) continue
            url.searchParams.append(key, String(value))
        }
    }

    return url.toString()
}

async function buildHeaders(init: RequestInit | undefined, auth: boolean, options: RequestOptions | undefined, useCaptcha: boolean): Promise<Headers> {
    const headers = new Headers(init?.headers ?? {})
    headers.set("X-App-Platform", Platform.OS)
    if (Platform.OS !== "web") headers.set("X-Device-Timezone", deviceCompanionTimezone())
    const tokens = getAuthTokens()
    const isFormDataBody =
        typeof FormData !== "undefined" &&
        init?.body instanceof FormData

    if (init?.body !== undefined && !isFormDataBody && !headers.has("Content-Type")) {
        headers.set("Content-Type", "application/json")
    }

    if (auth && tokens?.accessToken) {
        headers.set("Authorization", `Bearer ${tokens.accessToken}`)
    }

    if (useCaptcha) {
        headers.set("X-App-Integrity-Platform", Platform.OS)
        headers.set("X-App-Integrity-Captcha", "1")
        return headers
    }

    const action = options?.appIntegrityAction
    const proof = getAppIntegrityHeaders(action)
    let timer: ReturnType<typeof setTimeout> | undefined
    const appIntegrityHeaders = native && auth && tokens?.sessionId != null && action
        ? await Promise.race([proof, new Promise<never>((_, reject) => {
            timer = setTimeout(() => reject(new AppIntegrityUnavailableError(action, Platform.OS, "integrity_timeout")), NATIVE_PROOF_TIMEOUT_MS)
        })]).finally(() => clearTimeout(timer))
        : await proof
    for (const [key, value] of Object.entries(appIntegrityHeaders)) {
        headers.set(key, value)
    }

    return headers
}

function buildApiError(response: Response, raw: string): ApiError {
    let body: unknown = raw
    let message = `HTTP ${response.status}`

    if (raw) {
        if (isLikelyHtmlResponse(raw)) {
            return new ApiError(response.status, SERVICE_UNAVAILABLE_MESSAGE, raw)
        }

        try {
            body = JSON.parse(raw)

            if (
                typeof body === "object" &&
                body !== null &&
                "detail" in body
            ) {
                if (typeof body.detail === "string") {
                    message = body.detail
                } else if (
                    typeof body.detail === "object" &&
                    body.detail !== null &&
                    "message" in body.detail &&
                    typeof body.detail.message === "string"
                ) {
                    message = body.detail.message
                }
            }
        } catch {
            body = raw
        }
    }

    return new ApiError(response.status, message, body)
}

function isAppIntegrityApiError(error: ApiError) {
    if (error.message === "App integrity check failed") {
        return true
    }

    return (
        typeof error.body === "object" &&
        error.body !== null &&
        "detail" in error.body &&
        error.body.detail === "App integrity check failed"
    )
}

function integrityErrorCode(error: ApiError) {
    return (error.body as { detail?: { code?: string } } | null)?.detail?.code
}

function isNativeIntegrityFailure(error: unknown) {
    if (error instanceof AppIntegrityUnavailableError) return true
    if (!(error instanceof ApiError)) return false
    const code = integrityErrorCode(error)
    if (error.status === 403 && code === "app_captcha_required") return true
    if (Platform.OS === "ios") {
        return (error.status === 403 && isAppIntegrityApiError(error))
            || (error.status === 503 && error.message === "App integrity verifier is unavailable")
    }
    return (error.status === 403 && code !== undefined && androidIntegrityDenials.has(code))
        || (error.status === 503 && code === "android_verifier_unavailable")
}

async function request<T>(
    baseUrl: string,
    path: string,
    init?: RequestInit,
    query?: QueryParams,
    options?: RequestOptions,
    deadline = Date.now() + REQUEST_TIMEOUT_MS,
    hasRetried = false,
    hasRetriedAppIntegrity = false,
): Promise<T> {
    const auth = options?.auth ?? true
    const sessionId = getAuthTokens()?.sessionId
    const useCaptcha = native && auth && Boolean(options?.appIntegrityAction) && hasVerifiedCaptcha(sessionId)
    const retryOnUnauthorized = options?.retryOnUnauthorized ?? auth
    let response: Response
    let rawResponse: string
    if (Platform.OS === "android" && options?.appIntegrityAction && !useCaptcha && Date.now() < androidVerifyAfter) {
        throw new ApiError(503, SERVICE_UNAVAILABLE_MESSAGE, { detail: { code: "android_verifier_unavailable" } })
    }

    try {
        if (Date.now() >= deadline) throw new RequestDeadlineError()
        const headers = await buildHeaders(init, auth, options, useCaptcha)
        if (auth && sessionId !== getAuthTokens()?.sessionId) {
            throw new ApiError(409, "Session changed; please try again")
        }
        const remaining = deadline - Date.now()
        if (remaining <= 0) throw new RequestDeadlineError()
        const result = await fetchTextWithDeadline(buildUrl(baseUrl, path, query), {
            ...init,
            headers,
        }, remaining, options?.responseType === "blob")
        response = result.response
        rawResponse = result.text
        if (auth && sessionId !== getAuthTokens()?.sessionId) {
            throw new ApiError(409, "Session changed; please try again")
        }
        if (result.blob) return result.blob as T
    } catch (error) {
        if (error instanceof AppIntegrityUnavailableError || error instanceof ApiError) throw error
        if (error instanceof TypeError && /network request failed|failed to fetch|load failed|fetch failed/i.test(error.message)) {
            throw new ApiError(0, "Network connection failed")
        }
        throw new ApiError(503, error instanceof RequestDeadlineError ? REQUEST_TIMEOUT_MESSAGE : SERVICE_UNAVAILABLE_MESSAGE)
    }

    if (
        response.status === 401 &&
        auth &&
        retryOnUnauthorized &&
        !hasRetried &&
        getAuthTokens()?.refreshToken
    ) {
        const refreshedTokens = await refreshAuthTokens()
        if (sessionId !== getAuthTokens()?.sessionId) throw new ApiError(409, "Session changed; please try again")

        if (refreshedTokens?.accessToken) {
            return request<T>(baseUrl, path, init, query, options, deadline, true, hasRetriedAppIntegrity)
        }
    }

    if (!response.ok) {
        const apiError = buildApiError(response, rawResponse)
        const detail = (apiError.body as { detail?: { code?: string; retry_after_seconds?: number } } | null)?.detail
        if (Platform.OS === "android" && options?.appIntegrityAction && response.status === 503 && detail?.code === "android_verifier_unavailable") {
            const delay = detail.retry_after_seconds
            const seconds = typeof delay === "number" && Number.isFinite(delay) ? Math.min(86400, Math.max(1, delay)) : 30
            androidVerifyAfter = Math.max(androidVerifyAfter, Date.now() + seconds * 1000)
        }

        if (
            response.status === 403 &&
            Platform.OS === "ios" &&
            options?.appIntegrityAction &&
            !useCaptcha &&
            !hasRetriedAppIntegrity &&
            isAppIntegrityApiError(apiError)
        ) {
            await resetAppIntegrityState()
            if (auth && sessionId !== getAuthTokens()?.sessionId) throw new ApiError(409, "Session changed; please try again")
            return request<T>(baseUrl, path, init, query, options, deadline, hasRetried, true)
        }

        throw apiError
    }

    if (response.status === 204) return undefined as T

    if (!rawResponse) {
        return undefined as T
    }

    try {
        return JSON.parse(rawResponse) as T
    } catch {
        if (isLikelyHtmlResponse(rawResponse)) {
            throw new ApiError(response.status, SERVICE_UNAVAILABLE_MESSAGE, rawResponse)
        }

        throw new ApiError(response.status, INVALID_RESPONSE_MESSAGE, rawResponse)
    }
}

function requestWithTimeout<T>(
    path: string,
    init: RequestInit | undefined,
    query: QueryParams | undefined,
    options: RequestOptions | undefined,
    deadline: number,
): Promise<T> {
    const timeoutMs = deadline - Date.now()
    if (timeoutMs <= 0) return Promise.reject(new ApiError(503, REQUEST_TIMEOUT_MESSAGE))
    // Native proof and session refresh can stall before fetch has a signal to abort.
    let timer: ReturnType<typeof setTimeout>
    const timeout = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new ApiError(503, REQUEST_TIMEOUT_MESSAGE)), timeoutMs)
    })
    return Promise.race([request<T>(API_BASE_URL, path, init, query, options, deadline), timeout])
        .finally(() => clearTimeout(timer))
}

async function waitForCaptchaBefore(sessionId: number, deadline: number, signal?: AbortSignal | null) {
    const result = waitForAppIntegrityCaptcha(sessionId)
    let stop!: () => void
    const interrupted = new Promise<false>(resolve => { stop = () => resolve(false) })
    const timer = setTimeout(stop, Math.max(0, deadline - Date.now()))
    signal?.addEventListener("abort", stop, { once: true })
    try {
        return await Promise.race([result, interrupted])
    } finally {
        clearTimeout(timer)
        signal?.removeEventListener("abort", stop)
    }
}

export async function apiFetch<T>(
    path: string,
    init?: RequestInit,
    query?: QueryParams,
    options?: RequestOptions,
): Promise<T> {
    const sessionId = getAuthTokens()?.sessionId
    const deadline = Date.now() + Math.min(options?.timeoutMs ?? REQUEST_TIMEOUT_MS, REQUEST_TIMEOUT_MS)
    try {
        return await requestWithTimeout<T>(path, init, query, options, deadline)
    } catch (error) {
        if (!native || options?.auth === false || !options?.appIntegrityAction || sessionId == null
            || init?.signal?.aborted || getAuthTokens()?.sessionId !== sessionId || !isNativeIntegrityFailure(error)) throw error

        // A request already using the fallback can be refused if its session approval was revoked.
        if (error instanceof ApiError && integrityErrorCode(error) === "app_captcha_required") {
            finishAppIntegrityCaptcha(sessionId, false)
        }
        if (!await waitForCaptchaBefore(sessionId, deadline, init?.signal) || init?.signal?.aborted
            || getAuthTokens()?.sessionId !== sessionId || Date.now() >= deadline) throw error

        return requestWithTimeout<T>(path, init, query, options, deadline)
    }
}


export function apiGet<T>(path: string, query?: QueryParams, options?: RequestOptions): Promise<T> {
    return apiFetch<T>(path, { method: "GET" }, query, options)
}

export function apiPost<TResponse, TBody>(
    path: string,
    body: TBody,
    options?: RequestOptions,
): Promise<TResponse> {
    return apiFetch<TResponse>(path, { method: "POST", body: JSON.stringify(body) }, undefined, options)
}

export function apiPostMultipart<TResponse>(
    path: string,
    body: FormData,
    options?: RequestOptions,
): Promise<TResponse> {
    return apiFetch<TResponse>(path, { method: "POST", body }, undefined, options)
}

export function apiPatch<TResponse, TBody>(
    path: string,
    body: TBody,
    options?: RequestOptions,
): Promise<TResponse> {
    return apiFetch<TResponse>(path, { method: "PATCH", body: JSON.stringify(body) }, undefined, options)
}

export function apiDelete<TResponse = void>(path: string, options?: RequestOptions): Promise<TResponse> {
    return apiFetch<TResponse>(path, { method: "DELETE" }, undefined, options)
}
