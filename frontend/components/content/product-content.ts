import type { ProductRead, ProductVariantRead, ProductWithVariantsRead } from "@/types/product"
import { getTranslationLocale, translate } from "@/i18n/translations"
import { stripEmbeddedProductCode } from "@/components/content/html-content.utils"

const decodeHtmlEntities = (value: string) =>
    value
        .replace(/&nbsp;/gi, " ")
        .replace(/&amp;/gi, "&")
        .replace(/&quot;/gi, '"')
        .replace(/&#39;|&apos;/gi, "'")
        .replace(/&lt;/gi, "<")
        .replace(/&gt;/gi, ">")

export const getPlainTextContent = (value?: string | null) => {
    if (!value) {
        return null
    }

    const plainText = decodeHtmlEntities(
        stripEmbeddedProductCode(value)
            .replace(/<[^>]+>/g, " ")
            .replace(/\s+/g, " ")
            .trim()
    )

    return plainText || null
}

type ProductTextSource = Pick<ProductRead, "description" | "sku">

const getNumericPrice = (value?: number | string | null) => {
    if (value === null || value === undefined || value === "") {
        return null
    }

    const numericPrice = typeof value === "string" ? Number(value) : value

    return Number.isFinite(numericPrice) ? numericPrice : null
}

export const formatProductPrice = (value?: number | string | null) => {
    const numericPrice = getNumericPrice(value)

    if (numericPrice === null) {
        return null
    }

    const hasFraction = Math.round(numericPrice * 100) % 100 !== 0

    return `${new Intl.NumberFormat(getTranslationLocale(), {
        maximumFractionDigits: hasFraction ? 2 : 0,
        minimumFractionDigits: 0,
    }).format(numericPrice)} ₽`
}

const quantityPattern = "[0-9]+(?:[.,][0-9]+)?"
const labeledMassPattern = `(${quantityPattern})\\s*(?:мг|mg)`
const componentMass = new RegExp(`^${labeledMassPattern}$`, "iu")
const packageMass = new RegExp(
    `^(?:картридж\\s+)?${labeledMassPattern}(?:\\s*/\\s*${quantityPattern}\\s*(?:мл|ml))?`
        + "(?:\\s*,\\s*в\\s+(?:картридже|виале|флаконе))?$",
    "iu",
)
const liquidVolume = new RegExp(`^(${quantityPattern})\\s*(?:мл|ml)$`, "iu")

const asPositiveQuantity = (value?: string): number | null => {
    const quantity = Number(value?.replace(",", "."))
    return Number.isFinite(quantity) && quantity > 0 ? quantity : null
}

export function getVariantMilligrams(name: string, productName?: string) {
    const label = name.trim()
    const mass = asPositiveQuantity(packageMass.exec(label)?.[1])
    if (mass !== null) return { mass, approximate: false }

    const components = label.split(/[+/]/)
    if (components.length > 1) {
        const masses = components.map(part => asPositiveQuantity(componentMass.exec(part.trim())?.[1]))
        if (masses.every((value): value is number => value !== null)) {
            return { mass: masses.reduce((sum, value) => sum + value, 0), approximate: false }
        }
    }

    if (productName?.trim().toLowerCase() === "бактериостатическая вода") {
        const volume = asPositiveQuantity(liquidVolume.exec(label)?.[1])
        // Approximate mass of the aqueous solution, not of an active ingredient.
        if (volume !== null) return { mass: volume * 1000, approximate: true }
    }
    return null
}

const getPricePerMgLabel = (price: number, variantName: string, productName?: string) => {
    const quantity = getVariantMilligrams(variantName, productName)
    if (!quantity) return null
    const amount = price / quantity.mass
    if (!Number.isFinite(amount)) return null
    const formatted = new Intl.NumberFormat(getTranslationLocale(), {
        maximumFractionDigits: quantity.approximate ? 4 : 2,
    }).format(amount)
    const unit = translate(quantity.approximate ? "product.perMilligramOfSolution" : "product.perMilligram")
    return `${quantity.approximate ? "≈" : ""}${formatted} ₽${unit}`
}

export type ProductPriceDisplay = {
    currentLabel: string
    perMilligramLabel: string | null
    originalLabel: string | null
    discountLabel: string | null
    effectiveDiscountLabel: string | null
    discountKind: "product" | "category" | null
    hasDiscount: boolean
    prefix: string
}

type ProductPriceDisplayCandidate = ProductPriceDisplay & {
    currentPrice: number
}

export function getVariantPriceDisplay(
    variant?: ProductVariantRead | null,
    prefix = "",
    product?: Pick<ProductRead, "discount_percent"> & Partial<Pick<ProductRead, "name">> | null,
): ProductPriceDisplay | null {
    if (!variant) {
        return null
    }

    const originalPrice = getNumericPrice(variant.original_price ?? variant.price)
    const discountedPrice = getNumericPrice(variant.discounted_price ?? variant.price)
    if (originalPrice === null || discountedPrice === null) {
        return null
    }

    const discountPercent = getNumericPrice(variant.discount_percent)
    const catalogDiscountPercent = getNumericPrice(variant.catalog_discount_percent)
    const productDiscountPercent = getNumericPrice(product?.discount_percent)
    const hasDiscount = Boolean(discountPercent && discountPercent > 0 && discountedPrice < originalPrice)
    const hasCatalogDiscount = Boolean(catalogDiscountPercent && catalogDiscountPercent > 0)
    const shownPrice = hasDiscount ? discountedPrice : originalPrice
    const currentLabel = formatProductPrice(shownPrice)
    if (!currentLabel) {
        return null
    }

    return {
        currentLabel,
        perMilligramLabel: originalPrice > 0 && !variant.archived
            ? getPricePerMgLabel(shownPrice, variant.name, product?.name)
            : null,
        originalLabel: hasDiscount ? formatProductPrice(originalPrice) : null,
        discountLabel: hasCatalogDiscount ? `−${Number(catalogDiscountPercent)}%` : null,
        effectiveDiscountLabel: hasDiscount ? `−${Number(discountPercent)}%` : null,
        discountKind: hasCatalogDiscount
            ? productDiscountPercent && productDiscountPercent >= (catalogDiscountPercent ?? 0)
                ? "product"
                : "category"
            : null,
        hasDiscount,
        prefix,
    }
}

const getVariantPriceDisplayCandidate = (
    variant: ProductVariantRead,
    prefix: string,
    product: Pick<ProductRead, "discount_percent">,
): ProductPriceDisplayCandidate | null => {
    const display = getVariantPriceDisplay(variant, prefix, product)
    const currentPrice = getNumericPrice(variant.discounted_price ?? variant.price)
    if (!display || currentPrice === null) {
        return null
    }

    return {
        ...display,
        currentPrice,
    }
}

export const getProductPriceDisplay = (
    product: Pick<ProductWithVariantsRead, "variants" | "discount_percent">,
): ProductPriceDisplay | null => {
    const availableVariants = product.variants.filter(variant => variant.stock > 0)
    const candidates = (availableVariants.length ? availableVariants : product.variants)
        .map((variant) => getVariantPriceDisplayCandidate(variant, translate("product.priceFromPrefix"), product))
        .filter((candidate): candidate is ProductPriceDisplayCandidate => candidate !== null)
        .sort((left, right) => left.currentPrice - right.currentPrice)

    return candidates[0] ?? null
}

export const getProductPriceLabel = (
    product: Pick<ProductWithVariantsRead, "variants" | "discount_percent">,
) => {
    const priceDisplay = getProductPriceDisplay(product)

    return priceDisplay ? `${priceDisplay.prefix}${priceDisplay.currentLabel}` : null
}

export function isProductOutOfStock(product: Pick<ProductWithVariantsRead, "variants">) {
    return !product.variants.some((variant) => variant.stock > 0)
}

export function getProductContentSubtitle(product: ProductTextSource) {
    const trimmedDescription = getPlainTextContent(product.description)

    return trimmedDescription ? trimmedDescription : product.sku
}
