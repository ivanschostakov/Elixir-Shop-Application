import { StyleSheet } from "react-native"

/** The same message appearance in AI, Mentor, support and Community. */
export const chatMessageStyles = StyleSheet.create({
    bubble: { maxWidth: "83%", borderRadius: 18, paddingHorizontal: 12, paddingTop: 8, paddingBottom: 7 },
    incoming: { alignSelf: "flex-start", backgroundColor: "rgba(255,255,255,0.96)", borderBottomLeftRadius: 8 },
    outgoing: { alignSelf: "flex-end", backgroundColor: "rgba(228,255,203,0.92)", borderBottomLeftRadius: 18, borderBottomRightRadius: 8 },
    text: { color: "#15191E", fontSize: 16, lineHeight: 22 },
    outgoingText: { color: "#17311C" },
    meta: { alignSelf: "flex-end", marginTop: 4, color: "rgba(36,43,47,0.58)", fontSize: 11, lineHeight: 13 },
    outgoingMeta: { color: "rgba(23,49,28,0.58)" },
    link: { color: "#078AFF", textDecorationLine: "underline" },
})
