import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react"
import { ActivityIndicator, Alert, Image, Keyboard, StyleSheet, View } from "react-native"
import { useLanguage } from "@/providers/language-provider"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { draftMentorCourse, getCompanionEntries, getCompanionEvents, getCompanionHealthNotes, getCourseCatalog, reviewCourseQuestionnaire } from "@/services/api/companion"
import type {
    CompanionAction, CompanionEntry, CompanionEvent, CourseCatalogPlan, CourseCatalogProduct, CourseDraft, CourseHealthNotes,
    CourseProfileDetails, CourseProgram, CourseQuestionnaire, CourseReview, EntryData,
} from "@/services/api/companion"
import { addFavouriteProduct, getFavouriteProductStatus, removeFavouriteProduct } from "@/services/api/favourites"
import { getErrorMessage } from "@/utils/errors"
import type { useCompanion } from "./companion"
import { CompanionActionCancelled } from "./companion-consent"
import { calendarDate, companionCalendarDay, deviceCompanionTimezone, shiftCalendarDay } from "./companion-timezones"
import { appointmentDraft, appointmentPlan, blankCourseAnswers, blankCourseProfile, courseAnswersForSex, courseDayLabel, courseEntryFor, courseProfileDetails, courseProgramTopics, courseRangeLabel, courseRhythmTime, courseTitle, courseTopics, courseWeek, hasCourseHealthAnswers, missingCourseProfile, nextCourseWeek } from "./mentor-course-data"
import { CourseAppointment, CourseAppointmentReview, CourseAppointmentSchedule, CourseToggle } from "./mentor-course-appointment"
import { CourseCheckinForm, CourseCheckinSaved, CourseDayEvent, CourseHistory, CourseWeekStrip } from "./mentor-course-diary"
import { CourseProgramDetails, CourseSurvey } from "./mentor-course-survey"
import { CourseButton, CourseCard, CourseField, CourseFrame, CourseIconButton, CourseModeControl, CourseRow, CourseSparkle, CourseSurface, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorReminderTime } from "./mentor-reminder-time"
import { MentorQuestionIcon } from "./mentor-question-icon"
import { CourseMedicalStep } from "./mentor-health-notes"

type Controller = ReturnType<typeof useCompanion>
type Page = "home" | "goal" | "health" | "medical" | "profile" | "program" | "explain" | "history" | "checkin" |
    "weekly" | "settings" | "reminder" | "recommendations" | "draft" | "appointment" | "confirm" | "schedule" | "catalog" | "product"
type Mode = "program" | "appointment"
type ScreenProps = { controller: Controller; active: boolean; onClose: () => void; onChat: (text: string) => void; onProduct?: (id: number) => void; backRequest?: RefObject<(() => void) | null> }
type Snapshot = { key: string; entries: CompanionEntry[]; events: CompanionEvent[] }
type MedicalSnapshot = Awaited<ReturnType<typeof getCompanionHealthNotes>>
type ProgramNotes = Pick<CompanionAction, "health_notes" | "health_notes_consent" | "resource_id" | "expected_version">
type SurveyReview = { questionnaire: CourseQuestionnaire; result: CourseReview; notes?: ProgramNotes }
const medicalFields = ["allergies", "medicines", "conditions", "doctor_restrictions"] as const

const actionLabel = (event: CompanionEvent) => event.status === "pending" ? "done" : "pending"
const dropTime = (time?: string | null) => time?.slice(0, 5) || ""

export function MentorCourseScreen(props: ScreenProps) {
    return <CourseSurface><CourseNavigator key={props.controller.state?.profile?.id ?? "course"} {...props} /></CourseSurface>
}

