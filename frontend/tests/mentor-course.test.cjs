const { test } = require("node:test")
const assert = require("node:assert/strict")
const loadTs = require("./load-ts.cjs")

const timezone = loadTs("screens/chat/companion-timezones.ts")
const data = loadTs("screens/chat/mentor-course-data.ts", { "./companion-timezones": timezone })

test("course form submits through the shared keyboard-aware footer and hides the action behind an overlay", () => {
    const jsx = (type, props) => ({ type, props })
    let shared = true
    const { CourseFrame } = loadTs("screens/chat/mentor-course-ui.tsx", {
        react: { createContext: value => ({ value, Provider: "Palette" }), useContext: context => context.value },
        "react/jsx-runtime": { jsx, jsxs: jsx },
        "react-native": { View: "View", ScrollView: "ScrollView", StyleSheet: { create: value => value } },
        "react-native-svg": {},
        "@/components/platform/app-form-layout": { AppFormLayout: "Form" },
        "@/components/platform/app-segmented-control": {},
        "@/providers/theme-provider": {},
        "./mentor-home": { MentorHomeHeader: "Header" },
        "./mentor-question-icon": {},
        "./mentor-tab-footer": { MentorFooterAction: "FooterAction", useMentorFooterSlot: () => shared },
    })
    const props = { title: "Мой курс", page: "goal", onBack() {}, children: "question", footer: "Далее" }
    const footer = frame => frame.props.children[0].props.children.find(node => node?.type === "FooterAction")
    const form = CourseFrame(props)
    assert.equal(form.props.enabled, false, "the outer form moves the shared footer and course together")
    assert.equal(footer(form).props.children.props.children.props.children, "Далее")
    assert.equal(footer(CourseFrame({ ...props, overlay: "dialog" })).props.children, null)
    shared = false
    assert.equal(CourseFrame(props).props.enabled, true)
})

test("free-form course goals stay intact and health answers retain skipped as a distinct value", () => {
    const answers = { ...data.blankCourseAnswers(), goal: "Хочу спокойнее проводить вечера", topics: ["wellbeing"] }
    assert.equal(answers.pregnancy, "skip")
    const start = data.nextCourseWeek({ answers, title: "Спокойные вечера", started_on: null, week_start: null, reminder_time: null, simple: false }, "2026-12-08")
    assert.equal(start.answers.goal, answers.goal)
    assert.equal(start.started_on, "2026-12-08")
    assert.equal(start.reminder_time, null)
    const next = data.nextCourseWeek(start, "2026-12-15")
    assert.equal(next.started_on, "2026-12-08")
    assert.equal(next.week_start, "2026-12-15")
})

test("gender-specific health questions require explicit answers only for a female profile", () => {
    const answers = { ...data.blankCourseAnswers(), restrictions: "no", pregnancy: "yes" }
    assert.equal(data.hasCourseHealthAnswers(answers, "female"), false)
    assert.equal(data.hasCourseHealthAnswers({ ...answers, breastfeeding: "no" }, "female"), true)
    for (const sex of ["male", null, undefined]) {
        assert.deepEqual(data.visibleCourseHealthQuestions(sex).map(([key]) => key), ["restrictions"])
        assert.equal(data.hasCourseHealthAnswers(answers, sex), true)
        assert.equal(data.courseAnswersForSex(answers, sex).pregnancy, "skip")
        assert.equal(data.hasCourseHealthAnswers(data.blankCourseAnswers(), sex), false)
    }
})

test("only missing profile values are collected and weight is not confused with the weight goal", () => {
    const state = { profile: { data: { age: 35, height_cm: "175", sex: "male", target_weight_kg: 70 } } }
    const missing = data.missingCourseProfile(state)
    const draft = { ...data.blankCourseProfile(), sex: "female", age: "36", weight_kg: "72,5", activity: "light" }
    assert.deepEqual(data.courseProfileDetails(missing, draft), { weight_kg: 72.5, activity: "light" })
    assert.equal(data.courseProfileDetails(missing, { ...draft, weight_kg: "0" }), null)
    state.mentor = { latest_weight: { data: { weight_kg: "74" } } }
    assert.deepEqual(data.courseProfileDetails(data.missingCourseProfile(state), draft), { activity: "light" })
})

