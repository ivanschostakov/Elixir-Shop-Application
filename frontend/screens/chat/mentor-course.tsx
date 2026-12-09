import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react"
import { ActivityIndicator, Alert, Image, Keyboard, StyleSheet, TextInput, View } from "react-native"
import * as Clipboard from "expo-clipboard"
import { useLanguage } from "@/providers/language-provider"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { ensureAiDataConsent, AiConsentDeclinedError } from "@/services/api/ai-data-consent"
import { getCompanionEntries, getCompanionEvents, getCourseCatalog, summarizeCourseGoal } from "@/services/api/companion"
import type { CompanionEntry, CompanionEvent, CourseCatalogProduct, CourseProgram, EntryData } from "@/services/api/companion"
import { addFavouriteProduct, getFavouriteProductStatus, removeFavouriteProduct } from "@/services/api/favourites"
import { getErrorMessage } from "@/utils/errors"
import type { useCompanion } from "./companion"
import { CompanionActionCancelled } from "./companion-consent"
import { calendarDate, companionCalendarDay, deviceCompanionTimezone, shiftCalendarDay } from "./companion-timezones"
import { appointmentDraft, appointmentPlan, blankCourseAnswers, courseDayLabel, courseEntryFor, courseHealthQuestions, courseRangeLabel, courseRhythmTime, courseTitle, courseTopics, courseWeek, needsCourseConsultation, nextCourseWeek } from "./mentor-course-data"
import { CourseAppointment, CourseAppointmentReview, CourseAppointmentSchedule, CourseToggle } from "./mentor-course-appointment"
import { CourseCalendar, CourseCheckinForm, CourseCheckinSaved, CourseDayEvent, CourseHistory, CourseWeekStrip } from "./mentor-course-diary"
import { CourseProgramDetails, CourseSurvey } from "./mentor-course-survey"
import { CourseButton, CourseCard, CourseFrame, CourseIconButton, CourseRow, CourseSparkle, CourseSurface, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorReminderTime } from "./mentor-reminder-time"
import { MentorQuestionIcon } from "./mentor-question-icon"

type Controller = ReturnType<typeof useCompanion>
type Page = "home" | "goal" | "health" | "rhythm" | "profile" | "program" | "explain" | "calendar" | "history" | "checkin" |
    "weekly" | "settings" | "reminder" | "consult" | "questions" | "appointment" | "confirm" | "schedule" | "catalog" | "product"
type Mode = "program" | "appointment"
type ScreenProps = { controller: Controller; active: boolean; onClose: () => void; onChat: (text: string) => void; backRequest?: RefObject<(() => void) | null> }
type Snapshot = { key: string; entries: CompanionEntry[]; events: CompanionEvent[] }

const actionLabel = (event: CompanionEvent) => event.status === "pending" ? "done" : "pending"
const dropTime = (time?: string | null) => time?.slice(0, 5) || ""

export function MentorCourseScreen(props: ScreenProps) {
    return <CourseSurface><CourseNavigator key={props.controller.state?.profile?.id ?? "course"} {...props} /></CourseSurface>
}

