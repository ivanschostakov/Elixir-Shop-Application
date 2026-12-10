import { useEffect, useRef, useState } from "react"
import { ActivityIndicator, Alert, type AlertButton, Image, Modal, Platform, Pressable, ScrollView, Text, TextInput, View } from "react-native"
import { router, type Href } from "expo-router"

import { getProductRoute, ROUTES } from "@/constants/routes"
import { useAsyncData } from "@/hooks/shared/use-async-data"
import { useAppSafeAreaInsets } from "@/hooks/use-app-safe-area-insets"
import { useThemeStyles } from "@/hooks/use-theme-styles"
import { getTranslationLocale } from "@/i18n/translations"
import { partnerOfferBody } from "@/i18n/loyalty"
import { useAuth } from "@/providers/auth-provider"
import { useLanguage } from "@/providers/language-provider"
import { useTheme } from "@/providers/theme-provider"
import { discountsIcons } from "@/screens/profile/discounts-menu-assets"
import { createProfileDiscountsScreenStyles } from "@/screens/profile/profile-discounts-screen.styles"
import { getMyAppRewards, getMyReviewPromotions } from "@/services/api/benefits"
import type { AppRewardsResponse } from "@/services/api/benefits.types"
import type { SettlementResponse } from "@/services/api/settlement"
import { bindMyReferrerCode, claimMyPersonalPromoCode, detachMyReferrerCode, getMyPromotions } from "@/services/api/users"
import { commerceAccountRevision } from "@/services/commerce-account"
import { choosePersonalPromoCode, hasNativePersonalPromoPrompt } from "@/services/personal-promo-prompt"
import { confirmPromoBinding } from "@/screens/cart/confirm-promo-binding"
import { getErrorMessage } from "@/utils/errors"
import { createUuid } from "@/utils/uuid"
import type { ProfilePromotionResponse } from "@/services/api/users.types"
import { formatSettlementMoney } from "@/utils/settlement"

export type DiscountSection = "offers" | "reviews" | "terms" | "codes" | "welcome"

type DetailsProps = {
    section: DiscountSection
    account: SettlementResponse | null
    accountStatus: string | null
    userId: number
    onClose: () => void
    onUnlinked: () => void
    onBound: (code: string) => void
    onOwnCodeClaimed: (code: string) => void
}