test("manual appointment creates only events and rejects ranges without a scheduled day", () => {
    const initial = data.appointmentDraft(undefined, "2026-12-07", false)
    assert.equal(data.appointmentPlan(initial, "America/Chicago"), null)
    assert.equal(data.appointmentPlan({ ...initial, name: "My appointment", days: [1] }, "America/Chicago"), null)
    const plan = data.appointmentPlan({ ...initial, name: " My appointment ", days: [0, 3], end: "2026-12-31" }, "America/Chicago")
    assert.equal(plan.source, "user_supplied_plan")
    assert.equal(plan.name, "My appointment")
    assert.equal(plan.items[0].stages[0].unit, "event")
    assert.equal(plan.items[0].variant_id, undefined)
    assert.equal(plan.items[0].home_amount, null)
    assert.deepEqual(data.appointmentDraft(plan, "2026-12-10", true).days, [0, 3])
})

test("course diary finds only the course check-in on the selected local day", () => {
    const clock = "America/Chicago|360|2026-12-08"
    const entries = [
        { id: 1, occurred_at: "2026-12-08T01:00:00Z", data: { wellbeing: 2 } },
        { id: 2, occurred_at: "2026-12-08T02:00:00Z", data: { wellbeing: 4, course_checkin: {} } },
        { id: 3, occurred_at: "2026-12-08T15:00:00Z", data: { wellbeing: 5, course_checkin: {} } },
    ]
    assert.equal(data.courseEntryFor(entries, "2026-12-07", clock).id, 2)
    assert.equal(data.courseEntryFor(entries, "2026-12-08", clock).id, 3)
    assert.equal(data.courseWeek("2026-12-13"), "2026-12-07")
})

