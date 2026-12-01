import { useCallback, useEffect, useState, useSyncExternalStore } from "react"
import { ActivityIndicator, Modal, Platform, Pressable, ScrollView, StyleSheet, Text, View } from "react-native"
import { SafeAreaView } from "react-native-safe-area-context"

import { useAuth } from "@/providers/auth-provider"
import { useLanguage } from "@/providers/language-provider"
import { useTheme } from "@/providers/theme-provider"
import { ApiError, apiFetch, apiPost } from "@/services/api/client"
import { finishAppIntegrityCaptcha, getPendingCaptchaSession, subscribeAppIntegrityCaptcha } from "@/services/api/app-integrity-captcha"
import { getAuthTokens, subscribeAuthSession } from "@/services/auth/session"

const endpoint = "/v1/app-integrity"
const captchaEndpoint = `${endpoint}/captcha`
const getSessionId = () => getAuthTokens()?.sessionId

type CaptchaChallenge = { ticket: string | null; questions: { prompt: string; choices: string[] }[] }
type CaptchaStatus = { verified: boolean }
type CaptchaNotice = "captcha.incorrect" | "captcha.expired" | "captcha.rateLimit" | "captcha.requestFailed"

export function AppIntegrityCaptchaGate() {
    const { isReady } = useAuth()
    const sessionId = useSyncExternalStore(subscribeAuthSession, getSessionId)
    const pendingSession = useSyncExternalStore(subscribeAppIntegrityCaptcha, getPendingCaptchaSession)
    const native = Platform.OS === "ios" || Platform.OS === "android"

    useEffect(() => {
        if (!native || !isReady || sessionId == null) return

        const controller = new AbortController()
        const { signal } = controller
        void (async () => {
            const { verified } = await apiFetch<CaptchaStatus>(`${captchaEndpoint}/status`, { signal }, undefined, { timeoutMs: 8000 })
            if (signal.aborted || getSessionId() !== sessionId) return
            if (verified) {
                finishAppIntegrityCaptcha(sessionId, true)
            } else if (getPendingCaptchaSession() !== sessionId) {
                await apiFetch(`${endpoint}/session/check`, { method: "POST", signal }, undefined, { appIntegrityAction: "app:access" })
            }
        })().catch(() => undefined)

        return () => {
            controller.abort()
            finishAppIntegrityCaptcha(sessionId, false)
        }
    }, [isReady, native, sessionId])

    if (!native || sessionId == null || sessionId !== pendingSession) return null
    return <AppIntegrityCaptcha key={sessionId} sessionId={sessionId} />
}

