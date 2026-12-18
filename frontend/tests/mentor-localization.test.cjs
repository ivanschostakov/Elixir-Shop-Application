/* global __dirname */
const { test } = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const ts = require("typescript")
const loadTs = require("./load-ts.cjs")
const language = loadTs("i18n/translations.ts")
const { mentorText, mentorLocale, mentorDateLabel, mentorDateTimeLabel, mentorTranslations, mentorNumber } = loadTs("i18n/mentor-translations.ts", { "@/i18n/translations": language })
const data = loadTs("screens/chat/mentor-data.ts", { "@/i18n/mentor-translations": { mentorText } })
const dates = loadTs("screens/chat/companion-timezones.ts", { "@/i18n/mentor-translations": { mentorText, mentorLocale, mentorDateTimeLabel } })

test("mentor follows language changes without freezing module labels or altering entered values", () => {
    try {
        for (const [locale, title, goal, waist] of [
            ["ru", "Наставник ElixirPeptide", "Снижение веса", "Талия, см"],
            ["en", "ElixirPeptide Mentor", "Weight loss", "Waist, cm"],
            ["kz", "ElixirPeptide тәлімгері", "Салмақ азайту", "Бел, см"],
        ]) {
            language.setTranslationLanguage(locale)
            assert.equal(mentorText("Наставник ElixirPeptide"), title)
            assert.equal(data.goalLabels.weight_loss, goal)
            assert.equal(data.measurementLabels.waist_cm, waist)
            const meal = { kind: "meal", data: { kind: "meal", name: "Сегодня", note: "Моя запись {0}", occurred_at: "2026-09-29T12:00:00Z", nutrition: { kcal: "450" } } }
            assert.deepEqual(data.repeatMeal(meal, meal.data.occurred_at), { ...meal.data, favorite: false })
            assert.equal(mentorText("{0} кг", ["Моя запись {0}"]), `Моя запись {0} ${locale === "en" ? "kg" : "кг"}`)
        }
    } finally { language.setTranslationLanguage("ru") }
})

test("both mentor catalogs cover all interface phrases and preserve every interpolation", () => {
    for (const [source, translations] of Object.entries(mentorTranslations)) {
        for (const locale of ["en", "kz"]) {
            assert.ok(translations[locale]?.trim(), `${locale}: ${source}`)
            assert.deepEqual([...source.matchAll(/\{\d+\}/g)].map(v => v[0]).sort(), [...translations[locale].matchAll(/\{\d+\}/g)].map(v => v[0]).sort(), `${locale}: ${source}`)
            if (locale === "en") assert.doesNotMatch(translations[locale], /[А-Яа-яЁё]/, source)
        }
    }
    for (const file of ["mentor-weight-editor.tsx", "mentor-notification-setting.tsx", "mentor-profile-summary.tsx", "mentor-training-ui.tsx", "mentor-training.tsx", "mentor-training-plan.tsx", "mentor-training-session.tsx", "mentor-training-data.ts", "mentor-wellbeing.tsx", "mentor-wellbeing-form.tsx", "mentor-wellbeing-data.ts", "mentor.tsx", "mentor-progress.tsx", "mentor-workouts.tsx", "mentor-photos.tsx", "mentor-data.ts", "companion.tsx", "companion-dialogue.tsx", "companion-timezones.ts", "mentor-onboarding.tsx", "mentor-onboarding-data.ts", "mentor-setup.tsx", "mentor-onboarding-layout.tsx", "mentor-onboarding-optional.tsx", "mentor-nutrition-result.tsx", "mentor-development-notice.tsx", "mentor-reminder-time.tsx", "mentor-custom-answer.tsx", "mentor-home.tsx", "mentor-home-data.ts", "mentor-main.tsx", "mentor-navigation.tsx", "mentor-food.tsx", "mentor-food-data.ts", "mentor-food-suggestions.tsx", "mentor-meal-screens.tsx", "mentor-meal-selector.tsx", "mentor-nutrition-summary.tsx", "mentor-course.tsx", "mentor-course-ui.tsx", "mentor-course-data.ts", "mentor-course-diary.tsx", "mentor-course-appointment.tsx", "mentor-course-intake.tsx", "mentor-course-survey.tsx"]) {
        const filename = path.join(__dirname, "../screens/chat", file)
        const source = ts.createSourceFile(filename, fs.readFileSync(filename, "utf8"), ts.ScriptTarget.Latest, true)
        const visit = node => {
            if (ts.isCallExpression(node) && node.expression.getText(source) === "mt" && ts.isStringLiteral(node.arguments[0])) {
                assert.ok(Object.hasOwn(mentorTranslations, node.arguments[0].text.trim()), `${file}: missing ${node.arguments[0].text}`)
            }
            ts.forEachChild(node, visit)
        }
        visit(source)
    }
})

test("phone time remains the same instant while dates, numbers and validation errors change language", () => {
    const value = "2026-09-29T18:42:00Z", clock = "UTC+05:45|0|2026-09-29"
    try {
        for (const locale of ["ru", "en", "kz"]) {
            language.setTranslationLanguage(locale)
            assert.equal(dates.companionCalendarDay(value, clock), "2026-09-30")
            assert.equal(dates.formatCompanionDate(value, clock), mentorDateTimeLabel(new Date("2026-09-30T00:27:00Z"), "UTC"))
            assert.equal(dates.localEntryTimestamp(dates.localDateTime(value), value), value)
            assert.throws(() => dates.localEntryTimestamp("invalid", value), { message: mentorText("Укажите дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ") })
        }
        assert.equal(mentorLocale("kz"), "kk-KZ")
        assert.equal(mentorDateLabel(new Date(2026, 8, 29), { day: "numeric", month: "long" }, "kz"), "29 қыркүйек")
        assert.equal(mentorDateTimeLabel(new Date("2026-09-30T00:27:00Z"), "UTC", "kz"), "30.09.2026, 00:27:00")
        assert.equal(mentorText("Выполнено {0} из {1}", [2, 5], "en"), "Completed 2 of 5")
        assert.equal(mentorText("Выполнено {0} из {1}", [2, 5], "kz"), "5 тапсырманың 2 орындалды")
    } finally { language.setTranslationLanguage("ru") }
})


test("mentor numbers use decimal points in every language without changing precision or digit grouping", () => {
    try {
        for (const locale of ["ru", "en", "kz"]) {
            language.setTranslationLanguage(locale)
            assert.equal(mentorNumber(191.8), "191.8")
            assert.equal(mentorNumber(78.05, { maximumFractionDigits: 2 }), "78.05")
            assert.equal(mentorNumber(78.5, { minimumFractionDigits: 2 }), "78.50")
            assert.equal(mentorNumber(NaN), "—")
            assert.equal(mentorNumber(1900.5).replace(/[^0-9.]/g, ""), "1900.5")
        }
    } finally { language.setTranslationLanguage("ru") }
})