function courseFlow(initialState = {}) {
    let cursor = 0
    const slots = [], jsx = (type, props) => ({ type, props })
    const symbols = names => Object.fromEntries(names.split(" ").map(name => [name, name]))
    const react = {
        useState(initial) {
            const i = cursor++
            if (!(i in slots)) slots[i] = typeof initial === "function" ? initial() : initial
            return [slots[i], value => { slots[i] = typeof value === "function" ? value(slots[i]) : value }]
        },
        useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial } },
        useEffect(callback, deps) {
            const i = cursor++
            if (slots[i] && deps.every((value, j) => value === slots[i].deps[j])) return
            slots[i]?.cleanup?.()
            slots[i] = { deps, cleanup: callback() }
        },
    }
    const goals = [], drafts = [], writes = [], entries = [], reads = [], catalogReads = [], openedProducts = [], questions = [], departures = [], editors = []
    let resume = null
    const journal = { id: 25, name: "Paper journal", image_url: "", price_from: "790", usefulness_score: 93,
        rationale_headline: "Ежедневные записи", rationale: "Подходит для ежедневных записей о привычках." }
    const bottle = { id: 26, name: "Water bottle", image_url: "" }
    const catalogPlan = ids => ({ topics: ["wellbeing"], products: ids.map(product_id => ({ product_id, topic: "wellbeing" })) })
    const { MentorCourseScreen } = loadTs("screens/chat/mentor-course.tsx", {
        react, "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "Fragment" },
        "react-native": { ...symbols("ActivityIndicator Image TextInput View"), StyleSheet: { create: styles => styles }, Keyboard: { dismiss() {} }, Linking: {}, Alert: {} },
        "@/providers/language-provider": { useLanguage: () => ({ language: "ru" }) },
        "@/components/content/product-content": { formatProductPrice: value => value == null ? null : value + " ₽" },
        "@/services/api/ai-data-consent": { ensureAiDataConsent: async () => {}, AiConsentDeclinedError: class extends Error {} },
        "@/services/api/companion": {
            reviewCourseQuestionnaire: async input => {
                goals.push(input)
                const products = input.feedback ? [journal] : [journal, bottle]
                return { focus: "wellbeing", catalog_plan: catalogPlan(products.map(item => item.id)), products, selection_token: `selection-${goals.length}`, suggested_product_id: 25 }
            },
            draftMentorCourse: async input => {
                drafts.push(input)
                const productIds = input.auto_select ? [25, 26] : input.product_ids
                return { focus: "wellbeing", catalog_plan: catalogPlan(productIds), preview_token: `preview-${drafts.length}`,
                    ...(initialState.intakeProposal ? { intake_proposal: initialState.intakeProposal } : {}),
                    ...(input.auto_select ? { choice_explanations: [
                        { product_id: 25, explanation: "Дневник фиксирует регулярность привычки." },
                        { product_id: 26, explanation: "Бутылка помогает отмерять выпитую воду." },
                    ] } : {}),
                    tracking_plan: { first_checkin: "record_baseline", weekly_review: input.feedback ? "review_routine" : "compare_checkins" },
                    presentation: { description: "Course overview", purposes: productIds.map(product_id => ({ product_id, purpose: null })) } }
            },
            getCourseCatalog: async forProgram => {
                catalogReads.push(forProgram)
                return { products: [{ id: 25, name: "Paper journal", image_url: "" }] }
            },
            getCompanionHealthNotes: async () => ({ notes: {}, profile_id: 1, version: 1 }),
            getCompanionEntries: async () => ({ entries: [...entries] }),
            getCompanionEvents: async (...range) => {
                reads.push(range)
                return range.length === 2 && initialState.moreEvents
                    ? { events: initialState.events ?? [], next_offset: 200 }
                    : { events: range.length === 3 ? initialState.moreEvents : initialState.events ?? [] }
            },
        },
        "@/services/api/favourites": {}, "@/utils/errors": { getErrorMessage: error => error.message },
        "./companion-consent": { CompanionActionCancelled: class extends Error {} },
        "./companion-timezones": timezone, "./mentor-course-data": data,
        "./mentor-course-appointment": symbols("CourseAppointment CourseAppointmentReview CourseAppointmentSchedule CourseToggle"),
        "./mentor-course-diary": symbols("CourseCalendar CourseCheckinForm CourseCheckinSaved CourseDayEvent CourseHistory CourseWeekStrip"),
        "./mentor-course-intake": symbols("CourseIntakeChoices CourseIntakePreview CourseIntakeStatus"),
        "./mentor-course-overview": { ...symbols("CourseOverview CoursePages"), courseIntakeRowHeight: 70 },
        "./mentor-course-survey": symbols("CourseProgramDetails CourseSurvey"),
        "./mentor-health-notes": symbols("CourseMedicalStep"),
        "./mentor-course-ui": { ...symbols("CourseButton CourseCard CourseField CourseFrame CourseIconButton CourseModeControl CourseRow CourseSparkle CourseSurface CourseText"), useCourseColors: () => ({}), courseLayout: {} },
        "./mentor-reminder-time": symbols("MentorReminderTime"), "./mentor-question-icon": symbols("MentorQuestionIcon"),
    })
    const controller = { clock: "America/Chicago|360|2026-12-08", state: {
        profile: { id: 1, version: 1, enabled: true, settings: {}, data: { sex: "male", age: 35, height_cm: 175, activity: "light" } },
        mentor: { latest_weight: { data: { weight_kg: 74 } } }, ...initialState,
    }, setEditor(editor) { editors.push(editor) }, async perform(action) {
        writes.push(action)
        const previous = this.state.profile
        if (action.kind === "entry") entries.push({ id: 1, version: 1, occurred_at: action.entry.occurred_at, data: action.entry })
        const course = action.course_program ?? previous.course_program
        const course_program = action.kind === "course_intake_review" ? { ...course, intake_decision: action.intake_decision } : course
        this.state = { ...this.state, entries: [...entries], profile: { ...previous, version: previous.version + 1, course_program } }
        return this.state
    } }
    const collect = node => Array.isArray(node) ? node.flatMap(collect) : node?.props
        ? [node, ...collect(node.props.children), ...collect(node.props.footer), ...collect(node.props.overlay)] : []
    let closeCount = 0
    const findMaybe = (type, label) => {
        cursor = 0
        const { type: Navigator, props } = MentorCourseScreen({ controller, active: true, onClose() { closeCount++ }, onChat(...args) { questions.push(args) },
            onProduct(id, snapshot) { openedProducts.push(id); departures.push(snapshot) }, resume }).props.children
        const node = collect(Navigator(props)).find(item => item.type === type && (label === undefined || (type === "CourseText" ? item.props.children : item.props.label) === label))
        return node?.props
    }
    const find = (type, label) => {
        const props = findMaybe(type, label)
        assert.ok(props, label ?? type)
        return props
    }
    const press = label => find("CourseButton", label).onPress()
    const flush = () => new Promise(resolve => setImmediate(resolve))
    return { find, findMaybe, press, flush, goals, drafts, writes, reads, catalogReads, openedProducts, questions, editors, controller,
        returnFromProduct() { slots.length = 0; resume = departures.at(-1) }, closeCount: () => closeCount }
}