function AppIntegrityCaptcha({ sessionId }: { sessionId: number }) {
    const { language, t } = useLanguage()
    const { signOut } = useAuth()
    const { palette, accentPalette } = useTheme()
    const [challenge, setChallenge] = useState<CaptchaChallenge | null>(null)
    const [answers, setAnswers] = useState<(number | null)[]>([])
    const [notice, setNotice] = useState<CaptchaNotice>()
    const [busy, setBusy] = useState(true)

    const load = useCallback(async (nextNotice?: CaptchaNotice) => {
        setBusy(true)
        setChallenge(null)
        setNotice(nextNotice)
        try {
            const next = await apiPost<CaptchaChallenge, { language: typeof language }>(captchaEndpoint, { language }, { timeoutMs: 8000 })
            if (getSessionId() !== sessionId) return
            if (next.ticket === null) {
                finishAppIntegrityCaptcha(sessionId, true)
                return
            }
            setAnswers(next.questions.map(() => null))
            setChallenge(next)
        } catch (error) {
            setNotice(error instanceof ApiError && error.status === 429 ? "captcha.rateLimit" : "captcha.requestFailed")
        } finally {
            setBusy(false)
        }
    }, [language, sessionId])

    useEffect(() => { void load() }, [load])

    async function submit() {
        if (busy || !challenge?.ticket || answers.some(answer => answer === null)) return
        setBusy(true)
        setNotice(undefined)
        try {
            const { verified } = await apiPost<CaptchaStatus, { ticket: string; answers: (number | null)[] }>(
                `${captchaEndpoint}/verify`, { ticket: challenge.ticket, answers }, { timeoutMs: 8000 },
            )
            if (getSessionId() !== sessionId) return
            if (verified) finishAppIntegrityCaptcha(sessionId, true)
            else await load("captcha.incorrect")
        } catch (error) {
            if (error instanceof ApiError && error.status === 409 && getSessionId() === sessionId) {
                await load("captcha.expired")
            } else {
                setNotice(error instanceof ApiError && error.status === 429 ? "captcha.rateLimit" : "captcha.requestFailed")
            }
        } finally {
            setBusy(false)
        }
    }

    const canSubmit = !busy && Boolean(challenge) && answers.every(answer => answer !== null)
    return (
        <Modal animationType="slide" presentationStyle="fullScreen" onRequestClose={() => undefined}>
            <SafeAreaView style={[styles.page, { backgroundColor: palette.background }]}>
                <ScrollView contentContainerStyle={styles.content}>
                    <Text accessibilityRole="header" style={[styles.title, { color: palette.text }]}>{t("captcha.title")}</Text>
                    <Text style={[styles.text, { color: palette.stateText }]}>{t("captcha.instructions")}</Text>
                    {challenge?.questions.map(({ prompt, choices }, questionIndex) => (
                        <View key={prompt} style={styles.question} accessibilityRole="radiogroup">
                            <Text accessibilityRole="header" style={[styles.prompt, { color: palette.text }]}>{questionIndex + 1}. {prompt}</Text>
                            {choices.map((choice, choiceIndex) => {
                                const selected = answers[questionIndex] === choiceIndex
                                return (
                                    <Pressable
                                        key={choice}
                                        accessibilityRole="radio"
                                        accessibilityState={{ checked: selected, disabled: busy }}
                                        disabled={busy}
                                        onPress={() => setAnswers(previous => previous.map((value, index) => index === questionIndex ? choiceIndex : value))}
                                        style={[styles.choice, {
                                            borderColor: selected ? accentPalette.primary : palette.border,
                                            backgroundColor: selected ? accentPalette.primaryMuted : palette.fieldBackground,
                                        }]}
                                    >
                                        <View style={[styles.radio, { borderColor: selected ? accentPalette.primary : palette.stateText }]}>
                                            {selected ? <View style={[styles.radioDot, { backgroundColor: accentPalette.primary }]} /> : null}
                                        </View>
                                        <Text style={[styles.choiceText, { color: palette.text }]}>{choice}</Text>
                                    </Pressable>
                                )
                            })}
                        </View>
                    ))}
                    {!challenge && busy ? <ActivityIndicator color={accentPalette.primary} /> : null}
                </ScrollView>
                <View style={[styles.actions, { borderTopColor: palette.border }]}>
                    {notice ? <Text accessibilityRole="alert" style={[styles.text, { color: palette.danger }]}>{t(notice)}</Text> : null}
                    {challenge || !busy ? (
                        <Pressable
                            accessibilityRole="button"
                            disabled={Boolean(challenge) && !canSubmit}
                            onPress={() => void (challenge ? submit() : load())}
                            style={[styles.button, {
                                backgroundColor: accentPalette.primary,
                                opacity: challenge && !canSubmit ? 0.5 : 1,
                            }]}
                        >
                            {busy ? <ActivityIndicator color={accentPalette.onPrimary} /> : (
                                <Text style={[styles.buttonText, { color: accentPalette.onPrimary }]}>
                                    {t(challenge ? "captcha.submit" : "common.retry")}
                                </Text>
                            )}
                        </Pressable>
                    ) : null}
                    <Pressable accessibilityRole="button" onPress={() => void signOut().catch(() => undefined)} style={styles.button}>
                        <Text style={[styles.buttonText, { color: palette.text }]}>{t("common.signOut")}</Text>
                    </Pressable>
                </View>
            </SafeAreaView>
        </Modal>
    )
}

const styles = StyleSheet.create({
    page: { flex: 1 },
    content: { alignSelf: "center", width: "100%", maxWidth: 540, padding: 20, gap: 14 },
    title: { fontSize: 26, fontWeight: "700" },
    text: { fontSize: 16 },
    question: { gap: 8, marginTop: 8 },
    prompt: { fontSize: 17, fontWeight: "600" },
    choice: { flexDirection: "row", alignItems: "center", gap: 12, minHeight: 48, padding: 12, borderWidth: 1, borderRadius: 12 },
    choiceText: { fontSize: 16, flexShrink: 1 },
    radio: { width: 20, height: 20, borderRadius: 10, borderWidth: 1.5, alignItems: "center", justifyContent: "center" },
    radioDot: { width: 10, height: 10, borderRadius: 5 },
    actions: { alignSelf: "center", width: "100%", maxWidth: 540, padding: 16, gap: 4, borderTopWidth: StyleSheet.hairlineWidth },
    button: { minHeight: 48, alignItems: "center", justifyContent: "center", borderRadius: 12, padding: 10 },
    buttonText: { fontSize: 16, fontWeight: "600" },
})
