import { useEffect, useRef, useState } from "react"
import { Alert } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { getMentorAiConsent, grantMentorAiConsent, type CompanionState } from "@/services/api/companion"
import { getAuthTokens } from "@/services/auth/session"

export function useMentorEntryConsent(visible: boolean, onAccept: (state: CompanionState) => void, onDecline: () => void) {
    const [allowed, setAllowed] = useState(false)
    const [retry, setRetry] = useState(0)
    const callbacks = useRef({ onAccept, onDecline })
    callbacks.current = { onAccept, onDecline }
    useEffect(() => {
        if (!visible) { setAllowed(false); return }
        let active = true
        let choiceMade = false
        const sessionId = getAuthTokens()?.sessionId
        const choose = (action: () => void) => {
            if (!active || choiceMade) return
            choiceMade = true
            action()
        }
        const showError = () => {
            if (!active) return
            Alert.alert(mt("Наставник временно недоступен"), mt("Не удалось проверить согласие. Попробуйте ещё раз."), [
                { text: mt("Закрыть"), style: "cancel", onPress: () => { if (active) callbacks.current.onDecline() } },
                { text: mt("Повторить"), onPress: () => { if (active) setRetry(value => value + 1) } },
            ], { cancelable: false })
        }
        void getMentorAiConsent().then(status => {
            if (!active) return
            if (getAuthTokens()?.sessionId !== sessionId) { callbacks.current.onDecline(); return }
            if (status.granted) { setAllowed(true); return }
            Alert.alert(mt("Данные в Наставнике"), mt("Для работы Наставника мы собираем данные, которые вы здесь указываете, включая сведения о здоровье, и передаём нужные ответы OpenAI для обработки и подбора сопровождения. При отказе Наставник не откроется, магазин останется доступен."), [
                { text: mt("Не согласен"), style: "cancel", onPress: () => choose(() => callbacks.current.onDecline()) },
                { text: mt("Согласен, мне есть 18"), onPress: () => choose(() => {
                    if (getAuthTokens()?.sessionId !== sessionId) { callbacks.current.onDecline(); return }
                    void grantMentorAiConsent(status.version).then(result => {
                        if (!active) return
                        if (getAuthTokens()?.sessionId !== sessionId) { callbacks.current.onDecline(); return }
                        if (!result.granted) { showError(); return }
                        callbacks.current.onAccept(result.state)
                        setAllowed(true)
                    }).catch(showError)
                }) },
            ], { cancelable: true, onDismiss: () => choose(() => callbacks.current.onDecline()) })
        }).catch(showError)
        return () => { active = false }
    }, [visible, retry])
    return allowed
}
