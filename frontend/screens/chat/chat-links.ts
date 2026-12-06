export type ChatTextPart = { text: string; href?: string }

const linkPattern = /(?:https?:\/\/|www\.)[^\s<>"'`]+|[\w.+%~-]+@[\p{L}\p{N}.-]+\.[\p{L}]{2,}/giu

/** Keep opening links limited to web, email and the app's product routes. */
export function normalizeChatHref(value: string): string | null {
    const href = value.trim()
    if (!href || /[\u0000-\u0020\u007f]/.test(href)) return null
    if (/^\/products\/\d+(?:[/?#].*)?$/.test(href)) return href
    const normalized = /^www\./i.test(href) ? `https://${href}` : href
    try {
        const url = new URL(normalized)
        if ((url.protocol === "https:" || url.protocol === "http:") && url.hostname) return normalized
        if (url.protocol === "mailto:" && url.pathname.includes("@")) return normalized
    } catch { /* Leave malformed URLs as ordinary text. */ }
    return null
}

function trimLinkPunctuation(value: string) {
    let result = value.replace(/[.,!?;:*]+$/g, "")
    for (const [open, close] of [["(", ")"], ["[", "]"], ["{", "}"]]) {
        while (result.endsWith(close) && result.split(close).length > result.split(open).length) {
            result = result.slice(0, -1).replace(/[.,!?;:*]+$/g, "")
        }
    }
    return result
}

export function splitChatLinks(text: string): ChatTextPart[] {
    const parts: ChatTextPart[] = []
    let cursor = 0
    for (const match of text.matchAll(linkPattern)) {
        const start = match.index
        if (start > 0 && /[\p{L}\p{N}_@]/u.test(text[start - 1])) continue
        const label = trimLinkPunctuation(match[0])
        const candidate = label.includes("://") || /^www\./i.test(label) ? label : `mailto:${label}`
        const href = normalizeChatHref(candidate)
        if (!href) continue
        if (start > cursor) parts.push({ text: text.slice(cursor, start) })
        parts.push({ text: label, href })
        cursor = start + label.length
    }
    if (cursor < text.length) parts.push({ text: text.slice(cursor) })
    return parts
}
