import { View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import type { CourseAnswers, CourseProgram, ProfileData } from "@/services/api/companion"
import { courseAnswersForSex, courseHealthQuestions, courseTitle, courseTopics, hasCourseHealthAnswers, needsCourseConsultation, visibleCourseHealthQuestions, type CourseProfileDraft, type missingCourseProfile } from "./mentor-course-data"
import { CourseButton, CourseCard, CourseField, CourseRow, CourseSparkle, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"

const profileNumbers = [
    ["age", "Сколько вам лет?", "18–120", "numeric", 3],
    ["height_cm", "Рост, см", "50–260", "decimal", 6],
    ["weight_kg", "Текущий вес, кг", "До 500", "decimal", 6],
] as const
const activityOptions = [
    ["low", "Большую часть дня сижу"],
    ["light", "Хожу пешком или иногда тренируюсь"],
    ["moderate", "Много двигаюсь или тренируюсь несколько раз в неделю"],
    ["high", "Интенсивно двигаюсь почти каждый день"],
] as const
const sexOptions = [["female", "Женский"], ["male", "Мужской"]] as const

export function CourseSurvey({ page, answers, sex, change, missing, draft, changeDraft, restrictions, changeRestrictions, busy }: {
    page: "goal" | "health"; answers: CourseAnswers; sex: ProfileData["sex"]; change: (next: CourseAnswers) => void
    missing: ReturnType<typeof missingCourseProfile>; draft: CourseProfileDraft; changeDraft: (next: CourseProfileDraft) => void
    restrictions: string; changeRestrictions: (text: string) => void; busy: boolean
}) {
    const numberField = ([key, label, placeholder, inputMode, maxLength]: typeof profileNumbers[number]) => missing[key] && <CourseField key={key} label={mt(label)}
        placeholder={mt(placeholder)} inputMode={inputMode} maxLength={maxLength} value={draft[key]} editable={!busy}
        onChangeText={value => changeDraft({ ...draft, [key]: value })} />
    if (page === "goal") return <>
        <CourseText type="title">{mt("Ваши планы и цели")}</CourseText>
        <CourseField label={mt("Расскажите о ваших планах и целях")} placeholder={mt("Чего хотите достичь с помощью пептидов?")} value={answers.goal}
            onChangeText={goal => change({ ...answers, goal })} multiline editable={!busy} maxLength={500} />
        <CourseField label={mt("Что ещё важно учесть?")} placeholder={mt("Например: хочу начать постепенно")} value={answers.obstacle}
            onChangeText={obstacle => change({ ...answers, obstacle })} multiline editable={!busy} maxLength={500} />
        {Object.values(missing).some(Boolean) && <CourseText type="heading">{mt("Немного о вас")}</CourseText>}
        {missing.sex && <View style={courseLayout.group}>
            <CourseText>{mt("Ваш пол")}</CourseText>
            <View style={courseLayout.inline}>{sexOptions.map(([value, label]) =>
                <View key={value} style={courseLayout.flex}><CourseButton type="choice" label={mt(label)} disabled={busy}
                    selected={draft.sex === value} onPress={() => changeDraft({ ...draft, sex: value })} /></View>
            )}</View>
        </View>}
        {numberField(profileNumbers[0])}
        {(missing.height_cm || missing.weight_kg) && <View style={courseLayout.inline}>
            {profileNumbers.slice(1).map(item => missing[item[0]] && <View key={item[0]} style={courseLayout.flex}>{numberField(item)}</View>)}
        </View>}
        {missing.activity && <View style={courseLayout.group}>
            <CourseText>{mt("Обычная активность")}</CourseText>
            {activityOptions.map(([value, label]) => <CourseButton key={value} type="choice" label={mt(label)} disabled={busy}
                selected={draft.activity === value} onPress={() => changeDraft({ ...draft, activity: value })} />)}
        </View>}
    </>
    return <><CourseText type="title">{mt("Что важно учесть?")}</CourseText>
        {visibleCourseHealthQuestions(sex).map(([key, label]) => <View key={key} style={courseLayout.group}>
            <CourseText>{mt(label)}</CourseText>
            <View style={courseLayout.inline}>
                {([["no", "Нет"], ["yes", "Да"]] as const).map(([value, choice]) => <View key={value} style={courseLayout.flex}>
                    <CourseButton type="choice" selected={answers[key] === value} label={mt(choice)} disabled={busy}
                        accessibilityLabel={mt(label) + " " + mt(choice)} onPress={() => change({ ...answers, [key]: value })} />
                </View>)}
            </View>
            {key === "restrictions" && answers.restrictions === "yes" && <>
                <CourseField label={mt("Какие ограничения назвал врач?")} placeholder={mt("Напишите, что врач просил исключить или ограничить")}
                    value={restrictions} onChangeText={changeRestrictions} multiline editable={!busy} maxLength={1500}
                    autoCorrect={false} autoComplete="off" spellCheck={false} textContentType="none" />
                <CourseText type="muted">{mt("Обязательное поле")}</CourseText>
            </>}
        </View>)}
    </>
}

export function CourseProgramDetails({ page, program, sex }: {
    page: "profile" | "program" | "explain" | "consult" | "questions"; program: CourseProgram; sex: ProfileData["sex"]
}) {
    const c = useCourseColors()
    const answers = courseAnswersForSex(program.answers, sex)
    const topics = (program.simple ? answers.topics.slice(0, 1) : answers.topics).map(topic => mt(courseTopics[topic])).join(" · ")
    if (page === "profile") return <><CourseText type="title">{mt("Ваша анкета")}</CourseText>
        <CourseCard><View style={courseLayout.group}><CourseText type="muted">{mt("Цель")}</CourseText><CourseText type="heading">{answers.goal}</CourseText>
            {!!answers.obstacle && <CourseText type="muted">{answers.obstacle}</CourseText>}</View>
            <CourseRow icon="maintain" label={mt("Здоровье")} value={mt(needsCourseConsultation(answers) ? "Есть что обсудить с врачом" : hasCourseHealthAnswers(answers, sex) ? "Ответы заполнены" : "Есть пропущенные ответы")} />
        </CourseCard>
        {program.review_focus && <><CourseText type="heading">{mt("С чего начать")}</CourseText>
            <CourseText>{mt(program.review_focus === "doctor" ? "Подготовить вопросы к врачу" : program.review_focus === "wellbeing" ? "Отмечать самочувствие" : "Уточнить свою цель")}</CourseText></>}
    </>
    if (page === "consult") return <><CourseText type="title">{mt("Обсудите курс с врачом")}</CourseText>
        <CourseCard tone="warning"><CourseText>{mt(answers.pregnancy === "yes" ? "Вы отметили беременность или её планирование."
            : answers.breastfeeding === "yes" ? "Вы отметили грудное вскармливание."
            : answers.restrictions === "yes" ? "Вы указали ограничения от врача." : "Обсудите с врачом, подходит ли вам курс.")}</CourseText></CourseCard>
        <CourseCard><CourseText type="heading">{mt("Вопросы к врачу")}</CourseText><CourseText type="muted">{mt("По вашим ответам")}</CourseText></CourseCard>
    </>
    if (page === "questions") return <><CourseText type="title">{mt("Вопросы к врачу")}</CourseText>
        <CourseText type="muted">{mt("Можно дополнить перед приёмом")}</CourseText>
        {courseHealthQuestions(answers).map(label => <CourseRow key={label} label={label} />)}
    </>
    return <>
        {page === "explain" && <CourseText type="title">{mt("Почему этот шаг?")}</CourseText>}
        <View style={courseLayout.inline}><CourseSparkle color={c.accent} /><View style={courseLayout.flex}><CourseCard>
            <CourseText>{page === "program" ? mt("Ваша цель — {0}.", [program.title]) : mt("Одна короткая отметка в удобное время.")}</CourseText>
        </CourseCard></View></View>
        <CourseCard tone="outline"><CourseText type="heading">{courseTitle(answers.rhythm)}</CourseText>
            <CourseText type="muted">{topics + " · " + mt("1 минута")}</CourseText>
            {page === "explain" ? <CourseRow label={mt("Цель")} value={program.title} />
                : <CourseRow label={mt("Первый шаг")} value={mt("Отметить в дневнике")} />}
        </CourseCard>
        <CourseCard><CourseText type="heading">{mt(program.started_on ? (program.reminder_time ? "Наставник напомнит" : "Без напоминаний") : (answers.rhythm === "none" ? "Без напоминаний" : "Наставник напомнит"))}</CourseText>
            <CourseText type="muted">{mt("История отметок будет доступна в курсе.")}</CourseText></CourseCard>
    </>
}
