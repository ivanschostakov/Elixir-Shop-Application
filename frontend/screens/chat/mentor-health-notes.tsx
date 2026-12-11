import { useEffect, useState } from "react"
import { ActivityIndicator, Alert, StyleSheet, TextInput, View } from "react-native"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { getCompanionHealthNotes, type CompanionAction, type CourseHealthNotes } from "@/services/api/companion"
import { CourseField, CourseText } from "./mentor-course-ui"
import { MentorButton, MentorText, mentorStyles, useMentorPalette } from "./mentor-ui"

const commonFields = [
    ["allergies", "Аллергии и реакции на лекарства", 1500, "На что была реакция и как она проявилась"],
    ["medicines", "Лекарства, которые принимаете", 1500, "Названия препаратов, которые принимаете сейчас"],
    ["conditions", "Диагнозы", 1500, "Какие диагнозы вам поставил врач"],
] as const
const profileFields = [
    ["doctor_restrictions", "Ограничения врача", 1500, "Напишите, что врач просил исключить или ограничить"],
    ...commonFields,
    ["lab_results", "Результаты анализов", 6000, "Дата, название анализа и результат"],
    ["medical_history", "История здоровья", 6000, "Важные события и даты"],
] as const
type Snapshot = Awaited<ReturnType<typeof getCompanionHealthNotes>>

function useHealthNotes() {
    const [original, setOriginal] = useState<Snapshot | null>(null)
    const [draft, setDraft] = useState<Snapshot["notes"] | null>(null)
    const [error, setError] = useState(false)
    const [retry, setRetry] = useState(0)
    useEffect(() => {
        let current = true
        setError(false)
        void getCompanionHealthNotes("profile").then(value => {
            if (current) { setOriginal(value); setDraft(value.notes) }
        }).catch(() => { if (current) setError(true) })
        return () => { current = false }
    }, [retry])
    const changes = Object.fromEntries(profileFields.flatMap(([key]) => {
        const value = draft?.[key]?.trim() ?? ""
        return value !== (original?.notes[key] ?? "") ? [[key, value]] : []
    }))
    return { original, draft, setDraft, error, retry: () => setRetry(value => value + 1), changes }
}

function confirmHealthStorage(yes: () => void) {
    Alert.alert(mt("Сохранить медицинские записи?"),
        mt("Записи сохранятся в профиле. При сохранении анкеты Наставника её медицинские ответы передаются ИИ для обработки."), [
            { text: mt("Отмена"), style: "cancel" },
            { text: mt("Согласен и сохраняю"), onPress: yes },
        ], { cancelable: true })
}

export function CourseMedicalStep({ busy, draft, onChange }: {
    busy: boolean; draft: Partial<CourseHealthNotes>; onChange: (notes: Partial<CourseHealthNotes>) => void
}) {
    return <>
        <CourseText type="title">{mt("Медицинские сведения")}</CourseText>
        <CourseText type="muted">{mt("Эти сведения помогут подобрать подходящее сопровождение с учётом вашего здоровья и ограничений врача.")}</CourseText>
        {commonFields.map(([key, label, limit, placeholder]) => <CourseField key={key} label={mt(label)} placeholder={mt(placeholder)}
            value={draft[key] ?? ""} onChangeText={text => onChange({ ...draft, [key]: text })} multiline editable={!busy} maxLength={limit}
            autoCorrect={false} spellCheck={false} autoComplete="off" textContentType="none" />)}
    </>
}

export function MentorHealthNotes({ busy, onSave }: { busy: boolean; onSave: (action: CompanionAction) => void }) {
    const colors = useMentorPalette()
    const { original, draft, setDraft, error, retry, changes } = useHealthNotes()
    if (error) return <><MentorText>{mt("Не удалось открыть медицинские записи")}</MentorText>
        <MentorButton label={mt("Повторить")} onPress={retry} /></>
    if (!original || !draft) return <ActivityIndicator color={colors.green} />
    const hasSavedNotes = Object.values(original.notes).some(Boolean)
    const save = () => confirmHealthStorage(() => onSave({ kind: "health_notes", health_notes: changes, health_notes_consent: "health-notes-v1",
        resource_id: original.profile_id, expected_version: original.version }))
    return <View style={styles.form}>
        <MentorText>{mt("Личные заметки для разговора с врачом.")}</MentorText>
        {profileFields.map(([key, label, limit, placeholder]) => <View key={key} style={styles.field}>
            <MentorText muted>{mt(label)}</MentorText>
            <TextInput accessibilityLabel={mt(label)} placeholder={mt(placeholder)} placeholderTextColor={colors.muted}
                value={draft[key] ?? ""} onChangeText={text => setDraft({ ...draft, [key]: text })} multiline editable={!busy} maxLength={limit}
                autoCorrect={false} spellCheck={false} autoComplete="off" textContentType="none"
                style={[mentorStyles.input, styles.textArea, { color: colors.text, backgroundColor: colors.input, borderColor: colors.border }]} />
        </View>)}
        <MentorButton label={mt("Сохранить")} primary disabled={busy || !Object.keys(changes).length} onPress={save} />
        {hasSavedNotes && <MentorButton label={mt("Удалить медицинские записи")} disabled={busy} onPress={() =>
                Alert.alert(mt("Удалить медицинские записи?"), mt("Это не удалит анкету, план курса или записи самочувствия."), [
                    { text: mt("Отмена"), style: "cancel" },
                    { text: mt("Удалить"), style: "destructive", onPress: () => onSave({ kind: "health_notes", health_notes: null, resource_id: original.profile_id, expected_version: original.version }) },
                ], { cancelable: true })} />}
    </View>
}

const styles = StyleSheet.create({
    form: { gap: 16 },
    field: { gap: 6 },
    textArea: { minHeight: 78, textAlignVertical: "top", borderRadius: 8 },
})
