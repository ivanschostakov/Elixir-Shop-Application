const { test } = require("node:test")
const assert = require("node:assert/strict")
const loadTs = require("./load-ts.cjs")

const html = loadTs("components/content/html-content.utils.ts", {
    "@/components/content/html-content.const": { HTML_TAG_PATTERN: /<\/?[a-z][\s\S]*>/i },
})
const { getPlainTextContent, getVariantMilligrams, getVariantPriceDisplay } = loadTs("components/content/product-content.ts", {
    "@/components/content/html-content.utils": html,
})
const { formatAppliedDiscount } = loadTs("utils/discount-display.ts")

test("FAQ script artifacts are removed from rich text and product subtitles", () => {
    const faq = "(function () { var items = document.querySelectorAll('details'); items.forEach(function (item) { item.open = true; }); })();"
    const value = `<h3>FAQ</h3>${faq}&lt;script&gt;broken&lt;/script&gt;<p>Visible text</p>`
    assert.equal(html.normalizeHtml(value), "<div><h3>FAQ</h3><p>Visible text</p></div>")
    assert.equal(getPlainTextContent(value), "FAQ Visible text")
    assert.equal(html.hasRenderableHtmlContent(faq), false)
})

test("price per milligram uses total labeled mass and adds the components of blends", () => {
    for (const [name, mass] of [
        ["5мг", 5], ["2,5 мг", 2.5], ["картридж 15мг/3мл", 15], ["60мг/3мл, В картридже", 60],
        ["5мг/10мг", 15], ["10мг/10мг/5мг", 25], ["20мг+5мг+5мг", 30],
    ]) {
        assert.deepEqual(getVariantMilligrams(name), { mass, approximate: false })
    }
    for (const name of ["10мл", "0 мг", "10мг/мл", "250мг/60 капсул", "5мг x 10", "5мг + 2мл"]) {
        assert.equal(getVariantMilligrams(name), null)
    }
    assert.deepEqual(getVariantMilligrams("10мл", "Бактериостатическая вода"), { mass: 10000, approximate: true })
})

test("the unit label uses the same discounted price as the selected variant", () => {
    const variant = { name: "60мг/3мл, В картридже", price: "5890", discounted_price: "5301", discount_percent: 10 }
    const result = getVariantPriceDisplay(variant)
    assert.equal(result.currentLabel.replace(/\s+/g, " "), "5 301 ₽")
    assert.equal(result.perMilligramLabel, "88,35 ₽/мг")
    assert.equal(getVariantPriceDisplay({ ...variant, name: "10мг/10мг/5мг", price: "2500", discounted_price: "2500" }).perMilligramLabel, "100 ₽/мг")
    assert.equal(getVariantPriceDisplay({ ...variant, name: "250мг/60 капсул" }).perMilligramLabel, null)
    assert.equal(getVariantPriceDisplay({ ...variant, archived: true }).perMilligramLabel, null)
    const water = getVariantPriceDisplay({ name: "10мл", price: "349" }, "", { name: "Бактериостатическая вода" })
    assert.equal(water.perMilligramLabel, "≈0,0349 ₽/мг раствора")
})

test("the promo name and actual percent are shown without calling a balance payment a promo", () => {
    const t = key => ({
        "checkout.promoCodeTitle": "Промокод",
        "checkout.bonusRublesTitle": "Бонусные рубли",
        "checkout.estimatedBalance": "С баланса автоматически (предварительно)",
        "checkout.discountTitle": "Скидка",
    })[key]
    assert.equal(formatAppliedDiscount({ source_kind: "bitrix_promo", code: "ROMANI", discount_percent: "3.00" }, t), "Промокод ROMANI −3%")
    assert.equal(formatAppliedDiscount({ source_kind: "bitrix_promo", code: "SALE", discount_percent: null }, t), "Промокод SALE")
    assert.equal(formatAppliedDiscount({ source_kind: "moysklad_settlement", discount_percent: null }, t, "automatic"), "С баланса автоматически (предварительно)")
    assert.equal(formatAppliedDiscount({ source_kind: "moysklad_bonus" }, t), "Бонусные рубли")
})
