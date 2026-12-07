import { useEffect, useState } from "react"
import { ActivityIndicator, Image, Pressable, Text, View } from "react-native"
import Svg, { Path } from "react-native-svg"
import { useThemeStyles } from "@/hooks/use-theme-styles"
import { useLanguage } from "@/providers/language-provider"
import { useTheme } from "@/providers/theme-provider"
import { previewSupportAttachment } from "@/services/api/support"
import type { SupportAttachment } from "@/services/api/support.types"
import { createSupportChatStyles } from "./support-chat-screen.styles"
import { asSupportDataUrl } from "./support-preview-file"

export function SupportMessageAttachment({ attachment, onOpen }: {
    attachment: SupportAttachment
    onOpen: () => void
}) {
    const { t } = useLanguage()
    const { palette } = useTheme()
    const styles = useThemeStyles(createSupportChatStyles)
    const [uri, setUri] = useState("")
    const [failed, setFailed] = useState(false)
    const { id, original_filename: name, mime_type: mime } = attachment
    const isImage = mime.startsWith("image/")
    useEffect(() => {
        if (!isImage) return
        let active = true
        void previewSupportAttachment(id, "thumbnail").then(asSupportDataUrl).then(value => {
            if (active) setUri(value)
        }).catch(() => { if (active) setFailed(true) })
        return () => { active = false }
    }, [id, isImage])

    return <Pressable accessibilityRole="button"
        accessibilityLabel={`${t("chat.supportOpenAttachment")}: ${name}`}
        onPress={onOpen} style={({ pressed }) => ({ opacity: pressed ? 0.72 : 1 })}>
        {isImage && !failed ? <View style={styles.attachmentImage}>
            {uri ? <Image source={{ uri }} style={styles.attachmentThumbnail} resizeMode="cover" onError={() => setFailed(true)} />
                : <ActivityIndicator color={palette.primary} />}
        </View> : <View style={styles.attachmentFile}>
            <View style={styles.attachmentFileIcon}>
                <Svg width={23} height={23} viewBox="0 0 24 24" fill="none" stroke={palette.primary} strokeWidth={1.8}>
                    <Path d="M13 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9ZM13 2v7h7M8 13h8m-8 4h6" />
                </Svg>
            </View>
            <View style={styles.attachmentFileText}>
                <Text numberOfLines={2} style={styles.attachmentName}>{name}</Text>
                <Text style={styles.attachmentType}>{mime === "application/pdf" ? "PDF" : t("chat.attachmentsFileTitle")}</Text>
            </View>
        </View>}
    </Pressable>
}