export function DiscountsDetails({ section, account, accountStatus, userId, onClose, onUnlinked, onBound, onOwnCodeClaimed }: DetailsProps) {
    const styles = useThemeStyles(createProfileDiscountsScreenStyles)
    const { milestones } = useAuth()
    const [claimedCode, setClaimedCode] = useState<string | null>(null)
    const ownCode = claimedCode ?? account?.own_promo_code ?? milestones?.data?.own_promo_code
    const canChooseOwn = !ownCode && !accountStatus && account?.status === "fresh"
        && (milestones?.data?.own_code_eligible || Number(account.total_purchases_rubles) >= 100_000)
    const { t } = useLanguage()
    const { palette, accentPalette } = useTheme()
    const { bottom } = useAppSafeAreaInsets()
    const [busy, setBusy] = useState(false)
    const [notice, setNotice] = useState("")
    const [entry, setEntry] = useState("")
    const [ownEntry, setOwnEntry] = useState("")
    const [ownNotice, setOwnNotice] = useState("")
    const pendingAction = useRef<"bind" | "unlink" | "claim" | null>(null)
    const nativePromoPrompt = hasNativePersonalPromoPrompt()
    const offers = useAsyncData<ProfilePromotionResponse[] | null>({
        deps: [userId, section], enabled: section === "offers" || section === "reviews",
        fetcher: section === "reviews" ? getMyReviewPromotions : getMyPromotions, initialData: null, showErrorAlert: false,
    })
    const rewards = useAsyncData<AppRewardsResponse | null>({
        deps: [userId], enabled: section === "welcome", fetcher: getMyAppRewards, initialData: null, showErrorAlert: false,
    })
    const resource = section === "welcome" ? rewards : offers
    const noReviewPromotions = section === "reviews" && !offers.loading && !offers.error && offers.data?.length === 0
    const reviewNoticeShown = useRef(false)
    useEffect(() => {
        if (!noReviewPromotions || reviewNoticeShown.current) return
        reviewNoticeShown.current = true
        const message = t("profile.discounts.reviewPromotionsEmpty")
        onClose()
        if (Platform.OS === "web") window.alert(message)
        else Alert.alert(t("profile.discounts.reviews"), message, [{ text: t("common.close") }])
    }, [noReviewPromotions, onClose, t])
    function openRoute(href: Href) {
        onClose()
        router.push(href)
    }

    function close() {
        if (pendingAction.current !== "unlink" && pendingAction.current !== "claim") onClose()
    }

    async function bind() {
        const code = entry.trim()
        if (!code || pendingAction.current || account?.status !== "fresh" || account.referrer_promo_code) return
        pendingAction.current = "bind"
        setBusy(true)
        setNotice("")
        try {
            if (!await confirmPromoBinding(t("cart.applyPromoCode"),
                t("cart.confirmPartnerOrder").replace("{code}", code), t("common.cancel"))) return
            const result = await bindMyReferrerCode(code)
            setEntry("")
            onBound(result.referrer_promo_code)
        } catch (error) {
            setNotice(getErrorMessage(error, t("cart.promoCodeUnavailableMessage")))
        } finally {
            setBusy(false)
            pendingAction.current = null
        }
    }

    async function claimOwnCode() {
        if (pendingAction.current || !canChooseOwn || (!nativePromoPrompt && !ownEntry.trim())) return
        const revision = commerceAccountRevision()
        pendingAction.current = "claim"
        setBusy(true)
        setOwnNotice("")
        try {
            const result = nativePromoPrompt
                ? await choosePersonalPromoCode(() => revision === commerceAccountRevision())
                : await claimMyPersonalPromoCode(ownEntry.trim())
            if (!result) return
            if (!result.own_promo_code) throw new Error(t("profile.referral.ownPromoFailed"))
            if (revision !== commerceAccountRevision()) return
            setClaimedCode(result.own_promo_code)
            milestones?.personalCodeClaimed(result)
            onOwnCodeClaimed(result.own_promo_code)
        } catch (error) {
            if (revision === commerceAccountRevision()) setOwnNotice(getErrorMessage(error, t("profile.referral.ownPromoFailed")))
        } finally {
            setBusy(false)
            pendingAction.current = null
        }
    }

    function confirmUnlink(title: string, message: string, action: Pick<AlertButton, "text" | "style">): Promise<boolean> {
        if (Platform.OS === "web") return Promise.resolve(window.confirm(`${title}\n\n${message}`))
        return new Promise(resolve => Alert.alert(title, message, [
            { text: t("common.cancel"), style: "cancel", onPress: () => resolve(false) },
            { ...action, onPress: () => resolve(true) },
        ], { cancelable: true, onDismiss: () => resolve(false) }))
    }

    async function unlink() {
        const code = account?.referrer_promo_code
        if (!code || account.status !== "fresh" || accountStatus || pendingAction.current) return
        const revision = commerceAccountRevision()
        pendingAction.current = "unlink"
        setBusy(true)
        setNotice("")
        try {
            const rate = account.personal_discount_percent
            const currentDiscount = Number(rate)
            const discount = rate && Number.isFinite(currentDiscount) && currentDiscount > 0 && currentDiscount <= 100
                ? t("profile.referral.detachCurrentDiscount").replace("{percent}", new Intl.NumberFormat(getTranslationLocale()).format(currentDiscount)) + "\n\n"
                : ""
            const proceed = await confirmUnlink(
                t("profile.referral.detachConfirmTitle"),
                discount + t("profile.referral.detachConfirmMessage").replace("{code}", code),
                { text: t("profile.referral.detachContinue") },
            )
            if (!proceed || revision !== commerceAccountRevision()) return
            const confirmed = await confirmUnlink(
                t("profile.referral.detachLossTitle"),
                t("profile.referral.detachLossMessage").replace("{code}", code),
                { text: t("profile.referral.detachConfirmAction"), style: "destructive" },
            )
            if (!confirmed || revision !== commerceAccountRevision()) return
            await detachMyReferrerCode(code, createUuid())
            if (revision !== commerceAccountRevision()) return
            onUnlinked()
            setNotice(t("profile.referral.detachSuccessTitle") + ". " + t("profile.referral.detachSuccessMessage"))
        } catch (error) {
            if (revision === commerceAccountRevision()) setNotice(getErrorMessage(error, t("profile.referral.detachFailed")))
        } finally {
            setBusy(false)
            pendingAction.current = null
        }
    }

    if (noReviewPromotions || (section === "reviews" && offers.loading && !offers.data)) return null

    return <Modal visible transparent animationType="fade" onRequestClose={close}>
        <View style={styles.modalBackdrop}>
            <Pressable accessible={false} importantForAccessibility="no" onPress={close} style={styles.dismissArea} />
            <View accessibilityViewIsModal onAccessibilityEscape={close} style={[styles.sheet, { paddingBottom: Math.max(bottom, 12) }]}>
                <View style={styles.sheetHeader}>
                    <Text accessibilityRole="header" style={styles.sheetTitle}>{t(`profile.discounts.${section}`)}</Text>
                    <Pressable accessibilityRole="button" accessibilityLabel={t("common.close")} onPress={close} style={styles.iconButton}>
                        <Image accessible={false} source={discountsIcons.close} style={{ width: 17, height: 17, tintColor: palette.mutedText }} />
                    </Pressable>
                </View>
                <ScrollView contentContainerStyle={styles.sheetBody}>
                    {section === "terms" && <>
                        <Text style={styles.body}>{t("profile.discounts.balanceHint")}</Text>
                        {([1, 2] as const).map(id => {
                            const selected = account?.loyalty_program === id
                            return <View key={id} testID={`loyalty-program-${id}`} accessibilityState={{ selected }}
                                style={[styles.detailCard, selected && { borderColor: accentPalette.primary }]}>
                                <Text style={styles.detailTitle}>{t(id === 1 ? "profile.referral.bonusProgramTitle" : "profile.referral.partnerProgramTitle")}</Text>
                                {selected && <Text style={styles.rowSubtitle}>{t("profile.discounts.programSelected")}</Text>}
                                <Text style={styles.value}>{id === 1 ? "5%" : "3–20%"}</Text>
                                <Text style={styles.body}>{t(id === 1 ? "profile.discounts.guideCashbackText" : "profile.discounts.guidePromoText")}</Text>
                                {id === 2 && <Text style={styles.body}>{t("profile.discounts.programRangeHint")}</Text>}
                            </View>
                        })}
                        {account?.loyalty_program === 2 && !milestones?.data?.offer_partner &&
                            <Text style={styles.body}>{t("profile.referral.programLockedHint")}</Text>}
                    </>}
                    {(section === "terms" || section === "codes") && accountStatus && <Text style={styles.body}>{accountStatus}</Text>}
                    {(section === "terms" || section === "codes") && milestones && <>
                        {milestones.data?.offer_partner && <View style={styles.detailCard}>
                            <Text style={styles.detailTitle}>{t("milestone.offerTitle")}</Text>
                            <Text style={styles.body}>{partnerOfferBody(milestones.data.company_promo_code)}</Text>
                            <Pressable accessibilityRole="button" disabled={!!milestones.pending} style={styles.action}
                                onPress={() => void milestones.accept()}>
                                <Text style={styles.actionLabel}>{t("milestone.accept")}</Text>
                            </Pressable>
                        </View>}
                        {!!milestones.pending && <ActivityIndicator accessibilityLabel={t("common.loading")} />}
                        {milestones.error && <>
                            <Text accessibilityLiveRegion="polite" style={styles.body}>{t(milestones.error === "accept" ? "milestone.acceptFailed" : "milestone.checkFailed")}</Text>
                            <Pressable accessibilityRole="button" onPress={() => void milestones.check()} style={styles.action}>
                                <Text style={styles.actionLabel}>{t("common.retry")}</Text>
                            </Pressable>
                        </>}
                    </>}
                    {section === "codes" && <>
                        {!!notice && <Text accessibilityLiveRegion="polite" style={styles.body}>{notice}</Text>}
                        {account?.referrer_promo_code ? <View style={styles.detailCard}>
                            <Text style={styles.rowSubtitle}>{t("profile.referral.attachedPromo")}</Text>
                            <Text selectable style={styles.value}>{account.referrer_promo_code}</Text>
                            {account.status === "fresh" && !accountStatus && <Pressable accessibilityRole="button" disabled={busy} onPress={unlink}
                                style={[styles.action, busy && styles.pressed]}>
                                <Text style={[styles.actionLabel, { color: palette.danger }]}>
                                    {t(busy ? "profile.referral.detachLoading" : "profile.referral.detachAction")}
                                </Text>
                            </Pressable>}
                        </View> : !accountStatus && account?.status === "fresh" && <View style={styles.detailCard}>
                            <Text style={styles.body}>{t("profile.discounts.noAttachedPromo")}</Text>
                            <TextInput value={entry} onChangeText={setEntry} editable={!busy}
                                accessibilityLabel={t("cart.promoCodePlaceholder")} placeholder={t("cart.promoCodePlaceholder")}
                                placeholderTextColor={palette.mutedText} autoCapitalize="none" autoCorrect={false}
                                style={styles.promoInput} returnKeyType="done" onSubmitEditing={() => void bind()} />
                            <Pressable accessibilityRole="button" disabled={busy || !entry.trim()} onPress={bind}
                                style={[styles.action, (busy || !entry.trim()) && styles.pressed]}>
                                {busy ? <ActivityIndicator /> : <Text style={styles.actionLabel}>{t("profile.referral.attachAction")}</Text>}
                            </Pressable>
                        </View>}
                        {!!ownCode && <View style={styles.detailCard}>
                            <Text style={styles.rowSubtitle}>{t("profile.referral.ownPromo")}</Text>
                            <Text selectable style={styles.value}>{ownCode}</Text>
                        </View>}
                        {!!canChooseOwn && <View style={styles.detailCard}>
                            <Text style={styles.detailTitle}>{t("profile.referral.ownPromoChoose")}</Text>
                            {!nativePromoPrompt && <TextInput value={ownEntry} editable={!busy} maxLength={32}
                                onChangeText={code => { setOwnEntry(code); setOwnNotice("") }}
                                accessibilityLabel={t("profile.referral.ownPromo")} placeholder={t("profile.referral.ownPromoPlaceholder")}
                                placeholderTextColor={palette.mutedText} autoCapitalize="none" autoCorrect={false}
                                style={styles.promoInput} returnKeyType="done" onSubmitEditing={() => void claimOwnCode()} />}
                            {!!ownNotice && <Text accessibilityLiveRegion="polite" style={styles.body}>{ownNotice}</Text>}
                            <Pressable accessibilityRole="button" disabled={busy || (!nativePromoPrompt && !ownEntry.trim())}
                                onPress={() => void claimOwnCode()} style={[styles.action, (busy || (!nativePromoPrompt && !ownEntry.trim())) && styles.pressed]}>
                                {pendingAction.current === "claim" ? <ActivityIndicator /> :
                                    <Text style={styles.actionLabel}>{t(nativePromoPrompt ? "profile.referral.ownPromoChoose" : "profile.referral.ownPromoCreate")}</Text>}
                            </Pressable>
                        </View>}
                    </>}

                    {(section === "offers" || section === "reviews") && <>
                        {section === "offers" && !offers.loading && !offers.error && offers.data?.length === 0 &&
                            <Text style={styles.body}>{t("profile.discounts.empty")}</Text>}
                        {offers.data?.map(promotion => <Pressable key={`${promotion.kind}-${promotion.category_id ?? promotion.product_id}-${promotion.product_id}`}
                            accessibilityRole="button" onPress={() => openRoute(promotion.kind === "category" && promotion.category_id
                                ? { pathname: ROUTES.discover, params: { categoryId: String(promotion.category_id) } }
                                : getProductRoute(promotion.product_id))}
                            style={({ pressed }) => [styles.offer, pressed && styles.pressed]}>
                            <Image accessible={false} resizeMode="contain" source={{ uri: promotion.image_url }} style={styles.offerImage} />
                            <View style={styles.offerCopy}>
                                <Text style={styles.rowTitle}>{promotion.title}</Text>
                                <Text style={styles.rowSubtitle}>{t(promotion.kind === "category" ? "profile.discounts.category" : "profile.discounts.product")}</Text>
                            </View>
                            <Text style={styles.detailTitle}>−{Number(promotion.discount_percent)}%</Text>
                        </Pressable>)}
                    </>}

                    {section === "welcome" && <>
                        <Text style={styles.body}>{t("profile.discounts.welcomeHint")}</Text>
                        {rewards.data && <View style={styles.detailCard}>
                            <Text style={styles.rowSubtitle}>{t("profile.discounts.balance")}</Text>
                            <Text style={styles.value}>{formatSettlementMoney(rewards.data.welcome_balance_rubles, 0)}</Text>
                            {Number(rewards.data.welcome_balance_rubles) > 0 && rewards.data.welcome_expires_at &&
                                <Text style={styles.body}>{t("profile.discounts.expires")} {new Date(rewards.data.welcome_expires_at).toLocaleString(getTranslationLocale(), {dateStyle: "medium", timeStyle: "short"})}</Text>}
                        </View>}
                    </>}
                    {(section === "offers" || section === "reviews" || section === "welcome") && <>
                        {resource.loading && <ActivityIndicator accessibilityLabel={t("common.loading")} color={accentPalette.primary} />}
                        {resource.error && <><Text style={styles.body}>{t(section === "reviews" ? "profile.discounts.reviewPromotionsError" : "profile.settlement.unavailable")}</Text>
                            <Pressable accessibilityRole="button" onPress={() => void resource.reload()} style={styles.action}>
                                <Text style={styles.actionLabel}>{t("common.retry")}</Text>
                            </Pressable></>}
                    </>}
                </ScrollView>
            </View>
        </View>
    </Modal>
}
