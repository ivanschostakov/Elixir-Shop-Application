import { LinkOutlined, ReloadOutlined } from "@ant-design/icons"
import { useQuery } from "@tanstack/react-query"
import { Button, Card, Col, Descriptions, Row, Skeleton, Typography } from "antd"
import { apiRequest } from "../../api/client"
import type { CustomerAmoCRMFinance, CustomerMoySkladFinance, Locale } from "../../api/types"
import { dateTime, money } from "../../utils/format"

const copy = {
  ru: {
    title: "Финансы и связи", refresh: "Обновить", unavailable: "Не удалось загрузить данные",
    unlinked: "Карточка не привязана", stale: "Данные из последнего успешного обновления",
    counterparty: "Открыть контрагента", contact: "Открыть контакт",
    crmBalance: "Баланс", sales: "Сумма продаж", points: "Бонусные баллы",
    discount: "Персональная скидка", purchases: "Сумма покупок",
    program: "Программа лояльности", balance: "Баланс взаиморасчётов", ownCode: "Свой промокод",
    referrerCode: "Закреплённый промокод", updated: "Обновлено", contactUpdated: "Контакт изменён",
    loyalty: ["Нулевая", "Накопительная", "Реферальная"],
  },
  en: {
    title: "Financials and records", refresh: "Refresh", unavailable: "Could not load data",
    unlinked: "No linked record", stale: "Last successfully loaded data",
    counterparty: "Open counterparty", contact: "Open contact",
    crmBalance: "Balance", sales: "Total sales", points: "Bonus points",
    discount: "Personal discount", purchases: "Total purchases",
    program: "Loyalty program", balance: "Settlement balance", ownCode: "Own promo code",
    referrerCode: "Linked promo code", updated: "Updated", contactUpdated: "Contact updated",
    loyalty: ["None", "Rewards", "Referral"],
  },
} as const

function RecordLink({ href, children }: { href: string | null; children: string }) {
  return href ? <Typography.Link href={href} target="_blank" rel="noopener noreferrer">
    <LinkOutlined aria-hidden="true" /> {children}
  </Typography.Link> : null
}

export function CustomerFinanceCards({ customerId, locale }: { customerId: number; locale: Locale }) {
  const t = copy[locale]
  const ms = useQuery({
    queryKey: ["customer-finance", customerId, "moysklad"],
    queryFn: ({ signal }) => apiRequest<CustomerMoySkladFinance>(`/customers/${customerId}/finance/moysklad`, { signal }),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
  })
  const amo = useQuery({
    queryKey: ["customer-finance", customerId, "amocrm"],
    queryFn: ({ signal }) => apiRequest<CustomerAmoCRMFinance>(`/customers/${customerId}/finance/amocrm`, { signal }),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
  })
  const msAccount = ms.data?.account
  const contact = amo.data
  const rubles = (value: string | null) => value === null ? "—" : money(value, "RUB", locale)
  const formatter = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 })
  const number = (value: string | null) => value === null ? "—" : formatter.format(Number(value))
  const percent = (value: string | null) => value === null ? "—" : `${number(value)}%`
  const refresh = (name: string, busy: boolean, refetch: () => void) => <Button
    aria-label={`${t.refresh}: ${name}`} title={t.refresh} size="small"
    icon={<ReloadOutlined />} loading={busy} onClick={refetch}
  />

  return <section aria-label={t.title}>
    <Typography.Title level={4}>{t.title}</Typography.Title>
    <Row gutter={[16, 16]}>
      <Col xs={24} lg={12}>
        <Card title="МойСклад" extra={refresh("МойСклад", ms.isFetching, () => void ms.refetch())}>
          {ms.isPending ? <Skeleton active paragraph={{ rows: 4 }} /> : null}
          {ms.data?.counterparty_url ? <RecordLink href={ms.data.counterparty_url}>{t.counterparty}</RecordLink> : null}
          {ms.isError || msAccount?.status === "unavailable" ? <div><Typography.Text type="warning">{t.unavailable}</Typography.Text></div> : null}
          {msAccount?.status === "unlinked" ? <Typography.Text type="secondary">{t.unlinked}</Typography.Text> : null}
          {msAccount?.status === "fresh" || msAccount?.status === "stale" ? <>
            {msAccount.status === "stale" ? <div><Typography.Text type="warning">{t.stale}</Typography.Text></div> : null}
            <Descriptions size="small" column={{ xs: 1, xl: 2 }} style={{ marginTop: 12 }}>
              <Descriptions.Item label={t.balance}>{rubles(msAccount.balance_rubles)}</Descriptions.Item>
              <Descriptions.Item label={t.purchases}>{rubles(msAccount.total_purchases_rubles)}</Descriptions.Item>
              <Descriptions.Item label={t.discount}>{percent(msAccount.personal_discount_percent)}</Descriptions.Item>
              <Descriptions.Item label={t.program}>{msAccount.loyalty_program === null ? "—" : t.loyalty[msAccount.loyalty_program]}</Descriptions.Item>
              <Descriptions.Item label={t.ownCode}>{msAccount.own_promo_code || "—"}</Descriptions.Item>
              <Descriptions.Item label={t.referrerCode}>{msAccount.referrer_promo_code || "—"}</Descriptions.Item>
            </Descriptions>
            {msAccount.fetched_at ? <Typography.Text type="secondary">{t.updated}: {dateTime(msAccount.fetched_at, locale)}</Typography.Text> : null}
          </> : null}
        </Card>
      </Col>
      <Col xs={24} lg={12}>
        <Card title="amoCRM" extra={refresh("amoCRM", amo.isFetching, () => void amo.refetch())}>
          {amo.isPending ? <Skeleton active paragraph={{ rows: 4 }} /> : null}
          {contact ? <RecordLink href={contact.contact_url}>{t.contact}</RecordLink> : null}
          {amo.isError || contact?.status === "unavailable" ? <div><Typography.Text type="warning">{t.unavailable}</Typography.Text></div> : null}
          {contact?.status === "unlinked" ? <Typography.Text type="secondary">{t.unlinked}</Typography.Text> : null}
          {contact?.status === "fresh" ? <>
            <Descriptions size="small" column={{ xs: 1, xl: 2 }} style={{ marginTop: 12 }}>
              <Descriptions.Item label={t.crmBalance}>{number(contact.balance)}</Descriptions.Item>
              <Descriptions.Item label={t.sales}>{number(contact.sales_total)}</Descriptions.Item>
              <Descriptions.Item label={t.points}>{number(contact.bonus_points)}</Descriptions.Item>
              <Descriptions.Item label={t.program}>{contact.loyalty_program || "—"}</Descriptions.Item>
              <Descriptions.Item label={t.ownCode}>{contact.own_promo_code || "—"}</Descriptions.Item>
              <Descriptions.Item label={t.referrerCode}>{contact.referrer_promo_code || "—"}</Descriptions.Item>
            </Descriptions>
            {contact.updated_at ? <Typography.Text type="secondary">{t.contactUpdated}: {dateTime(contact.updated_at, locale)}</Typography.Text> : null}
          </> : null}
        </Card>
      </Col>
    </Row>
  </section>
}
