import { EditOutlined, PlusOutlined } from "@ant-design/icons"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Alert, Button, Col, Drawer, Form, Input, InputNumber, Row, Select, Space, Switch, Table, Tag, Typography, message } from "antd"
import { useState } from "react"

import { apiRequest } from "../api/client"
import { LocalDateTimeInput } from "../components/LocalDateTimeInput"
import { PageHeader } from "../components/PageHeader"
import { QueryState } from "../components/QueryState"
import { useLanguage } from "../i18n/LanguageProvider"
import { money } from "../utils/format"

type Kind = "product" | "variant" | "category"
type Option = { value: number; label: string }
type Target = { kind: Kind; id: number; quantity: number }
type Promotion = {
  id: number; updated_at: string; title: string; public_text: string; enabled: boolean; priority: number;
  starts_at: string | null; ends_at: string | null;
  rules: { targets: Target[]; match: "any" | "all"; shipping: "none" | "free" | "amount"; stack: boolean;
    gift?: { variant_id?: number; product_id?: number; quantity: number; limit: number; budget?: number; per_quantity?: number };
    discount?: { kind: "percent" | "amount" | "bundle"; value: number; scope: "matched" | "cart" };
    bonus?: { kind: "amount" | "percent"; value: number; limit?: number }; [key: string]: unknown };
}
type FormData = Omit<Promotion, "id" | "updated_at"> & { gift_on?: boolean; gift_kind?: "product" | "variant"; discount_on?: boolean; bonus_on?: boolean }
type PreviewData = { applies: boolean; discount: string; delivery: string; total: string; gifts: { name: string; quantity: number }[] }
type FreeDeliverySettings = { enabled: boolean; minimum_subtotal: string }
type FreeDeliveryForm = { enabled: boolean; minimum_subtotal: number }
const initial: FormData = { title: "", public_text: "", enabled: false, priority: 0, starts_at: null, ends_at: null,
  rules: { match: "any", targets: [], shipping: "none", stack: false, min_quantity: 1, audience: "any" } }

function CatalogSelect({ kind, value, onChange, mode }: { kind: Kind; value?: number | number[];
  onChange?: (value: number | number[]) => void; mode?: "multiple" }) {
  const [search, setSearch] = useState("")
  const selected = Array.isArray(value) ? value : value == null ? [] : [value]
  const params = new URLSearchParams({ kind, q: search.trim() })
  for (const id of selected) params.append("selected", String(id))
  const { data, isFetching } = useQuery({ queryKey: ["checkout-promotion-options", params.toString()],
    queryFn: () => apiRequest<Option[]>(`/checkout-promotions/options?${params}`) })
  const options = [...(data || []), ...selected.filter(id => !data?.some(option => option.value === id)).map(id => ({ value: id, label: `#${id}` }))]
  return <Select showSearch filterOption={false} mode={mode} onSearch={setSearch} options={options}
    loading={isFetching} value={value} onChange={onChange} style={{ width: "100%" }} />
}

function payloadFor(form: FormData) {
  const { gift_on, gift_kind, discount_on, bonus_on, rules, starts_at, ends_at, title, public_text, priority, enabled } = form
  const gift = rules.gift ? { ...rules.gift, quantity: rules.gift.quantity ?? 1, limit: rules.gift.limit ?? 1,
    product_id: gift_kind !== "variant" ? rules.gift.product_id : null,
    variant_id: gift_kind === "variant" ? rules.gift.variant_id : null } : null
  return { title, public_text: public_text ?? "", priority: priority ?? 0, enabled,
    starts_at: starts_at ? new Date(starts_at).toISOString() : null,
    ends_at: ends_at ? new Date(ends_at).toISOString() : null,
    rules: { ...rules, min_quantity: rules.min_quantity ?? 1, min_cart: rules.min_cart ?? 0, min_matched: rules.min_matched ?? 0,
      shipping_amount: rules.shipping === "amount" ? rules.shipping_amount : null,
      gift: gift_on ? gift : null, discount: discount_on ? rules.discount : null, bonus: bonus_on ? rules.bonus : null } }
}

