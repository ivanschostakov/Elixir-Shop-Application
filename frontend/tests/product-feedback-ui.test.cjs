const assert = require("node:assert/strict")
const test = require("node:test")
const loadTs = require("./load-ts.cjs")
function fixture(panel) {
    const state = []; let cursor = 0
    const calls = []; let reject = false
    const imageSelections = []
    const jsx = (type, props) => ({ type, props })
    const feedbackStyle = loadTs("screens/product/product-feedback.styles.ts", { "react-native": { StyleSheet: { create: styles => styles, hairlineWidth: 1 } } })
    const { ProductFeedbackPanels } = loadTs("screens/product/product-feedback-panels.tsx", {
        "expo-image-picker": { launchImageLibraryAsync: async () => ({ canceled: false, assets: imageSelections }) },
        react: {
            useState: initial => { const i = cursor++; if (!(i in state)) state[i] = initial; return [state[i], value => { state[i] = typeof value === "function" ? value(state[i]) : value }] },
            useRef: initial => { const i = cursor++; return state[i] ??= { current: initial } },
        },
        "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "Fragment" },
        "react-native": { Keyboard: { dismiss() {} }, ...Object.fromEntries(["ActivityIndicator", "Image", "Pressable", "ScrollView", "Text", "TextInput", "View"].map(x => [x, x])) },
        "react-native-svg": { Path: "Path", Svg: "Svg" },
        "@/hooks/use-theme-styles": { useThemeStyles: create => create({}) },
        "@/providers/theme-provider": { useTheme: () => ({ accentPalette: {}, palette: {} }) },
        "@/screens/product/product-screen.constants": { REVIEW_STAR_PATH: "" },
        "@/screens/product/product-feedback.styles": feedbackStyle,
    })
    const props = {
        activePanel: panel, onChangePanel: value => { props.activePanel = value },
        onSubmitQuestion: async text => { calls.push(text); if (reject) throw Error("Offline") },
        onSubmitReview: async (...args) => { calls.push(args); if (reject) throw Error("Offline") },
        questionError: null, questionLoading: false, questionSubmitting: false, questionTotalCount: 0, questions: [],
        reviewEligibilityLoading: false, reviews: [], reviewsCanSubmit: true, reviewsError: null, reviewsLoading: false, reviewsSubmitting: false,
        reviewRatingAverage: 0, reviewTotalCount: 0, t: value => value,
    }
    function find(tree, predicate) {
        if (!tree || typeof tree !== "object") return []
        if (Array.isArray(tree)) return tree.flatMap(n => find(n, predicate))
        return [...(predicate(tree) ? [tree] : []), ...find(tree.props?.children, predicate)]
    }
    const render = () => { cursor = 0; return ProductFeedbackPanels(props) }
    const buttons = tree => find(tree, n => n.type === "Pressable")
    const action = (tree, label) => buttons(tree).find(n => n.props.accessibilityLabel === label || find(n, x => x.type === "Text" && x.props.children === label).length)
    const part = id => find(render(), node => node.props.testID === id)[0]
    return { render, find, action, calls, props, part, imageSelections, fail: () => { reject = true } }
}
const flush = () => new Promise(resolve => setImmediate(resolve))

test("feedback starts with its list; write opens a form and a failed question keeps its draft", async () => {
    const h = fixture("questions")
    assert.equal(h.find(h.render(), n => n.type === "TextInput").length, 0)
    h.action(h.render(), "product.askQuestion").props.onPress()
    h.find(h.render(), n => n.type === "TextInput")[0].props.onChangeText("Question about this product")
    h.fail()
    h.action(h.render(), "product.questionSubmit").props.onPress()
    await flush()
    assert.deepEqual(h.calls, ["Question about this product"])
    assert.equal(h.find(h.render(), n => n.type === "TextInput")[0].props.value, "Question about this product")
})

test("review keeps rating and anonymity then closes its form after a successful send", async () => {
    const h = fixture("reviews")
    h.action(h.render(), "product.writeReview").props.onPress()
    h.find(h.render(), n => n.type === "TextInput")[0].props.onChangeText("Helpful product")
    h.action(h.render(), "product.reviewHideName").props.onPress()
    h.action(h.render(), "product.reviewSubmit").props.onPress()
    await flush()
    assert.deepEqual(h.calls, [[5, "Helpful product", [], true]])
    assert.equal(h.find(h.render(), n => n.type === "TextInput").length, 0)
    assert.equal(h.find(h.render(), n => n.type === "Text" && n.props.children === "product.reviewModerationNotice").length, 1)
})

