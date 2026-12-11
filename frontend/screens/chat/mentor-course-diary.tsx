import { useState } from "react"
import { Pressable, StyleSheet, Text, View } from "react-native"
import { LocaleConfig } from "react-native-calendars"
import { useLanguage } from "@/providers/language-provider"
import type { CompanionEntry, CompanionEvent, CourseProgram, EntryData } from "@/services/api/companion"
import { mentorText as mt, mentorNumber } from "@/i18n/mentor-translations"
import { AppCalendar } from "@/components/platform/app-calendar"
import { companionCalendarDay, formatCompanionDate, localEntryTimestamp, shiftCalendarDay } from "./companion-timezones"
import { courseDayLabel, courseMoodLabel, courseMoods, courseRangeLabel, courseTopics, courseWeek, courseWeekdays } from "./mentor-course-data"
import { CourseButton, CourseCard, CourseField, CourseIconButton, CourseRow, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { mentorUnitLabel } from "./mentor-data"

export function CourseWeekStrip({ day, today, events, activeFrom, onDay }: {
    day: string; today: string; events: Set<string>; activeFrom?: string | null; onDay: (day: string) => void
}) {
    const c = useCourseColors()
    const start = courseWeek(day)
    return <View style={styles.week}>
        <View style={courseLayout.split}>
            <CourseIconButton icon="back" label={mt("Предыдущая неделя")} onPress={() => onDay(shiftCalendarDay(day, -7))} />
            <Text style={[styles.weekLabel, { color: c.text }]}>{courseRangeLabel(start, shiftCalendarDay(start, 6))}</Text>
            <CourseIconButton icon="chevronRight" label={mt("Следующая неделя")} onPress={() => onDay(shiftCalendarDay(day, 7))} />
        </View>
        <View style={styles.weekDays}>{courseWeekdays.map((name, i) => {
            const date = shiftCalendarDay(start, i)
            const selected = date === day
            const dot = events.has(date) || !!activeFrom && date >= activeFrom && date === today
            return <Pressable key={date} accessibilityRole="button" accessibilityLabel={courseDayLabel(date, { weekday: "long", day: "numeric", month: "long" })} accessibilityState={{ selected }} onPress={() => onDay(date)} style={styles.day}>
                <Text style={[styles.dayLabel, { color: c.muted }]}>{mt(name)}</Text>
                <View style={[styles.dayNumber, selected && { backgroundColor: c.green }]}><Text style={[styles.date, { color: selected ? "#FFFFFF" : c.text }]}>{Number(date.slice(-2))}</Text></View>
                <View style={[styles.dot, { backgroundColor: dot ? c.accent : "transparent" }]} />
            </Pressable>
        })}</View>
    </View>
}

export function CourseCalendar({ day, marks, onDay, onMonth, minDate, maxDate }: {
    day: string; marks?: Set<string>; onDay: (day: string) => void; onMonth?: (day: string) => void; minDate?: string; maxDate?: string
}) {
    const c = useCourseColors()
    const { language } = useLanguage()
    if (LocaleConfig.locales["mentor-" + language]) LocaleConfig.defaultLocale = "mentor-" + language
    const markedDates = Object.fromEntries([...(marks ?? []), day].map(date => [date, { selected: date === day, marked: marks?.has(date), selectedColor: c.green }]))
    return <AppCalendar current={day} firstDay={1} minDate={minDate} maxDate={maxDate} markedDates={markedDates}
        onDayPress={value => onDay(value.dateString)} onMonthChange={value => onMonth?.(value.dateString)}
        theme={{ backgroundColor: c.surface, calendarBackground: c.surface, textSectionTitleColor: c.muted, dayTextColor: c.text,
            textDisabledColor: c.muted, todayTextColor: c.accent, monthTextColor: c.text, arrowColor: c.accent, dotColor: c.green,
            textDayFontWeight: "700", textMonthFontWeight: "800", textDayFontSize: 16, textMonthFontSize: 21 }} />
}

export function CourseCheckinForm({ today, day, program, entry, busy, save }: {
    day: string; today: string; program: CourseProgram; entry?: CompanionEntry; busy: boolean; save: (value: EntryData) => void
}) {
    const [mood, setMood] = useState<number | null>(entry?.data.wellbeing ?? null)
    const [sleep, setSleep] = useState(entry?.data.sleep_hours == null ? "" : String(entry.data.sleep_hours))
    const [habit, setHabit] = useState<boolean | null>(entry?.data.course_checkin?.habit_done ?? null)
    const [note, setNote] = useState(entry?.data.note ?? "")
    const topics = program.simple ? program.answers.topics.slice(0, 1) : program.answers.topics
    const hours = Number(sleep.trim().replace(",", "."))
    const validSleep = !sleep.trim() || Number.isFinite(hours) && hours >= 0 && hours <= 24
    const hasValue = topics.includes("wellbeing") && mood !== null || topics.includes("sleep") && !!sleep.trim() || topics.includes("habits") && habit !== null || !!note.trim()
    const submit = () => {
        const instant = new Date().toISOString()
        const occurred_at = entry?.occurred_at ?? (day === today ? instant : localEntryTimestamp(day + " 12:00", instant))
        save({ ...entry?.data, kind: "wellbeing", occurred_at, note: note.trim(),
            wellbeing: topics.includes("wellbeing") ? mood : entry?.data.wellbeing,
            sleep_hours: topics.includes("sleep") ? (sleep.trim() ? hours : null) : entry?.data.sleep_hours,
            course_checkin: { habit_done: topics.includes("habits") ? habit : entry?.data.course_checkin?.habit_done },
        })
    }
    return <>
        <CourseText type="title">{mt(program.answers.rhythm === "evening" && topics.includes("wellbeing") ? "Как прошёл вечер?" : "Отметка за день")}</CourseText>
        <CourseText type="muted">{courseDayLabel(day)}</CourseText>
        {topics.includes("wellbeing") && courseMoods.map(option => <CourseButton key={option.value} type="choice" label={mt(option.label)} selected={mood === option.value} onPress={() => setMood(option.value)} />)}
        {topics.includes("sleep") && <CourseField label={mt("Сколько часов вы спали?")} inputMode="decimal" value={sleep} onChangeText={setSleep} maxLength={5} />}
        {topics.includes("habits") && <><CourseText type="heading">{mt("Удалось выполнить привычку?")}</CourseText><View style={courseLayout.choiceRow}>
            <CourseButton type="choice" label={mt("Да")} selected={habit === true} onPress={() => setHabit(true)} />
            <CourseButton type="choice" label={mt("Нет")} selected={habit === false} onPress={() => setHabit(false)} />
        </View></>}
        {!program.simple && <CourseField label={mt("Заметка")} placeholder={mt("Если хочется добавить детали")} multiline value={note} onChangeText={setNote} maxLength={2000} />}
        {!validSleep && <CourseText type="muted">{mt("Укажите от 0 до 24 часов.")}</CourseText>}
        <CourseButton label={mt("Сохранить отметку")} disabled={busy || !hasValue || !validSleep} onPress={submit} />
    </>
}

export function CourseHistory({ entries, events, clock, onEntry }: { entries: CompanionEntry[]; events: CompanionEvent[]; clock: string; onEntry: (day: string) => void }) {
    const [checkinsOnly, filter] = useState(false)
    const rows = [
        ...entries.filter(entry => entry.data.course_checkin != null).map(entry => ({
            key: "entry-" + entry.id, instant: entry.occurred_at, label: courseDayLabel(companionCalendarDay(entry.occurred_at, clock)),
            value: entry.data.wellbeing ? courseMoodLabel(entry.data.wellbeing) : entry.data.sleep_hours != null ? mt("{0} ч", [entry.data.sleep_hours]) : entry.data.course_checkin?.habit_done != null ? mt(entry.data.course_checkin.habit_done ? "Выполнено" : "Пропущено") : mt("Отметка"),
            onPress: () => onEntry(companionCalendarDay(entry.occurred_at, clock)),
        })),
        ...(!checkinsOnly ? events.filter(e => e.status !== "pending").map(event => ({ key: "event-" + event.id, instant: event.scheduled_at,
            label: event.data.name, value: courseDayLabel(companionCalendarDay(event.scheduled_at, clock)) + " · " + mt(event.status === "done" ? "Выполнено" : "Пропущено"), onPress: undefined })) : []),
    ].sort((a, b) => Date.parse(b.instant) - Date.parse(a.instant))
    return <>
        <View style={courseLayout.choiceRow}><CourseButton type="choice" label={mt("Все")} selected={!checkinsOnly} onPress={() => filter(false)} />
            <CourseButton type="choice" label={mt("Отметки")} selected={checkinsOnly} onPress={() => filter(true)} /></View>
        {!rows.length && <CourseText type="muted">{mt("Записей пока нет.")}</CourseText>}
        {rows.map(row => <CourseRow key={row.key} label={row.label} value={row.value} onPress={row.onPress} />)}
    </>
}

export function CourseDayEvent({ event, clock, onMark, onSkip, busy }: { event: CompanionEvent; clock: string; onMark: () => void; onSkip: () => void; busy: boolean }) {
    const time = formatCompanionDate(event.scheduled_at, clock).match(/\d{2}:\d{2}/)?.[0]
    const detail = event.data.unit === "event" ? "" : " · " + mentorNumber(Number(event.data.amount)) + " " + mentorUnitLabel(event.data.unit)
    return <View style={courseLayout.group}>
        <CourseRow label={event.data.name + detail} value={time} />
        {event.status === "pending" ? <View style={courseLayout.choiceRow}>
            <CourseButton label={mt("Отметить выполнение")} onPress={onMark} disabled={busy || Date.parse(event.scheduled_at) > Date.now()} />
            <CourseButton type="link" label={mt("Пропущено")} onPress={onSkip} disabled={busy || Date.parse(event.scheduled_at) > Date.now()} />
        </View> : <CourseRow label={mt(event.status === "done" ? "Выполнено" : "Пропущено")} value={mt("Снять отметку")} onPress={busy ? undefined : onMark} />}
    </View>
}

export function CourseCheckinSaved({ entry, day, program }: { entry: CompanionEntry; day: string; program: CourseProgram }) {
    const rhythm = program.simple ? program.answers.topics.slice(0, 1) : program.answers.topics
    return <CourseCard tone="success"><CourseText type="accent">{mt("Отметка сохранена")}</CourseText><CourseText type="muted">
        {(rhythm.includes("wellbeing") && entry.data.wellbeing ? courseMoodLabel(entry.data.wellbeing) : rhythm.map(topic => mt(courseTopics[topic])).join(" · ")) + " · " + courseDayLabel(day)}
    </CourseText></CourseCard>
}

const styles = StyleSheet.create({
    week: { gap: 7 },
    weekLabel: { flex: 1, minWidth: 0, textAlign: "center", fontSize: 16, lineHeight: 22, fontWeight: "600" },
    weekDays: { flexDirection: "row", alignItems: "center" },
    day: { minWidth: 0, minHeight: 52, flex: 1, alignItems: "center", gap: 3 },
    dayLabel: { fontSize: 12, fontWeight: "600" },
    dayNumber: { width: 36, height: 36, borderRadius: 18, alignItems: "center", justifyContent: "center" },
    date: { fontSize: 16, fontWeight: "800" },
    dot: { width: 4, height: 4, borderRadius: 2 },
})
