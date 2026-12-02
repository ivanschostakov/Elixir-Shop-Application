import { LinkOutlined, ReloadOutlined } from "@ant-design/icons"
import { useQuery } from "@tanstack/react-query"
import { Button, Card, Descriptions, Skeleton, Space, Typography } from "antd"
import { apiRequest } from "../../api/client"
import type { CustomerMoySkladFinance, Locale } from "../../api/types"
import { dateTime, money } from "../../utils/format"
import { CustomerMoySkladLink } from "./CustomerMoySkladLink"

const copy = {
  ru: {
    refresh: "Обновить", unavailable: "Не удалось загрузить данные",
    unlinked: "Карточка не привязана", stale: "Данные из последнего успешного обновления",
    counterparty: "Открыть контрагента", discount: "Персональная скидка", purchases: "Сумма покупок",
    program: "Программа лояльности", balance: "Баланс взаиморасчётов", ownCode: "Свой промокод",
    referrerCode: "Закреплённый промокод", updated: "Обновлено",
    loyalty: ["Нулевая", "Накопительная", "Реферальная"],
  },
  en: {
    refresh: "Refresh", unavailable: "Could not load data",
    unlinked: "No linked record", stale: "Last successfully loaded data",
    counterparty: "Open counterparty", discount: "Personal discount", purchases: "Total purchases",
    program: "Loyalty program", balance: "Settlement balance", ownCode: "Own promo code",
    referrerCode: "Linked promo code", updated: "Updated",
    loyalty: ["None", "Rewards", "Referral"],
  },
} as const

type Props = {
  customerId: number
  locale: Locale
  counterpartyId: string | null
  expectedUpdatedAt: string
  canManage: boolean
}

export function CustomerFinanceCards({ customerId, locale, counterpartyId, expectedUpdatedAt, canManage }: Props) {
  const t = copy[locale]
  const ms = useQuery({
    queryKey: ["customer-finance", customerId, "moysklad"],
    queryFn: ({ signal }) => apiRequest<CustomerMoySkladFinance>(`/customers/${customerId}/finance/moysklad`, { signal }),
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    retry: false,
  })
  const account = ms.data?.account
  const rubles = (value: string | null) => value === null ? "—" : money(value, "RUB", locale)
  const formatter = new Intl.NumberFormat(locale, { maximumFractionDigits: 2 })

  return <Card title="МойСклад" extra={<Button
    aria-label={`${t.refresh}: МойСклад`} title={t.refresh} size="small"
    icon={<ReloadOutlined />} loading={ms.isFetching} onClick={() => void ms.refetch()}
  />}>
    {ms.isPending ? <Skeleton active paragraph={{ rows: 3 }} /> : null}
    {ms.data?.counterparty_url ? <Typography.Link href={ms.data.counterparty_url} target="_blank" rel="noopener noreferrer">
      <LinkOutlined aria-hidden="true" /> {t.counterparty}
    </Typography.Link> : null}
    {ms.isError || account?.status === "unavailable" ? <div><Typography.Text type="warning">{t.unavailable}</Typography.Text></div> : null}
    {!counterpartyId && !ms.data?.counterparty_url ? <Space orientation="vertical" size="middle">
      <Typography.Text type="secondary">{t.unlinked}</Typography.Text>
      {canManage ? <CustomerMoySkladLink customerId={customerId} expectedUpdatedAt={expectedUpdatedAt} locale={locale} /> : null}
    </Space> : null}
    {account?.status === "fresh" || account?.status === "stale" ? <>
      {account.status === "stale" ? <div><Typography.Text type="warning">{t.stale}</Typography.Text></div> : null}
      <Descriptions size="small" column={{ xs: 1, xl: 2 }} style={{ marginTop: 12 }}>
        <Descriptions.Item label={t.balance}>{rubles(account.balance_rubles)}</Descriptions.Item>
        <Descriptions.Item label={t.purchases}>{rubles(account.total_purchases_rubles)}</Descriptions.Item>
        <Descriptions.Item label={t.discount}>{account.personal_discount_percent === null ? "—" : `${formatter.format(Number(account.personal_discount_percent))}%`}</Descriptions.Item>
        <Descriptions.Item label={t.program}>{account.loyalty_program === null ? "—" : t.loyalty[account.loyalty_program]}</Descriptions.Item>
        <Descriptions.Item label={t.ownCode}>{account.own_promo_code || "—"}</Descriptions.Item>
        <Descriptions.Item label={t.referrerCode}>{account.referrer_promo_code || "—"}</Descriptions.Item>
      </Descriptions>
      {account.fetched_at ? <Typography.Text type="secondary">{t.updated}: {dateTime(account.fetched_at, locale)}</Typography.Text> : null}
    </> : null}
  </Card>
}
