import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react"
import { InteractionManager, Keyboard, Pressable, ScrollView, StyleSheet, Text, View } from "react-native"
import { GestureHandlerRootView, type GestureType } from "react-native-gesture-handler"
import { useSafeAreaInsets } from "react-native-safe-area-context"
import { AppFormLayout } from "@/components/platform/app-form-layout"
import { mentorText as mt } from "@/i18n/mentor-translations"
import { useLanguage } from "@/providers/language-provider"
import { CompanionPanel, type useCompanion } from "@/screens/chat/companion"
import { MentorHomeHeader, MentorHomeScreen, mentorHomeStyles } from "@/screens/chat/mentor-home"
import { getNavigationFooterHeight } from "@/components/footer/sticky-footer.styles"
import { mentorHomeData } from "@/screens/chat/mentor-home-data"
import { MentorBottomNavigation, MentorTabPages, mentorTabs, type MentorPage, type MentorTab } from "@/screens/chat/mentor-navigation"
import { MentorQuestionIcon, type MentorQuestionIconName } from "@/screens/chat/mentor-question-icon"
import { useMentorPalette } from "@/screens/chat/mentor-ui"
import type { MentorQuestion } from "@/hooks/chat/use-mentor-question"
import { MentorTrainingScreen } from "@/screens/chat/mentor-training"
import { MentorWellbeingScreen } from "@/screens/chat/mentor-wellbeing"
import { MentorGoalCelebration } from "@/screens/chat/mentor-goal-celebration"
import { MentorCourseScreen, type CourseResume } from "@/screens/chat/mentor-course"

type Controller = ReturnType<typeof useCompanion>
export type MentorChatRenderer = (props: { active: boolean; onBack: () => void; question?: MentorQuestion | null; onQuestionHandled?: (id: string) => void }) => ReactNode
const unchanged = async () => {}