test("users can revise product and course drafts, then confirm and see the saved program", async () => {
    const { find, findMaybe, press, flush, goals, drafts, writes, catalogReads, openedProducts, returnFromProduct } = courseFlow()
    const survey = find("CourseSurvey")
    assert.equal(survey.page, "goal")
    assert.deepEqual(goals, [])
    assert.deepEqual(writes, [])
    assert.deepEqual(Object.values(survey.missing), [false, false, false, false, false])
    survey.change({ ...survey.answers, goal: "Хочу спокойнее проводить вечера", obstacle: "Забываю" })
    press("Далее")
    const health = find("CourseSurvey")
    assert.equal(health.page, "health")
    assert.equal(find("CourseButton", "Продолжить к подбору").disabled, true)
    health.change({ ...health.answers, restrictions: "no" })
    press("Продолжить к подбору")
    await flush()
    assert.equal(goals.length, 1)
    assert.equal(goals[0].answers.goal, "Хочу спокойнее проводить вечера")
    assert.equal(find("CourseFrame").page, "recommendations")
    assert.equal(goals[0].include_ranking, true)
    assert.equal(find("CourseFrame").title, "Ваш курс")
    assert.ok(find("CourseText", "Ежедневные записи"))
    assert.ok(find("CourseText", "От 790 ₽"))
    assert.ok(find("CourseText", "Подходит для ежедневных записей о привычках."))
    assert.ok(find("CourseText", "Связь с вашей целью пока не подтверждена."))
    assert.equal(findMaybe("CourseText", "Самочувствие"), undefined)
    assert.equal(find("CourseButton", "Выбрать за меня").disabled, false)
    assert.deepEqual(writes, [])
    assert.deepEqual(drafts, [])
    assert.equal(findMaybe("CourseField", "Что изменить в подборке?"), undefined)
    press("Изменить подборку")
    find("CourseField", "Что изменить в подборке?").onChangeText("Только бумажный дневник")
    press("Применить")
    await flush()
    assert.equal(goals[1].feedback, "Только бумажный дневник")
    assert.deepEqual(goals[1].previous_product_ids, [25, 26])
    press("Выбрать товар")
    assert.equal(find("CourseButton", "Подтвердить выбор").disabled, false)
    press("Открыть карточку")
    assert.deepEqual(openedProducts, [25])
    returnFromProduct()
    assert.equal(find("CourseFrame").page, "recommendations")
    assert.equal(find("CourseButton", "Подтвердить выбор").disabled, false)
    assert.equal(goals.length, 2)
    press("Подтвердить выбор")
    await flush()
    assert.equal(find("CourseFrame").page, "draft")
    assert.deepEqual(drafts[0].product_ids, [25])
    assert.equal(drafts[0].selection_token, "selection-2")
    assert.equal(drafts[0].include_presentation, true)
    assert.deepEqual(writes, [])
    press("Изменить курс")
    find("CourseField", "Что изменить в курсе?").onChangeText("Хочу оценить регулярность")
    press("Применить")
    await flush()
    assert.deepEqual(drafts[1].product_ids, [25])
    assert.equal(drafts[1].feedback, "Хочу оценить регулярность")
    assert.equal(drafts[1].previous.tracking_plan.weekly_review, "compare_checkins")
    assert.equal(find("CourseProgramDetails").program.tracking_plan.weekly_review, "review_routine")
    assert.deepEqual(writes, [])
    press("Подтвердить курс")
    await flush()
    assert.equal(writes.length, 1)
    assert.equal(writes[0].action_token, "preview-2")
    assert.deepEqual(writes[0].course_profile, {})
    assert.equal(writes[0].course_program.answers.rhythm, "none")
    assert.equal(writes[0].course_program.reminder_time, null)
    assert.equal(find("CourseOverview").program.review_focus, "wellbeing")
    assert.equal(find("CourseFrame").page, "home")
    assert.deepEqual(writes[0].course_program.catalog_plan, { topics: ["wellbeing"], products: [{ product_id: 25, topic: "wellbeing" }] })
    assert.equal(writes[0].course_program.started_on, "2026-12-08")
    assert.equal(writes[0].course_program.tracking_plan.weekly_review, "review_routine")
    await flush()
    assert.deepEqual(catalogReads, [true])
    assert.equal(writes[0].course_program.presentation.description, "Course overview")
    assert.equal(find("CourseOverview").products[0].id, 25)
    assert.equal(find("CourseModeControl").value, "program")
    find("CourseModeControl").onChange("appointment")
    await flush()
    assert.ok(find("CourseWeekStrip"))
})

