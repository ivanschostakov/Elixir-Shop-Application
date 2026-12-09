const { test } = require("node:test")
const assert = require("node:assert/strict")
const loadTs = require("./load-ts.cjs")

const timezone = loadTs("screens/chat/companion-timezones.ts")
const data = loadTs("screens/chat/mentor-course-data.ts", { "./companion-timezones": timezone })

test("free-form course goals stay intact and health answers retain skipped as a distinct value", () => {
    const answers = { ...data.blankCourseAnswers(), goal: "Хочу спокойнее проводить вечера", topics: ["wellbeing"] }
    assert.equal(answers.pregnancy, "skip")
    assert.equal(data.needsCourseConsultation(answers), false)
    assert.equal(data.needsCourseConsultation({ ...answers, breastfeeding: "yes" }), true)
    const start = data.nextCourseWeek({ answers, title: "Спокойные вечера", started_on: null, week_start: null, reminder_time: null, simple: false }, "2026-12-08")
    assert.equal(start.answers.goal, answers.goal)
    assert.equal(start.started_on, "2026-12-08")
    assert.equal(start.reminder_time, null)
    const next = data.nextCourseWeek(start, "2026-12-15")
    assert.equal(next.started_on, "2026-12-08")
    assert.equal(next.week_start, "2026-12-15")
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

test("course flow sends just the goal to AI and saves a dated check-in", async () => {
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
    const goals = [], writes = [], entries = []
    const { MentorCourseScreen } = loadTs("screens/chat/mentor-course.tsx", {
        react, "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "Fragment" },
        "react-native": { ...symbols("ActivityIndicator Image TextInput View"), StyleSheet: { create: styles => styles }, Keyboard: { dismiss() {} } },
        "expo-clipboard": {}, "@/providers/language-provider": { useLanguage: () => ({ language: "ru" }) },
        "@/services/api/ai-data-consent": { ensureAiDataConsent: async () => {}, AiConsentDeclinedError: class extends Error {} },
        "@/services/api/companion": {
            summarizeCourseGoal: async (...input) => { goals.push(input); return { title: "Спокойные вечера" } },
            getCompanionEntries: async () => ({ entries: [...entries] }),
        },
        "@/services/api/favourites": {}, "@/utils/errors": { getErrorMessage: error => error.message },
        "./companion-consent": { CompanionActionCancelled: class extends Error {} },
        "./companion-timezones": timezone, "./mentor-course-data": data,
        "./mentor-course-appointment": symbols("CourseAppointment CourseAppointmentReview CourseAppointmentSchedule CourseToggle"),
        "./mentor-course-diary": symbols("CourseCalendar CourseCheckinForm CourseCheckinSaved CourseDayEvent CourseHistory CourseWeekStrip"),
        "./mentor-course-survey": symbols("CourseProgramDetails CourseSurvey"),
        "./mentor-course-ui": { ...symbols("CourseButton CourseCard CourseFrame CourseIconButton CourseRow CourseSparkle CourseSurface CourseText"), useCourseColors: () => ({}), courseLayout: {} },
        "./mentor-reminder-time": symbols("MentorReminderTime"), "./mentor-question-icon": symbols("MentorQuestionIcon"),
    })
    const controller = { clock: "America/Chicago|360|2026-12-08", state: { profile: { id: 1, version: 1, enabled: true } }, async perform(action) {
        writes.push(action)
        const previous = this.state.profile
        if (action.kind === "entry") entries.push({ id: 1, version: 1, occurred_at: action.entry.occurred_at, data: action.entry })
        this.state = { entries: [...entries], profile: { ...previous, version: previous.version + 1, course_program: action.course_program ?? previous.course_program } }
    } }
    const collect = node => Array.isArray(node) ? node.flatMap(collect) : node?.props
        ? [node, ...collect(node.props.children), ...collect(node.props.footer)] : []
    const find = (type, label) => {
        cursor = 0
        const { type: Navigator, props } = MentorCourseScreen({ controller, active: true, onClose() {}, onChat() {} }).props.children
        const node = collect(Navigator(props)).find(item => item.type === type && (label === undefined || item.props.label === label))
        assert.ok(node, label ?? type)
        return node.props
    }
    const press = label => find("CourseButton", label).onPress()
    const flush = () => new Promise(resolve => setImmediate(resolve))

    press("Пройти опрос")
    const survey = find("CourseSurvey")
    survey.change({ ...survey.answers, goal: "Хочу спокойнее проводить вечера", obstacle: "Забываю" })
    press("Далее")
    assert.equal(find("CourseSurvey").page, "health")
    press("Далее")
    const rhythm = find("CourseSurvey")
    rhythm.change({ ...rhythm.answers, topics: ["wellbeing"] })
    press("Проверить ответы")
    await flush()
    assert.deepEqual(goals, [["Хочу спокойнее проводить вечера", "ru"]])
    assert.equal(find("CourseProgramDetails").program.title, "Спокойные вечера")
    press("Посмотреть программу")
    press("Начать неделю")
    await flush()
    find("CourseWeekStrip")
    await flush()
    assert.equal(writes[1].course_program.started_on, "2026-12-08")
    press("Отметить самочувствие")
    find("CourseCheckinForm").save({ kind: "wellbeing", occurred_at: "2026-12-08T20:00:00Z", wellbeing: 5, course_checkin: {} })
    await flush()
    assert.equal(writes[2].entry.wellbeing, 5)
    assert.equal(find("CourseCheckinSaved").entry.id, 1)
})
