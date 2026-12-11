import { useState } from "react"
import { StyleSheet, Switch, View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import type { PlanData } from "@/services/api/companion"
import { shiftCalendarDay } from "./companion-timezones"
import { courseDayLabel, courseRangeLabel, courseRouteLabels, courseWeekdays, type AppointmentDraft } from "./mentor-course-data"
import { CourseCalendar } from "./mentor-course-diary"
import { CourseButton, CourseCard, CourseField, CourseRow, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorReminderTime } from "./mentor-reminder-time"
import { mentorUnitLabel } from "./mentor-data"

export function CourseToggle({ label, value, change, disabled }: { label: string; value: boolean; change: (value: boolean) => void; disabled?: boolean }) {
    const c = useCourseColors()
    return <View style={courseLayout.split}><View style={courseLayout.flex}><CourseText type="heading">{label}</CourseText></View>
        <Switch accessibilityLabel={label} value={value} onValueChange={change} disabled={disabled} trackColor={{ false: c.border, true: c.green }} /></View>
}

export function CourseAppointment({ draft, change, today, busy }: { draft: AppointmentDraft; change: (value: AppointmentDraft) => void; today: string; busy: boolean }) {
    const [picker, setPicker] = useState<"start" | "end" | null>(null)
    return <><CourseText type="title">{mt("Готовое назначение")}</CourseText><CourseText type="muted">{mt("Перенесите расписание из назначения врача.")}</CourseText>
        <CourseField label={mt("Название")} placeholder={mt("Введите название")} value={draft.name} onChangeText={name => change({ ...draft, name })} maxLength={200} />
        <CourseText type="heading">{mt("Дни и время")}</CourseText>
        <View style={courseLayout.choiceRow}>{courseWeekdays.map((label, index) => <CourseButton type="choice" key={label} label={mt(label)} selected={draft.days.includes(index)}
            onPress={() => change({ ...draft, days: draft.days.includes(index) ? draft.days.filter(day => day !== index) : [...draft.days, index].sort((a, b) => a - b) })} />)}</View>
        <View style={courseLayout.split}><CourseText>{mt("Время")}</CourseText><MentorReminderTime label={mt("Время")} value={draft.time} onChange={time => change({ ...draft, time })} disabled={busy} /></View>
        <View style={courseLayout.inline}>
            <View style={courseLayout.flex}><CourseRow label={mt("Дата начала")} value={courseDayLabel(draft.start, { day: "numeric", month: "short" })} onPress={() => setPicker("start")} /></View>
            <View style={courseLayout.flex}><CourseRow label={mt("Дата окончания")} value={courseDayLabel(draft.end, { day: "numeric", month: "short" })} onPress={() => setPicker("end")} /></View>
        </View>
        {picker && <CourseCalendar key={picker} day={draft[picker]} minDate={picker === "start" ? undefined : draft.start} maxDate={shiftCalendarDay(picker === "start" ? today : draft.start, 730)}
            onDay={day => { change(picker === "start" ? { ...draft, start: day, end: draft.end < day ? day : draft.end } : { ...draft, end: day }); setPicker(null) }} />}
        {!picker && <CourseText type="muted">{mt("Напоминания можно включить после проверки")}</CourseText>}
    </>
}

export function CourseAppointmentReview({ draft, change, busy }: { draft: AppointmentDraft; change: (value: AppointmentDraft) => void; busy: boolean }) {
    return <><CourseText type="title">{mt("Проверьте расписание")}</CourseText><CourseText type="muted">{mt("По вашей записи")}</CourseText>
        <CourseCard tone="outline">
            <CourseRow label={mt("Название")} value={draft.name.trim()} /><CourseRow label={mt("Расписание")} value={draft.days.map(day => mt(courseWeekdays[day])).join(", ") + " · " + draft.time} />
            <CourseRow label={mt("Период")} value={courseRangeLabel(draft.start, draft.end)} />
        </CourseCard>
        <CourseCard><CourseToggle label={mt("Напоминания")} value={draft.reminders} change={reminders => change({ ...draft, reminders })} disabled={busy} /></CourseCard>
    </>
}

export function CourseAppointmentSchedule({ plan }: { plan: PlanData }) {
    const c = useCourseColors()
    return <View style={courseLayout.group}>
        {(plan.items.length !== 1 || plan.items[0].name !== plan.name) ? <CourseText type="muted">{plan.name}</CourseText> : null}
        {plan.items.map((item, i) => <View key={i} style={[styles.scheduleItem, { borderColor: c.border }]}>
            <CourseText type="heading">{item.name}</CourseText>
            {item.stages.map((stage, j) => {
                const when = [
                    stage.weekdays.map(day => mt(courseWeekdays[day])).join(", "),
                    !stage.weekdays.length && stage.interval_days > 1 ? mt("Каждые {0} дн.", [stage.interval_days]) : null,
                    stage.times.map(time => time.slice(0, 5)).join(", "),
                ].filter(Boolean).join(" · ")
                const intake = stage.unit === "event" ? null : [`${stage.amount} ${mentorUnitLabel(stage.unit)}`,
                    stage.route && courseRouteLabels()[stage.route]].filter(Boolean).join(" · ")
                return <View key={j} style={styles.scheduleStage}>
                    <CourseText>{courseRangeLabel(stage.start_date, stage.end_date)}</CourseText>
                    {when ? <CourseText type="muted">{when}</CourseText> : null}
                    {!!intake && <CourseText type="muted">{intake}</CourseText>}
                </View>
            })}
        </View>)}
    </View>
}

const styles = StyleSheet.create({
    scheduleItem: { paddingVertical: 10, gap: 6, borderBottomWidth: StyleSheet.hairlineWidth },
    scheduleStage: { gap: 2 },
})
