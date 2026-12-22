import { useLayoutEffect, useMemo, useRef, type ReactNode, type RefObject } from "react"
import { Animated, Easing, Pressable, StyleSheet, Text, View } from "react-native"
import { Gesture, GestureDetector, type GestureType } from "react-native-gesture-handler"
import { mentorDateLabel, mentorNumber, mentorText as mt } from "@/i18n/mentor-translations"
import { useChatReducedMotion } from "@/screens/chat/chat-mode-transition"
import { trainingDayNames, trainingWeekdays } from "@/screens/chat/mentor-training-data"
import { TrainingIcon, trainingStyles } from "@/screens/chat/mentor-training-ui"
import { useMentorPalette } from "@/screens/chat/mentor-ui"

type CalendarDay = { date?: string; today?: boolean; planned: boolean; completed?: boolean }

export function TrainingWeekStrip({ days, selected, onSelect, disabled }: {
    days: CalendarDay[]; selected: number; onSelect: (index: number) => void; disabled?: boolean
}) {
    const colors = useMentorPalette()
    return <View style={styles.week}>
        {days.map(({ date, today, planned, completed }, index) => {
            const active = index === selected
            const foreground = active ? colors.surface : colors.text
            const marker = active ? colors.surface : colors.green
            const label = date ? mentorDateLabel(new Date(`${date}T12:00:00Z`), { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" }) : mt(trainingDayNames[index])
            const status = completed ? mt("Тренировка завершена") : planned ? mt("Тренировка запланирована") : mt("День отдыха")
            return <Pressable key={date ?? trainingWeekdays[index]} accessibilityRole="button" accessibilityLabel={`${label}, ${status}`} accessibilityState={{ selected: active, disabled: !!disabled }}
                disabled={disabled} onPress={() => onSelect(index)} style={({ pressed }) => [styles.day, {
                    backgroundColor: active ? colors.green : planned || completed ? colors.input : colors.surface,
                    borderColor: active || today ? colors.green : colors.border,
                    opacity: pressed ? 0.75 : 1,
                }]}>
                <Text style={[date ? styles.weekday : styles.dayNumber, { color: foreground }]}>{mt(trainingWeekdays[index])}</Text>
                {date ? <Text style={[styles.dayNumber, { color: foreground }]}>{mentorNumber(Number(date.slice(-2)))}</Text> : null}
                <View style={styles.mark}>
                    {completed ? <TrainingIcon name="check" size={12} color={marker} /> : planned ? <View style={[styles.dot, { backgroundColor: marker }]} /> : null}
                </View>
            </Pressable>
        })}
    </View>
}

export function TrainingDayPager({ page, onSwipe, disabled, gestureRef, header, children }: {
    page: number; onSwipe: (direction: number) => void; disabled?: boolean; gestureRef?: RefObject<GestureType | undefined>; header: ReactNode; children: ReactNode
}) {
    const reducedMotion = useChatReducedMotion()
    const previousPage = useRef(page)
    const offset = useRef(new Animated.Value(0)).current
    useLayoutEffect(() => {
        const direction = Math.sign(page - previousPage.current)
        previousPage.current = page
        if (reducedMotion || !direction) { offset.setValue(0); return }
        offset.setValue(36 * direction)
        const animation = Animated.timing(offset, { toValue: 0, duration: 230, easing: Easing.out(Easing.cubic), useNativeDriver: true })
        animation.start()
        return () => animation.stop()
    }, [offset, page, reducedMotion])

    const swipeDay = useRef(onSwipe)
    useLayoutEffect(() => { swipeDay.current = onSwipe }, [onSwipe])
    const swipe = useMemo(() => {
        const gesture = Gesture.Pan().enabled(!disabled).activeOffsetX([-18, 18]).failOffsetY([-16, 16]).maxPointers(1).runOnJS(true)
            .onEnd(({ translationX, velocityX }, success) => {
                if (!success) return
                const swipeDirection = Math.abs(translationX) >= 44 ? translationX : Math.abs(velocityX) >= 500 ? velocityX : 0
                if (swipeDirection) swipeDay.current(swipeDirection < 0 ? 1 : -1)
            })
        return gestureRef ? gesture.withRef(gestureRef) : gesture
    }, [disabled, gestureRef])

    return <GestureDetector gesture={swipe} touchAction="pan-y"><View style={[trainingStyles.fill, styles.viewport]}>
        {header}
        <Animated.View style={[trainingStyles.fill, { transform: [{ translateX: offset }] }]} key={page}>{children}</Animated.View>
    </View></GestureDetector>
}

const styles = StyleSheet.create({
    viewport: { overflow: "hidden" },
    week: { flexDirection: "row", gap: 4 },
    day: { flex: 1, minWidth: 0, alignItems: "center", justifyContent: "center", borderWidth: 1, borderRadius: 12, paddingVertical: 6, gap: 2, minHeight: 48 },
    weekday: { fontSize: 12, lineHeight: 16, fontWeight: "600" },
    dayNumber: { fontSize: 16, lineHeight: 22, fontWeight: "700" },
    mark: { height: 12, alignItems: "center", justifyContent: "center" },
    dot: { width: 6, height: 6, borderRadius: 3 },
})
