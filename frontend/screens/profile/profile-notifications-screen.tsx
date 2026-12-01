import { useRef, useState } from "react"
import { ActivityIndicator, Alert, Linking, Platform, Pressable, Text, View } from "react-native"

import { FeedTemplate } from "@/components/templates/feed-template"
import { useAsyncData } from "@/hooks/shared/use-async-data"
import { useThemeStyles } from "@/hooks/use-theme-styles"
import { useAuth } from "@/providers/auth-provider"
import { useLanguage } from "@/providers/language-provider"
import { useTheme } from "@/providers/theme-provider"
import { CommunityGroupNotificationSwitch } from "@/screens/chat/community-notifications"
import { createProfileScreenStyles } from "@/screens/profile/profile-screen.styles"
import { getCommunityNotificationSettings, setCommunityNotificationsMuted } from "@/services/api/community"
import type { CommunityNotificationSettings } from "@/services/api/community.types"
import { syncPushNotifications } from "@/services/notifications/order-status-notifications"

export default function ProfileNotificationsScreen() {
    const { user } = useAuth()
    return user ? <NotificationSettings key={user.id} userId={user.id} /> : null
}

function NotificationSettings({ userId }: { userId: number }) {
    const styles = useThemeStyles(createProfileScreenStyles)
    const { t } = useLanguage()
    const { palette } = useTheme()
    const { data, error, reload, setData } = useAsyncData<CommunityNotificationSettings | null>({
        deps: [userId],
        fetcher: getCommunityNotificationSettings,
        initialData: null,
        showErrorAlert: false,
    })
    const saving = useRef(false)
    const [busy, setBusy] = useState(false)
    const [saveFailed, setSaveFailed] = useState(false)
    const supportsDeviceSettings = Platform.OS === "ios" || Platform.OS === "android"

    async function changeGroupNotifications(muted: boolean) {
        if (saving.current) return
        saving.current = true
        setBusy(true)
        setSaveFailed(false)
        try {
            const settings = await setCommunityNotificationsMuted(muted)
            setData(settings)
            if (supportsDeviceSettings && !settings.muted) void syncPushNotifications({ requestPermissions: true })
        } catch {
            setSaveFailed(true)
        } finally {
            saving.current = false
            setBusy(false)
        }
    }

    return (
        <FeedTemplate contentContainerStyle={styles.content} scrollViewStyle={styles.container} style={styles.screen}>
            <View style={styles.sectionCard}>
                {data ? (
                    <>
                        <CommunityGroupNotificationSwitch muted={data.muted} busy={busy} onChange={changeGroupNotifications} />
                        <Text style={styles.sectionDescription}>{t("profile.notifications.groupDescription")}</Text>
                        {saveFailed ? <Text accessibilityLiveRegion="polite" style={styles.sectionDescription}>{t("chat.communityNotificationSaveFailed")}</Text> : null}
                    </>
                ) : error ? (
                    <>
                        <Text accessibilityLiveRegion="polite" style={styles.sectionDescription}>{t("profile.notifications.loadFailed")}</Text>
                        <Pressable accessibilityRole="button" onPress={() => { void reload() }} style={styles.signOutButton}>
                            <Text style={styles.signOutButtonText}>{t("common.retry")}</Text>
                        </Pressable>
                    </>
                ) : <ActivityIndicator accessibilityLabel={t("common.loading")} color={palette.primary} />}
            </View>
            {supportsDeviceSettings ? (
                <Pressable
                    accessibilityRole="button"
                    onPress={() => {
                        void Linking.openSettings().catch(() => Alert.alert(t("route.profileNotifications"), t("profile.notifications.deviceFailed")))
                    }}
                    style={({ pressed }) => [styles.historyCardButton, pressed && styles.historyCardButtonPressed]}
                >
                    <View style={styles.sectionCard}>
                        <View style={styles.historyCardHeader}>
                            <View style={styles.historyCardCopy}>
                                <Text style={styles.historyCardTitle}>{t("profile.notifications.deviceSettings")}</Text>
                                <Text style={styles.historyCardSubtitle}>{t("profile.notifications.deviceDescription")}</Text>
                            </View>
                            <Text accessible={false} style={styles.historyCardArrow}>{">"}</Text>
                        </View>
                    </View>
                </Pressable>
            ) : null}
        </FeedTemplate>
    )
}
