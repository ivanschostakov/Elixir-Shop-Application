import { requireOptionalNativeModule } from "expo"
import { createElement, useEffect, useState } from "react"
import { ActivityIndicator, Alert, Image, Modal, Platform, Pressable, StyleSheet, Text, View } from "react-native"
import { useSafeAreaInsets } from "react-native-safe-area-context"
import { Gesture, GestureDetector, GestureHandlerRootView } from "react-native-gesture-handler"
import Animated, { useAnimatedStyle, useSharedValue } from "react-native-reanimated"
import Svg, { Path } from "react-native-svg"
import { useLanguage } from "@/providers/language-provider"
import { previewSupportAttachment } from "@/services/api/support"
import type { SupportAttachment } from "@/services/api/support.types"
import { asSupportDataUrl, prepareTemporarySupportPdf, saveSupportAttachment } from "./support-preview-file"

type PdfPage = { base64: string; pageCount: number }
type PdfModule = { renderPdfPage: (uri: string, page: number) => Promise<PdfPage> }
const nativePreview = Platform.OS === "web" ? null : requireOptionalNativeModule<PdfModule>("ElixirSupportPreview")

const paths = {
    close: "m6 6 12 12M6 18 18 6",
    download: "M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4",
    back: "m15 5-7 7 7 7",
    next: "m9 5 7 7-7 7",
}

function IconButton({ label, icon, onPress, disabled, busy }: {
    label: string; icon: keyof typeof paths; onPress: () => void; disabled?: boolean; busy?: boolean
}) {
    return <Pressable accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ disabled, busy }}
        disabled={disabled || busy} onPress={onPress}
        style={({ pressed }) => [styles.iconButton, (pressed || disabled) && styles.dim]}>
        {busy ? <ActivityIndicator color="#fff" /> : <Svg width={23} height={23} viewBox="0 0 24 24"
            fill="none" stroke="#fff" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round" accessible={false}>
            <Path d={paths[icon]} />
        </Svg>}
    </Pressable>
}

function FailedPreview({ onRetry, label }: { onRetry?: () => void; label?: string }) {
    const { t } = useLanguage()
    return <View style={styles.center}>
        <Text style={styles.message}>{label ?? t("chat.attachmentsLoadFailedTitle")}</Text>
        {onRetry ? <Pressable accessibilityRole="button" onPress={onRetry} style={styles.retry}>
            <Text style={styles.message}>{t("common.retry")}</Text>
        </Pressable> : null}
    </View>
}

function WebPdfPreview({ file, title }: { file: Blob; title: string }) {
    const [url, setUrl] = useState("")
    useEffect(() => {
        const next = URL.createObjectURL(new Blob([file], { type: "application/pdf" }))
        setUrl(next)
        return () => URL.revokeObjectURL(next)
    }, [file])
    return url ? createElement("iframe", { src: url, title, style: { width: "100%", height: "100%", border: 0 } }) : null
}

function ZoomablePreview({ uri, label, onError }: { uri: string; label: string; onError?: () => void }) {
    const scale = useSharedValue(1)
    const x = useSharedValue(0)
    const y = useSharedValue(0)
    const beforeScale = useSharedValue(1)
    const beforeX = useSharedValue(0)
    const beforeY = useSharedValue(0)
    const viewport = useSharedValue({ width: 0, height: 0 })
    const pinch = Gesture.Pinch()
        .onStart(() => { beforeScale.value = scale.value })
        .onUpdate(event => { scale.value = Math.min(4, Math.max(1, beforeScale.value * event.scale)) })
        .onEnd(() => {
            const maxX = viewport.value.width * (scale.value - 1) / 2
            const maxY = viewport.value.height * (scale.value - 1) / 2
            x.value = Math.max(-maxX, Math.min(maxX, x.value))
            y.value = Math.max(-maxY, Math.min(maxY, y.value))
        })
    const pan = Gesture.Pan().maxPointers(1)
        .onStart(() => { beforeX.value = x.value; beforeY.value = y.value })
        .onUpdate(event => {
            const maxX = viewport.value.width * (scale.value - 1) / 2
            const maxY = viewport.value.height * (scale.value - 1) / 2
            x.value = Math.max(-maxX, Math.min(maxX, beforeX.value + event.translationX))
            y.value = Math.max(-maxY, Math.min(maxY, beforeY.value + event.translationY))
        })
    const doubleTap = Gesture.Tap().numberOfTaps(2).onEnd((_, success) => {
        if (!success) return
        scale.value = scale.value > 1 ? 1 : 2
        x.value = 0
        y.value = 0
    })
    const transform = useAnimatedStyle(() => ({
        transform: [{ translateX: x.value }, { translateY: y.value }, { scale: scale.value }],
    }))
    return <GestureHandlerRootView style={styles.zoomViewport} onLayout={event => { viewport.value = event.nativeEvent.layout }}>
        <GestureDetector gesture={Gesture.Simultaneous(pinch, pan, doubleTap)}>
            <Animated.View style={[styles.canvas, transform]}>
                <Image accessibilityLabel={label} source={{ uri }} resizeMode="contain" style={styles.fullImage} onError={onError} />
            </Animated.View>
        </GestureDetector>
    </GestureHandlerRootView>
}

