import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react"
import { ActivityIndicator, Alert, Image, Keyboard, Linking, Pressable, StyleSheet, View } from "react-native"
import type { MentorCourseQuestion } from "@/hooks/chat/use-mentor-question"
import { useLanguage } from "@/providers/language-provider"
import { formatProductPrice } from "@/components/content/product-content"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { draftMentorCourse, getCompanionEvents, getCompanionHealthNotes, getCourseCatalog, reviewCourseQuestionnaire } from "@/services/api/companion"
import type {
    CompanionAction, CompanionEvent, CourseCatalogProduct, CourseDraft, CourseDraftChoice, CourseHealthNotes, CourseIntakeProposal,
    CourseProfileDetails, CourseProgram, CourseQuestionnaire, CourseReview,
} from "@/services/api/companion"
import { addFavouriteProduct, getFavouriteProductStatus, removeFavouriteProduct } from "@/services/api/favourites"
import { getErrorMessage } from "@/utils/errors"
import type { useCompanion } from "./companion"
import { CompanionActionCancelled } from "./companion-consent"
import { calendarDate, companionCalendarDay, deviceCompanionTimezone, shiftCalendarDay } from "./companion-timezones"
import { appointmentDraft, appointmentPlan, blankCourseAnswers, blankCourseProfile, courseAnswersForSex, courseDayLabel, courseProfileDetails, courseRhythmTime, courseWeek, hasCourseHealthAnswers, missingCourseProfile, nextCourseWeek, type AppointmentDraft } from "./mentor-course-data"
import { CourseAppointment, CourseAppointmentReview, CourseAppointmentSchedule, CourseToggle } from "./mentor-course-appointment"
import { CourseDayEvent, CourseWeekStrip } from "./mentor-course-diary"
import { CourseOverview, CoursePages, courseIntakeRowHeight } from "./mentor-course-overview"
import { CourseProgramDetails, CourseSurvey } from "./mentor-course-survey"
import { CourseButton, CourseCard, CourseField, CourseFrame, CourseIconButton, CourseModeControl, CourseRow, CourseSurface, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorReminderTime } from "./mentor-reminder-time"
import { MentorQuestionIcon } from "./mentor-question-icon"
import { CourseMedicalStep } from "./mentor-health-notes"

type Controller = ReturnType<typeof useCompanion>
type Page = "home" | "goal" | "health" | "medical" | "profile" | "overview" | "settings" | "reminder" | "recommendations" | "draft" | "intake" | "appointment" | "confirm" | "schedule" | "product"
type Mode = "program" | "appointment"
type ScreenProps = { controller: Controller; active: boolean; onClose: () => void; onChat: (text: string, course?: MentorCourseQuestion) => void; onProduct?: (id: number, resume: CourseResume) => void; resume?: CourseResume | null; backRequest?: RefObject<(() => void) | null> }
type Snapshot = { key: string; events: CompanionEvent[] }
type MedicalSnapshot = Awaited<ReturnType<typeof getCompanionHealthNotes>>
type ProgramNotes = Pick<CompanionAction, "health_notes" | "health_notes_consent" | "resource_id" | "expected_version">
type SurveyReview = { questionnaire: CourseQuestionnaire; result: CourseReview; notes?: ProgramNotes }
export type CourseResume = {
    profileId?: number; stack: Page[]; viewMode: Mode | null; answers: CourseQuestionnaire["answers"];
    profileDraft: ReturnType<typeof blankCourseProfile>; medical: Partial<CourseHealthNotes>; medicalSnapshot: MedicalSnapshot | null;
    appointment: AppointmentDraft; day: string | null; survey: SurveyReview | null; checked: number[];
    draftCourse: CourseDraft | null; productFeedback: string; draftFeedback: string;
}

const medicalFields = ["allergies", "medicines", "conditions", "doctor_restrictions"] as const

const actionLabel = (event: CompanionEvent) => event.status === "pending" ? "done" : "pending"
const dropTime = (time?: string | null) => time?.slice(0, 5) || ""

export function MentorCourseScreen(props: ScreenProps) {
    return <CourseSurface><CourseNavigator key={props.controller.state?.profile?.id ?? "course"} {...props} /></CourseSurface>
}

