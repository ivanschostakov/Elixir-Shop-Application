import { mentorText as mt, mentorDateLabel } from "@/i18n/mentor-translations"
import type { CompanionEntry, CompanionState, CourseAnswers, CourseProfileDetails, CourseProgram, CourseRhythm, CourseTopic, PlanData, ProfileData } from "@/services/api/companion"
import { companionCalendarDay, shiftCalendarDay } from "./companion-timezones"

const healthQuestions = [
    ["pregnancy", "Беременность или её планирование?"],
    ["breastfeeding", "Грудное вскармливание?"],
    ["restrictions", "Есть ограничения от врача?"],
] as const
export const courseTopics: Record<CourseTopic, string> = { wellbeing: "Самочувствие", sleep: "Сон", habits: "Привычки" }
export const courseWeekdays = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
export const courseMoods = [{ value: 5, label: "Спокойно" }, { value: 3, label: "Как обычно" }, { value: 1, label: "Напряжённо" }] as const

export type CourseProfileDraft = {
    sex: ProfileData["sex"]; age: string; height_cm: string; weight_kg: string; activity: ProfileData["activity"]
}
export const blankCourseProfile = (): CourseProfileDraft => ({ sex: null, age: "", height_cm: "", weight_kg: "", activity: null })

export function missingCourseProfile(state: CompanionState | null | undefined) {
    const profile = state?.profile?.data
    return {
        sex: profile?.sex == null, age: profile?.age == null, height_cm: profile?.height_cm == null,
        weight_kg: state?.mentor?.latest_weight?.data.weight_kg == null && !state?.entries?.some(entry => entry.kind === "weight" && entry.data.weight_kg != null),
        activity: profile?.activity == null,
    }
}

export function courseProfileDetails(missing: ReturnType<typeof missingCourseProfile>, draft: CourseProfileDraft): CourseProfileDetails | null {
    const numeric = (raw: string) => /^\d+(?:[.,]\d{1,2})?$/.test(raw.trim()) ? Number(raw.replace(",", ".")) : NaN
    const age = numeric(draft.age), height = numeric(draft.height_cm), weight = numeric(draft.weight_kg)
    if ((missing.sex && !draft.sex) || (missing.activity && !draft.activity)
        || (missing.age && (!Number.isInteger(age) || age < 18 || age > 120))
        || (missing.height_cm && !(height >= 50 && height <= 260))
        || (missing.weight_kg && !(weight > 0 && weight <= 500))) return null
    return {
        ...(missing.sex ? { sex: draft.sex } : {}), ...(missing.age ? { age } : {}),
        ...(missing.height_cm ? { height_cm: height } : {}), ...(missing.weight_kg ? { weight_kg: weight } : {}),
        ...(missing.activity ? { activity: draft.activity } : {}),
    }
}

export function blankCourseAnswers(): CourseAnswers {
    return { goal: "", obstacle: "", pregnancy: "skip", breastfeeding: "skip", restrictions: "skip", rhythm: "none", topics: ["wellbeing"] }
}

export function visibleCourseHealthQuestions(sex: ProfileData["sex"]) {
    return sex === "female" ? healthQuestions : healthQuestions.filter(([key]) => key === "restrictions")
}

export function hasCourseHealthAnswers(answers: CourseAnswers, sex: ProfileData["sex"]) {
    return visibleCourseHealthQuestions(sex).every(([key]) => answers[key] === "yes" || answers[key] === "no")
}

export function courseAnswersForSex(answers: CourseAnswers, sex: ProfileData["sex"]): CourseAnswers {
    // The wire format uses skip for questions that were not asked.
    return sex === "female" ? answers : { ...answers, pregnancy: "skip", breastfeeding: "skip" }
}

export function courseHealthQuestions(answers: CourseAnswers) {
    const questions = []
    if (answers.pregnancy === "yes") questions.push(mt("Что важно учесть при беременности или её планировании?"))
    if (answers.breastfeeding === "yes") questions.push(mt("Что важно учесть при грудном вскармливании?"))
    if (answers.restrictions === "yes") questions.push(mt("Какие ограничения важно записать в мой план?"))
    return [...questions, mt("Какие сведения о моём здоровье подготовить?"), mt("О каких изменениях вам сообщать?")]
}

export function needsCourseConsultation(answers: CourseAnswers) {
    return healthQuestions.some(([key]) => answers[key] === "yes")
}

export function courseTitle(rhythm: CourseRhythm) {
    return mt(rhythm === "morning" ? "Утренняя отметка" : rhythm === "evening" ? "Вечерняя отметка" : "Дневная отметка")
}

export function courseRhythmTime(rhythm: CourseRhythm) {
    return rhythm === "morning" ? "08:00" : rhythm === "evening" ? "20:00" : null
}

export function nextCourseWeek(program: CourseProgram, today: string) {
    return { ...program, started_on: program.started_on ?? today, week_start: today, reminder_time: program.started_on ? program.reminder_time : courseRhythmTime(program.answers.rhythm) }
}

export function courseDayLabel(day: string, options: Intl.DateTimeFormatOptions = { day: "numeric", month: "long" }) {
    return mentorDateLabel(new Date(day + "T12:00:00Z"), { ...options, timeZone: "UTC" })
}

export function courseWeek(day: string) {
    const weekday = new Date(day + "T12:00:00Z").getUTCDay()
    return shiftCalendarDay(day, -((weekday + 6) % 7))
}

export function courseRangeLabel(first: string, last: string) {
    return (first.slice(0, 7) === last.slice(0, 7) ? Number(first.slice(-2)).toString() : courseDayLabel(first)) + "–" + courseDayLabel(last)
}

export function courseEntryFor(entries: CompanionEntry[], day: string, clock: string) {
    return entries.find(entry => entry.data.course_checkin != null && companionCalendarDay(entry.occurred_at, clock) === day)
}

export function courseMoodLabel(value: number | null | undefined) {
    return mt(courseMoods.find(option => option.value === value)?.label ?? "Отметка")
}

export type AppointmentDraft = { name: string; start: string; end: string; days: number[]; time: string; reminders: boolean }

export function appointmentDraft(plan: PlanData | undefined, date: string, reminders: boolean): AppointmentDraft {
    const item = plan?.items.length === 1 ? plan.items[0] : undefined
    const stage = item?.stages.length === 1 && item.stages[0].unit === "event" ? item.stages[0] : undefined
    if (stage) return { name: item!.name, start: stage.start_date, end: stage.end_date, days: stage.weekdays, time: stage.times[0].slice(0, 5), reminders }
    return { name: "", start: date, end: date, days: [], time: "09:00", reminders: false }
}

export function appointmentPlan(draft: AppointmentDraft, timezone: string): PlanData | null {
    const { start, end, days, time } = draft
    if (!draft.name.trim() || !days.length || end < start || end > shiftCalendarDay(start, 730) || !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time)) return null
    const occurs = Array.from({ length: 7 }, (_, i) => shiftCalendarDay(start, i)).some(day => day <= end && days.includes((new Date(day + "T12:00:00Z").getUTCDay() + 6) % 7))
    return occurs ? {
        name: draft.name.trim(), timezone, source: "user_supplied_plan",
        items: [{ name: draft.name.trim(), home_amount: null, stages: [{ start_date: start, end_date: end, amount: 1, unit: "event", interval_days: 1, weekdays: days, times: [time] }] }],
    } : null
}
