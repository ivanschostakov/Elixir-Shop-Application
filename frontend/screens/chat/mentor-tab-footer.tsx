import { createContext, useContext, useLayoutEffect, useSyncExternalStore, type ReactNode } from "react"

export function createMentorFooterSlot() {
    let action: ReactNode = null
    const listeners = new Set<() => void>()
    return {
        getAction: () => action,
        subscribe(listener: () => void) {
            listeners.add(listener)
            return () => { listeners.delete(listener) }
        },
        publish(next: ReactNode) {
            if (Object.is(action, next)) return
            action = next
            listeners.forEach(listener => listener())
        },
    }
}

type FooterSlot = ReturnType<typeof createMentorFooterSlot>
export const MentorFooterSlotContext = createContext<FooterSlot | null>(null)

export function useMentorFooterSlot() {
    return useContext(MentorFooterSlotContext) !== null
}

export function MentorFooterAction({ children }: { children: ReactNode }) {
    const slot = useContext(MentorFooterSlotContext)
    useLayoutEffect(() => { slot?.publish(children) }, [slot, children])
    useLayoutEffect(() => () => slot?.publish(null), [slot])
    return slot ? null : children
}

export function MentorFooterOutlet({ slot, render }: { slot: FooterSlot; render: (action: ReactNode) => ReactNode }) {
    const action = useSyncExternalStore(slot.subscribe, slot.getAction, slot.getAction)
    return render(action)
}
