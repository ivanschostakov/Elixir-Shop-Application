import { createContext, useContext, type ReactNode } from "react"
import { Pressable, ScrollView, StyleSheet, Text, TextInput, View, type TextInputProps } from "react-native"
import Svg, { Path } from "react-native-svg"
import { AppFormLayout } from "@/components/platform/app-form-layout"
import { AppSegmentedControl } from "@/components/platform/app-segmented-control"
import { useTheme } from "@/providers/theme-provider"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { MentorHomeHeader } from "./mentor-home"
import { MentorQuestionIcon, type MentorQuestionIconName } from "./mentor-question-icon"
import { MentorFooterAction, useMentorFooterSlot } from "./mentor-tab-footer"

const light = { surface: "#FFFFFF", text: "#151515", muted: "#626262", soft: "#F3F3F1", border: "#E4E5E3", green: "#3C7658", accent: "#326A4E", pale: "#E7F0E9", warning: "#FFF4E2", warningText: "#73501D", intakeBackground: "#F6F8F5", intakeCard: "#FFFFFF" }
const dark = { surface: "#171A1D", text: "#F2F5F3", muted: "#B1B9B4", soft: "#242927", border: "#414944", green: "#347353", accent: "#9CD9B4", pale: "#263D30", warning: "#392F21", warningText: "#F3D5A0", intakeBackground: "#171A1D", intakeCard: "#242927" }
const Palette = createContext(light)
export const useCourseColors = () => useContext(Palette)

export function CourseSurface({ children }: { children: ReactNode }) {
    const colors = useTheme().isDark ? dark : light
    return <Palette.Provider value={colors}><View style={[styles.screen, { backgroundColor: colors.surface }]}>{children}</View></Palette.Provider>
}

export function CourseFrame({ title, page, step, steps = 2, onBack, onSettings, footer, overlay, children }: {
    title: string; page: string; step?: number; steps?: number; onBack: () => void; onSettings?: () => void; footer?: ReactNode; overlay?: ReactNode; children: ReactNode
}) {
    const colors = useCourseColors()
    const intake = page === "intake"
    const sharedFooter = useMentorFooterSlot()
    return <AppFormLayout style={styles.frame} testID={"mentor-course-" + page} enabled={!sharedFooter} androidBehavior={null}>
        <View style={[styles.screen, intake && { backgroundColor: colors.intakeBackground }]} pointerEvents={overlay ? "none" : "auto"}
            accessibilityElementsHidden={!!overlay} importantForAccessibility={overlay ? "no-hide-descendants" : "auto"}>
            <MentorHomeHeader title={title} leftAlignTitle={intake} onBack={onBack} onSettings={onSettings} settingsLabel={mt("Настройки курса")} />
            {!!step && <View style={styles.stepRow}>
                <View accessibilityRole="progressbar" accessibilityValue={{ min: 0, max: steps, now: step }} style={[styles.progressTrack, { backgroundColor: colors.soft }]}>
                    <View style={[styles.progress, { width: `${step * 100 / steps}%`, backgroundColor: colors.green }]} />
                </View>
                <Text style={[styles.step, { color: colors.muted }]}>{step}/{steps}</Text>
            </View>}
            {page === "home" ? <View style={[styles.body, styles.fixedBody]}>{children}</View> :
            <ScrollView key={page} style={styles.scroll} contentContainerStyle={[styles.body, intake && styles.intakeBody]} keyboardShouldPersistTaps="handled" keyboardDismissMode="on-drag">{children}</ScrollView>}
            <MentorFooterAction>{footer && (!sharedFooter || !overlay) ? <Palette.Provider value={colors}>
                <View style={sharedFooter ? styles.footerActions : [styles.footer, intake && styles.intakeFooter]}>{footer}</View>
            </Palette.Provider> : null}</MentorFooterAction>
        </View>
        {overlay}
    </AppFormLayout>
}

export function CourseText({ children, type = "body", numberOfLines }: { children: ReactNode; numberOfLines?: number; type?: "body" | "title" | "heading" | "muted" | "accent" | "inverse" | "hero" }) {
    const c = useCourseColors()
    const color = type === "muted" ? c.muted : type === "accent" ? c.accent : type === "inverse" || type === "hero" ? "#FFFFFF" : c.text
    return <Text numberOfLines={numberOfLines} accessibilityRole={type === "title" || type === "heading" || type === "hero" ? "header" : undefined} style={[styles.text, type === "body" ? undefined : styles[type], { color }]}>{children}</Text>
}