function CourseNavigator({ controller: c, active, onClose, onChat, onProduct, backRequest }: ScreenProps) {
    const { language } = useLanguage()
    const colors = useCourseColors()
    const profile = c.state?.profile
    const program = profile?.course_program ?? null
    const plan = c.state?.plan ?? null
    const today = c.clock.split("|")[2] || calendarDate()
    const [stack, setStack] = useState<Page[]>(["home"])
    const requestedPage = stack[stack.length - 1]
    const questionnaireRequired = !!profile?.enabled && !program
    const atQuestionnaireEntry = questionnaireRequired && !["health", "medical", "recommendations", "draft", "product"].includes(requestedPage)
    const page = atQuestionnaireEntry ? "goal" : requestedPage
    const hasMedicalStep = !!c.state?.health_notes_available
    const [viewMode, setViewMode] = useState<Mode | null>(null)
    const mode = !program?.started_on ? "appointment" : !plan ? "program" : viewMode ?? "appointment"
    const [answers, setAnswers] = useState(blankCourseAnswers)
    const [profileDraft, setProfileDraft] = useState(blankCourseProfile)
    const missing = missingCourseProfile(c.state)
    const details = courseProfileDetails(missing, profileDraft)
    const profileSex = profile?.data?.sex
    const surveySex = profileSex ?? profileDraft.sex
    const topics = program ? courseProgramTopics(program) : []
    const [medical, setMedical] = useState<Partial<CourseHealthNotes>>({})
    const [medicalSnapshot, setMedicalSnapshot] = useState<MedicalSnapshot | null>(null)
    const [medicalReadError, setMedicalReadError] = useState(false)
    const [medicalReload, setMedicalReload] = useState(0)
    const doctorNoteRequired = answers.restrictions === "yes"
    const healthReady = hasCourseHealthAnswers(answers, surveySex)
        && (!doctorNoteRequired || !!medical.doctor_restrictions?.trim())
    const shouldReadMedical = active && hasMedicalStep && (page === "health" || page === "medical") && !medicalSnapshot
    useEffect(() => {
        if (!shouldReadMedical) return
        let alive = true
        setMedicalReadError(false)
        void getCompanionHealthNotes("course").then(data => {
            if (alive) { setMedicalSnapshot(data); setMedical(data.notes) }
        }).catch(() => { if (alive) setMedicalReadError(true) })
        return () => { alive = false }
    }, [shouldReadMedical, medicalReload])
    const [appointment, setAppointment] = useState(() => appointmentDraft(undefined, today, false))
    const [selectedDay, setDay] = useState<string | null>(null)
    const day = selectedDay ?? today
    const [time, setTime] = useState("20:00")
    const [review, setReview] = useState<"keep" | "time" | "simple">("keep")
    const [products, setProducts] = useState<CourseCatalogProduct[] | null>(null)
    const [selection, setSelection] = useState<{ key: string; products: CourseCatalogProduct[] } | null>(null)
    const [product, setProduct] = useState<CourseCatalogProduct | null>(null)
    const [favourite, setFavourite] = useState<boolean | null>(null)
    const [survey, setSurvey] = useState<SurveyReview | null>(null)
    const [checked, setChecked] = useState<number[]>([])
    const [draftCourse, setDraftCourse] = useState<CourseDraft | null>(null)
    const [productFeedback, setProductFeedback] = useState("")
    const [draftFeedback, setDraftFeedback] = useState("")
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
        if (stack.length === 1 || atQuestionnaireEntry) onClose()
        else setStack(current => current.slice(0, -1))
    }
    useEffect(() => {
        if (!active || stack.length === 1 || atQuestionnaireEntry || !backRequest) return
        backRequest.current = () => {
            if (!pending) { Keyboard.dismiss(); setFailure(""); setStack(current => current.slice(0, -1)) }
        }
        return () => { backRequest.current = null }
    }, [active, stack.length, atQuestionnaireEntry, pending, backRequest])

    const monday = courseWeek(day)
    const weekStart = program?.week_start ?? today
    const weekEnd = shiftCalendarDay(weekStart, 6)
    const from = page === "history" ? shiftCalendarDay(today, -29) : page === "weekly" ? weekStart : monday
    const to = page === "history" ? shiftCalendarDay(today, 1) : page === "weekly" ? shiftCalendarDay(weekEnd, 1) : shiftCalendarDay(monday, 7)
    const hasPlan = !!plan
    const shouldRead = active && !!profile?.enabled && !!program && (hasPlan || !!program.started_on)
        && (page === "home" || page === "history" || page === "checkin" || page === "weekly")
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
            if (mounted.current && !(error instanceof CompanionActionCancelled)) setFailure(getErrorMessage(error))
        }).finally(() => { working.current = false; if (mounted.current) setPending(false) })
    }
    const storeProgram = async (value: CourseProgram, courseProfile?: CourseProfileDetails, notes?: ProgramNotes, token?: string) => {
        await c.perform({ kind: "course_program", course_program: value, ...(courseProfile ? { course_profile: courseProfile } : {}),
            expected_version: profile?.version, ...notes, ...(token ? { action_token: token } : {}) })
    }
    const notificationAccess = async () => {
        const { syncPushNotifications } = await import("@/services/notifications/order-status-notifications")
        return !!await syncPushNotifications({ requestPermissions: true })
    }
    const enableNotifications = async () => {
        if (!await notificationAccess()) {
            throw new Error(mt("Разрешите уведомления на телефоне или продолжите без напоминаний."))
        }
    }
    const beginSurvey = () => {
        setSurvey(null); setDraftCourse(null); setChecked([]); setProductFeedback(""); setDraftFeedback("")
        setAnswers(program?.answers ?? blankCourseAnswers()); setProfileDraft(blankCourseProfile())
        setMedical({}); setMedicalSnapshot(null); setMedicalReadError(false); go("goal")
    }
    const preview = () => run(async () => {
        const goal = answers.goal.trim()
        if (!goal || !details || !healthReady || !profile || (hasMedicalStep && medicalSnapshot?.profile_id !== profile.id)) return
        const cleanedAnswers = { ...courseAnswersForSex(answers, surveySex), goal, obstacle: answers.obstacle.trim() }
        const cleanedMedical = Object.fromEntries(medicalFields.map(field => [field,
            field === "doctor_restrictions" && !doctorNoteRequired ? "" : medical[field]?.trim() ?? "",
        ])) as CourseHealthNotes
        const changes = Object.fromEntries(medicalFields.filter(field =>
            cleanedMedical[field] !== (medicalSnapshot?.notes[field] ?? "") || (field === "doctor_restrictions" && doctorNoteRequired),
        ).map(field => [field, cleanedMedical[field]]))
        const notes = medicalSnapshot && Object.keys(changes).length ? {
            health_notes: changes, health_notes_consent: "health-notes-v1" as const,
            resource_id: medicalSnapshot.profile_id, expected_version: medicalSnapshot.version,
        } : undefined
        const questionnaire: CourseQuestionnaire = {
            profile_id: profile.id, language, sex: surveySex, answers: cleanedAnswers, medical: cleanedMedical, details,
        }
        const result = await reviewCourseQuestionnaire(questionnaire)
        if (!mounted.current) return
        setSurvey({ questionnaire, result, notes }); setChecked([]); setDraftCourse(null)
        setProductFeedback(""); setDraftFeedback(""); go("recommendations")
    })
    const reviseProducts = () => run(async () => {
        if (!survey) return
        const result = await reviewCourseQuestionnaire({
            ...survey.questionnaire, feedback: productFeedback.trim(), previous_product_ids: survey.result.products.map(item => item.id),
        })
        if (!mounted.current) return
        setSurvey({ ...survey, result }); setDraftCourse(null)
        setChecked(current => current.filter(id => result.products.some(item => item.id === id)))
        setProductFeedback(""); setDraftFeedback(""); Keyboard.dismiss()
    })
    const prepareDraft = (revise = false) => run(async () => {
        if (!survey) return
        const previous = revise && draftCourse ? {
            focus: draftCourse.focus, catalog_plan: draftCourse.catalog_plan, tracking_plan: draftCourse.tracking_plan,
        } : undefined
        const result = await draftMentorCourse({
            questionnaire: survey.questionnaire, selection_token: survey.result.selection_token,
            product_ids: survey.result.products.filter(item => checked.includes(item.id)).map(item => item.id),
            ...(previous ? { feedback: draftFeedback.trim(), previous } : {}),
        })
        if (!mounted.current) return
        setDraftCourse(result); setDraftFeedback(""); Keyboard.dismiss()
        if (!revise) go("draft")
    })
    const draftProgram: CourseProgram | null = draftCourse && survey ? {
        answers: survey.questionnaire.answers,
        title: program?.answers.goal === survey.questionnaire.answers.goal ? program.title : mt("Цель курса"),
        started_on: program?.started_on ?? null, week_start: program?.week_start ?? null,
        reminder_time: program?.reminder_time ?? null, simple: program?.simple ?? false,
        review_focus: draftCourse.focus, catalog_plan: draftCourse.catalog_plan, tracking_plan: draftCourse.tracking_plan,
    } : null
    const approveDraft = () => run(async () => {
        if (!draftProgram || !survey || !draftCourse) return
        const value = draftProgram.started_on ? draftProgram : nextCourseWeek(draftProgram, today)
        await storeProgram(value, survey.questionnaire.details, survey.notes, draftCourse.preview_token)
        if (mounted.current) {
            setSurvey(null); setDraftCourse(null); setViewMode("program"); setStack(["home", "program"])
        }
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
    const openReminder = () => { setTime(dropTime(program?.reminder_time) || courseRhythmTime(program?.answers.rhythm ?? "none") || "20:00"); go("reminder") }
    const openCatalog = () => { setProducts(null); go("catalog") }
    const courseItems = program?.catalog_plan?.products
    const readSelection = active && page === "program" && !!courseItems?.length
    const selectionKey = `${profile?.version}:${reload}`
    const selectedProducts = courseItems?.length ? (selection?.key === selectionKey ? selection.products : null) : []
    useEffect(() => {
        if (!readSelection) return
        setSelection(null)
        let alive = true
        void getCourseCatalog(true).then(({ products }) => {
            if (alive) setSelection({ key: selectionKey, products })
        }).catch(error => { if (alive) setFailure(getErrorMessage(error)) })
        return () => { alive = false }
    }, [readSelection, selectionKey])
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
    const productCards = (items: CourseCatalogProduct[], placements?: CourseCatalogPlan["products"], canSelect = false) => items.map(item => {
        const topic = placements?.find(placement => placement.product_id === item.id)?.topic
        const selected = checked.includes(item.id)
        return <CourseCard key={item.id} tone="outline">
            <View style={courseLayout.inline}>
                {!!item.image_url && <Image source={{ uri: item.image_url }} style={styles.thumbnail} />}
                <View style={courseLayout.flex}>
                    <CourseText type="heading">{item.name}</CourseText>
                    {topic && <CourseText type="muted">{mt(courseTopics[topic])}</CourseText>}
                </View>
            </View>
            {canSelect && <CourseButton type="choice" label={mt(selected ? "Выбрано" : "Выбрать товар")} selected={selected}
                accessibilityLabel={mt(selected ? "Убрать из выбора {0}" : "Выбрать {0}", [item.name])} disabled={busy}
                onPress={() => setChecked(ids => selected ? ids.filter(id => id !== item.id) : [...ids, item.id])} />}
            {button("Открыть карточку", () => {
                if (onProduct) onProduct(item.id)
                else { setProduct(item); setFavourite(null); go("product") }
            }, "link")}
        </CourseCard>
    })
    const feedbackField = (value: string, change: (text: string) => void) =>
        <CourseField label={mt("Что изменить?")} placeholder={mt("Комментарий для ИИ")} value={value} onChangeText={change}
            multiline editable={!busy} maxLength={1500} autoCorrect={false} autoComplete="off" spellCheck={false} />
    const eventRows = () => dayEvents.map(event => <CourseDayEvent key={event.id} event={event} clock={c.clock} busy={busy}
        onMark={() => markEvent(event, actionLabel(event))} onSkip={() => markEvent(event, "skipped")} />)
    const appointmentPreview = page === "appointment" || page === "confirm"
        ? appointmentPlan(appointment, plan?.data.timezone ?? deviceCompanionTimezone()) : null
    let title = mt("Мой курс")
    let step: number | undefined
    let footer: ReactNode
    let content: ReactNode

    switch (page) {
        case "goal": case "health":
            step = page === "goal" ? 1 : 2
            footer = page === "goal" ? button("Далее", () => go("health"), "primary", !answers.goal.trim() || !details)
                : button(hasMedicalStep ? "Далее" : "Продолжить к подбору", () => hasMedicalStep ? go("medical") : preview(), "primary",
                    !healthReady || !details || (hasMedicalStep && !medicalSnapshot))
            content = <><CourseSurvey page={page} answers={answers} sex={surveySex} change={setAnswers} missing={missing} draft={profileDraft}
                changeDraft={setProfileDraft} restrictions={medical.doctor_restrictions ?? ""}
                changeRestrictions={text => setMedical(value => ({ ...value, doctor_restrictions: text }))}
                busy={busy || (page === "health" && hasMedicalStep && !medicalSnapshot)} />
                {page === "health" && hasMedicalStep && !medicalSnapshot && (medicalReadError
                    ? <><CourseText>{mt("Не удалось открыть медицинские записи")}</CourseText>{button("Повторить", () => setMedicalReload(value => value + 1), "link")}</>
                    : <ActivityIndicator color={colors.accent} />)}
            </>
            break
        case "medical":
            step = hasMedicalStep ? 3 : 2
            content = hasMedicalStep ? <CourseMedicalStep busy={busy || !details || !healthReady || !medicalSnapshot} draft={medical} onChange={setMedical} /> : null
            footer = button("Продолжить к подбору", preview, "primary",
                !healthReady || !details || (hasMedicalStep && !medicalSnapshot))
            break
        case "recommendations":
            if (!survey) break
            title = mt("Подбор товаров")
            step = hasMedicalStep ? 4 : 3
            content = <>
                <CourseText type="title">{mt("Выберите товары для курса")}</CourseText>
                {survey.result.products.length ? productCards(survey.result.products, survey.result.catalog_plan.products, true)
                    : <CourseText type="muted">{mt("Подходящих товаров пока нет")}</CourseText>}
                {feedbackField(productFeedback, setProductFeedback)}
                {button(productFeedback.trim() ? "Отправить комментарий" : "Обновить подборку", reviseProducts, "link")}
            </>
            footer = button(survey.result.products.length ? "Подтвердить выбор" : "Продолжить без товаров", () => prepareDraft(), "primary",
                (!!survey.result.products.length && !checked.length) || !!productFeedback.trim())
            break
        case "draft": {
            if (!survey || !draftProgram || !draftCourse) break
            title = mt("Черновик курса")
            step = hasMedicalStep ? 5 : 4
            const confirmedProducts = draftCourse.catalog_plan.products.flatMap(({ product_id }) =>
                survey.result.products.filter(item => item.id === product_id))
            content = <>
                <CourseProgramDetails page="program" program={draftProgram} sex={survey.questionnaire.sex} />
                {!!confirmedProducts.length && <>
                    <CourseText type="heading">{mt("Товары для курса")}</CourseText>
                    {productCards(confirmedProducts, draftCourse.catalog_plan.products)}
                </>}
                {feedbackField(draftFeedback, setDraftFeedback)}
                {button("Отправить комментарий", () => prepareDraft(true), "link", !draftFeedback.trim())}
            </>
            footer = button("Подтвердить курс", approveDraft, "primary", !!draftFeedback.trim())
            break
        }
        case "profile": case "program": case "explain":
            if (!program) { content = button("Пройти опрос", beginSurvey); break }
            if (page === "program") title = mt("Ваша программа")
            content = <><CourseProgramDetails page={page} program={program} sex={profileSex} />
                {page === "program" && program.catalog_plan && <>
                    {!!courseItems?.length && <CourseText type="heading">{mt("Товары для курса")}</CourseText>}
                    {selectedProducts === null && !failure && <ActivityIndicator accessibilityLabel={mt("Загрузка")} color={colors.accent} />}
                    {!!courseItems?.length && selectedProducts?.length === 0 && <CourseText type="muted">{mt("Выбранных товаров сейчас нет в наличии")}</CourseText>}
                    {selectedProducts && productCards(selectedProducts, courseItems)}
                    <CourseRow label={mt("Ваша анкета")} onPress={() => go("profile")} />
                </>}
            </>
            footer = page === "profile" ? (program.review_focus === "doctor" ? button("Подобрать товары", beginSurvey)
                : <>{button("Посмотреть программу", () => go("program"))}{button("Изменить ответы", beginSurvey, "link")}</>)
                : page === "program" ? <>{button(program.started_on ? "Открыть курс" : "Начать неделю", start)}{button("Почему этот шаг?", () => go("explain"), "link")}</>
                : <>{button("Вернуться к плану", back)}{!program.catalog_plan && button("Открыть подборку", openCatalog, "link")}</>
            break
        case "checkin":
            if (program?.started_on && day <= today && recent) content = <CourseCheckinForm key={day + "|" + (recorded?.version ?? "new")} today={today} day={day} program={program} entry={recorded}
                busy={busy} save={(entry: EntryData) => run(async () => {
                    await c.perform({ kind: "entry", entry, resource_id: recorded?.id, expected_version: recorded?.version })
                    setStack(["home"]); setViewMode("program")
                })} />
            break
        case "history":
            title = mt("История курса")
            content = <CourseHistory entries={entries} events={events} clock={c.clock} onEntry={value => { setDay(value); go("checkin") }} />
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
            title = mt("Настройки курса")
            content = <>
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
            title = mt("Расписание")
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
                        {productCards(products)}</>}
                </>
                footer = button("Вернуться к плану", () => setStack(["home", "program"]))
            } else if (product) {
                content = <><CourseText type="title">{product.name}</CourseText>{!!product.image_url && <Image source={{ uri: product.image_url }} style={styles.productImage} />}</>
                footer = <>{button(favourite ? "Убрать из избранного" : "В избранное", () => run(async () => {
                    if (favourite) { await removeFavouriteProduct(product.id); setFavourite(false) }
                    else setFavourite((await addFavouriteProduct(product.id)).is_favoured)
                }), "primary", favourite === null)}{button("Назад", back, "link")}</>
            }
            break
        case "home":
            if (!profile?.enabled || !program) break
            if (!program.started_on && !plan) {
                content = <>
                    <CourseText type="title">{mt("Расписание")}</CourseText>
                    <CourseText type="muted">{mt("Расписание ещё не записано")}</CourseText>
                    <CourseRow label={mt("Записать расписание")} onPress={bookAppointment} />
                    <CourseRow label={mt("Спросить наставника")} onPress={() => onChat("")} />
                </>
                footer = <>{program.catalog_plan && button("Открыть курс", () => go("program"))}
                    {button("Открыть анкету", () => go("profile"), program.catalog_plan ? "link" : "primary")}</>
                break
            }
            content = <>
                {plan && program?.started_on ? <CourseModeControl value={mode} onChange={setViewMode} disabled={busy} /> : null}
                <View style={courseLayout.split}><CourseText type="title">{day === today ? mt("Сегодня") : courseDayLabel(day)}</CourseText>
                    <CourseIconButton icon="custom" label={mt(mode === "appointment" ? "Изменить расписание" : "Изменить ответы")}
                        disabled={busy} onPress={mode === "appointment" ? bookAppointment : beginSurvey} /></View>
                <CourseWeekStrip day={day} today={today} events={marked} activeFrom={mode === "program" ? program?.started_on : null} onDay={setDay} />
                {mode === "appointment" && plan ? <>
                    <CourseText type="heading">{mt("На выбранный день")}</CourseText>
                    {plan.status !== "active" && <CourseText type="muted">{mt(plan.status === "paused" ? "На паузе" : "Завершён")}</CourseText>}
                    {dayEvents.length ? eventRows() : recent ? <CourseText type="muted">{mt("На этот день нет событий.")}</CourseText> : null}
                    <CourseText type="heading">{mt("Расписание")}</CourseText>
                    <CourseAppointmentSchedule plan={plan.data} />
                    {!program.started_on && <CourseRow label={mt("Ваша анкета")} onPress={() => go("profile")} />}
                    {!program.started_on && program.catalog_plan && <CourseRow label={mt("Моя программа")} onPress={() => go("program")} />}
                </>
                    : program?.started_on && <>
                        <CourseText type="title">{courseTitle(program.answers.rhythm)}</CourseText>
                        <CourseText type="muted">{program.catalog_plan ? program.answers.goal : program.title}</CourseText>
                        {recorded ? <><CourseCheckinSaved entry={recorded} day={day} program={program} />{button("Изменить отметку", () => go("checkin"), "link")}</>
                            : <>{topics.map((topic, index) => <CourseRow key={topic} label={mt(courseTopics[topic])}
                                value={index === 0 ? dropTime(program.reminder_time) : undefined} />)}
                                {!program.simple && <CourseRow label={mt("Заметка")} value={mt("По желанию")} />}</>}
                        {today > weekEnd && <CourseRow label={mt("Итоги недели")} onPress={() => { setReview("keep"); go("weekly") }} />}
                        <CourseRow label={mt("Моя программа")} onPress={() => go("program")} />
                    </>}
            </>
            footer = button("История курса", () => go("history"), "link")
            if (program?.started_on && mode === "program" && !recorded && day >= program.started_on && day <= today) {
                const single = topics.length === 1 && topics[0] === "wellbeing"
                footer = <>{footer}{button(single ? "Отметить самочувствие" : "Сделать отметку", () => go("checkin"), "primary", !recent)}</>
            }
            break
    }

    const showReadError = shouldRead && !!readError
    return <CourseFrame title={title} step={step} steps={hasMedicalStep ? 5 : 4} page={page} onBack={back} onSettings={page === "home" ? () => go("settings") : undefined} footer={footer}>
        {(failure || showReadError || (!profile && c.error)) ? <CourseCard tone="warning"><CourseText>{failure || readError || c.error}</CourseText>
            {button("Обновить данные", () => { setFailure(""); setReload(value => value + 1); void c.refresh() }, "link")}</CourseCard> : null}
        {pending || shouldRead && !recent && !showReadError || !profile && !c.error ? <ActivityIndicator accessibilityLabel={mt("Загрузка")} color={colors.accent} /> : null}
        {content}
    </CourseFrame>
}

const styles = StyleSheet.create({
    progress: { height: 8, borderRadius: 4 },
    thumbnail: { width: 90, height: 90, borderRadius: 10 },
    productImage: { width: "100%", aspectRatio: 1.5, borderRadius: 14 },
})
