import { Alert, Pressable, StyleSheet, Text, View } from "react-native"
import { LocaleConfig } from "react-native-calendars"
import { useLanguage } from "@/providers/language-provider"
import type { CompanionEvent } from "@/services/api/companion"
import { mentorText as mt, mentorNumber } from "@/i18n/mentor-translations"
import { AppCalendar } from "@/components/platform/app-calendar"
import { formatCompanionDate, shiftCalendarDay } from "./companion-timezones"
import { courseDayLabel, courseRangeLabel, courseRouteLabels, courseWeek, courseWeekdays } from "./mentor-course-data"
import { CourseIconButton, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorQuestionIcon } from "./mentor-question-icon"
import { mentorUnitLabel } from "./mentor-data"

export function CourseWeekStrip({ day, events, onDay }: {
    day: string; events: Set<string>; onDay: (day: string) => void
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
            const dot = events.has(date)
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

export function CourseDayEvent({ event, clock, onMark, onSkip, onHelp, busy }: {
    event: CompanionEvent; clock: string; onMark: () => void; onSkip: () => void; onHelp: () => void; busy: boolean
}) {
    const c = useCourseColors()
    const time = formatCompanionDate(event.scheduled_at, clock).match(/\d{1,2}:\d{2}/)?.[0]
    const dose = event.data.unit === "event" ? null : mentorNumber(Number(event.data.amount)) + " " + mentorUnitLabel(event.data.unit)
    const route = event.data.route && courseRouteLabels()[event.data.route]
    const pending = event.status === "pending"
    const future = pending && Date.parse(event.scheduled_at) > Date.now()
    const label = mt(future ? "Запланировано" : pending ? "Отметить" : event.status === "done" ? "Отмечено" : "Пропущено")
    const choose = () => {
        if (!pending) { onMark(); return }
        Alert.alert(event.data.name, undefined, [
            { text: mt("Отмена"), style: "cancel" },
            { text: mt("Пропущено"), onPress: onSkip },
            { text: mt("Отметить выполнение"), onPress: onMark },
        ])
    }
    return <View style={[styles.eventRow, { borderColor: c.border }]}>
        <MentorQuestionIcon name={dose ? "course" : "clock"} size={21} color={c.accent} />
        <View style={courseLayout.flex}>
            <CourseText type="heading" numberOfLines={1}>{event.data.name}</CourseText>
            <CourseText type="muted" numberOfLines={2}>{[time, dose, route].filter(Boolean).join(" · ")}</CourseText>
        </View>
        <Pressable onPress={choose} disabled={future || busy} accessibilityRole="button"
            accessibilityLabel={pending ? label : mt("Снять отметку")} style={styles.mark}>
            <CourseText type={future ? "muted" : "accent"}>{label}</CourseText>
        </Pressable>
        <Pressable onPress={onHelp} accessibilityRole="button"
            accessibilityLabel={mt("Помощь с приёмом {0}", [event.data.name])} style={styles.helpTarget}>
            <View style={[styles.help, { borderColor: c.accent }]}><CourseText type="accent">?</CourseText></View>
        </Pressable>
    </View>
}

const styles = StyleSheet.create({
    eventRow: { height: 70, flexDirection: "row", alignItems: "center", gap: 7, borderBottomWidth: StyleSheet.hairlineWidth },
    mark: { minHeight: 44, justifyContent: "center", maxWidth: "30%" },
    helpTarget: { width: 44, height: 44, justifyContent: "center", alignItems: "center" },
    help: { width: 27, height: 27, borderWidth: 1, borderRadius: 14, justifyContent: "center", alignItems: "center" },
    week: { gap: 7 },
    weekLabel: { flex: 1, minWidth: 0, textAlign: "center", fontSize: 16, lineHeight: 22, fontWeight: "600" },
    weekDays: { flexDirection: "row", alignItems: "center" },
    day: { minWidth: 0, minHeight: 52, flex: 1, alignItems: "center", gap: 3 },
    dayLabel: { fontSize: 12, fontWeight: "600" },
    dayNumber: { width: 36, height: 36, borderRadius: 18, alignItems: "center", justifyContent: "center" },
    date: { fontSize: 16, fontWeight: "800" },
    dot: { width: 4, height: 4, borderRadius: 2 },
})