export function CourseButton({ label, accessibilityLabel, onPress, type = "primary", disabled = false, selected }: {
    label: string; accessibilityLabel?: string; onPress: () => void; type?: "primary" | "link" | "inverse" | "choice"; disabled?: boolean; selected?: boolean
}) {
    const c = useCourseColors()
    const bg = type === "primary" ? c.green : type === "inverse" ? "#FFFFFF" : type === "choice" ? (selected ? c.pale : c.soft) : "transparent"
    return <Pressable accessibilityRole="button" accessibilityLabel={accessibilityLabel} accessibilityState={{ disabled, selected }} disabled={disabled} onPress={onPress}
        style={({ pressed }) => [styles.button, type === "link" && styles.link, { backgroundColor: bg, opacity: disabled ? .48 : pressed ? .76 : 1 }]}>
        <Text style={[styles.buttonText, { color: type === "primary" ? "#FFFFFF" : type === "inverse" ? light.accent : c.accent }]}>{label}</Text>
    </Pressable>
}

export function CourseIconButton({ icon, label, onPress, disabled = false }: { icon: MentorQuestionIconName; label: string; onPress: () => void; disabled?: boolean }) {
    const c = useCourseColors()
    return <Pressable accessibilityRole="button" accessibilityLabel={label} accessibilityState={{ disabled }} disabled={disabled} onPress={onPress}
        style={({ pressed }) => [styles.iconButton, { opacity: disabled ? 0.45 : pressed ? 0.7 : 1 }]}>
        <MentorQuestionIcon name={icon} size={23} color={c.accent} />
    </Pressable>
}

export function CourseModeControl({ value, onChange, disabled }: {
    value: "appointment" | "program"; onChange: (mode: "appointment" | "program") => void; disabled?: boolean
}) {
    const { isDark } = useTheme()
    const c = useCourseColors()
    return <View style={styles.modeRow}>
        <AppSegmentedControl options={[
            { value: "appointment", label: mt("Расписание") },
            { value: "program", label: mt("Моя программа") },
        ]} value={value} onChange={onChange} disabled={disabled} nativeDark={isDark}
            styles={{
                modeSwitcher: [styles.modeSwitcher, { backgroundColor: c.soft }],
                modeIndicator: [styles.modeIndicator, { backgroundColor: c.pale }],
                modeButton: styles.modeButton,
                modeText: [styles.modeText, { color: c.muted }],
                modeTextActive: { color: c.accent },
            }} />
    </View>
}

export function CourseSparkle({ color }: { color: string }) {
    return <Svg width={22} height={22} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth={1.7} strokeLinejoin="round" accessible={false}>
        <Path d="M10 2c1.2 4.3 2.7 5.8 7 7-4.3 1.2-5.8 2.7-7 7-1.2-4.3-2.7-5.8-7-7 4.3-1.2 5.8-2.7 7-7Zm8 11c.8 2.6 1.4 3.2 4 4-2.6.8-3.2 1.4-4 4-.8-2.6-1.4-3.2-4-4 2.6-.8 3.2-1.4 4-4Z" />
    </Svg>
}

export function CourseCard({ children, tone = "soft" }: { children: ReactNode; tone?: "soft" | "outline" | "green" | "warning" | "success" }) {
    const c = useCourseColors()
    return <View style={[styles.card, { backgroundColor: tone === "outline" ? c.surface : tone === "green" ? c.green : tone === "warning" ? c.warning : tone === "success" ? c.pale : c.soft, borderWidth: tone === "outline" ? 1 : 0, borderColor: c.accent }]}>{children}</View>
}

export function CourseRow({ label, value, onPress, icon }: { label: string; value?: string; onPress?: () => void; icon?: MentorQuestionIconName }) {
    const c = useCourseColors()
    const content = <>{icon && <MentorQuestionIcon name={icon} color={c.accent} size={22} />}<Text style={[styles.rowLabel, { color: c.text }]}>{label}</Text>
        {!!value && <Text style={[styles.rowValue, { color: c.muted }]}>{value}</Text>}{onPress && <MentorQuestionIcon name="chevronRight" color={c.accent} size={18} />}</>
    const style = [styles.row, { borderColor: c.border }]
    return onPress ? <Pressable accessibilityRole="button" onPress={onPress} style={style}>{content}</Pressable> : <View style={style}>{content}</View>
}