function CourseNavigator({ controller: c, active, onClose, onChat, backRequest }: ScreenProps) {
    const { language } = useLanguage()
    const colors = useCourseColors()
    const profile = c.state?.profile
    const program = profile?.course_program ?? null
    const plan = c.state?.plan ?? null
    const today = c.clock.split("|")[2] || calendarDate()
    const [stack, setStack] = useState<Page[]>(["home"])
    const page = stack[stack.length - 1]
    const [viewMode, setViewMode] = useState<Mode | null>(null)
    const mode = viewMode === "program" && !program?.started_on ? "appointment" : viewMode ?? (program?.started_on ? "program" : "appointment")
    const [answers, setAnswers] = useState(blankCourseAnswers)
    const [appointment, setAppointment] = useState(() => appointmentDraft(undefined, today, false))
    const [selectedDay, setDay] = useState<string | null>(null)
    const day = selectedDay ?? today
    const [monthDay, setMonthDay] = useState<string | null>(null)
    const [time, setTime] = useState("20:00")
    const [review, setReview] = useState<"keep" | "time" | "simple">("keep")
    const [question, setQuestion] = useState("")
    const [products, setProducts] = useState<CourseCatalogProduct[] | null>(null)
    const [product, setProduct] = useState<CourseCatalogProduct | null>(null)
    const [favourite, setFavourite] = useState<boolean | null>(null)
    const [copied, setCopied] = useState(false)
    const [pending, setPending] = useState(false)
    const [failure, setFailure] = useState("")
    const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
    const [readError, setReadError] = useState("")
    const [reload, setReload] = useState(0)
    const working = useRef(false)
    const mounted = useRef(false)
    useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])

    const go = (next: Page) => { Keyboard.dismiss(); setFailure(""); setStack(current => [...current, next]) }
    const home = () => { Keyboard.dismiss(); setFailure(""); setDay(null); setStack(["home"]) }
    const back = () => {
        if (pending) return
        Keyboard.dismiss(); setFailure("")
        if (stack.length === 1) onClose()
        else setStack(current => current.slice(0, -1))
    }
    useEffect(() => {
        if (!active || stack.length === 1 || !backRequest) return
        backRequest.current = () => {
            if (!pending) { Keyboard.dismiss(); setFailure(""); setStack(current => current.slice(0, -1)) }
        }
        return () => { backRequest.current = null }
    }, [active, stack.length, pending, backRequest])

    const monday = courseWeek(day)
    const month = (monthDay ?? day).slice(0, 7)
    const nextMonth = shiftCalendarDay(month + "-28", 4).slice(0, 7) + "-01"
    const weekStart = program?.week_start ?? today
    const weekEnd = shiftCalendarDay(weekStart, 6)
    const from = page === "calendar" ? month + "-01" : page === "history" ? shiftCalendarDay(today, -29) : page === "weekly" ? weekStart : monday
    const to = page === "calendar" ? nextMonth : page === "history" ? shiftCalendarDay(today, 1) : page === "weekly" ? shiftCalendarDay(weekEnd, 1) : shiftCalendarDay(monday, 7)
    const hasPlan = !!plan
    const shouldRead = active && !!profile?.enabled && (hasPlan || !!program?.started_on)
        && (page === "home" || page === "calendar" || page === "history" || page === "checkin" || page === "weekly")
    const key = [from, to, profile?.version, c.clock, reload].join("|")
    useEffect(() => {
        if (!shouldRead) return
        let alive = true
        setReadError("")
        void Promise.all([
            getCompanionEntries(from, to, "wellbeing", true),
            hasPlan ? getCompanionEvents(from, to) : Promise.resolve({ events: [] }),
        ]).then(([entries, events]) => {
            if (alive) setSnapshot({ key, entries: entries.entries, events: events.events })
        }).catch(error => { if (alive) setReadError(getErrorMessage(error)) })
        return () => { alive = false }
    }, [from, to, key, shouldRead, hasPlan])
    const recent = snapshot?.key === key ? snapshot : null
    const entries = recent?.entries ?? c.state?.entries ?? []
    const events = recent?.events ?? c.state?.events ?? []
    const dayEvents = events.filter(event => companionCalendarDay(event.scheduled_at, c.clock) === day && (!event.plan_id || event.plan_id === plan?.id))
    const recorded = courseEntryFor(entries, day, c.clock)
    const marked = new Set([
        ...entries.filter(entry => entry.data.course_checkin != null).map(entry => companionCalendarDay(entry.occurred_at, c.clock)),
        ...events.map(event => companionCalendarDay(event.scheduled_at, c.clock)),
    ])
    const busy = pending || c.busy
    const run = (operation: () => Promise<void>) => {
        if (working.current) return
        working.current = true; setFailure(""); setPending(true)
        void operation().catch(error => {
            if (mounted.current && !(error instanceof AiConsentDeclinedError) && !(error instanceof CompanionActionCancelled)) setFailure(getErrorMessage(error))
        }).finally(() => { working.current = false; if (mounted.current) setPending(false) })
    }
    const storeProgram = async (value: CourseProgram) => { await c.perform({ kind: "course_program", course_program: value, expected_version: profile?.version }) }
    const notificationAccess = async () => {
        const { syncPushNotifications } = await import("@/services/notifications/order-status-notifications")
        return !!await syncPushNotifications({ requestPermissions: true })
    }
    const enableNotifications = async () => {
        if (!await notificationAccess()) {
            throw new Error(mt("Разрешите уведомления на телефоне или продолжите без напоминаний."))
        }
    }
    const beginSurvey = () => { setAnswers(program?.answers ?? blankCourseAnswers()); go("goal") }
    const preview = () => run(async () => {
        const goal = answers.goal.trim()
        if (!goal || !answers.topics.length) return
        let title = program?.answers.goal === goal ? program.title : ""
        if (!title) {
            await ensureAiDataConsent()
            title = (await summarizeCourseGoal(goal, language)).title
        }
        const previousRhythm = program?.answers.rhythm
        const reminder = program?.started_on ? previousRhythm === answers.rhythm ? program.reminder_time : courseRhythmTime(answers.rhythm) : null
        await storeProgram({ answers: { ...answers, goal, obstacle: answers.obstacle.trim() }, title, started_on: program?.started_on ?? null,
            week_start: program?.week_start ?? null, reminder_time: reminder, simple: program?.simple ?? false })
        if (mounted.current) { Keyboard.dismiss(); setStack(["home", "profile"]) }
    })
    const start = () => run(async () => {
        if (!program) return
        if (!program.started_on) {
            const starting = nextCourseWeek(program, today)
            const denied = !!starting.reminder_time && !await notificationAccess()
            await storeProgram({ ...starting, reminder_time: denied ? null : starting.reminder_time })
            if (denied) Alert.alert(mt("Без напоминаний"), mt("Разрешите уведомления на телефоне или продолжите без напоминаний."))
        }
        if (mounted.current) { setViewMode("program"); home() }
    })
    const bookAppointment = () => {
        if (plan && plan.data.items.some(item => item.stages.some(stage => stage.unit !== "event"))) { c.setEditor({ page: "plan" }); return }
        const simple = plan && plan.data.items.length === 1 && plan.data.items[0].stages.length === 1
            && plan.data.items[0].stages[0].weekdays.length > 0 && plan.data.items[0].stages[0].times.length === 1
        if (plan && !simple) { c.setEditor({ page: "plan" }); return }
        setAppointment(appointmentDraft(plan?.data, today, !!profile?.settings.course_reminders)); go("appointment")
    }
    const openCalendar = () => { setMonthDay(day); go("calendar") }
    const openReminder = () => { setTime(dropTime(program?.reminder_time) || courseRhythmTime(program?.answers.rhythm ?? "none") || "20:00"); go("reminder") }
    const openCatalog = () => { setProducts(null); go("catalog") }
    useEffect(() => {
        if (!active || page !== "catalog") return
        let alive = true
        void getCourseCatalog().then(result => { if (alive) setProducts(result.products) }).catch(error => {
            if (alive) setFailure(getErrorMessage(error))
        })
        return () => { alive = false }
    }, [active, page, reload])
    useEffect(() => {
        if (!active || page !== "product" || !product) return
        let alive = true
        void getFavouriteProductStatus(product.id).then(result => { if (alive) setFavourite(result.is_favoured) }).catch(error => {
            if (alive) setFailure(getErrorMessage(error))
        })
        return () => { alive = false }
    }, [active, page, product, reload])
    const markEvent = (event: CompanionEvent, status: "pending" | "done" | "skipped") => run(async () => {
        await c.perform({ kind: "event", status, resource_id: event.id, expected_version: event.version })
    })
    const confirmClosePlan = (status: "paused" | "completed") => Alert.alert(mt(status === "paused" ? "Приостановить напоминания курса" : "Завершить учёт курса?"), mt("Будущие напоминания будут отменены. История сохранится."), [
        { text: mt("Отмена"), style: "cancel" }, { text: mt("Подтвердить"), onPress: () => run(async () => {
            await c.perform({ kind: "plan_status", status, expected_version: profile?.version }); home()
        }) },
    ])
    const button = (label: string, onPress: () => void, type: "primary" | "link" = "primary", disabled = false) => <CourseButton label={mt(label)} onPress={onPress} type={type} disabled={busy || disabled} />
    const eventRows = () => dayEvents.map(event => <CourseDayEvent key={event.id} event={event} clock={c.clock} busy={busy}
        onMark={() => markEvent(event, actionLabel(event))} onSkip={() => markEvent(event, "skipped")} />)
    const appointmentPreview = appointmentPlan(appointment, plan?.data.timezone ?? deviceCompanionTimezone())
    let title = mt("Мой курс")
    let step: number | undefined
    let footer: ReactNode
    let content: ReactNode

    switch (page) {
        case "goal": case "health": case "rhythm":
            step = page === "goal" ? 1 : page === "health" ? 2 : 3
            footer = page === "goal" ? button("Далее", () => go("health"), "primary", !answers.goal.trim())
                : page === "health" ? button("Далее", () => go("rhythm")) : button("Проверить ответы", preview, "primary", !answers.topics.length)
            content = <CourseSurvey page={page} answers={answers} change={setAnswers} />
            break
        case "profile": case "program": case "explain": case "consult": case "questions":
            if (!program) { content = button("Пройти опрос", beginSurvey); break }
            if (page === "program") { title = mt("Ваша программа"); step = 3 }
            content = <CourseProgramDetails page={page} program={program} />
            footer = page === "profile" ? <>{button("Посмотреть программу", () => go(needsCourseConsultation(program.answers) ? "consult" : "program"))}{button("Изменить ответы", beginSurvey, "link")}</>
                : page === "program" ? <>{button(program.started_on ? "Открыть курс" : "Начать неделю", start)}{button("Почему этот шаг?", () => go("explain"), "link")}</>
                : page === "explain" ? <>{button("Вернуться к плану", back)}{button("Открыть подборку", openCatalog, "link")}</>
                : page === "consult" ? <>{button("Собрать вопросы", () => { setCopied(false); go("questions") })}{button("Записать готовое назначение", bookAppointment, "link")}</>
                : <>{button(copied ? "Вопросы скопированы" : "Скопировать вопросы", () => run(async () => {
                    if (await Clipboard.setStringAsync(courseHealthQuestions(program.answers).join("\n"))) setCopied(true)
                }))}{button("Посмотреть программу", () => go("program"), "link")}</>
            break
        case "checkin":
            if (program?.started_on && day <= today && recent) content = <CourseCheckinForm key={day + "|" + (recorded?.version ?? "new")} today={today} day={day} program={program} entry={recorded}
                busy={busy} save={(entry: EntryData) => run(async () => {
                    await c.perform({ kind: "entry", entry, resource_id: recorded?.id, expected_version: recorded?.version })
                    setStack(["home"]); setViewMode("program")
                })} />
            break
        case "calendar":
            title = mt("Календарь")
            content = <><CourseCalendar day={day} marks={marked} onDay={value => { setDay(value); setMonthDay(value) }} onMonth={setMonthDay} />
                <CourseText type="heading">{courseDayLabel(day, { weekday: "long", day: "numeric", month: "long" })}</CourseText>
                {mode === "appointment" ? eventRows() : program?.started_on && day >= program.started_on
                    ? <CourseRow label={recorded ? mt("Отметка сохранена") : courseTitle(program.answers.rhythm)} value={dropTime(program.reminder_time)} /> : null}</>
            footer = button("Открыть день", () => setStack(["home"]))
            break
        case "history":
            content = <CourseHistory entries={entries} events={events} clock={c.clock} onEntry={value => { setDay(value); go("checkin") }} />
            footer = button("Календарь", openCalendar, "link")
            break
        case "weekly": {
            const count = new Set(entries.filter(entry => entry.data.course_checkin != null)
                .map(entry => companionCalendarDay(entry.occurred_at, c.clock)).filter(value => value >= weekStart && value <= weekEnd)).size
            const choices = [["keep", "Оставить как есть"], ["time", "Изменить время"], ["simple", "Упростить шаг"]] as const
            content = <><CourseText type="title">{mt("Итоги недели")}</CourseText><CourseText type="muted">{courseRangeLabel(weekStart, weekEnd)}</CourseText>
                <CourseCard><CourseText type="title">{mt("{0} из {1}", [count, 7])}</CourseText><CourseText type="muted">{mt("дней с отметкой")}</CourseText>
                    <View style={[styles.progress, { backgroundColor: colors.border }]}><View style={[styles.progress, { width: `${count / 7 * 100}%`, backgroundColor: colors.green }]} /></View></CourseCard>
                <CourseText type="heading">{mt("Как продолжим?")}</CourseText>
                {choices.map(([value, label]) => <CourseButton key={value} type="choice" label={mt(label)} selected={review === value} onPress={() => setReview(value)} />)}</>
            footer = button("Сохранить на неделю", () => {
                if (!program) return
                if (review === "time") openReminder()
                else run(async () => { await storeProgram({ ...nextCourseWeek(program, today), simple: review === "simple" || program.simple }); home() })
            }, "primary", !recent || today <= weekEnd)
            break
        }
        case "settings":
            content = <><CourseText type="title">{mt("Настройки курса")}</CourseText>
                {program?.started_on && <><CourseToggle label={mt("Напоминания")} value={!!program.reminder_time} disabled={busy}
                    change={enabled => run(async () => {
                        if (enabled) await enableNotifications()
                        await storeProgram({ ...program, reminder_time: enabled ? courseRhythmTime(program.answers.rhythm) ?? "20:00" : null })
                    })} />
                    <CourseRow label={mt("Время отметки")} value={dropTime(program.reminder_time)} onPress={openReminder} /></>}
                <CourseRow label={mt("Анкета")} onPress={program ? () => go("profile") : beginSurvey} />
                <CourseRow label={mt(plan ? "Расписание назначения" : "Записать расписание")} onPress={plan ? () => go("schedule") : bookAppointment} />
                {profile?.settings.notifications_paused && <CourseRow label={mt("Уведомления приостановлены")} onPress={() => c.setEditor({ page: "settings" })} />}</>
            footer = button("Готово", back)
            break
        case "reminder":
            content = <><CourseText type="title">{mt("Время напоминания")}</CourseText><CourseText type="muted">{mt("Выберите удобное время для отметки.")}</CourseText>
                <MentorReminderTime inline label={mt("Время напоминания")} value={time} onChange={setTime} disabled={busy} /></>
            footer = button("Сохранить время", () => run(async () => {
                if (!program) return
                await enableNotifications()
                const continuing = stack.includes("weekly")
                await storeProgram({ ...(continuing ? nextCourseWeek(program, today) : program), reminder_time: time })
                if (continuing) home(); else setStack(current => current.slice(0, -1))
            }))
            break
        case "appointment":
            content = <CourseAppointment draft={appointment} change={setAppointment} today={today} busy={busy} />
            footer = button("Проверить расписание", () => go("confirm"), "primary", !appointmentPreview)
            break
        case "confirm":
            content = <CourseAppointmentReview draft={appointment} change={setAppointment} busy={busy} />
            footer = <>{button("Сохранить расписание", () => run(async () => {
                if (!appointmentPreview) return
                if (appointment.reminders) await enableNotifications()
                await c.perform({ kind: "plan", plan: appointmentPreview, plan_reminders: appointment.reminders, expected_version: profile?.version })
                setViewMode("appointment"); home()
            }), "primary", !appointmentPreview)}{button("Исправить запись", back, "link")}</>
            break
        case "schedule":
            if (plan) {
                content = <><CourseAppointmentSchedule plan={plan.data} />
                    {plan.status === "active" && button("Приостановить напоминания курса", () => confirmClosePlan("paused"), "link")}
                    {plan.status !== "completed" && button("Завершить учёт курса", () => confirmClosePlan("completed"), "link")}
                    {button("История событий", () => go("history"), "link")}
                    {plan.data.items.some(item => item.stages[0]?.unit !== "event") && button("Запас по моей схеме", () => c.setEditor({ page: "supply" }), "link")}</>
                footer = button("Изменить расписание", bookAppointment)
            } else content = button("Записать расписание", bookAppointment)
            break
        case "catalog": case "product":
            title = mt("Каталог")
            if (page === "catalog") {
                content = <><CourseText type="title">{mt("Подбор к вашему плану")}</CourseText>
                    {products === null && !failure && <ActivityIndicator color={colors.accent} />}
                    {products?.length === 0 && <CourseCard><MentorQuestionIcon name="search" color={colors.accent} /><CourseText type="heading">{mt("Подходящих товаров пока нет")}</CourseText><CourseText type="muted">{mt("Ваш план уже доступен")}</CourseText></CourseCard>}
                    {!!products?.length && <><View style={courseLayout.inline}><CourseSparkle color={colors.accent} /><CourseText type="accent">{mt("Наставник советует")}</CourseText></View>
                        {products.map(item => <CourseCard key={item.id} tone="outline"><View style={courseLayout.inline}>
                            {!!item.image_url && <Image source={{ uri: item.image_url }} style={styles.thumbnail} />}
                            <View style={courseLayout.flex}><CourseText type="heading">{item.name}</CourseText><CourseText type="muted">{mt("Если удобнее отмечать на бумаге")}</CourseText></View></View>
                            {button("Открыть карточку", () => { setProduct(item); setFavourite(null); go("product") })}</CourseCard>)}</>}
                </>
                footer = button("Вернуться к плану", () => setStack(["home", "program"]))
            } else if (product) {
                content = <><CourseText type="title">{product.name}</CourseText>{!!product.image_url && <Image source={{ uri: product.image_url }} style={styles.productImage} />}
                    <CourseText>{mt("Для тех, кому удобнее делать отметки на бумаге.")}</CourseText></>
                footer = <>{button(favourite ? "Убрать из избранного" : "В избранное", () => run(async () => {
                    if (favourite) { await removeFavouriteProduct(product.id); setFavourite(false) }
                    else setFavourite((await addFavouriteProduct(product.id)).is_favoured)
                }), "primary", favourite === null)}{button("Вернуться к плану", () => setStack(["home", "program"]), "link")}</>
            }
            break
        case "home":
            if (!profile) break
            if (!program?.started_on && !plan) {
                content = <>
                    <CourseCard tone="green">
                        <View style={courseLayout.inline}><CourseSparkle color="#FFFFFF" /><CourseText type="inverse">{mt("ИИ-наставник")}</CourseText></View>
                        <CourseText type="hero">{mt("Подберу первый шаг")}</CourseText><CourseText type="inverse">{mt("Соберём план под вашу цель.")}</CourseText>
                        <CourseButton type="inverse" label={mt(program ? "Открыть анкету" : "Пройти опрос")} onPress={program ? () => go("profile") : beginSurvey} disabled={busy} />
                        <View style={styles.composer}><TextInput accessibilityLabel={mt("Спросите о курсе…")} placeholder={mt("Спросите о курсе…")} placeholderTextColor="#E0EBE4"
                            value={question} onChangeText={setQuestion} maxLength={20000} onSubmitEditing={() => { onChat(question.trim()); setQuestion("") }} style={styles.composerInput} />
                            <CourseButton type="inverse" label="↑" onPress={() => { onChat(question.trim()); setQuestion("") }} /></View>
                    </CourseCard>
                    <CourseCard><CourseText type="heading">{mt("Уже есть назначение?")}</CourseText><CourseRow label={mt("Записать расписание")} onPress={bookAppointment} /></CourseCard>
                </>
                break
            }
            content = <>
                <View style={courseLayout.split}><CourseText type="title">{day === today ? mt("Сегодня") : courseDayLabel(day)}</CourseText>
                    <CourseIconButton icon="custom" label={mt("Настройки курса")} onPress={() => go("settings")} /></View>
                <CourseWeekStrip day={day} today={today} events={marked} activeFrom={mode === "program" ? program?.started_on : null} onDay={setDay} />
                {mode === "appointment" && plan ? <>
                    <CourseText type="title">{mt("По назначению врача")}</CourseText>
                    {plan.status !== "active" && <CourseText type="muted">{mt(plan.status === "paused" ? "На паузе" : "Завершён")}</CourseText>}
                    {dayEvents.length ? eventRows() : <CourseText type="muted">{mt("На этот день нет событий.")}</CourseText>}
                    <CourseRow label={mt("Расписание")} onPress={() => go("schedule")} />
                    <CourseRow label={mt(program?.started_on ? "Моя программа" : program ? "Ваша анкета" : "Пройти опрос")} onPress={() => program?.started_on ? setViewMode("program") : program ? go("profile") : beginSurvey()} /></>
                    : program?.started_on && <>
                        <CourseText type="title">{courseTitle(program.answers.rhythm)}</CourseText>
                        <CourseText type="muted">{program.title}</CourseText>
                        {recorded ? <><CourseCheckinSaved entry={recorded} day={day} program={program} />{button("Изменить отметку", () => go("checkin"), "link")}</>
                            : <>{(program.simple ? program.answers.topics.slice(0, 1) : program.answers.topics).map((topic, index) => <CourseRow key={topic} label={mt(courseTopics[topic])}
                                value={index === 0 ? dropTime(program.reminder_time) : undefined} />)}
                                {!program.simple && <CourseRow label={mt("Заметка")} value={mt("По желанию")} />}</>}
                        {today > weekEnd && <CourseRow label={mt("Итоги недели")} onPress={() => { setReview("keep"); go("weekly") }} />}
                        <CourseRow label={mt("Моя программа")} onPress={() => go("program")} />
                        {plan && <CourseRow label={mt("Готовое назначение")} onPress={() => setViewMode("appointment")} />}
                    </>}
                <View style={courseLayout.inline}><View style={courseLayout.flex}>{button("История", () => go("history"), "link")}</View>
                    <View style={courseLayout.flex}>{button("Календарь", openCalendar, "link")}</View></View>
            </>
            if (program?.started_on && mode === "program" && !recorded && day >= program.started_on && day <= today) {
                const single = (program.simple || program.answers.topics.length === 1) && program.answers.topics[0] === "wellbeing"
                footer = button(single ? "Отметить самочувствие" : "Сделать отметку", () => go("checkin"), "primary", !recent)
            }
            break
    }

    const showReadError = shouldRead && !!readError
    return <CourseFrame title={title} step={step} page={page} onBack={back} onSettings={page === "home" ? () => go("settings") : undefined} footer={footer}>
        {(failure || showReadError || (!profile && c.error)) ? <CourseCard tone="warning"><CourseText>{failure || readError || c.error}</CourseText>
            {button("Обновить данные", () => { setFailure(""); setReload(value => value + 1); void c.refresh() }, "link")}</CourseCard> : null}
        {pending || shouldRead && !recent && !showReadError || !profile && !c.error ? <ActivityIndicator accessibilityLabel={mt("Загрузка")} color={colors.accent} /> : null}
        {content}
    </CourseFrame>
}

const styles = StyleSheet.create({
    composer: { flexDirection: "row", alignItems: "center", borderRadius: 12, borderWidth: 1, borderColor: "#A0C1AE", backgroundColor: "#285D44", paddingLeft: 10, paddingRight: 4, gap: 8, minHeight: 49 },
    composerInput: { flex: 1, color: "#FFFFFF", paddingVertical: 8, fontSize: 16 },
    progress: { height: 8, borderRadius: 4 },
    thumbnail: { width: 90, height: 90, borderRadius: 10 },
    productImage: { width: "100%", aspectRatio: 1.5, borderRadius: 14 },
})
