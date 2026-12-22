import type {
    CreateOrderDraftPayload,
    DeliveryAddressRead,
    DeliveryRecipientRead,
    NewDeliveryAddressPayload,
    OrderDraftCheckoutOptionsRead,
    OrderDraftRead,
} from "@/services/api/order-drafts.types"
import type { BenefitCheckResponse } from "@/services/api/benefits.types"
import type { AuthUser, PersonalDataUpdatePayload } from "@/services/auth/auth.types"
import type { BasketRead } from "@/types/basket"
import {
    calculateCdekDelivery,
    calculateYandexDelivery,
} from "@/services/api/delivery"
import type { CdekDeliveryCalculation } from "@/services/api/delivery.types"
import type { GuestBasketItemPayload } from "@/services/api/guest.types"
import type { TranslationKey } from "@/i18n/translations"
import { buildOrderDraftCalculationPayload } from "@/utils/order-drafts"
import { ADD_NEW_RECIPIENT_VALUE, NO_RECIPIENT_VALUE, SELF_RECIPIENT_VALUE } from "@/screens/checkout/checkout-screen.constants"

import type {
    OrderDraftWithLegacyRecipientFields,
    RecipientFormErrors,
    RecipientFormState,
} from "@/screens/checkout/checkout-screen.types"
export { formatMoney, formatSavedCartDraftName } from "@/utils/formatting"
export { parseDraftId } from "@/utils/route-params"
export { getErrorMessage as getDraftUpdateErrorMessage } from "@/utils/errors"

function rubles(value: string | number | null | undefined) {
    if (value == null || (typeof value === "string" && !value.trim())) return undefined
    const amount = Number(value)
    return Number.isFinite(amount) && amount >= 0 ? amount : undefined
}

export function checkoutTotalKopecks(draft: OrderDraftRead | null, needsQuote: boolean, quote: BenefitCheckResponse | null) {
    if (!draft) return undefined
    let total
    if (!needsQuote) {
        total = rubles(draft.grand_total)
    } else if (quote?.cash_total != null) {
        total = rubles(quote.cash_total)
    } else {
        // Older quotes supply the discounted goods and delivery separately.
        const goods = rubles(quote?.total_after_discounts)
        const delivery = rubles(draft.delivery_total)
        if (goods !== undefined && delivery !== undefined) total = goods + delivery
    }
    if (total === undefined) return undefined
    const kopecks = Math.round(total * 100)
    return Number.isSafeInteger(kopecks) ? kopecks : undefined
}

export function createEmptyRecipientForm(): RecipientFormState {
    return {
        firstName: "",
        lastName: "",
        phone: "",
        email: "",
    }
}

export function getRecipientFormFromRecipient(recipient: DeliveryRecipientRead | null | undefined) {
    if (!recipient) {
        return createEmptyRecipientForm()
    }

    return {
        firstName: recipient.name ?? "",
        lastName: recipient.surname ?? "",
        phone: recipient.phone ?? "",
        email: recipient.email ?? "",
    }
}

export function getDraftRecipient(orderDraft: OrderDraftRead | null | undefined): DeliveryRecipientRead | null {
    if (!orderDraft) {
        return null
    }

    const draftWithLegacyRecipient = orderDraft as OrderDraftWithLegacyRecipientFields
    if (draftWithLegacyRecipient.recipient) {
        return draftWithLegacyRecipient.recipient
    }

    const hasLegacyRecipientData = Boolean(
        draftWithLegacyRecipient.recipient_name?.trim()
        || draftWithLegacyRecipient.recipient_phone?.trim()
        || draftWithLegacyRecipient.recipient_email?.trim(),
    )
    if (!hasLegacyRecipientData) {
        return null
    }

    const normalizedName = draftWithLegacyRecipient.recipient_name?.trim() ?? ""
    const [name = "Покупатель", ...rest] = normalizedName ? normalizedName.split(/\s+/) : ["Покупатель"]

    return {
        id:
            draftWithLegacyRecipient.recipient_id && draftWithLegacyRecipient.recipient_id > 0
                ? draftWithLegacyRecipient.recipient_id
                : -orderDraft.id,
        user_id: orderDraft.user_id,
        name,
        surname: rest.join(" "),
        phone: draftWithLegacyRecipient.recipient_phone ?? "",
        email: draftWithLegacyRecipient.recipient_email ?? "",
        created_at: "",
        updated_at: "",
    }
}

export function getSelfRecipient(user: AuthUser | null | undefined): DeliveryRecipientRead | null {
    if (!user) {
        return null
    }

    return {
        id: 0,
        user_id: user.id,
        name: user.name,
        surname: user.surname,
        phone: user.phoneNumber ?? "",
        email: user.email ?? "",
        created_at: "",
        updated_at: "",
    }
}

export function normalizePhoneValue(value: string) {
    return value.replace(/[\s()-]/g, "")
}

export function isValidPhone(value: string) {
    const normalized = normalizePhoneValue(value.trim())
    return /^\+?\d{10,15}$/.test(normalized)
}

export function isValidEmail(value: string) {
    return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(value.trim())
}