test("a missing sex is collected before health questions and all female answers must be filled", async () => {
    const flow = courseFlow({ profile: { id: 1, enabled: true, version: 1, settings: {}, data: { age: 36, height_cm: 167, activity: "light" } } })
    const first = flow.find("CourseSurvey")
    assert.equal(first.missing.sex, true)
    first.change({ ...first.answers, goal: "Больше энергии" })
    assert.equal(flow.find("CourseButton", "Далее").disabled, true)
    first.changeDraft({ ...first.draft, sex: "female" })
    flow.press("Далее")
    const health = flow.find("CourseSurvey")
    assert.equal(health.sex, "female")
    health.change({ ...health.answers, restrictions: "no", pregnancy: "no" })
    assert.equal(flow.find("CourseButton", "Продолжить к подбору").disabled, true)
    const updated = flow.find("CourseSurvey")
    updated.change({ ...updated.answers, breastfeeding: "no" })
    flow.press("Продолжить к подбору")
    await flow.flush()
    assert.deepEqual(flow.goals[0].details, { sex: "female" })
    assert.deepEqual(flow.writes, [])
})

test("health notes reach the questionnaire review and are saved separately on course confirmation", async () => {
    const flow = courseFlow({ health_notes_available: true })
    const first = flow.find("CourseSurvey")
    first.change({ ...first.answers, goal: "Больше энергии" })
    flow.press("Далее")
    assert.equal(flow.find("CourseButton", "Далее").disabled, true)
    const health = flow.find("CourseSurvey")
    await flow.flush()
    health.change({ ...health.answers, restrictions: "yes" })
    assert.equal(flow.find("CourseButton", "Далее").disabled, true)
    flow.find("CourseSurvey").changeRestrictions("   ")
    assert.equal(flow.find("CourseButton", "Далее").disabled, true)
    flow.find("CourseSurvey").changeRestrictions("Тестовое ограничение")
    flow.press("Далее")
    assert.equal(flow.find("CourseFrame").step, 3)
    const medical = flow.find("CourseMedicalStep")
    medical.onChange({ ...medical.draft, allergies: "test only" })
    flow.press("Продолжить к подбору")
    await flow.flush()
    assert.equal(flow.goals.length, 1)
    assert.equal(flow.goals[0].answers.goal, "Больше энергии")
    assert.equal(flow.goals[0].medical.doctor_restrictions, "Тестовое ограничение")
    assert.equal(flow.goals[0].medical.allergies, "test only")
    assert.equal(flow.find("CourseFrame").page, "recommendations")
    assert.deepEqual(flow.writes, [])
    assert.deepEqual(flow.catalogReads, [])
    flow.press("Выбрать товар")
    flow.press("Подтвердить выбор")
    await flow.flush()
    flow.press("Подтвердить курс")
    await flow.flush()
    assert.equal(flow.writes.length, 1)
    assert.equal(flow.writes[0].kind, "course_program")
    assert.deepEqual(flow.writes[0].health_notes, { allergies: "test only", doctor_restrictions: "Тестовое ограничение" })
    assert.ok(!Object.hasOwn(flow.writes[0].course_program.answers, "allergies"))
    assert.equal(flow.find("CourseModeControl").value, "program")
})