export function MentorMainScreen({ controller: c, onClose, renderChat, onContinue, visible = true, initialTab = "nutrition", courseBack, onProduct, courseResume }: {
    controller: Controller; onClose: () => void; renderChat: MentorChatRenderer; onContinue: () => void; visible?: boolean; initialTab?: MentorTab;
    courseBack?: RefObject<(() => void) | null>; onProduct?: (id: number, resume: CourseResume) => void; courseResume?: CourseResume | null
}) {
    useLanguage()
    const colors = useMentorPalette()
    const { top, bottom } = useSafeAreaInsets()
    const [measuredFooterHeight, setMeasuredFooterHeight] = useState(0)
    const footerHeight = measuredFooterHeight || getNavigationFooterHeight(bottom)
    const trainingDaySwipe = useRef<GestureType | undefined>(undefined)
    const [navigation, setNavigation] = useState({ tab: initialTab, settingsOpen: false, direction: 1, revision: 0 })
    const { tab, settingsOpen, direction, revision } = navigation
    const route = useRef(navigation); route.current = navigation
    const chatReturn = useRef<MentorTab>("nutrition")
    const [chatInteractive, setChatInteractive] = useState(initialTab === "chat")
    const [chatVisited, setChatVisited] = useState(initialTab === "chat")
    const [entrance, setEntrance] = useState(0)
    const callbacks = useRef(c); callbacks.current = c
    useLayoutEffect(() => {
        if (!visible) return
        setNavigation({ tab: initialTab, settingsOpen: false, direction: 1, revision: 0 }); setChatInteractive(initialTab === "chat")
        chatReturn.current = "nutrition"
        if (initialTab === "chat") setChatVisited(true)
        setEntrance(value => value + 1); void callbacks.current.refresh()
    }, [visible, initialTab])
    useEffect(() => {
        if (!visible || chatVisited) return
        let idle: ReturnType<typeof InteractionManager.runAfterInteractions> | undefined
        // Prepare the retained composer after the modal's entrance, with no API request.
        const timer = setTimeout(() => { idle = InteractionManager.runAfterInteractions(() => setChatVisited(true)) }, 350)
        return () => { clearTimeout(timer); idle?.cancel() }
    }, [visible, chatVisited])
    const select = useCallback((next: MentorTab) => {
        const current = route.current
        if (current.tab === next && !current.settingsOpen) return
        Keyboard.dismiss(); callbacks.current.setEditor(null); setChatInteractive(false)
        if (next === "chat") setChatVisited(true)
        const destination = { tab: next, settingsOpen: false, direction: mentorTabs.indexOf(next) > (current.settingsOpen ? mentorTabs.length : mentorTabs.indexOf(current.tab)) ? 1 : -1, revision: current.revision + 1 }
        route.current = destination; setNavigation(destination)
    }, [])
    const backToMenu = useCallback(() => {
        const pending = callbacks.current.mentorQuestion
        if (pending) callbacks.current.questionHandled(pending.id)
        const destination = chatReturn.current
        chatReturn.current = "nutrition"
        select(destination)
    }, [select])
    useEffect(() => { if (visible && c.mentorQuestion) select("chat") }, [visible, c.mentorQuestion, select])
    const openSettings = () => { Keyboard.dismiss(); setNavigation(current => ({ ...current, settingsOpen: true, direction: 1, revision: current.revision + 1 })) }
    const closeSettings = () => setNavigation(current => ({ ...current, settingsOpen: false, direction: -1, revision: current.revision + 1 }))
    const settled = useCallback((page: MentorPage) => { if (page === (route.current.settingsOpen ? "settings" : route.current.tab)) setChatInteractive(page === "chat") }, [])
    const home = mentorHomeData(c.state, c.clock)
    const [, updateBadgeClock] = useState(0)
    const delay = home.mealDueAt - Date.parse(home.instant)
    useEffect(() => {
        if (!visible || !(delay > 0)) return
        const timer = setTimeout(() => updateBadgeClock(value => value + 1), delay)
        return () => clearTimeout(timer)
    }, [visible, delay])
    const today = c.state?.mentor?.today
    const settings: { label: string; icon: MentorQuestionIconName; action: () => void }[] = [
        { label: mt("Уведомления"), icon: "bell", action: () => c.setEditor({ page: "settings" }) },
        { label: mt("Настроить питание"), icon: "food", action: () => c.setEditor({ page: "nutrition" }) },
        { label: mt("Мой профиль"), icon: "profile", action: () => c.setEditor({ page: "profile" }) },
    ]
    const render = (page: MentorPage) => {
        if (page === "nutrition") return <View style={[styles.fill, { paddingTop: top, paddingBottom: footerHeight }]}><MentorHomeScreen state={c.state} clock={c.clock} animationKey={entrance} error={c.error} busy={c.busy} onRefresh={() => void c.refresh()} onClose={onClose}
            onSettings={openSettings} onAddFood={mealType => c.setEditor({ page: "meal", mealType })} onMealGroup={(mealType, mealKey) => c.setEditor({ page: "meal_group", mealType, mealKey })} onWater={() => c.setEditor({ page: "water" })} onFoodHelp={helpMode => c.setEditor({ page: "food_help", helpMode })} onNutrition={() => c.setEditor({ page: "nutrition" })}
            onMeal={entry => c.setEditor({ page: "meal", entry })} onJournal={() => c.setEditor({ page: "journal", entryKind: "meal" })} /></View>
        if (page === "chat") return chatVisited ? <View style={styles.fill}>{renderChat({ active: visible && tab === "chat" && chatInteractive && !settingsOpen, onBack: backToMenu, question: c.mentorQuestion, onQuestionHandled: c.questionHandled })}</View> : null
        if (page === "workouts") return <View style={[styles.fill, { paddingTop: top, paddingBottom: footerHeight }]}><MentorTrainingScreen controller={c} active={visible && tab === "workouts" && !settingsOpen} onClose={onClose} onSettings={openSettings} daySwipeRef={trainingDaySwipe} /></View>
        if (page === "wellbeing") return <View style={[styles.fill, { paddingTop: top, paddingBottom: footerHeight }]}><MentorWellbeingScreen controller={c} active={visible && tab === "wellbeing" && !settingsOpen} onClose={onClose} onSettings={openSettings} /></View>
        if (page === "course") return <View style={[styles.fill, { paddingTop: top, paddingBottom: footerHeight }]}><MentorCourseScreen controller={c} active={visible && tab === "course" && !settingsOpen} onClose={onClose} backRequest={courseBack} onProduct={onProduct} resume={courseResume}
            onChat={(text, course) => { chatReturn.current = "course"; select("chat"); if (text) c.askMentor(text, course) }} /></View>
        if (page === "settings") return <View style={[styles.fill, { paddingTop: top, paddingBottom: footerHeight }]}>
            <MentorHomeHeader title={mt("Настройки")} onBack={closeSettings} />
            <ScrollView contentContainerStyle={mentorHomeStyles.body}>
                <View style={[styles.settingGroup, { borderColor: colors.border }]}>
                    {settings.map((item, index) => <Pressable key={item.label} accessibilityRole="button" accessibilityLabel={item.label} onPress={item.action}
                        style={({ pressed }) => [styles.setting, { borderTopWidth: index ? StyleSheet.hairlineWidth : 0, borderColor: colors.border, opacity: pressed ? 0.65 : 1 }]}>
                        <View style={[styles.settingIcon, { backgroundColor: colors.input }]}><MentorQuestionIcon name={item.icon} size={22} color={colors.green} /></View>
                        <Text style={[styles.settingText, { color: colors.text }]}>{item.label}</Text>
                        <MentorQuestionIcon name="chevronRight" size={18} color={colors.muted} />
                    </Pressable>)}
                </View>
            </ScrollView>
        </View>
        return null
    }
    return <GestureHandlerRootView style={[styles.fill, { backgroundColor: colors.surface }]}>
        <AppFormLayout style={styles.fill} enabled={tab === "course" && !settingsOpen} androidBehavior={null}>
            <MentorTabPages active={settingsOpen ? "settings" : tab} direction={direction} transitionKey={revision} render={render} onSelect={select} onSettled={settled}
                footerHeight={footerHeight} footerVisible={tab !== "chat" || settingsOpen} onFooterLayout={event => setMeasuredFooterHeight(event.nativeEvent.layout.height)}
                footer={action => <MentorBottomNavigation badges={home.badges} active={tab} onSelect={select} action={action} />}
                waitFor={tab === "workouts" && !settingsOpen ? trainingDaySwipe : undefined} />
        </AppFormLayout>
        <CompanionPanel controller={c} onChanged={unchanged} onContinue={home.optionalIncomplete ? onContinue : undefined} workspaceVisible navigationVisible={false} />
        {visible && c.state?.profile?.enabled && today && today.date === home.date &&
            <MentorGoalCelebration key={`${c.state.profile.id}:${today.date}`} today={today} visible={tab === "nutrition" && !settingsOpen && !c.editor} top={top} />}
    </GestureHandlerRootView>
}

const styles = StyleSheet.create({ fill: { flex: 1, minHeight: 0 }, settingGroup: { borderWidth: 1, borderRadius: 18, paddingHorizontal: 14 }, settingIcon: { width: 36, height: 36, borderRadius: 12, alignItems: "center", justifyContent: "center" }, setting: { minHeight: 64, flexDirection: "row", gap: 14, alignItems: "center", paddingVertical: 12 }, settingText: { fontWeight: "600", flex: 1, fontSize: 17, lineHeight: 24 } })