export function hasRecipientErrors(errors: RecipientFormErrors) {
    return Object.values(errors).some(Boolean)
}

export function getRecipientFormErrors(form: RecipientFormState, t: (key: TranslationKey) => string): RecipientFormErrors {
    const phone = form.phone.trim()
    const email = form.email.trim()
    return {
        firstName: form.firstName.trim() ? undefined : t("checkout.recipientFirstNameRequired"),
        lastName: form.lastName.trim() ? undefined : t("checkout.recipientLastNameRequired"),
        phone: !phone ? t("checkout.recipientPhoneRequired")
            : isValidPhone(phone) ? undefined : t("checkout.recipientPhoneInvalid"),
        email: !email ? t("checkout.recipientEmailRequired")
            : isValidEmail(email) ? undefined : t("checkout.recipientEmailInvalid"),
    }
}

export function getProfileRecipientUpdate(form: RecipientFormState, fields: RecipientFormErrors): PersonalDataUpdatePayload {
    return {
        ...(fields.firstName ? { name: form.firstName.trim() } : {}),
        ...(fields.lastName ? { surname: form.lastName.trim() } : {}),
        ...(fields.phone ? { phone_number: normalizePhoneValue(form.phone.trim()) } : {}),
        ...(fields.email ? { email: form.email.trim().toLowerCase() } : {}),
    }
}

export function normalizeTextInputValue(value: string) {
    const normalized = value.trim()
    return normalized ? normalized : null
}

export function titleCaseWords(value: string | null | undefined) {
    const normalized = value?.trim()
    if (!normalized) {
        return ""
    }

    return normalized
        .toLocaleLowerCase("ru-RU")
        .replace(/\S+/g, (part) => part.charAt(0).toLocaleUpperCase("ru-RU") + part.slice(1))
}

export function recipientPickerLabel(recipient: DeliveryRecipientRead, options: DeliveryRecipientRead[]) {
    const name = formatRecipientName(recipient)
    const matches = options.filter(option => formatRecipientName(option).toLowerCase() === name.toLowerCase())
    if (matches.length < 2) return name
    const phone = recipient.phone?.trim()
    if (phone && matches.filter(option => option.phone?.trim() === phone).length === 1) return name + " · " + phone
    const email = recipient.email?.trim()
    if (email && matches.filter(option => option.email?.trim() === email).length === 1) return name + " · " + email
    return name + " · #" + recipient.id
}

export function formatRecipientName(recipient: DeliveryRecipientRead | null | undefined) {
    if (!recipient) {
        return "Покупатель"
    }

    const fullName = [titleCaseWords(recipient.name), titleCaseWords(recipient.surname)].filter(Boolean).join(" ").trim()
    return fullName || "Покупатель"
}

export function buildAvailableRecipients(
    selectedRecipient: DeliveryRecipientRead | null,
    checkoutOptions: OrderDraftCheckoutOptionsRead | null,
) {
    const recipients = checkoutOptions?.recipients?.length ? [...checkoutOptions.recipients] : []

    if (selectedRecipient && selectedRecipient.id > 0 && !recipients.some((option) => option.id === selectedRecipient.id)) {
        recipients.unshift(selectedRecipient)
    }

    return recipients
}

export function getRecipientPickerValue(
    selected: DeliveryRecipientRead | null,
    hasSelfRecipient: boolean,
) {
    return selected?.id ?? (hasSelfRecipient ? SELF_RECIPIENT_VALUE : NO_RECIPIENT_VALUE)
}

export function updateSavedRecipientOptions(
    options: OrderDraftCheckoutOptionsRead | null,
    recipient: DeliveryRecipientRead | null,
): OrderDraftCheckoutOptionsRead | null {
    if (!options || !recipient || recipient.id <= 0) return options
    return {
        ...options,
        recipients: [recipient, ...options.recipients.filter((option) => option.id !== recipient.id)],
    }
}

export function resolveRecipientPickerAction(
    value: string | number,
    selected: string | number,
    available: readonly DeliveryRecipientRead[],
    hasSelfRecipient: boolean,
) {
    if (value === NO_RECIPIENT_VALUE || String(value) === String(selected)) return null
    if (value === ADD_NEW_RECIPIENT_VALUE) return { type: "add" } as const
    if (value === SELF_RECIPIENT_VALUE) return hasSelfRecipient ? { type: "select", recipient: null } as const : null
    const recipient = available.find((option) => String(option.id) === String(value))
    return recipient ? { type: "select", recipient } as const : null
}

export function buildAvailableAddresses(orderDraft: OrderDraftRead, checkoutOptions: OrderDraftCheckoutOptionsRead | null) {
    const addresses = checkoutOptions?.addresses?.length ? [...checkoutOptions.addresses] : []
    const deliveryAddress = orderDraft.delivery_address

    if (deliveryAddress && !addresses.some((address) => address.id === deliveryAddress.id)) {
        addresses.unshift(deliveryAddress)
    }

    return addresses
}