test("lists, composers and photo preview share the fixed card and tab sizes", () => {
    const h = fixture("questions")
    const card = () => h.part("product-feedback-card").props.style
    const tabs = () => h.part("product-feedback-tabs").props.style
    const initialCard = card()
    const initialTabs = tabs()
    assert.equal(initialCard.height, 208)
    assert.equal(initialTabs.height, 48)
    assert.equal(h.part("product-feedback-tab-questions").props["aria-selected"], true)
    const baseTabStyle = id => h.part(id).props.style({ pressed: false })[0]
    assert.deepEqual(baseTabStyle("product-feedback-tab-reviews"), baseTabStyle("product-feedback-tab-questions"))

    h.action(h.render(), "product.askQuestion").props.onPress()
    assert.equal(h.find(h.render(), node => node.type === "TextInput").length, 1)
    assert.equal(h.find(h.render(), node => node.type === "ScrollView").length, 0)
    assert.equal(h.action(h.render(), "nav.back").props.style({ pressed: false })[1].position, "absolute")
    assert.deepEqual(card(), initialCard)
    assert.deepEqual(tabs(), initialTabs)
    h.action(h.render(), "nav.back").props.onPress()

    const picture = "https://example.test/review.jpg"
    h.props.reviews = [{ id: 1, author_username: "Ira", value: 5, text: "Great", answer: null, attachments: [{ id: 3, image_url: picture }] }]
    h.part("product-feedback-tab-reviews").props.onPress()
    assert.deepEqual(h.find(h.render(), node => node.type === "Image")[0].props.source, { uri: picture })
    h.action(h.render(), "product.reviewViewPhoto").props.onPress()
    assert.equal(h.find(h.render(), node => node.type === "Image")[0].props.resizeMode, "contain")
    assert.deepEqual(card(), initialCard)
    assert.deepEqual(tabs(), initialTabs)
    h.action(h.render(), "nav.back").props.onPress()
    h.action(h.render(), "product.writeReview").props.onPress()
    assert.deepEqual(card(), initialCard)
    assert.deepEqual(tabs(), initialTabs)
})

test("a review can add four photos, remove one and send the remaining images", async () => {
    const h = fixture("reviews")
    h.imageSelections.push(...Array.from({ length: 5 }, (_, index) => ({ uri: `file:///${index}.jpg`, fileName: `${index}.jpg`, mimeType: "image/jpeg" })))
    h.action(h.render(), "product.writeReview").props.onPress()
    h.action(h.render(), "product.reviewAddPhoto").props.onPress()
    await flush()
    assert.equal(h.find(h.render(), node => node.type === "Image").length, 4)
    assert.equal(h.action(h.render(), "product.reviewAddPhoto").props.disabled, true)
    h.action(h.render(), "product.reviewRemovePhoto 2").props.onPress()
    assert.equal(h.action(h.render(), "product.reviewAddPhoto").props.disabled, false)
    h.action(h.render(), "product.reviewSubmit").props.onPress()
    h.action(h.render(), "product.reviewSubmit").props.onPress()
    await flush()
    assert.equal(h.calls.length, 1)
    assert.deepEqual(h.calls[0][2], [0, 2, 3].map(index => ({ uri: `file:///${index}.jpg`, fileName: `${index}.jpg`, mimeType: "image/jpeg" })))
    assert.equal(h.find(h.render(), node => node.type === "Image").length, 0)
})

test("review photos selected in the browser are sent as multipart files", async () => {
    let request
    const { createProductReview } = loadTs("services/api/products.ts", {
        "@/services/api/constants": { ENDPOINTS: { PRODUCTS: "/products" } },
        "@/services/api/client": { apiPostMultipart: async (url, form) => { request = { url, form } } },
    })
    const image = new File(["photo contents"], "review.jpg", { type: "image/jpeg" })
    await createProductReview(12, { value: 5, attachments: [{ uri: "blob:photo", fileName: image.name, file: image }] })
    assert.equal(request.url, "/products/12/reviews")
    const attachment = request.form.get("attachments")
    assert.equal(attachment.name, "review.jpg")
    assert.equal(attachment.type, "image/jpeg")
    assert.equal(await attachment.text(), "photo contents")
})

test("purchase eligibility remains enforced when the review form is opened", () => {
    const h = fixture("reviews")
    h.props.reviewsCanSubmit = false
    h.action(h.render(), "product.writeReview").props.onPress()
    assert.equal(h.find(h.render(), n => n.type === "TextInput").length, 0)
    assert.equal(h.find(h.render(), n => n.type === "Text" && n.props.children === "product.reviewRequiresPurchase").length, 1)
    assert.equal(h.action(h.render(), "product.reviewSubmit"), undefined)
})
