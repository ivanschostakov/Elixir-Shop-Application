import { Link } from "react-router-dom"
import type { Locale, OrderListItem } from "../../api/types"

export function OrderNumberLink({ order, locale }: {
  order: Pick<OrderListItem, "id" | "order_code" | "moysklad_customerorder_number">
  locale: Locale
}) {
  const number = order.moysklad_customerorder_number
  const systemCode = `${locale === "ru" ? "Системный код" : "System code"}: ${order.order_code}`

  return (
    <div className="table-primary">
      <Link to={`/sales/orders/${order.id}`}><strong>{number || systemCode}</strong></Link>
      {number && <small>{systemCode}</small>}
    </div>
  )
}