function FreeDeliverySection() {
  const { locale } = useLanguage()
  const l = (ru: string, en: string) => locale === "ru" ? ru : en
  const queryClient = useQueryClient()
  const queryKey = ["free-delivery-settings"]
  const url = "/checkout-promotions/free-delivery"
  const query = useQuery({ queryKey, queryFn: () => apiRequest<FreeDeliverySettings>(url) })
  const save = useMutation({
    mutationFn: (values: FreeDeliveryForm) => apiRequest<FreeDeliverySettings>(url, {
      method: "PUT", body: JSON.stringify(values),
    }),
    onSuccess: (settings) => {
      queryClient.setQueryData(queryKey, settings)
      void message.success(l("Настройка доставки сохранена", "Delivery settings saved"))
    },
    onError: (error: Error) => void message.error(error.message),
  })

  return <section aria-labelledby="free-delivery-title">
    <Typography.Title level={4} id="free-delivery-title">{l("Бесплатная доставка", "Free delivery")}</Typography.Title>
    <QueryState loading={query.isLoading} error={query.isError} onRetry={() => void query.refetch()} />
    {query.data && <Form<FreeDeliveryForm>
      key={`${query.data.enabled}:${query.data.minimum_subtotal}`}
      layout="vertical"
      initialValues={{ enabled: query.data.enabled, minimum_subtotal: Number(query.data.minimum_subtotal) }}
      onFinish={values => save.mutate(values)}
    >
      <Row gutter={16} align="bottom">
        <Col xs={24} sm={4} lg={3}>
          <Form.Item name="enabled" label={l("Включена", "Enabled")} valuePropName="checked">
            <Switch aria-label={l("Бесплатная доставка", "Free delivery")} disabled={save.isPending} />
          </Form.Item>
        </Col>
        <Col xs={24} sm={9} lg={6}>
          <Form.Item name="minimum_subtotal" label={l("Сумма товаров от, ₽", "Merchandise subtotal from, RUB")}
            rules={[{ required: true, type: "number", min: 0.01, max: 1000000,
              message: l("Введите сумму от 0,01 до 1 000 000 ₽", "Enter an amount from 0.01 to 1,000,000 RUB") }]}>
            <InputNumber min={0.01} max={1000000} precision={2} step={1000} style={{ width: "100%" }} disabled={save.isPending} />
          </Form.Item>
        </Col>
        <Col xs={24} sm={5} lg={4}>
          <Form.Item>
            <Button htmlType="submit" loading={save.isPending}>{l("Сохранить", "Save")}</Button>
          </Form.Item>
        </Col>
      </Row>
    </Form>}
  </section>
}