test("an old appointment does not bypass the questionnaire or appear before it is saved", async () => {
    const draft = { ...data.appointmentDraft(undefined, "2026-12-08", false), name: "Recorded schedule", days: [0, 3], end: "2026-12-31" }
    const plan = { id: 5, status: "active", data: data.appointmentPlan(draft, "America/Chicago") }
    assert.ok(plan.data)
    const flow = courseFlow({ plan })
    assert.equal(flow.find("CourseSurvey").page, "goal")
    assert.equal(flow.findMaybe("CourseAppointmentSchedule"), undefined)
    assert.equal(flow.findMaybe("CourseWeekStrip"), undefined)
    assert.equal(flow.find("CourseFrame").onSettings, undefined)
    flow.find("CourseFrame").onBack()
    assert.equal(flow.closeCount(), 1)
    assert.deepEqual(flow.writes, [])
    assert.deepEqual(flow.reads, [])
    const answers = data.blankCourseAnswers()
    flow.controller.state.profile.course_program = { answers, title: "Saved answers", started_on: null }
    assert.equal(flow.find("CourseFrame").page, "home")
    assert.equal(flow.findMaybe("CourseAppointmentSchedule"), undefined)
    flow.find("CourseModeControl").onChange("program")
    assert.equal(flow.find("CourseOverview").plan, plan.data)
    flow.find("CourseModeControl").onChange("appointment")
    assert.ok(flow.find("CourseWeekStrip"))
    assert.equal(flow.findMaybe("CourseRow", "Расписание"), undefined)
    assert.equal(flow.findMaybe("CourseButton", "Календарь"), undefined)
    assert.equal(flow.reads.length, 2)
    flow.find("CourseIconButton", "Изменить расписание").onPress()
    assert.ok(flow.find("CourseAppointment"))
    await flow.flush()
})

test("the schedule shows past events, loads later pages and passes the selected intake to chat", async () => {
    const event = { id: 45, plan_id: 9, version: 2, status: "pending", scheduled_at: "2026-12-07T15:00:00Z",
        data: { name: "Recorded product", amount: "3", unit: "mg", route: "subcutaneous" } }
    const flow = courseFlow({ events: [], moreEvents: [event] })
    flow.controller.state.profile.course_program = { answers: data.blankCourseAnswers(), title: "Course", started_on: "2026-12-07" }
    flow.find("CourseWeekStrip").onDay("2026-12-07")
    await flow.flush()
    const rows = flow.find("CoursePages")
    assert.deepEqual(rows.items, [event])
    assert.deepEqual(flow.reads.map(args => args[2]), [undefined, 200])
    const { props } = rows.render(rows.items[0])
    props.onHelp()
    assert.equal(flow.questions[0][1].eventId, 45)
    assert.match(flow.questions[0][0], /Recorded product/)
    assert.deepEqual(flow.writes, [])
    props.onMark()
    await flow.flush()
    assert.equal(flow.writes[0].status, "done")
    assert.equal(flow.find("CoursePages").items[0].status, "done")
})

