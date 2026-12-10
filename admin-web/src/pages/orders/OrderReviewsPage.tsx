import { CheckOutlined, LinkOutlined, ReloadOutlined, SearchOutlined } from "@ant-design/icons"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Alert, Button, Input, Popconfirm, Select, Space, Table, Tag, Typography, message } from "antd"
import { useState } from "react"
import { Link } from "react-router-dom"
import { apiRequest, queryString } from "../../api/client"
import type { Page } from "../../api/types"
import { useAuth } from "../../auth/AuthProvider"
import { PageHeader } from "../../components/PageHeader"
import { useLanguage } from "../../i18n/LanguageProvider"
import { dateTime } from "../../utils/format"
import { OrderNumberLink } from "./OrderNumberLink"

type Kind = "identity" | "payment" | "crm" | "checkout"
type ReviewSort = "priority" | "newest" | "oldest"
type Review = {
  id: number
  kind: Kind
  order_id: number | null
  order_code: string | null
  moysklad_customerorder_number: string | null
  moysklad_customerorder_id: string | null
  customer_id: number | null
  customer_name: string | null
  counterparty_ids: string[]
  amocrm_url: string | null
  payment_invoice_id: string | null
  is_paid: boolean
  title_ru: string
  title_en: string
  message: string
  last_occurred_at: string
}

const PAGE_SIZE = 50
const kindColors = { identity: "gold", payment: "red", crm: "blue", checkout: "volcano" }
const msUrl = (entity: "company" | "customerorder", id: string) =>
  `https://online.moysklad.ru/app/#${entity}/edit?id=${encodeURIComponent(id)}`

