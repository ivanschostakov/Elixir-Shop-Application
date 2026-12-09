import { useState } from "react"
import { Pressable, StyleSheet, View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import type { CourseAnswer, CourseAnswers, CourseProgram, CourseRhythm, CourseTopic } from "@/services/api/companion"
import { courseHealthQuestions, courseRhythms, courseTitle, courseTopics, healthQuestions, needsCourseConsultation } from "./mentor-course-data"
import { CourseButton, CourseCard, CourseField, CourseRow, CourseSparkle, CourseText, courseLayout, useCourseColors } from "./mentor-course-ui"
import { MentorQuestionIcon } from "./mentor-question-icon"

export function CourseSurvey({ page, answers, change }: { page: "goal" | "health" | "rhythm"; answers: CourseAnswers; change: (next: CourseAnswers) => void }) {
    const [open, setOpen] = useState<string | null>(null)
    const c = useCourseColors()
    if (page === "goal") return <>
        <CourseText type="title">{mt("Расскажите о своей цели")}</CourseText>
        <CourseField label={mt("Что хотите изменить?")} value={answers.goal} onChangeText={goal => change({ ...answers, goal })} multiline maxLength={500} />
        <CourseField label={mt("Что вам сейчас мешает?")} placeholder={mt("Необязательно")} value={answers.obstacle} onChangeText={obstacle => change({ ...answers, obstacle })} multiline maxLength={500} />
    </>
    if (page === "health") {
        const choices: Record<CourseAnswer, string> = { yes: "Да", no: "Нет", skip: "Пропустить" }
        return <><CourseText type="title">{mt("Что важно учесть?")}</CourseText>
            {healthQuestions.map(([key, label]) => <View key={key} style={[styles.health, { backgroundColor: c.soft }]}>
                <Pressable accessibilityRole="button" accessibilityState={{ expanded: open === key }} onPress={() => setOpen(open === key ? null : key)} style={courseLayout.split}>
                    <View style={courseLayout.flex}><CourseText>{mt(label)}</CourseText></View>
                    <View style={[styles.answer, { backgroundColor: c.pale }]}><CourseText>{mt(choices[answers[key]])}</CourseText><MentorQuestionIcon name="chevronDown" size={17} color={c.accent} /></View>
                </Pressable>
                {open === key && <View style={courseLayout.choiceRow}>{(Object.keys(choices) as CourseAnswer[]).map(value => <CourseButton key={value} type="choice" selected={answers[key] === value}
                    label={mt(choices[value])} onPress={() => { change({ ...answers, [key]: value }); setOpen(null) }} />)}</View>}
            </View>)}
            <CourseText type="muted">{mt("Можно пропустить")}</CourseText></>
    }
    return <><CourseText type="title">{mt("Как вам будет удобно?")}</CourseText>
        <CourseText type="heading">{mt("Когда напомнить?")}</CourseText>
        <View style={courseLayout.choiceRow}>{(Object.keys(courseRhythms) as CourseRhythm[]).map(value => <View key={value} style={courseLayout.flex}>
            <CourseButton type="choice" selected={answers.rhythm === value} label={mt(courseRhythms[value])} onPress={() => change({ ...answers, rhythm: value })} />
        </View>)}</View>
        <CourseText type="heading">{mt("Что отслеживать?")}</CourseText>
        {(Object.keys(courseTopics) as CourseTopic[]).map(topic => <CourseButton key={topic} type="choice" selected={answers.topics.includes(topic)}
            label={mt(courseTopics[topic])} onPress={() => change({ ...answers, topics: answers.topics.includes(topic) ? answers.topics.filter(t => t !== topic) : [...answers.topics, topic] })} />)}
    </>
}

export function CourseProgramDetails({ page, program }: { page: "profile" | "program" | "explain" | "consult" | "questions"; program: CourseProgram }) {
    const c = useCourseColors()
    const { answers } = program
    const topics = (program.simple ? answers.topics.slice(0, 1) : answers.topics).map(topic => mt(courseTopics[topic])).join(" · ")
    const flags = healthQuestions.filter(([key]) => answers[key] === "skip").length
    if (page === "profile") return <><CourseText type="title">{mt("Ваша анкета")}</CourseText><CourseText type="muted">{mt("Так наставник понял ваши ответы")}</CourseText>
        <CourseCard><View style={courseLayout.group}><CourseText type="muted">{mt("Цель")}</CourseText><CourseText type="heading">{program.title}</CourseText>
            {!!answers.obstacle && <CourseText type="muted">{answers.obstacle}</CourseText>}</View>
            <CourseRow icon="maintain" label={mt("Здоровье")} value={mt(needsCourseConsultation(answers) ? "Есть что обсудить с врачом" : flags ? "Есть пропущенные ответы" : "Ответы заполнены")} />
            <CourseRow icon="weekly" label={mt("Ритм")} value={mt(courseRhythms[answers.rhythm]) + " · " + topics} /></CourseCard>
    </>
    if (page === "consult") return <><CourseText type="title">{mt("Обсудите курс с врачом")}</CourseText>
        <CourseCard tone="warning"><CourseText>{mt(answers.pregnancy === "yes" ? "Вы отметили беременность или её планирование." : answers.breastfeeding === "yes" ? "Вы отметили грудное вскармливание." : "Вы указали ограничения от врача.")}</CourseText></CourseCard>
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
            {page === "explain" ? <><CourseRow label={mt("Цель")} value={program.title} /><CourseRow label={mt("Ритм")} value={mt(courseRhythms[answers.rhythm])} /></>
                : <CourseRow label={mt("Первый шаг")} value={mt("Отметить в дневнике")} />}
        </CourseCard>
        <CourseCard><CourseText type="heading">{mt(program.started_on ? (program.reminder_time ? "Наставник напомнит" : "Без напоминаний") : (answers.rhythm === "none" ? "Без напоминаний" : "Наставник напомнит"))}</CourseText>
            <CourseText type="muted">{mt("История отметок будет доступна в курсе.")}</CourseText></CourseCard>
    </>
}

const styles = StyleSheet.create({
    health: { borderRadius: 14, padding: 11, gap: 8 },
    answer: { borderRadius: 10, paddingHorizontal: 9, minHeight: 40, gap: 4, flexDirection: "row", alignItems: "center" },
})