test("choose for me opens the AI draft with multiple selected products and saves only on confirmation", async () => {
    const flow = courseFlow()
    const survey = flow.find("CourseSurvey")
    survey.change({ ...survey.answers, goal: "Планировать привычки" })
    flow.press("Далее")
    const health = flow.find("CourseSurvey")
    health.change({ ...health.answers, restrictions: "no" })
    flow.press("Продолжить к подбору")
    await flow.flush()
    flow.press("Выбрать за меня")
    await flow.flush()
    assert.equal(flow.find("CourseFrame").page, "draft")
    assert.equal(flow.drafts[0].auto_select, true)
    assert.deepEqual(flow.drafts[0].product_ids, [])
    assert.deepEqual(flow.find("CourseOverview").products.map(item => item.id), [25, 26])
    assert.deepEqual(flow.drafts[0].candidate_context, [{ product_id: 25, rationale: "Подходит для ежедневных записей о привычках." }])
    assert.ok(flow.find("CourseText", "Дневник фиксирует регулярность привычки."))
    assert.ok(flow.find("CourseText", "Бутылка помогает отмерять выпитую воду."))
    assert.deepEqual(flow.writes, [])

    flow.press("Изменить курс")
    flow.find("CourseField", "Что изменить в курсе?").onChangeText("Добавить цель наблюдения")
    flow.press("Применить")
    await flow.flush()
    assert.deepEqual(flow.drafts[1].product_ids, [25, 26])
    assert.equal(flow.drafts[1].auto_select, undefined)
    assert.ok(flow.find("CourseText", "Дневник фиксирует регулярность привычки."))
    assert.deepEqual(flow.writes, [])
    flow.press("Подтвердить курс")
    await flow.flush()
    assert.deepEqual(flow.writes[0].course_program.catalog_plan.products.map(item => item.product_id), [25, 26])
})

for (const outcome of ["approved", "amended", "rejected"]) test(`an intake draft is saved for consultation and reviewed (${outcome})`, async () => {
    const partial = outcome === "amended"
    const intakeProposal = { plan: { name: "Fixture schedule", timezone: "UTC", items: [] },
        source_title: "Fixture source", source_url: "https://example.test/source",
        ...(partial ? { missing_products: ["Unresolved fixture"] } : {}) }
    const flow = courseFlow({ intakeProposal })
    const survey = flow.find("CourseSurvey")
    survey.change({ ...survey.answers, goal: "Планировать привычки" })
    flow.press("Далее")
    const health = flow.find("CourseSurvey")
    health.change({ ...health.answers, restrictions: "no" })
    flow.press("Продолжить к подбору")
    await flow.flush()
    flow.press("Выбрать за меня")
    await flow.flush()
    assert.equal(flow.drafts[0].include_intake_proposal, true)
    assert.deepEqual(flow.find("CourseIntakePreview").proposal, intakeProposal)
    assert.deepEqual(flow.writes, [])
    flow.press("Сохранить для консультации")
    await flow.flush()
    assert.equal(flow.find("CourseFrame").page, "intake")
    assert.equal(flow.writes.length, 1)
    assert.equal(flow.writes[0].kind, "course_program")
    assert.deepEqual(flow.writes[0].course_program.intake_proposal, intakeProposal)
    assert.deepEqual(flow.find("CourseIntakePreview").proposal, intakeProposal)
    assert.equal(flow.find("CourseIntakeChoices").canApprove, !partial)
    assert.equal(flow.find("CourseButton", "Сохранить решение").disabled, true)
    flow.find("CourseIntakeChoices").onChange(outcome)
    const action = { approved: "Сохранить и включить расписание", amended: "Внести правки", rejected: "Сохранить отказ" }[outcome]
    const approved = outcome === "approved"
    const comment = flow.find("CourseField", approved ? "Комментарий врача (необязательно)" : "Комментарий врача")
    assert.equal(flow.find("CourseButton", action).disabled, !approved)
    if (!approved) comment.onChangeText("  Решение после консультации  ")
    assert.equal(flow.find("CourseButton", action).disabled, false)
    flow.press(action)
    await flow.flush()
    if (outcome === "amended") {
        assert.equal(flow.writes.length, 1)
        assert.equal(flow.editors[0].intakeNote, "Решение после консультации")
        assert.deepEqual(flow.editors[0].proposal.plan, intakeProposal.plan)
        return
    }
    assert.equal(flow.writes[1].kind, "course_intake_review")
    assert.deepEqual(flow.writes[1].intake_decision, { outcome, note: approved ? "" : "Решение после консультации" })
})