export function CheckoutPromotionsPage() {
  const { locale } = useLanguage()
  const l = (ru: string, en: string) => locale === "ru" ? ru : en
  const queryClient = useQueryClient()
  const query = useQuery({ queryKey: ["checkout-promotions"], queryFn: () => apiRequest<Promotion[]>("/checkout-promotions") })
  const [current, setCurrent] = useState<Promotion | "new" | null>(null)
  const [previewItem, setPreviewItem] = useState<number>()
  const [previewQuantity, setPreviewQuantity] = useState(1)
  const [previewDelivery, setPreviewDelivery] = useState(0)
  const [previewCity, setPreviewCity] = useState("")
  const [previewCountry, setPreviewCountry] = useState("RU")
  const [previewMode, setPreviewMode] = useState<"pickup" | "door">("pickup")
  const [previewProvider, setPreviewProvider] = useState<"CDEK" | "YANDEX">("CDEK")
  const [previewUser, setPreviewUser] = useState<number>()
  const [previewItems, setPreviewItems] = useState<{ variant_id: number; quantity: number }[]>([])
  const [form] = Form.useForm<FormData>()
  const targets = Form.useWatch(["rules", "targets"], form)
  const shipping = Form.useWatch(["rules", "shipping"], form)
  const showGift = Form.useWatch("gift_on", form)
  const giftKind = Form.useWatch("gift_kind", form) ?? "product"
  const showDiscount = Form.useWatch("discount_on", form)
  const showBonus = Form.useWatch("bonus_on", form)
  const choices = (values: [string | number, string][]) => values.map(([value, label]) => ({ value, label }))
  const types = choices([["product", l("Товар (все варианты)", "Product (all variants)")],
    ["variant", l("Конкретный вариант", "Specific variant")], ["category", l("Категория", "Category")]])

  const save = useMutation({ mutationFn: (values: FormData) => {
    const row = current && current !== "new" ? current : null
    return apiRequest<Promotion>(row ? `/checkout-promotions/${row.id}` : "/checkout-promotions", {
      method: row ? "PUT" : "POST", body: JSON.stringify({ ...payloadFor(values), ...(row && { expected_updated_at: row.updated_at }) }),
    })
  }, onSuccess: () => { setCurrent(null); void queryClient.invalidateQueries({ queryKey: ["checkout-promotions"] }); void message.success(l("Акция сохранена", "Promotion saved")) },
  onError: (error: Error) => void message.error(error.message) })

  const preview = useMutation({ mutationFn: (values: FormData) => apiRequest<PreviewData>("/checkout-promotions/preview", {
    method: "POST", body: JSON.stringify({ promotion: payloadFor(values), items: previewItems.length ? previewItems : [{ variant_id: previewItem, quantity: previewQuantity }],
      delivery: previewDelivery, user_id: previewUser ?? null, city: previewCity, country_code: previewCountry.toUpperCase(),
      provider: previewProvider, mode: previewMode }),
  }) })

  function edit(row: Promotion | "new") {
    form.resetFields()
    if (row === "new") form.setFieldsValue({ ...initial, gift_kind: "product" })
    else form.setFieldsValue({ title: row.title, public_text: row.public_text, priority: row.priority, enabled: row.enabled,
      starts_at: row.starts_at, ends_at: row.ends_at, rules: row.rules, gift_kind: row.rules.gift?.variant_id ? "variant" : "product",
      gift_on: !!row.rules.gift, discount_on: !!row.rules.discount, bonus_on: !!row.rules.bonus })
    preview.reset()
    setPreviewItems([])
    setCurrent(row)
  }

  const numberField = (name: string[], label: string, minimum = 0, precision = 0, required = false) =>
    <Form.Item name={name} label={label} rules={required ? [{ required: true }] : undefined}>
      <InputNumber min={minimum} precision={precision} style={{ width: "100%" }} />
    </Form.Item>

  return <div className="page-stack">
    <PageHeader title={l("Акции", "Promotions")} actions={<Button type="primary" icon={<PlusOutlined />} onClick={() => edit("new")}>{l("Добавить акцию", "New promotion")}</Button>} />
    <FreeDeliverySection />
    <QueryState loading={query.isLoading} error={query.isError} onRetry={() => void query.refetch()} />
    <Table<Promotion> rowKey="id" dataSource={query.data ?? []} scroll={{ x: 620 }} columns={[
      { title: l("Акция", "Promotion"), dataIndex: "title" },
      { title: l("Приоритет", "Priority"), dataIndex: "priority", width: 100 },
      { title: l("Статус", "Status"), key: "status", width: 140, render: (_, row) => {
        const now = Date.now()
        if (!row.enabled) return <Tag>{l("Выключена", "Disabled")}</Tag>
        if (row.ends_at && Date.parse(row.ends_at) <= now) return <Tag>{l("Завершена", "Ended")}</Tag>
        if (row.starts_at && Date.parse(row.starts_at) > now) return <Tag color="blue">{l("Запланирована", "Scheduled")}</Tag>
        return <Tag color="green">{l("Активна", "Active")}</Tag>
      } },
      { title: l("Действия", "Actions"), key: "edit", width: 140, render: (_, row) => <Button icon={<EditOutlined />} onClick={() => edit(row)}>{l("Открыть", "Open")}</Button> },
    ]} />

    <Drawer open={current !== null} destroyOnHidden width={760} title={current === "new" ? l("Новая акция", "New promotion") : current?.title}
      onClose={() => setCurrent(null)} footer={<Space><Button onClick={() => setCurrent(null)}>{l("Закрыть", "Close")}</Button>
        <Button type="primary" loading={save.isPending} onClick={() => form.submit()}>{l("Сохранить", "Save")}</Button></Space>}>
      <Form<FormData> form={form} layout="vertical" initialValues={initial} onFinish={values => save.mutate(values)}>
        <Form.Item name="title" label={l("Название", "Name")} rules={[{ required: true, max: 120 }]}><Input maxLength={120} /></Form.Item>
        <Form.Item name="public_text" label={l("Текст в карточке товара", "Product page copy")}><Input.TextArea rows={2} maxLength={750} /></Form.Item>
        <Typography.Title level={5}>{l("Условия", "Conditions")}</Typography.Title>
        <Form.Item name={["rules", "match"]} label={l("Совпадение товаров", "Product match")}>
          <Select options={choices([["any", l("Любой из выбранных", "Any selected item")], ["all", l("Все выбранные позиции", "All selected items")]])} />
        </Form.Item>
        <Form.List name={["rules", "targets"]}>{(fields, { add, remove }) => <>
          {fields.map(({ key, name }) => <Row gutter={8} key={key} align="middle">
            <Col xs={24} sm={8}><Form.Item name={[name, "kind"]} label={l("Тип", "Type")}><Select options={types} onChange={() => form.setFieldValue(["rules", "targets", name, "id"], undefined)} /></Form.Item></Col>
            <Col xs={24} sm={8}><Form.Item name={[name, "id"]} label={l("Позиция", "Item")} rules={[{ required: true }]}><CatalogSelect kind={targets?.[name]?.kind ?? "product"} /></Form.Item></Col>
            <Col xs={12} sm={4}><Form.Item name={[name, "quantity"]} label={l("От, шт.", "Min. qty")} rules={[{ required: true }]}><InputNumber min={1} max={100} precision={0} /></Form.Item></Col>
            <Col xs={12} sm={4}><Button type="link" danger onClick={() => remove(name)}>{l("Убрать", "Remove")}</Button></Col>
          </Row>)}
          <Button icon={<PlusOutlined />} onClick={() => add({ kind: "product", quantity: 1 })}>{l("Добавить условие по товару", "Add product condition")}</Button>
        </>}</Form.List>
        <Form.Item name={["rules", "excluded_variant_ids"]} label={l("Исключённые SKU", "Excluded SKUs")}><CatalogSelect kind="variant" mode="multiple" /></Form.Item>
        <Row gutter={12}>
          <Col xs={24} sm={8}>{numberField(["rules", "min_quantity"], l("Минимум подходящих, шт.", "Minimum matched quantity"), 1)}</Col>
          <Col xs={24} sm={8}>{numberField(["rules", "min_cart"], l("Сумма корзины от, ₽", "Basket total from, RUB"), 0, 2)}</Col>
          <Col xs={24} sm={8}>{numberField(["rules", "min_matched"], l("Сумма подходящих от, ₽", "Matched total from, RUB"), 0, 2)}</Col>
        </Row>
        <Row gutter={12}>
          <Col xs={24} sm={12}><Form.Item name={["rules", "countries"]} label={l("Коды стран (RU, KZ)", "Country codes (RU, KZ)")}><Select mode="tags" /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name={["rules", "cities"]} label={l("Города", "Cities")}><Select mode="tags" /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name={["rules", "delivery_providers"]} label={l("Службы доставки", "Carriers")}><Select mode="multiple" options={choices([["CDEK", l("СДЭК", "CDEK")], ["YANDEX", l("Яндекс", "Yandex")]])} /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name={["rules", "delivery_modes"]} label={l("Способы доставки", "Delivery methods")}><Select mode="multiple" options={choices([["pickup", l("ПВЗ", "Pickup")], ["door", l("Курьер", "Courier")]])} /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name={["rules", "audience"]} label={l("Покупатель", "Customer")}><Select options={choices([["any", l("Все", "All")], ["first", l("Первый заказ", "First order")], ["returning", l("Повторный заказ", "Returning")]])} /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name={["rules", "program"]} label={l("Программа лояльности", "Loyalty program")}><Select allowClear options={choices([[0, l("Нулевая", "None")], [1, l("Накопительная", "Cashback")], [2, l("Реферальная", "Referral")]])} /></Form.Item></Col>
        </Row>
        <Typography.Title level={5}>{l("Выгоды", "Rewards")}</Typography.Title>
        <Form.Item name={["rules", "shipping"]} label={l("Доставка", "Delivery")}><Select options={choices([["none", l("Обычная цена", "Regular price")], ["free", l("Бесплатная", "Free")], ["amount", l("Скидка в рублях", "Fixed reduction")]])} /></Form.Item>
        {shipping === "amount" && numberField(["rules", "shipping_amount"], l("Скидка на доставку, ₽", "Delivery reduction, RUB"), 0.01, 2, true)}
        <Form.Item name="gift_on" label={l("Подарок", "Gift")} valuePropName="checked"><Switch /></Form.Item>
        {showGift && <>
          <Form.Item name="gift_kind" label={l("Выбор подарка", "Gift selection")}>
            <Select options={choices([["product", l("Любой доступный вариант товара", "Any available product variant")],
              ["variant", l("Конкретный вариант", "Specific variant")]])} />
          </Form.Item>
          <Form.Item key={giftKind} name={["rules", "gift", giftKind === "variant" ? "variant_id" : "product_id"]}
            label={l("Какой товар подарить", "Gift item")} rules={[{ required: true }]}><CatalogSelect kind={giftKind} /></Form.Item>
          <Row gutter={12}>
            <Col xs={24} sm={12}>{numberField(["rules", "gift", "quantity"], l("Количество за применение", "Quantity per award"), 1)}</Col>
            <Col xs={24} sm={12}>{numberField(["rules", "gift", "per_quantity"], l("За каждые N подходящих товаров", "Per N matched units"), 1)}</Col>
            <Col xs={24} sm={12}>{numberField(["rules", "gift", "limit"], l("Максимум на заказ", "Per-order maximum"), 1)}</Col>
            <Col xs={24} sm={12}>{numberField(["rules", "gift", "budget"], l("Всего подарков по акции", "Total gifts available"), 1)}</Col>
          </Row>
        </>}
        <Form.Item name="discount_on" label={l("Скидка на товары / комплект", "Merchandise / bundle discount")} valuePropName="checked"><Switch /></Form.Item>
        {showDiscount && <Row gutter={12}>
          <Col xs={24} sm={8}><Form.Item name={["rules", "discount", "kind"]} label={l("Вид скидки", "Discount type")} rules={[{ required: true }]}><Select options={choices([["percent", "%"], ["amount", l("Рубли", "RUB")], ["bundle", l("Цена комплекта", "Bundle price")]])} /></Form.Item></Col>
          <Col xs={24} sm={8}>{numberField(["rules", "discount", "value"], l("Размер", "Value"), 0, 2, true)}</Col>
          <Col xs={24} sm={8}><Form.Item name={["rules", "discount", "scope"]} label={l("Для каких товаров", "Scope")}><Select options={choices([["matched", l("Подходящие", "Matched")], ["cart", l("Вся корзина", "Whole basket")]])} /></Form.Item></Col>
        </Row>}
        <Form.Item name="bonus_on" label={l("Бонусные рубли после отгрузки", "Bonus rubles after shipment")} valuePropName="checked"><Switch /></Form.Item>
        {showBonus && <Row gutter={12}>
          <Col xs={24} sm={8}><Form.Item name={["rules", "bonus", "kind"]} label={l("Начисление", "Credit type")} rules={[{ required: true }]}><Select options={choices([["amount", l("Рубли", "RUB")], ["percent", "%"]])} /></Form.Item></Col>
          <Col xs={24} sm={8}>{numberField(["rules", "bonus", "value"], l("Размер", "Value"), 0.01, 2, true)}</Col>
          <Col xs={24} sm={8}>{numberField(["rules", "bonus", "limit"], l("Максимум, ₽", "Cap, RUB"), 1)}</Col>
        </Row>}
        <Typography.Title level={5}>{l("Управление", "Controls")}</Typography.Title>
        <Row gutter={12}>
          <Col xs={24} sm={12}><Form.Item name="starts_at" label={l("Начало", "Starts")}><LocalDateTimeInput /></Form.Item></Col>
          <Col xs={24} sm={12}><Form.Item name="ends_at" label={l("Окончание", "Ends")}><LocalDateTimeInput /></Form.Item></Col>
          <Col xs={24} sm={8}>{numberField(["rules", "per_buyer_limit"], l("Раз на покупателя", "Uses per customer"), 1)}</Col>
          <Col xs={24} sm={8}>{numberField(["rules", "use_limit"], l("Всего применений", "Total uses"), 1)}</Col>
          <Col xs={24} sm={8}>{numberField(["priority"], l("Приоритет", "Priority"), -1000)}</Col>
        </Row>
        <Space size="large">
          <Form.Item name="enabled" label={l("Включена", "Enabled")} valuePropName="checked"><Switch /></Form.Item>
          <Form.Item name={["rules", "stack"]} label={l("Сочетать с другими акциями", "Combine with other promotions")} valuePropName="checked"><Switch /></Form.Item>
        </Space>
      </Form>
      <Typography.Title level={5}>{l("Тестовая корзина", "Test basket")}</Typography.Title>
      <Space wrap style={{ marginBottom: 12 }}>
        <div style={{ width: 250 }}><CatalogSelect kind="variant" value={previewItem} onChange={value => setPreviewItem(Number(value))} /></div>
        <InputNumber aria-label={l("Количество", "Quantity")} min={1} max={100} value={previewQuantity} onChange={n => setPreviewQuantity(n || 1)} />
        <Button icon={<PlusOutlined />} disabled={!previewItem} onClick={() => { if (previewItem) setPreviewItems(items => [...items, { variant_id: previewItem, quantity: previewQuantity }]) }}>{l("В корзину", "Add to basket")}</Button>
        {previewItems.map((item, index) => <Tag key={`${item.variant_id}-${index}`} closable onClose={() => setPreviewItems(items => items.filter((_, i) => i !== index))}>#{item.variant_id} × {item.quantity}</Tag>)}
      </Space>
      <Space wrap style={{ marginBottom: 12 }}>
        <Input style={{ width: 62 }} aria-label={l("Страна", "Country")} maxLength={2} value={previewCountry} onChange={e => setPreviewCountry(e.target.value)} />
        <Input style={{ width: 150 }} placeholder={l("Город", "City")} value={previewCity} onChange={e => setPreviewCity(e.target.value)} />
        <Select value={previewProvider} onChange={setPreviewProvider} options={choices([["CDEK", l("СДЭК", "CDEK")], ["YANDEX", l("Яндекс", "Yandex")]])} />
        <Select value={previewMode} onChange={setPreviewMode} options={choices([["pickup", l("ПВЗ", "Pickup")], ["door", l("Курьер", "Courier")]])} />
        <InputNumber aria-label={l("Тариф доставки", "Carrier price")} min={0} addonAfter="₽" value={previewDelivery} onChange={n => setPreviewDelivery(n || 0)} />
        <InputNumber min={1} placeholder={l("ID покупателя", "Customer ID")} value={previewUser} onChange={n => setPreviewUser(n ?? undefined)} />
        <Button loading={preview.isPending} disabled={!previewItem && !previewItems.length}
          onClick={() => void form.validateFields().then(values => preview.mutate(values)).catch(() => undefined)}>{l("Рассчитать", "Calculate")}</Button>
      </Space>
      {preview.data ? <Alert type={preview.data.applies ? "success" : "info"} showIcon title={preview.data.applies ? l("Акция применяется", "Promotion applies") : l("Акция не применяется", "Promotion does not apply")}
        description={`${l("Скидка", "Discount")}: ${money(preview.data.discount, "RUB", locale)}. ${l("Доставка", "Delivery")}: ${money(preview.data.delivery, "RUB", locale)}. ${l("Итого", "Total")}: ${money(preview.data.total, "RUB", locale)}. ${preview.data.gifts.map(gift => `${gift.name} × ${gift.quantity}`).join(", ")}`} /> : null}
      {preview.error ? <Alert type="error" showIcon title={preview.error.message} /> : null}
    </Drawer>
  </div>
}
