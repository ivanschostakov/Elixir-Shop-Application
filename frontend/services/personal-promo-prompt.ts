import { requireOptionalNativeModule } from "expo"
import { Alert, Platform } from "react-native"

import { translate } from "@/i18n/translations"
import { claimMyPersonalPromoCode } from "@/services/api/users"
import { presentStartupNotice } from "@/services/notifications/startup-notices"
import { getErrorMessage } from "@/utils/errors"

const androidPrompt = Platform.OS === "android" ? requireOptionalNativeModule<{
    prompt(title: string, message: string, cancel: string, confirm: string, initial: string, placeholder: string): Promise<string | null>
}>("ElixirPromoPrompt") : null

let choosing = false

export function hasNativePersonalPromoPrompt() {
    return Platform.OS === "ios" || !!androidPrompt
}

function prompt(initial: string) {
    const title = translate("profile.referral.ownPromoChoose")
    const message = translate("profile.referral.ownPromoInputHint")
    const cancel = translate("common.cancel")
    const confirm = translate("profile.referral.ownPromoCreate")
    const placeholder = translate("profile.referral.ownPromoPlaceholder")
    if (androidPrompt) return androidPrompt.prompt(title, message, cancel, confirm, initial, placeholder)
    return new Promise<string | null>(resolve => Alert.prompt(title, message, [
        { text: cancel, style: "cancel", onPress: () => resolve(null) },
        { text: confirm, onPress: (text?: string) => resolve(text ?? "") },
    ], "plain-text", initial))
}

export async function choosePersonalPromoCode(current: () => boolean, onPresented?: () => void) {
    if (choosing || !hasNativePersonalPromoPrompt() || !current()) return null
    choosing = true
    let initial = ""
    let first = true
    try {
        while (current()) {
            const pending = prompt(initial)
            if (first) onPresented?.()
            first = false
            const value = await pending
            if (value === null || !current()) return null
            initial = value.trim().slice(0, 32)
            try {
                const code = value.trim()
                if (!/^[A-Za-z\u0410-\u044f\u0401\u04510-9][A-Za-z\u0410-\u044f\u0401\u04510-9_-]{2,31}$/.test(code)) {
                    throw new Error(translate("profile.referral.ownPromoInputHint"))
                }
                const data = await claimMyPersonalPromoCode(code)
                if (!data.own_promo_code) throw new Error(translate("profile.referral.ownPromoFailed"))
                return current() ? data : null
            } catch (error) {
                if (!current()) return null
                const retry = await presentStartupNotice(translate("profile.referral.ownPromoChoose"),
                    getErrorMessage(error, translate("profile.referral.ownPromoFailed")),
                    [translate("common.cancel"), translate("common.retry")], true)
                if (retry !== 1) return null
            }
        }
        return null
    } finally {
        choosing = false
    }
}