export function basketMatchesDraft(basket: BasketRead | null | undefined, orderDraft: OrderDraftRead) {
    if (!basket || basket.items.length !== orderDraft.items.length) {
        return false
    }

    const basketItemQuantities = new Map(basket.items.map((item) => [item.variant_id, item.quantity]))
    if (basketItemQuantities.size !== basket.items.length) {
        return false
    }

    return orderDraft.items.every((item) => basketItemQuantities.get(item.variant_id) === item.quantity)
}

export function buildCheckoutDraftFromBasket(basket: BasketRead): OrderDraftRead {
    return {
        id: -basket.id,
        user_id: basket.user_id,
        delivery_address_id: basket.delivery_address_id,
        recipient_id: basket.recipient_id,
        status: "basket",
        items_count: basket.items_count,
        total_quantity: basket.total_quantity,
        basket_subtotal: basket.total_amount,
        delivery_total: basket.delivery_total,
        ...(basket.carrier_delivery_total !== undefined && { carrier_delivery_total: basket.carrier_delivery_total }),
        grand_total: basket.grand_total,
        currency: basket.currency,
        delivery_period_min: basket.delivery_period_min,
        delivery_period_max: basket.delivery_period_max,
        draft_name: null,
        comment: null,
        delivery_address: basket.delivery_address,
        recipient: basket.recipient,
        items: basket.items.map((item) => ({
            id: item.id,
            user_id: basket.user_id,
            draft_id: -basket.id,
            product_id: item.product.id,
            variant_id: item.variant_id,
            product_name: item.product.name,
            product_sku: item.product.sku,
            variant_name: item.variant.name,
            variant_sku: item.variant.sku,
            quantity: item.quantity,
            unit_price: item.unit_price,
            line_total: item.line_total,
            image_url: item.variant.image_url || item.product.image_url,
            created_at: item.created_at,
            updated_at: item.updated_at,
        })),
        created_at: basket.created_at,
        updated_at: basket.updated_at,
    }
}

export function buildDraftPayloadFromOrderDraft(orderDraft: OrderDraftRead): CreateOrderDraftPayload {
    if (!orderDraft.delivery_address) {
        return {}
    }

    const deliveryAddress = orderDraft.delivery_address

    return {
        mode: deliveryAddress.mode,
        provider: deliveryAddress.provider,
        country_code: deliveryAddress.country_code,
        name: deliveryAddress.name,
        full_address: deliveryAddress.full_address,
        details: deliveryAddress.details,
        city: deliveryAddress.city,
        postal_code: deliveryAddress.postal_code,
        latitude: deliveryAddress.latitude,
        longitude: deliveryAddress.longitude,
        provider_reference: deliveryAddress.provider_reference,
        ...(deliveryAddress.provider === "YANDEX"
            ? {
                  delivery_calculation: {
                      delivery_sum: Number(orderDraft.carrier_delivery_total ?? orderDraft.delivery_total),
                      period_min: orderDraft.delivery_period_min ?? 0,
                      period_max: orderDraft.delivery_period_max ?? 0,
                      currency: orderDraft.currency,
                  },
              }
            : {}),
    }
}

export async function calculateDeliveryForSavedAddress(
    deliveryAddress: DeliveryAddressRead,
    draftId: number | null = null,
    guestItems?: GuestBasketItemPayload[],
): Promise<CdekDeliveryCalculation> {
    if (deliveryAddress.provider === "CDEK") {
        return calculateCdekDelivery({
            latitude: deliveryAddress.latitude,
            longitude: deliveryAddress.longitude,
            mode: deliveryAddress.mode === "pickup" ? "office" : "door",
            draftId,
            countryCode: deliveryAddress.country_code,
            postalCode: deliveryAddress.postal_code,
            address: deliveryAddress.full_address,
            city: deliveryAddress.city,
            deliveryPointCode: deliveryAddress.provider_reference,
        }, guestItems)
    }

    if (deliveryAddress.provider === "YANDEX") {
        return calculateYandexDelivery(
            deliveryAddress.mode === "pickup"
                ? (deliveryAddress.provider_reference ?? deliveryAddress.full_address)
                : deliveryAddress.full_address,
        )
    }

    throw new Error(`Unsupported delivery provider: ${deliveryAddress.provider}`)
}

export function buildAddressUpdatePayloadWithCalculation(
    deliveryAddress: DeliveryAddressRead,
    deliveryCalculation: CdekDeliveryCalculation,
    isGuest = false,
): NewDeliveryAddressPayload {
    return {
        mode: deliveryAddress.mode,
        provider: deliveryAddress.provider,
        country_code: deliveryAddress.country_code,
        name: deliveryAddress.name,
        full_address: deliveryAddress.full_address,
        details: deliveryAddress.details,
        city: deliveryAddress.city,
        postal_code: deliveryAddress.postal_code,
        latitude: deliveryAddress.latitude,
        longitude: deliveryAddress.longitude,
        provider_reference: deliveryAddress.provider_reference,
        ...(isGuest || deliveryAddress.provider === "YANDEX"
            ? { delivery_calculation: buildOrderDraftCalculationPayload(deliveryCalculation) }
            : {}),
    }
}