function NativePdfPreview({ file }: { file: Blob }) {
    const { t } = useLanguage()
    const [uri, setUri] = useState("")
    const [index, setIndex] = useState(0)
    const [count, setCount] = useState(0)
    const [rendered, setRendered] = useState<{ index: number; base64: string } | null>(null)
    const [failed, setFailed] = useState(false)
    const [attempt, setAttempt] = useState(0)
    useEffect(() => {
        let active = true
        let temporary: Awaited<ReturnType<typeof prepareTemporarySupportPdf>> | null = null
        setUri("")
        setFailed(false)
        void prepareTemporarySupportPdf(file).then(value => {
            if (!active) {
                value.dispose()
                return
            }
            temporary = value
            setUri(value.uri)
        }).catch(() => { if (active) setFailed(true) })
        return () => {
            active = false
            temporary?.dispose()
        }
    }, [file, attempt])
    useEffect(() => {
        if (!uri || !nativePreview) return
        let active = true
        setFailed(false)
        void nativePreview.renderPdfPage(uri, index).then(page => {
            if (!active) return
            setCount(page.pageCount)
            setRendered({ index, base64: page.base64 })
        }).catch(() => { if (active) setFailed(true) })
        return () => { active = false }
    }, [uri, index])
    const ready = rendered?.index === index && !failed
    return <>
        <View style={styles.canvas}>
            {failed ? <FailedPreview onRetry={() => setAttempt(value => value + 1)} />
                : ready ? <ZoomablePreview key={index} label={`${t("chat.supportPdfPage")} ${index + 1}`}
                    uri={`data:image/jpeg;base64,${rendered.base64}`} />
                : <ActivityIndicator color="#fff" />}
        </View>
        {count > 1 ? <View style={styles.pager}>
            <IconButton label={t("chat.supportPreviousPage")} icon="back" disabled={index === 0}
                onPress={() => setIndex(value => Math.max(0, value - 1))} />
            <Text accessibilityLiveRegion="polite" style={styles.pageNumber}>{index + 1} / {count}</Text>
            <IconButton label={t("chat.supportNextPage")} icon="next" disabled={index >= count - 1}
                onPress={() => setIndex(value => Math.min(count - 1, value + 1))} />
        </View> : null}
    </>
}

export function SupportAttachmentViewer({ attachment, onClose }: { attachment: SupportAttachment; onClose: () => void }) {
    const { t } = useLanguage()
    const { top, bottom } = useSafeAreaInsets()
    const [file, setFile] = useState<Blob | null>(null)
    const [image, setImage] = useState("")
    const [failed, setFailed] = useState(false)
    const [attempt, setAttempt] = useState(0)
    const [saving, setSaving] = useState(false)
    const isImage = attachment.mime_type.startsWith("image/")
    const isPdf = attachment.mime_type === "application/pdf"
    const canPreview = isImage || isPdf && (Platform.OS === "web" || nativePreview != null)

    useEffect(() => {
        if (!canPreview) return
        let active = true
        setImage("")
        setFailed(false)
        void (async () => {
            const blob = await previewSupportAttachment(attachment.id, "inline")
            if (isImage) {
                const data = await asSupportDataUrl(blob)
                if (active) setImage(data)
            } else if (blob.type !== "application/pdf") {
                throw new Error("Invalid PDF preview")
            } else if (active) {
                setFile(blob)
            }
        })().catch(() => { if (active) setFailed(true) })
        return () => { active = false }
    }, [canPreview, attachment.id, isImage, attempt])

    async function save() {
        setSaving(true)
        try {
            await saveSupportAttachment(attachment)
        } catch (error) {
            if (!/cancel/i.test(String(error))) Alert.alert(t("common.errorTitle"), t("chat.attachmentsLoadFailedTitle"))
        } finally {
            setSaving(false)
        }
    }

    return <Modal visible animationType="fade" onRequestClose={onClose} statusBarTranslucent>
        <View accessibilityViewIsModal style={[styles.modal, { paddingTop: top, paddingBottom: bottom }]}>
            <View style={styles.toolbar}>
                <IconButton label={t("common.close")} icon="close" onPress={onClose} />
                <Text style={styles.title} numberOfLines={1}>{attachment.original_filename}</Text>
                <IconButton label={t("chat.saveAttachment")} icon="download" onPress={() => void save()} busy={saving} />
            </View>
            {!canPreview ? <FailedPreview label={isPdf ? t("chat.supportPdfNeedsUpdate") : undefined} />
                : failed ? <FailedPreview onRetry={() => setAttempt(value => value + 1)} />
                : isImage && image ? <ZoomablePreview label={attachment.original_filename}
                    uri={image} onError={() => setFailed(true)} />
                : file ? Platform.OS === "web"
                    ? <View style={styles.canvas}><WebPdfPreview file={file} title={attachment.original_filename} /></View>
                    : <NativePdfPreview file={file} />
                : <View style={styles.center}><ActivityIndicator color="#fff" /></View>}
        </View>
    </Modal>
}

const styles = StyleSheet.create({
    modal: { flex: 1, backgroundColor: "#121519" },
    toolbar: { height: 52, flexDirection: "row", alignItems: "center", gap: 8, paddingHorizontal: 8 },
    title: { flex: 1, color: "#fff", fontSize: 15, fontWeight: "600", textAlign: "center" },
    iconButton: { height: 44, width: 44, alignItems: "center", justifyContent: "center" },
    dim: { opacity: 0.45 },
    fullImage: { flex: 1, width: "100%", height: "100%" },
    zoomViewport: { flex: 1, overflow: "hidden" },
    center: { flex: 1, alignItems: "center", justifyContent: "center", gap: 14, padding: 24 },
    canvas: { flex: 1, justifyContent: "center", minHeight: 0 },
    message: { color: "#fff", textAlign: "center", fontSize: 15 },
    retry: { paddingVertical: 11, paddingHorizontal: 17, borderRadius: 6, backgroundColor: "#303841" },
    pager: { height: 52, flexDirection: "row", alignItems: "center", justifyContent: "center", gap: 18 },
    pageNumber: { color: "#fff", minWidth: 72, textAlign: "center", fontVariant: ["tabular-nums"] },
})