function CourseNavigator({ controller: c, active, onClose, onChat, onProduct, resume, backRequest }: ScreenProps) {
    const { language } = useLanguage()
    const colors = useCourseColors()
    const profile = c.state?.profile
    const program = profile?.course_program ?? null
    const restored = profile?.id != null && resume?.profileId === profile.id ? resume : null
    const plan = c.state?.plan ?? null
    const today = c.clock.split("|")[2] || calendarDate()
    const [stack, setStack] = useState<Page[]>(restored?.stack ?? ["home"])
    const requestedPage = stack[stack.length - 1]
    const questionnaireRequired = !!profile?.enabled && !program
    const atQuestionnaireEntry = questionnaireRequired && !["health", "medical", "recommendations", "draft", "product"].includes(requestedPage)
    const page = atQuestionnaireEntry ? "goal" : requestedPage
    const hasMedicalStep = !!c.state?.health_notes_available
    const [viewMode, setViewMode] = useState<Mode | null>(restored?.viewMode ?? null)
    const mode = viewMode ?? "appointment"
    const [answers, setAnswers] = useState(() => restored?.answers ?? blankCourseAnswers())
    const [profileDraft, setProfileDraft] = useState(() => restored?.profileDraft ?? blankCourseProfile())
    const missing = missingCourseProfile(c.state)
    const details = courseProfileDetails(missing, profileDraft)
    const profileSex = profile?.data?.sex
    const surveySex = profileSex ?? profileDraft.sex
    const [medical, setMedical] = useState<Partial<CourseHealthNotes>>(restored?.medical ?? {})
    const [medicalSnapshot, setMedicalSnapshot] = useState<MedicalSnapshot | null>(restored?.medicalSnapshot ?? null)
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
    const [appointment, setAppointment] = useState(() => restored?.appointment ?? appointmentDraft(undefined, today, false))
    const [selectedDay, setDay] = useState<string | null>(restored?.day ?? null)
    const day = selectedDay ?? today
    const [time, setTime] = useState("20:00")
    const [selection, setSelection] = useState<{ key: string; products: CourseCatalogProduct[]; variantProducts: Record<string, number> } | null>(null)
    const [product, setProduct] = useState<CourseCatalogProduct | null>(null)
    const [favourite, setFavourite] = useState<boolean | null>(null)
    const [survey, setSurvey] = useState<SurveyReview | null>(restored?.survey ?? null)
    const [checked, setChecked] = useState<number[]>(restored?.checked ?? [])
    const [draftCourse, setDraftCourse] = useState<CourseDraft | null>(restored?.draftCourse ?? null)
    const [productFeedback, setProductFeedback] = useState(restored?.productFeedback ?? "")
    const [draftFeedback, setDraftFeedback] = useState(restored?.draftFeedback ?? "")
    const [intakeNote, setIntakeNote] = useState("")
    const [feedbackDialog, setFeedbackDialog] = useState<"products" | "draft" | null>(null)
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
    const closeFeedback = () => {
        Keyboard.dismiss()
        if (feedbackDialog === "products") setProductFeedback("")
        if (feedbackDialog === "draft") setDraftFeedback("")
        setFailure("")
        setFeedbackDialog(null)
    }
    const back = () => {
        if (pending) return
        if (feedbackDialog) { closeFeedback(); return }
        Keyboard.dismiss(); setFailure("")
        if (stack.length === 1 || atQuestionnaireEntry) onClose()
        else setStack(current => current.slice(0, -1))
    }
    useEffect(() => {
        if (!active || stack.length === 1 || atQuestionnaireEntry || !backRequest) return
        backRequest.current = () => {
            if (pending) return
            if (feedbackDialog) { closeFeedback(); return }
            Keyboard.dismiss(); setFailure(""); setStack(current => current.slice(0, -1))
        }
        return () => { backRequest.current = null }
    }, [active, stack.length, atQuestionnaireEntry, pending, backRequest, feedbackDialog])

    const from = courseWeek(day)
    const to = shiftCalendarDay(from, 7)
    const shouldRead = active && !!profile?.enabled && !!program && page === "home" && mode === "appointment"
    const weekKey = (version?: number) => [from, to, version, c.clock, reload].join("|")
    const key = weekKey(profile?.version)
    useEffect(() => {
        if (!shouldRead) return
        let alive = true
        setReadError("")
        const read = async () => {
            const first = await getCompanionEvents(from, to)
            const events = [...first.events]
            let offset = first.next_offset
            while (alive && offset != null) {
                const next = await getCompanionEvents(from, to, offset)
                events.push(...next.events)
                offset = next.next_offset
            }
            if (alive) setSnapshot({ key, events })
        }
        void read().catch(error => { if (alive) setReadError(getErrorMessage(error)) })
        return () => { alive = false }
    }, [from, to, key, shouldRead])
    const recent = snapshot?.key === key ? snapshot : null
    const events = recent?.events ?? c.state?.events ?? []
    const dayEvents = events.filter(event => companionCalendarDay(event.scheduled_at, c.clock) === day)
    const marked = new Set(events.map(event => companionCalendarDay(event.scheduled_at, c.clock)))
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
        const result = await reviewCourseQuestionnaire({ ...questionnaire, include_rationale: true, include_ranking: true })
        if (!mounted.current) return
        setSurvey({ questionnaire, result, notes }); setChecked([]); setDraftCourse(null)
        setProductFeedback(""); setDraftFeedback(""); go("recommendations")
    })
    const reviseProducts = () => run(async () => {
        if (!survey) return
        const result = await reviewCourseQuestionnaire({
            ...survey.questionnaire, include_rationale: true, include_ranking: true, feedback: productFeedback.trim(), previous_product_ids: survey.result.products.map(item => item.id),
        })
        if (!mounted.current) return
        setSurvey({ ...survey, result }); setDraftCourse(null)
        setChecked(current => current.filter(id => result.products.some(item => item.id === id)))
        setProductFeedback(""); setDraftFeedback(""); setFeedbackDialog(null); Keyboard.dismiss()
    })
    const prepareDraft = (revise = false, autoSelect = false) => run(async () => {
        if (!survey) return
        const previous = revise && draftCourse ? {
            focus: draftCourse.focus, catalog_plan: draftCourse.catalog_plan, tracking_plan: draftCourse.tracking_plan, presentation: draftCourse.presentation,
        } : undefined
        const result = await draftMentorCourse({
            include_presentation: true, include_intake_proposal: true,
            questionnaire: survey.questionnaire, selection_token: survey.result.selection_token,
            product_ids: autoSelect ? [] : survey.result.products.filter(item => checked.includes(item.id)).map(item => item.id),
            ...(autoSelect ? {
                auto_select: true,
                candidate_context: survey.result.products.flatMap(item => {
                    const rationale = item.rationale?.trim()
                    return rationale ? [{ product_id: item.id, rationale }] : []
                }),
            } : {}),
            ...(previous ? { feedback: draftFeedback.trim(), previous } : {}),
        })
        if (!mounted.current) return
        setDraftCourse(revise ? { ...result, choice_explanations: draftCourse?.choice_explanations } : result)
        setDraftFeedback(""); setFeedbackDialog(null); Keyboard.dismiss()
        if (autoSelect) setChecked(result.catalog_plan.products.map(item => item.product_id))
        if (!revise) go("draft")
    })
    const draftProgram: CourseProgram | null = draftCourse && survey ? {
        answers: survey.questionnaire.answers,
        title: program?.answers.goal === survey.questionnaire.answers.goal ? program.title : mt("Цель курса"),
        started_on: program?.started_on ?? null, week_start: program?.week_start ?? null,
        reminder_time: program?.reminder_time ?? null, simple: program?.simple ?? false,
        review_focus: draftCourse.focus, catalog_plan: draftCourse.catalog_plan, tracking_plan: draftCourse.tracking_plan,
        ...(draftCourse.presentation ? { presentation: draftCourse.presentation } : {}),
        ...(draftCourse.intake_proposal ? { intake_proposal: draftCourse.intake_proposal } : {}),
    } : null
    const approveDraft = () => run(async () => {
        if (!draftProgram || !survey || !draftCourse) return
        const value = draftProgram.started_on ? draftProgram : nextCourseWeek(draftProgram, today)
        await storeProgram(value, survey.questionnaire.details, survey.notes, draftCourse.preview_token)
        if (mounted.current) {
            setSurvey(null); setDraftCourse(null); setViewMode("program")
            setIntakeNote(""); setStack(draftProgram.intake_proposal ? ["home", "intake"] : ["home"])
        }
    })
    const recordIntakeDecision = (outcome: "approved" | "rejected") => run(async () => {
        await c.perform({ kind: "course_intake_review", expected_version: profile?.version,
            intake_decision: { outcome, note: intakeNote.trim() } })
        if (mounted.current) {
            setIntakeNote("")
            if (outcome === "approved") { setViewMode("appointment"); home() }
        }
    })
    const editIntakes = (proposal: CourseIntakeProposal) => c.setEditor({ page: "plan", intakeNote: intakeNote.trim(),
        proposal: { kind: "plan", summary: mt("Расписание после консультации"),
            plan: proposal.plan ?? { name: program?.title ?? mt("Цель курса"), timezone: deviceCompanionTimezone(), items: [] } } })
    const bookAppointment = () => {
        if (plan && plan.data.items.some(item => item.stages.some(stage => stage.unit !== "event"))) { c.setEditor({ page: "plan" }); return }
        const simple = plan && plan.data.items.length === 1 && plan.data.items[0].stages.length === 1
            && plan.data.items[0].stages[0].weekdays.length > 0 && plan.data.items[0].stages[0].times.length === 1
        if (plan && !simple) { c.setEditor({ page: "plan" }); return }
        setAppointment(appointmentDraft(plan?.data, today, !!profile?.settings.course_reminders)); go("appointment")
    }
    const openReminder = () => { setTime(dropTime(program?.reminder_time) || courseRhythmTime(program?.answers.rhythm ?? "none") || "20:00"); go("reminder") }
    const courseItems = program?.catalog_plan?.products
    const hasProducts = !!courseItems?.length || !!plan?.data.items.some(item => item.variant_id != null)
    const readSelection = active && hasProducts && (page === "overview" || page === "home" && mode === "program")
    const selectionKey = [profile?.version, plan?.id, plan?.version, reload].join(":")
    const currentSelection = selection?.key === selectionKey ? selection : null
    const selectedProducts = hasProducts ? currentSelection?.products ?? null : []
    useEffect(() => {
        if (!readSelection) return
        setSelection(null)
        let alive = true
        void getCourseCatalog(true).then(({ products, variant_products }) => {
            if (alive) setSelection({ key: selectionKey, products, variantProducts: variant_products ?? {} })
        }).catch(error => { if (alive) setFailure(getErrorMessage(error)) })
        return () => { alive = false }
    }, [readSelection, selectionKey])
    useEffect(() => {
        if (!active || page !== "product" || !product) return
        let alive = true
        void getFavouriteProductStatus(product.id).then(result => { if (alive) setFavourite(result.is_favoured) }).catch(error => {
            if (alive) setFailure(getErrorMessage(error))
        })
        return () => { alive = false }
    }, [active, page, product, reload])
    const markEvent = (event: CompanionEvent, status: "pending" | "done" | "skipped") => run(async () => {
        const updated = await c.perform({ kind: "event", status, resource_id: event.id, expected_version: event.version })
        setSnapshot(current => current?.key === key ? {
            key: weekKey(updated.profile?.version),
            events: current.events.map(row => row.id === event.id ? { ...row, status, version: row.version + 1 } : row),
        } : current)
    })
    const confirmClosePlan = (status: "paused" | "completed") => Alert.alert(mt(status === "paused" ? "Приостановить напоминания курса" : "Завершить учёт курса?"), mt("Будущие напоминания будут отменены. История сохранится."), [
        { text: mt("Отмена"), style: "cancel" }, { text: mt("Подтвердить"), onPress: () => run(async () => {
            await c.perform({ kind: "plan_status", status, expected_version: profile?.version }); home()
        }) },
    ])
    const button = (label: string, onPress: () => void, type: "primary" | "link" = "primary", disabled = false) => <CourseButton label={mt(label)} onPress={onPress} type={type} disabled={busy || disabled} />
    const openProduct = (item: CourseCatalogProduct) => {
        if (onProduct) onProduct(item.id, {
            profileId: profile?.id, stack, viewMode, answers, profileDraft, medical, medicalSnapshot,
            appointment, day: selectedDay, survey, checked, draftCourse, productFeedback, draftFeedback,
        })
        else { setProduct(item); setFavourite(null); go("product") }
    }
    const overview = (full = false) => program && <CourseOverview program={program} plan={plan?.data}
        products={selectedProducts ?? []} variantProducts={currentSelection?.variantProducts ?? {}} onProduct={openProduct}
        onDescription={() => go("overview")} full={full} />
    const intakeSourceLink = (url: string, title?: string | null) => <Pressable accessibilityRole="link" onPress={() => {
        void Linking.openURL(url).catch(error => setFailure(getErrorMessage(error)))
    }}><CourseText type="accent">{title || mt("Источник")}</CourseText></Pressable>
    const intakePreview = (proposal: CourseIntakeProposal) => <>
        <CourseText type="heading">{mt("Черновик расписания приёмов")}</CourseText>
        {proposal.plan ? <CourseAppointmentSchedule plan={proposal.plan} />
            : <CourseText type="muted">{mt("Расписание заполняется после консультации.")}</CourseText>}
        {proposal.source_url && intakeSourceLink(proposal.source_url, proposal.source_title)}
        {!!proposal.missing_products?.length && <>
            <CourseText type="heading">{mt("Уточнить схему у врача")}</CourseText>
            <CourseText>{proposal.missing_products.join(", ")}</CourseText>
        </>}
        {!!proposal.references?.length && <>
            <CourseText type="heading">{mt("Материалы для консультации")}</CourseText>
            {proposal.references.map((item, index) => <CourseCard key={index}>
                <CourseText type="heading">{item.product_name || item.source_title}</CourseText>
                {!!item.excerpt && <CourseText>{item.excerpt}</CourseText>}
                {item.suggested_times && <CourseText type="muted">{mt("Время в черновике предварительное. Уточните его у врача.")}</CourseText>}
                {item.source_url ? intakeSourceLink(item.source_url, item.source_title)
                    : item.product_name && item.source_title !== item.product_name && !!item.source_title
                        && <CourseText type="muted">{item.source_title}</CourseText>}
            </CourseCard>)}
        </>}
    </>
    const productCards = (items: CourseCatalogProduct[], canSelect = false, explanations: CourseDraftChoice[] = []) => items.map(item => {
        const selected = checked.includes(item.id)
        const explanation = explanations.find(choice => choice.product_id === item.id)?.explanation
        const price = formatProductPrice(item.price_from)
        const score = item.usefulness_score
        const sourceUrl = item.source_url
        return <CourseCard key={item.id} tone={selected ? "success" : "outline"}>
            <View style={[courseLayout.inline, styles.productHeader]}>
                {!!item.image_url && <Image source={{ uri: item.image_url }} style={styles.thumbnail} />}
                <View style={courseLayout.flex}>
                    <CourseText type="heading">{item.name}</CourseText>
                    {price && <CourseText type="accent">{mt("От {0}", [price])}</CourseText>}
                </View>
                {score != null && <View accessible accessibilityLabel={mt("Соответствие цели {0} из 100", [score])}
                    style={[styles.score, { backgroundColor: colors.pale }]}>
                    <CourseText type="accent">{score}/100</CourseText>
                </View>}
            </View>
            {!!item.rationale_headline && <CourseText type="heading">{item.rationale_headline}</CourseText>}
            <CourseText type="muted">{explanation || item.rationale || mt("Связь с вашей целью пока не подтверждена.")}</CourseText>
            {!!sourceUrl && <Pressable accessibilityRole="link" onPress={() => {
                void Linking.openURL(sourceUrl).catch(error => setFailure(getErrorMessage(error)))
            }}><CourseText type="accent">{mt("Источник")}</CourseText></Pressable>}
            <View style={styles.productActions}>
                <CourseButton type="link" label={mt("Открыть карточку")} onPress={() => openProduct(item)} disabled={busy} />
                {canSelect && <CourseButton type="choice" label={mt(selected ? "Выбрано" : "Выбрать товар")} selected={selected}
                    accessibilityLabel={mt(selected ? "Убрать из выбора {0}" : "Выбрать {0}", [item.name])} disabled={busy}
                    onPress={() => setChecked(ids => selected ? ids.filter(id => id !== item.id) : [...ids, item.id])} />}
            </View>
        </CourseCard>
    })
    const changingProducts = feedbackDialog === "products"
    const feedbackValue = changingProducts ? productFeedback : draftFeedback
    const feedbackOverlay = feedbackDialog && <View style={styles.feedbackOverlay} accessibilityViewIsModal>
        <Pressable style={StyleSheet.absoluteFillObject} accessible={false} onPress={busy ? undefined : closeFeedback} />
        <View style={styles.feedbackPanel}>
            <CourseCard>
                <CourseText type="heading">{mt(changingProducts ? "Изменить подборку" : "Изменить курс")}</CourseText>
                <CourseField label={mt(changingProducts ? "Что изменить в подборке?" : "Что изменить в курсе?")}
                    value={feedbackValue} onChangeText={changingProducts ? setProductFeedback : setDraftFeedback}
                    multiline autoFocus editable={!busy} maxLength={1500} autoCorrect={false} autoComplete="off" spellCheck={false} />
                {!!failure && <CourseText>{failure}</CourseText>}
                {button("Применить", () => { Keyboard.dismiss(); if (changingProducts) reviseProducts(); else prepareDraft(true) },
                    "primary", !feedbackValue.trim())}
                {button("Отмена", closeFeedback, "link")}
            </CourseCard>
        </View>
    </View>
    const eventRow = (event: CompanionEvent) => <CourseDayEvent key={event.id} event={event} clock={c.clock} busy={busy}
        onMark={() => markEvent(event, actionLabel(event))} onSkip={() => markEvent(event, "skipped")}
        onHelp={() => onChat(mt("Помоги разобраться, как выполнить приём «{0}».", [event.data.name]), { eventId: event.id, language })} />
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
            title = mt("Ваш курс")
            step = hasMedicalStep ? 4 : 3
            content = <>
                <CourseText type="title">{mt("Выберите товары для курса")}</CourseText>
                {survey.result.products.length ? productCards(survey.result.products, true)
                    : <CourseText type="muted">{mt("Подходящих товаров пока нет")}</CourseText>}
                {button("Изменить подборку", () => { setFailure(""); setFeedbackDialog("products") }, "link")}
            </>
            footer = survey.result.products.length && !checked.length
                ? button("Выбрать за меня", () => prepareDraft(false, true))
                : button(survey.result.products.length ? "Подтвердить выбор" : "Продолжить без товаров", () => prepareDraft())
            break
        case "draft": {
            if (!survey || !draftProgram || !draftCourse) break
            title = mt("Черновик курса")
            step = hasMedicalStep ? 5 : 4
            const confirmedProducts = draftCourse.catalog_plan.products.flatMap(({ product_id }) =>
                survey.result.products.filter(item => item.id === product_id))
            content = <>
                <CourseProgramDetails page="program" program={draftProgram} sex={survey.questionnaire.sex} />
                {draftProgram.presentation && <CourseOverview program={draftProgram} products={confirmedProducts} variantProducts={{}} full onProduct={openProduct} />}
                {!!confirmedProducts.length && <>
                    <CourseText type="heading">{mt("Товары для курса")}</CourseText>
                    {productCards(confirmedProducts, false, draftCourse.choice_explanations)}
                </>}
                {draftCourse.intake_proposal ? <>
                    <CourseText type="muted">{mt("Покажите черновик врачу до начала приёмов.")}</CourseText>
                    {intakePreview(draftCourse.intake_proposal)}
                </> : confirmedProducts.length > 0 && <>
                    <CourseText type="heading">{mt("Расписание приёмов")}</CourseText>
                    <CourseText type="muted">{mt("Для выбранных вариантов нет проверенной схемы приёмов.")}</CourseText>
                </>}
                {button("Изменить курс", () => { setFailure(""); setFeedbackDialog("draft") }, "link")}
            </>
            footer = button(draftCourse.intake_proposal ? "Сохранить для консультации" : "Подтвердить курс", approveDraft)
            break
        }
        case "intake": {
            const proposal = program?.intake_proposal
            if (!proposal) break
            const canApprove = !!proposal.plan && !proposal.missing_products?.length
            title = mt("Решение после консультации")
            const decision = program.intake_decision
            content = <>
                {decision ? <>
                    <CourseText type="heading">{mt({ approved: "Врач одобрил", amended: "Врач исправил", rejected: "Врач отклонил" }[decision.outcome])}</CourseText>
                    <CourseText>{decision.note}</CourseText>
                </> : <>
                    <CourseText type="muted">{mt("Покажите черновик врачу до начала приёмов.")}</CourseText>
                    {intakePreview(proposal)}
                    <CourseField label={mt("Комментарий врача")} value={intakeNote} onChangeText={setIntakeNote}
                        multiline maxLength={500} editable={!busy} />
                    {plan && canApprove && <CourseText type="muted">{mt("Одобрение заменит будущие события действующего расписания.")}</CourseText>}
                </>}
            </>
            if (!decision) footer = <>
                {canApprove && button("Врач одобрил", () => recordIntakeDecision("approved"), "primary", !intakeNote.trim())}
                {button(proposal.plan ? "Исправить после консультации" : "Внести расписание после консультации",
                    () => editIntakes(proposal), canApprove ? "link" : "primary", !intakeNote.trim())}
                {button("Врач отклонил", () => recordIntakeDecision("rejected"), "link", !intakeNote.trim())}
            </>
            break
        }
        case "profile":
            if (!program) { content = button("Пройти опрос", beginSurvey); break }
            content = <CourseProgramDetails page="profile" program={program} sex={profileSex} />
            footer = program.review_focus === "doctor" ? button("Подобрать товары", beginSurvey)
                : <>{button("Посмотреть программу", () => { setViewMode("program"); home() })}{button("Изменить ответы", beginSurvey, "link")}</>
            break
        case "overview":
            title = mt("Моя программа")
            content = overview(true)
            break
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
                await storeProgram({ ...program, reminder_time: time })
                setStack(current => current.slice(0, -1))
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
                    {plan.data.items.some(item => item.stages[0]?.unit !== "event") && button("Запас по моей схеме", () => c.setEditor({ page: "supply" }), "link")}</>
                footer = button("Изменить расписание", bookAppointment)
            } else content = button("Записать расписание", bookAppointment)
            break
        case "product":
            title = mt("Каталог")
            if (product) {
                content = <><CourseText type="title">{product.name}</CourseText>{!!product.image_url && <Image source={{ uri: product.image_url }} style={styles.productImage} />}</>
                footer = <>{button(favourite ? "Убрать из избранного" : "В избранное", () => run(async () => {
                    if (favourite) { await removeFavouriteProduct(product.id); setFavourite(false) }
                    else setFavourite((await addFavouriteProduct(product.id)).is_favoured)
                }), "primary", favourite === null)}{button("Назад", back, "link")}</>
            }
            break
        case "home":
            if (!profile?.enabled || !program) break
            content = <>
                <CourseModeControl value={mode} onChange={setViewMode} disabled={busy} />
                {mode === "appointment" ? <>
                    <View style={courseLayout.split}><CourseText type="title">{day === today ? mt("Сегодня") : courseDayLabel(day)}</CourseText>
                        <CourseIconButton icon="custom" label={mt(plan ? "Изменить расписание" : "Записать расписание")}
                            disabled={busy} onPress={bookAppointment} /></View>
                    <CourseWeekStrip day={day} events={marked} onDay={setDay} />
                    <CourseText type="heading">{mt("Приёмы пептидов")}</CourseText>
                    {dayEvents.length ? <CoursePages key={day} items={dayEvents} rowHeight={courseIntakeRowHeight} render={eventRow} />
                        : recent && <CourseText type="muted">{mt(plan ? "На этот день нет событий." : "Расписание ещё не записано")}</CourseText>}
                </> : <>
                    {program.intake_proposal && button("Решение после консультации", () => go("intake"), "link")}
                    {overview()}
                </>}
            </>
            break
    }

    const showReadError = shouldRead && !!readError
    return <CourseFrame title={title} step={step} steps={hasMedicalStep ? 5 : 4} page={page} onBack={back} onSettings={page === "home" ? () => go("settings") : undefined} footer={footer} overlay={feedbackOverlay}>
        {(!feedbackDialog && failure || showReadError || (!profile && c.error)) ? <CourseCard tone="warning"><CourseText>{failure || readError || c.error}</CourseText>
            {button("Обновить данные", () => { setFailure(""); setReload(value => value + 1); void c.refresh() }, "link")}</CourseCard> : null}
        {pending || shouldRead && !recent && !showReadError || readSelection && !currentSelection && !failure || !profile && !c.error ? <ActivityIndicator accessibilityLabel={mt("Загрузка")} color={colors.accent} /> : null}
        {content}
    </CourseFrame>
}

const styles = StyleSheet.create({
    thumbnail: { width: 66, height: 66, borderRadius: 10, resizeMode: "contain" },
    productHeader: { alignItems: "center", gap: 12 },
    score: { borderRadius: 12, alignSelf: "flex-start", paddingVertical: 4, paddingHorizontal: 8 },
    feedbackOverlay: { ...StyleSheet.absoluteFillObject, justifyContent: "center", paddingHorizontal: 22, backgroundColor: "rgba(0, 0, 0, 0.38)" },
    feedbackPanel: { width: "100%", maxWidth: 480, alignSelf: "center" },
    productActions: { flexDirection: "row", flexWrap: "wrap", alignItems: "center", justifyContent: "space-between", gap: 8 },
    productImage: { width: "100%", aspectRatio: 1.5, borderRadius: 14 },
})
