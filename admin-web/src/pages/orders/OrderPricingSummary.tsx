import type { Locale, OrderDetail } from "../../api/types"
import { money } from "../../utils/format"

type PricingOrder = Pick<OrderDetail, "basket_subtotal" | "delivery_total" | "grand_total" | "currency" |
  "payment_method" | "manager_handoff_reason" | "is_paid" | "is_canceled" | "pricing_breakdown">

const labels = {
  ru: {
    items: "Товары", delivery: "Доставка", total: "Итого", due: "К оплате",
    partner: "Партнёрская скидка", promo: "Промокод", welcome: "Приветственные бонусы",
    legacyBalance: "Бонусные рубли", discount: "Скидка",
    beforeBalance: "До списания с баланса", projectedBalance: "Ожидаемое списание с баланса",
    confirmedBalance: "Учтено с баланса", pending: "Сумма уточняется",
    manager: "Менеджер подтвердит сумму", unconfirmed: "Списание не подтверждено",
  },
  en: {
    items: "Items", delivery: "Delivery", total: "Total", due: "Amount due",
    partner: "Partner discount", promo: "Promo code", welcome: "Welcome bonus",
    legacyBalance: "Bonus balance", discount: "Discount",
    beforeBalance: "Before balance redemption", projectedBalance: "Estimated balance deduction",
    confirmedBalance: "Covered by balance", pending: "Amount pending",
    manager: "Manager will confirm the amount", unconfirmed: "Balance deduction not confirmed",
  },
}

export function OrderPricingSummary({ order, locale }: { order: PricingOrder; locale: Locale }) {
  const copy = labels[locale]
  const { discounts = [], balance, agreed_amount_due } = order.pricing_breakdown ?? {}
  const pending = balance?.status === "pending"
  const unconfirmed = !order.is_paid && balance != null && balance.status !== "confirmed"
  const format = (amount: string) => money(amount, order.currency, locale)
  const amountRow = (key: string, label: string, value: string, total = false) => (
    <div key={key} className={total ? "amount-row total" : "amount-row"}>
      <span>{label}</span><strong>{value}</strong>
    </div>
  )
  return <div className="order-pricing-summary">
    {amountRow("items", copy.items, format(order.basket_subtotal))}
    {amountRow("delivery", copy.delivery, format(order.delivery_total))}
    {discounts.map((discount, index) => {
      const { source_kind: kind, code, discount_percent: percent } = discount
      const name = kind === "app_referral" ? copy.partner
        : kind === "app_welcome" ? copy.welcome
        : kind === "moysklad_bonus" ? copy.legacyBalance
        : (kind === "bitrix_promo" || code) ? `${copy.promo}${code ? ` ${code}` : ""}` : copy.discount
      const detail = percent ? ` (${new Intl.NumberFormat(locale).format(Number(percent))}%)` : ""
      return amountRow(`discount-${index}`, name + detail, `−${format(discount.amount)}`)
    })}
    {balance?.before_balance != null
      ? amountRow("before-balance", copy.beforeBalance, format(balance.before_balance)) : null}
    {balance?.amount != null && Number(balance.amount) > 0 && (!pending || !order.is_canceled)
      ? amountRow("balance", pending ? copy.projectedBalance : copy.confirmedBalance, `−${format(balance.amount)}`) : null}
    {agreed_amount_due != null
      ? amountRow("total", copy.due, format(agreed_amount_due), true)
      : unconfirmed
        ? amountRow("total", copy.due, order.is_canceled || balance.status === "released" ? copy.unconfirmed
          : order.manager_handoff_reason || order.payment_method === "later" ? copy.manager : copy.pending, true)
      : amountRow("total", copy.total, format(order.grand_total), true)}
  </div>
}
