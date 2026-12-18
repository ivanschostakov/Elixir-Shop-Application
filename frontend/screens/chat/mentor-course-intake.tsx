import { useState } from "react"
import { Pressable, StyleSheet, Text, View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import type { CourseIntakeDecision, CourseIntakeProposal, Stage } from "@/services/api/companion"
import { courseDayLabel, courseRouteLabels, courseWeekdays } from "./mentor-course-data"
import { CourseText, useCourseColors } from "./mentor-course-ui"
import { mentorUnitLabel } from "./mentor-data"
import { MentorQuestionIcon } from "./mentor-question-icon"

type Outcome = CourseIntakeDecision["outcome"]

const outcomes = [
    { value: "approved", label: "Одобрил" },
    { value: "amended", label: "С правками" },
    { value: "rejected", label: "Отклонил" },
] as const
const decisionLabels = { approved: "Врач одобрил", amended: "Врач исправил", rejected: "Врач отклонил" } as const

function stageTiming(stage: Stage) {
    const rhythm = stage.weekdays.length ? stage.weekdays.map(day => mt(courseWeekdays[day])).join(", ")
        : stage.interval_days === 1 ? mt("Каждый день") : mt("Каждые {0} дн.", [stage.interval_days])
    return rhythm + " · " + stage.times.map(time => time.slice(0, 5)).join(", ")
}

function amountLabel(amount: Stage["amount"], unit: Exclude<Stage["unit"], "event">) {
    const label = unit === "tablet" ? mt("табл.") : unit === "capsule" ? mt("капс.") : mentorUnitLabel(unit)
    return `${amount} ${label}`
}

function stageDates(stage: Stage) {
    const { start_date: start, end_date: end } = stage
    const spansYear = Date.parse(end) - Date.parse(start) >= 365 * 86400000
    const options = { day: "numeric", month: "short", year: spansYear ? "numeric" : undefined } as const
    if (start === end) return courseDayLabel(start, options)
    return courseDayLabel(start, options) + " – " + courseDayLabel(end, options)
}

export function CourseIntakeStatus({ decision }: { decision?: CourseIntakeDecision | null }) {
    const c = useCourseColors()
    const rejected = decision?.outcome === "rejected"
    const color = rejected ? c.muted : c.accent
    return <View style={[styles.status, { backgroundColor: rejected ? c.soft : c.pale }]} accessibilityLiveRegion="polite">
        <MentorQuestionIcon name={decision ? rejected ? "close" : "check" : "clock"} size={19} color={color} />
        <Text style={[styles.statusText, { color }]}>{mt(decision ? decisionLabels[decision.outcome] : "Черновик · ждёт решения")}</Text>
    </View>
}

export function CourseIntakePreview({ proposal, onOpenSource }: {
    proposal: CourseIntakeProposal
    onOpenSource: (url: string) => void
}) {
    const c = useCourseColors()
    const [expanded, setExpanded] = useState(false)
    const panel = { backgroundColor: c.intakeCard, borderColor: c.border }
    const hasNotes = !!proposal.source_url || !!proposal.references?.length
    const sourceLink = (url: string, title?: string | null) =>
        <Pressable accessibilityRole="link" onPress={() => onOpenSource(url)} style={styles.sourceLink}>
            <CourseText type="accent">{title || mt("Источник")}</CourseText>
        </Pressable>

    return <View style={styles.preview}>
        <View style={[styles.schedule, panel]}>
            <Text accessibilityRole="header" style={[styles.sectionTitle, { color: c.text }]}>{mt("Расписание приёмов")}</Text>
            {proposal.plan ? proposal.plan.items.map((item, index) => {
                const rows = item.stages.map(stage => ({ stage, timing: stageTiming(stage),
                    route: stage.unit !== "event" && stage.route ? courseRouteLabels()[stage.route] : "" }))
                const first = rows[0]
                const sharedTiming = first && rows.every(row => row.timing === first.timing) ? first.timing : ""
                const sharedRoute = first && rows.every(row => row.route === first.route) ? first.route : ""
                const subtitle = [sharedTiming, sharedRoute].filter(Boolean).join(" · ")
                return <View key={index} style={[styles.scheduleItem, index > 0 && styles.nextItem, { borderColor: c.border }]}>
                    <CourseText type="heading">{item.name}</CourseText>
                    {!!subtitle && <Text style={[styles.metadata, { color: c.muted }]}>{subtitle}</Text>}
                    <View style={styles.timeline}>
                        {rows.map(({ stage, timing, route }, stageIndex) => (
                            <View key={stageIndex} style={styles.timelineRow}>
                                <View style={styles.marker} accessible={false}>
                                    {stageIndex > 0 && <View style={[styles.line, styles.lineAbove, { backgroundColor: c.border }]} />}
                                    {stageIndex < rows.length - 1 && <View style={[styles.line, styles.lineBelow, { backgroundColor: c.border }]} />}
                                    <View style={[styles.dot, { backgroundColor: c.accent }]} />
                                </View>
                                <View style={[styles.stage, stageIndex > 0 && styles.itemDivider, { borderColor: c.border }]}>
                                    <View style={styles.stageDetails}>
                                        <Text style={[styles.date, { color: c.text }]}>{stageDates(stage)}</Text>
                                        {!sharedTiming && <Text style={[styles.metadata, { color: c.muted }]}>{timing}</Text>}
                                        {!sharedRoute && !!route && <Text style={[styles.metadata, { color: c.muted }]}>{route}</Text>}
                                    </View>
                                    {stage.unit !== "event" && <Text style={[styles.amount, { color: c.text }]}>{amountLabel(stage.amount, stage.unit)}</Text>}
                                </View>
                            </View>
                        ))}
                    </View>
                </View>
            }) : <CourseText type="muted">{mt("Расписание заполняется после консультации.")}</CourseText>}
            {!!proposal.missing_products?.length && <View style={styles.note}>
                <CourseText type="heading">{mt("Уточнить схему у врача")}</CourseText>
                <CourseText>{proposal.missing_products.join(", ")}</CourseText>
            </View>}
        </View>
        {hasNotes && <View style={[styles.notes, panel]}>
            <Pressable accessibilityRole="button" aria-expanded={expanded} onPress={() => setExpanded(value => !value)}
                style={({ pressed }) => [styles.disclosure, { opacity: pressed ? 0.72 : 1 }]}>
                <MentorQuestionIcon name="summary" size={21} color={c.accent} />
                <Text style={[styles.disclosureLabel, { color: c.text }]}>{mt(proposal.references?.length ? "Заметки ИИ" : "Материалы для консультации")}</Text>
                <View style={expanded ? styles.rotateChevron : undefined}><MentorQuestionIcon name="chevronDown" size={18} color={c.muted} /></View>
            </Pressable>
            {expanded && <View style={[styles.notesBody, { borderColor: c.border }]}>
                {proposal.source_url && sourceLink(proposal.source_url, proposal.source_title)}
                {proposal.references?.map((reference, index) => <View key={index} style={styles.note}>
                    <CourseText type="heading">{reference.product_name || reference.source_title}</CourseText>
                    {!!reference.excerpt && <CourseText>{reference.excerpt}</CourseText>}
                    {reference.suggested_times && <CourseText type="muted">{mt("Время в черновике предварительное. Уточните его у врача.")}</CourseText>}
                    {reference.source_url ? sourceLink(reference.source_url, reference.source_title)
                        : reference.product_name && reference.source_title !== reference.product_name && !!reference.source_title
                            && <CourseText type="muted">{reference.source_title}</CourseText>}
                </View>)}
            </View>}
        </View>}
    </View>
}

export function CourseIntakeChoices({ value, canApprove, busy, onChange }: {
    value: Outcome | null
    canApprove: boolean
    busy: boolean
    onChange: (outcome: Outcome) => void
}) {
    const c = useCourseColors()
    return <View style={styles.decision}>
        <Text accessibilityRole="header" style={[styles.sectionTitle, { color: c.text }]}>{mt("Решение врача")}</Text>
        <View accessibilityRole="radiogroup" accessibilityLabel={mt("Решение врача")}
            style={[styles.choices, { backgroundColor: c.intakeCard, borderColor: c.border }]}>
            {outcomes.map(({ value: outcome, label }) => {
                const selected = value === outcome
                const unavailable = outcome === "approved" && !canApprove
                return <Pressable key={outcome} accessibilityRole="radio" aria-checked={selected}
                    disabled={busy || unavailable} onPress={() => onChange(outcome)} style={({ pressed }) => [
                        styles.choice, { backgroundColor: selected ? c.pale : "transparent",
                            borderColor: selected ? c.accent : "transparent", opacity: unavailable ? 0.45 : pressed ? 0.72 : 1 },
                    ]}>
                    <View style={[styles.radio, { borderColor: selected ? c.green : c.muted, backgroundColor: selected ? c.green : "transparent" }]}>
                        {selected && <MentorQuestionIcon name="check" size={10} color="#FFFFFF" />}
                    </View>
                    <Text style={[styles.choiceLabel, { color: c.text }]}>{mt(label)}</Text>
                </Pressable>
            })}
        </View>
    </View>
}

const styles = StyleSheet.create({
    status: { minHeight: 42, paddingHorizontal: 12, paddingVertical: 8, borderRadius: 12, flexDirection: "row", alignItems: "center", gap: 8 },
    statusText: { flexShrink: 1, fontSize: 15, fontWeight: "600" },
    preview: { gap: 10 },
    schedule: { borderWidth: 1, borderRadius: 16, padding: 14, gap: 10 },
    sectionTitle: { fontSize: 21, lineHeight: 26, fontWeight: "800", letterSpacing: -0.4 },
    scheduleItem: { gap: 2 },
    nextItem: { borderTopWidth: StyleSheet.hairlineWidth, paddingTop: 10 },
    itemDivider: { borderTopWidth: StyleSheet.hairlineWidth },
    timeline: { marginTop: 4 },
    timelineRow: { flexDirection: "row", gap: 8 },
    marker: { width: 11, alignItems: "center" },
    line: { position: "absolute", width: 2, left: 4.5 },
    lineAbove: { top: 0, height: 18 },
    lineBelow: { top: 18, bottom: 0 },
    dot: { width: 8, height: 8, borderRadius: 4, marginTop: 14 },
    stage: { flex: 1, minHeight: 36, flexDirection: "row", justifyContent: "space-between", alignItems: "flex-start", gap: 8, paddingVertical: 8 },
    stageDetails: { flex: 1, minWidth: 0, gap: 2 },
    date: { fontSize: 15, lineHeight: 20, fontWeight: "600" },
    amount: { fontSize: 15, lineHeight: 20, fontWeight: "700", fontVariant: ["tabular-nums"], maxWidth: "40%", textAlign: "right" },
    metadata: { fontSize: 14, lineHeight: 19 },
    notes: { borderWidth: 1, borderRadius: 12 },
    disclosure: { minHeight: 46, paddingHorizontal: 12, paddingVertical: 9, flexDirection: "row", alignItems: "center", gap: 10 },
    disclosureLabel: { flex: 1, fontSize: 16, fontWeight: "700" },
    rotateChevron: { transform: [{ rotate: "180deg" }] },
    notesBody: { gap: 12, padding: 12, borderTopWidth: StyleSheet.hairlineWidth },
    note: { gap: 4 },
    sourceLink: { minHeight: 44, justifyContent: "center" },
    decision: { gap: 8 },
    choices: { flexDirection: "row", flexWrap: "wrap", borderWidth: 1, borderRadius: 12 },
    choice: { flexGrow: 1, flexBasis: 92, minHeight: 44, borderRadius: 11, borderWidth: 1, flexDirection: "row",
        alignItems: "center", justifyContent: "center", paddingVertical: 7, paddingHorizontal: 5, gap: 5 },
    radio: { width: 16, height: 16, borderRadius: 8, borderWidth: 1, justifyContent: "center", alignItems: "center" },
    choiceLabel: { fontSize: 14, fontWeight: "600", flexShrink: 1 },
})
