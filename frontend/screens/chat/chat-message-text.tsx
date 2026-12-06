import { Linking, Text, type TextProps } from "react-native"

import { splitChatLinks } from "./chat-links"
import { chatMessageStyles } from "./chat-message.styles"

export function ChatMessageText({ text, mine = false, style, ...props }: TextProps & { text: string; mine?: boolean }) {
    return <Text {...props} style={[chatMessageStyles.text, mine && chatMessageStyles.outgoingText, style]}>
        {splitChatLinks(text).map((part, index) => part.href
            ? <Text key={index} accessibilityRole="link" style={chatMessageStyles.link} onPress={event => {
                event.stopPropagation()
                void Linking.openURL(part.href!).catch(() => undefined)
            }}>{part.text}</Text>
            : part.text)}
    </Text>
}