export function CourseField({ label, accessibilityLabel = label, ...props }: TextInputProps & { label: string }) {
    const c = useCourseColors()
    return <View style={styles.field}><CourseText type="heading">{label}</CourseText>
        <TextInput {...props} accessibilityLabel={accessibilityLabel} placeholderTextColor={c.muted} selectionColor={c.accent}
            style={[styles.input, props.multiline && styles.multiline, { color: c.text, borderColor: c.border }, props.style]} /></View>
}

export const courseLayout = StyleSheet.create({
    inline: { flexDirection: "row", alignItems: "center", gap: 8 },
    split: { flexDirection: "row", alignItems: "center", justifyContent: "space-between", gap: 4 },
    flex: { flex: 1, minWidth: 0 },
    group: { gap: 6 },
    choiceRow: { flexDirection: "row", flexWrap: "wrap", gap: 6 },
})

const styles = StyleSheet.create({
    screen: { flex: 1, width: "100%", minHeight: 0 },
    frame: { flex: 1, width: "100%", maxWidth: 560, alignSelf: "center", minHeight: 0 },
    iconButton: { width: 44, height: 44, alignItems: "center", justifyContent: "center" },
    stepRow: { flexDirection: "row", alignItems: "center", gap: 12, marginHorizontal: 22, marginBottom: 6 },
    step: { fontWeight: "600", fontSize: 14 },
    progressTrack: { flex: 1, height: 4, borderRadius: 2 },
    progress: { height: 4, borderRadius: 2 },
    modeRow: { minHeight: 44, flexDirection: "row" },
    modeSwitcher: { flex: 1, flexDirection: "row", borderRadius: 9, minHeight: 44, padding: 3 },
    modeIndicator: { position: "absolute", top: 3, bottom: 3, left: 3, borderRadius: 7 },
    modeButton: { minWidth: 0, alignItems: "center", justifyContent: "center", paddingHorizontal: 6 },
    modeText: { fontSize: 15, lineHeight: 21, fontWeight: "600" },
    scroll: { flex: 1, minHeight: 0 },
    body: { paddingHorizontal: 22, paddingTop: 10, paddingBottom: 14, gap: 14, flexGrow: 1 },
    fixedBody: { flex: 1, minHeight: 0, flexGrow: 1, gap: 9 },
    footer: { paddingHorizontal: 22, paddingTop: 5, paddingBottom: 12, gap: 4 },
    footerActions: { gap: 4 },
    intakeBody: { paddingHorizontal: 16, paddingTop: 8, gap: 12 },
    intakeFooter: { paddingHorizontal: 16, paddingTop: 8 },
    text: { fontSize: 16, lineHeight: 22, flexShrink: 1 },
    title: { fontSize: 30, lineHeight: 36, fontWeight: "800" },
    heading: { fontSize: 17, lineHeight: 22, fontWeight: "800" },
    muted: { fontSize: 15, lineHeight: 21 },
    accent: { fontWeight: "800", fontSize: 16 },
    inverse: { fontSize: 16, fontWeight: "600" },
    hero: { fontSize: 30, lineHeight: 34, fontWeight: "900" },
    card: { borderRadius: 19, padding: 15, gap: 8 },
    button: { minHeight: 47, paddingHorizontal: 11, paddingVertical: 10, justifyContent: "center", alignItems: "center", borderRadius: 13 },
    link: { minHeight: 40, paddingVertical: 6 },
    buttonText: { fontSize: 16, fontWeight: "800", textAlign: "center", flexShrink: 1 },
    row: { minHeight: 44, paddingVertical: 8, flexDirection: "row", alignItems: "center", gap: 8, borderBottomWidth: StyleSheet.hairlineWidth },
    rowLabel: { flex: 1, fontSize: 16, fontWeight: "700" },
    rowValue: { maxWidth: "48%", fontSize: 14, flexShrink: 1, textAlign: "right" },
    field: { gap: 5 },
    input: { minHeight: 44, borderWidth: 1, borderRadius: 11, padding: 10, fontSize: 16, lineHeight: 21 },
    multiline: { minHeight: 78, textAlignVertical: "top" },
})