export function OrderReviewsPage() {
  const { locale } = useLanguage()
  const { hasPermission } = useAuth()
  const queryClient = useQueryClient()
  const ru = locale === "ru"
  const labels = ru
    ? { identity: "Покупатель в МойСкладе", payment: "СБП / IntellectMoney", crm: "Связь с amoCRM", checkout: "Оформление" }
    : { identity: "MoySklad identity", payment: "SBP / IntellectMoney", crm: "amoCRM link", checkout: "Checkout" }
  const [kind, setKind] = useState<Kind>()
  const [search, setSearch] = useState("")
  const [page, setPage] = useState(1)
  const [sort, setSort] = useState<ReviewSort>("priority")
  const query = useQuery({
    queryKey: ["order-reviews", kind, search, sort, page],
    queryFn: () => apiRequest<Page<Review>>(`/orders/reviews${queryString({ kind, q: search, sort, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE })}`),
    refetchInterval: 30_000,
  })
  const resolve = useMutation({
    mutationFn: (id: number) => apiRequest(`/alerts/${id}/resolve`, { method: "POST" }),
    onSuccess: () => { void queryClient.invalidateQueries({ queryKey: ["order-reviews"] }) },
    onError: (error: Error) => void message.error(error.message),
  })
  return <div className="page-stack">
    <PageHeader title={ru ? "Срочные сверки заказов" : "Order reviews"}
      actions={<Space><Link to="/sales/orders">{ru ? "Все заказы" : "All orders"}</Link>
        <Button icon={<ReloadOutlined />} onClick={() => void query.refetch()} aria-label={ru ? "Обновить" : "Refresh"} />
      </Space>} />
    <Space wrap>
      <Input.Search allowClear prefix={<SearchOutlined />} maxLength={100}
        placeholder={ru ? "Заказ, код EP или покупатель" : "Order, EP code or customer"}
        onSearch={(value) => { setSearch(value.trim()); setPage(1) }} />
      <Select<Kind> allowClear value={kind} style={{ width: 230 }}
        placeholder={ru ? "Все причины" : "All reasons"}
        options={Object.entries(labels).map(([value, label]) => ({ value: value as Kind, label }))}
        onChange={(value) => { setKind(value); setPage(1) }} />
      <Select<ReviewSort> value={sort} style={{ width: 180 }}
        aria-label={ru ? "Сортировка сверок" : "Sort reviews"}
        options={[
          { value: "priority", label: ru ? "По срочности" : "By urgency" },
          { value: "newest", label: ru ? "Сначала новые" : "Newest first" },
          { value: "oldest", label: ru ? "Сначала старые" : "Oldest first" },
        ]}
        onChange={(value) => { setSort(value); setPage(1) }} />
    </Space>
    {query.isError ? <Alert type="error" showIcon message={ru ? "Не удалось загрузить сверки" : "Could not load reviews"} /> : null}
    <Table<Review> rowKey="id" loading={query.isFetching} dataSource={query.data?.items}
      scroll={{ x: 915 }} locale={{ emptyText: ru ? "Открытых сверок нет" : "No open reviews" }}
      pagination={{ current: page, pageSize: PAGE_SIZE, total: query.data?.total, onChange: setPage, showSizeChanger: false }}
      columns={[
        { title: ru ? "Заказ и клиент" : "Order and customer", key: "order", width: 210, render: (_: unknown, row) =>
          <Space direction="vertical" size={2}>
            {row.order_id != null && row.order_code ? <OrderNumberLink locale={locale}
              order={{ id: row.order_id, order_code: row.order_code, moysklad_customerorder_number: row.moysklad_customerorder_number }} />
              : <Typography.Text type="secondary">{ru ? "Без заказа" : "No order"}</Typography.Text>}
            {row.customer_id && hasPermission("customers.read")
              ? <Link to={`/customers/${row.customer_id}`}>{row.customer_name || `#${row.customer_id}`}</Link>
              : row.customer_name}
            {row.is_paid ? <Tag color="green">{ru ? "Оплачен" : "Paid"}</Tag> : null}
          </Space> },
        { title: ru ? "Причина" : "Reason", key: "reason", render: (_: unknown, row) =>
          <Space direction="vertical" size={4}>
            <Tag color={kindColors[row.kind]}>{labels[row.kind]}</Tag>
            <Typography.Text strong>{ru ? row.title_ru : row.title_en}</Typography.Text>
            <Typography.Text style={{ overflowWrap: "anywhere" }}>{row.message}</Typography.Text>
          </Space> },
        { title: ru ? "Связанные записи" : "Linked records", key: "records", width: 205, render: (_: unknown, row) =>
          <Space direction="vertical" size={2}>
            {row.moysklad_customerorder_id ? <a href={msUrl("customerorder", row.moysklad_customerorder_id)} target="_blank" rel="noreferrer"><LinkOutlined /> {ru ? "Заказ МойСклад" : "MoySklad order"}</a> : null}
            {row.amocrm_url ? <a href={row.amocrm_url} target="_blank" rel="noreferrer"><LinkOutlined /> amoCRM</a> : null}
            {row.counterparty_ids.map((id) => <a key={id} href={msUrl("company", id)} target="_blank" rel="noreferrer"><LinkOutlined /> {ru ? "Карточка" : "Customer"} {id.slice(0, 8)}</a>)}
            {row.payment_invoice_id ? <Typography.Text copyable={{ text: row.payment_invoice_id }}>СБП: {row.payment_invoice_id}</Typography.Text> : null}
          </Space> },
        { title: ru ? "Обнаружено" : "Detected", key: "time", width: 155, render: (_: unknown, row) =>
          <Space direction="vertical" size={4}>
            <Typography.Text>{dateTime(row.last_occurred_at, locale)}</Typography.Text>
            {hasPermission("alerts.manage") ? <Popconfirm
              title={ru ? "Закрыть сверку?" : "Close review?"}
              description={ru ? "Это не меняет заказ, оплату или привязку." : "This does not change the order, payment, or customer link."}
              onConfirm={() => resolve.mutateAsync(row.id)}>
              <Button type="link" size="small" icon={<CheckOutlined />}>{ru ? "Закрыть" : "Close"}</Button>
            </Popconfirm> : null}
          </Space> },
      ]} />
  </div>
}
