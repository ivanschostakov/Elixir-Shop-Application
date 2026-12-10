import { Tag } from "antd"
import type { IntegrationRun, Locale } from "../api/types"
import { domainLabel } from "../i18n/domain"

const runColors: Record<string, string> = {
  queued: "default", running: "processing", retrying: "warning", success: "success", error: "error",
}

const skipReasons: Record<string, Record<Locale, string>> = {
  manager_owns_collection: { ru: "Заказ оставлен на ручную обработку.", en: "The order was left for manual handling." },
  identity_review: { ru: "Нужна сверка карточки покупателя в МойСкладе.", en: "The customer record in MoySklad needs review." },
  closed: { ru: "Заказ уже закрыт.", en: "The order is already closed." },
  order_missing: { ru: "Заказ не найден.", en: "The order was not found." },
  invoice_already_confirmed: { ru: "Счёт уже подтверждён.", en: "The invoice has already been confirmed." },
  ineligible_or_already_paid: { ru: "Заказ уже оплачен или больше не требует проверки оплаты.", en: "The order is already paid or no longer needs a payment check." },
  superseded: { ru: "Данные изменились, эта операция больше не нужна.", en: "The data changed and this operation is no longer needed." },
  on_time_qr: { ru: "QR уже был готов, передача менеджеру не понадобилась.", en: "The QR was ready, so no manager handoff was needed." },
  manager_already_confirmed: { ru: "Передача менеджеру уже подтверждена.", en: "The manager handoff has already been confirmed." },
}

export function IntegrationRunStatus({ run, locale }: { run: Pick<IntegrationRun, "status" | "counters_json">; locale: Locale }) {
  // A completed worker run may have intentionally done nothing. Numeric skips count items in a batch.
  const skipped = run.counters_json?.skipped
  const reasonCode = typeof skipped === "string" ? skipped.trim() : ""
  const wasSkipped = run.status === "skipped" || (run.status === "success" && (reasonCode !== "" || skipped === true))
  const status = wasSkipped ? "skipped" : run.status
  const reason = wasSkipped && Object.hasOwn(skipReasons, reasonCode) ? skipReasons[reasonCode][locale] : undefined
  const badge = <Tag color={runColors[status] || "default"}>{domainLabel(status, locale)}</Tag>

  return reason ? <div className="table-primary"><span>{badge}</span><small>{reason}</small></div> : badge
}
