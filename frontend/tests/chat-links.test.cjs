const assert = require("node:assert/strict")
const test = require("node:test")
const load = require("./load-ts.cjs")

const links = load("screens/chat/chat-links.ts")
const { markdownToHtml } = load("screens/chat/chat-markdown.ts", { "./chat-links": links })

test("plain links keep query strings, balanced parentheses and surrounding punctuation", () => {
    const text = "Смотри (https://example.com/a_(b)?q=one_two&next=3), www.example.com! Mail: help+shop@example.com."
    const parts = links.splitChatLinks(text)
    assert.equal(parts.map(part => part.text).join(""), text)
    assert.deepEqual(parts.filter(part => part.href).map(part => part.href), [
        "https://example.com/a_(b)?q=one_two&next=3",
        "https://www.example.com",
        "mailto:help+shop@example.com",
    ])
});

test("URLs can span lines and include Cyrillic without losing message text", () => {
    const text = "https://пример.рф/товар\nhttps://example.com/path.\nNo links here"
    const parts = links.splitChatLinks(text)
    assert.equal(parts.map(part => part.text).join(""), text)
    assert.equal(parts.filter(part => part.href).length, 2)
    assert.deepEqual(links.splitChatLinks("Just a message"), [{ text: "Just a message" }])
});

test("markdown links and naked URLs are clickable without nesting or corrupting ampersands", () => {
    const html = markdownToHtml("[**Product**](https://example.com/a_b?one=1&two=2)\nhttps://example.com/my_product?one=1&two=2")
    assert.equal((html.match(/<a /g) || []).length, 2)
    assert.ok(html.includes('<a href="https://example.com/a_b?one=1&amp;two=2"><strong>Product</strong></a>'))
    assert.ok(html.includes('href="https://example.com/my_product?one=1&amp;two=2"'))
    assert.ok(!html.includes("&amp;amp;"))
    assert.ok(!html.includes("<em>product"))
});

test("code samples stay literal and unsafe markup does not produce executable links", () => {
    const html = markdownToHtml("`https://example.com/a_b`\n\n```\nhttps://example.com/code\n```\n\n<script>run()</script>\n[bad](javascript:alert)")
    assert.equal((html.match(/<a /g) || []).length, 0)
    assert.ok(html.includes("<code>https://example.com/a_b</code>"))
    assert.ok(html.includes("&lt;script&gt;"))
    for (const href of ["javascript:alert(1)", "data:text/html,hi", "file:///etc/passwd", "https://\nexample.com"]) {
        assert.equal(links.normalizeChatHref(href), null)
    }
    assert.equal(links.normalizeChatHref("/products/42?variant=7"), "/products/42?variant=7")
});

test("a message link opens the URL without triggering the parent bubble's copy or double-tap action", async () => {
    const opened = []
    let stopped = false
    const { ChatMessageText } = load("screens/chat/chat-message-text.tsx", {
        "react-native": { Text: "Text", Linking: { openURL: async href => { opened.push(href) } } },
        "./chat-links": links,
        "./chat-message.styles": { chatMessageStyles: {} },
    })
    const tree = ChatMessageText({ text: "Go to https://example.com", mine: true })
    const link = tree.props.children.find(part => typeof part === "object")
    assert.equal(link.props.accessibilityRole, "link")
    link.props.onPress({ stopPropagation: () => { stopped = true } })
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(stopped, true)
    assert.deepEqual(opened, ["https://example.com"])
});
