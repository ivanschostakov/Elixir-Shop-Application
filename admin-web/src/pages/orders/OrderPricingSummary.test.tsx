import { cleanup, getDefaultNormalizer, render, screen, within } from "@testing-library/react"
import { afterEach, expect, test } from "vitest"
import { money } from "../../utils/format"
import { orderPaymentMethodLabel } from "../../i18n/domain"
import { OrderPricingSummary } from "./OrderPricingSummary"

const formatted = (amount: number) => getDefaultNormalizer()(money(amount))
afterEach(cleanup)

const order = {
  basket_subtotal: "16890.00", delivery_total: "423.55", grand_total: "0.00", currency: "RUB",
  payment_method: "later", is_paid: false, is_canceled: false,
  pricing_breakdown: {
    discounts: [
      { source_kind: "app_referral", amount: "3302.00", discount_percent: "20", code: null },
      { source_kind: "app_welcome", amount: "1000.00", discount_percent: null, code: null },
    ],
    balance: { status: "pending" as const, before_balance: "13011.55", amount: "13011.55" },
  },
}

function row(label: string) {
  return within(screen.getByText(label).parentElement!)
}

test("a manager order displays the discounts and pending balance without a final zero", () => {
  render(<OrderPricingSummary order={order} locale="ru" />)
  expect(row("Партнёрская скидка (20%)").getByText(`−${formatted(3302)}`)).toBeTruthy()
  expect(row("Приветственные бонусы").getByText(`−${formatted(1000)}`)).toBeTruthy()
  expect(row("До списания с баланса").getByText(formatted(13011.55))).toBeTruthy()
  expect(row("Ожидаемое списание с баланса").getByText(`−${formatted(13011.55)}`)).toBeTruthy()
  expect(row("К оплате").getByText("Менеджер подтвердит сумму")).toBeTruthy()
  expect(screen.queryByText(formatted(0))).toBeNull()
})

test("confirmed balance coverage can legitimately leave a final zero", () => {
  render(<OrderPricingSummary order={{
    ...order, is_paid: true,
    pricing_breakdown: {
      ...order.pricing_breakdown,
      balance: { ...order.pricing_breakdown.balance, status: "confirmed" },
    },
  }} locale="ru" />)
  expect(row("Учтено с баланса").getByText(`−${formatted(13011.55)}`)).toBeTruthy()
  expect(row("Итого").getByText(formatted(0))).toBeTruthy()
  expect(screen.queryByText("Ожидаемое списание с баланса")).toBeNull()
})

test("an SBP order already handed to a manager shows the agreed amount with the balance still reserved", () => {
  const handedOff = {
    ...order,
    payment_method: "sbp",
    manager_handoff_reason: "payment_reconciliation",
    pricing_breakdown: {
      discounts: [],
      balance: { status: "pending" as const, before_balance: "20581.82", amount: "1806.00" },
      agreed_amount_due: "18775.82",
    },
  }
  expect(orderPaymentMethodLabel(handedOff, "ru")).toBe("Через менеджера")
  render(<OrderPricingSummary order={handedOff} locale="ru" />)
  expect(row("К оплате").getByText(formatted(18775.82))).toBeTruthy()
  expect(row("Ожидаемое списание с баланса").getByText(`−${formatted(1806)}`)).toBeTruthy()
})
