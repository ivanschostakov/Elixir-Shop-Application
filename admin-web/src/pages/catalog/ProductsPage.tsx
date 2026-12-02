import { EditOutlined, LockOutlined, SearchOutlined, UploadOutlined } from "@ant-design/icons"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Avatar, Button, Card, Drawer, Form, Image, Input, InputNumber, Select, Space, Switch, Table, Tag, Typography, Upload, message } from "antd"
import { useEffect, useState } from "react"
import { useSearchParams } from "react-router-dom"
import { apiRequest, queryString } from "../../api/client"
import type { CatalogStockSettings, Category, Page, Product } from "../../api/types"
import { useAuth } from "../../auth/AuthProvider"
import { PageHeader } from "../../components/PageHeader"
import { parseVisibleColumns, TableToolbar, type TableColumnOption } from "../../components/TableToolbar"
import { useLanguage } from "../../i18n/LanguageProvider"
import { money } from "../../utils/format"
import { resolveAdminMediaUrl } from "../../utils/media"

type MerchandiseForm = {
  description: string | null
  usage: string | null
  expiration: string | null
  priority: number
  is_new_manual: boolean
  discount_percent: number
  stock_reduction_override: number | null
  category_ids: number[]
}

type StockSettingsForm = {
  enabled: boolean
  reduction: number
}

export function ProductsPage() {
  const { locale } = useLanguage()
  const { hasPermission } = useAuth()
  const canManage = hasPermission("catalog.merchandise")
  const client = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const search = searchParams.get("q") || ""
  const archived = searchParams.get("archived") === "true"
  const lowStock = searchParams.get("low_stock") === "true"
  const productId = Number(searchParams.get("product_id") || 0) || undefined
  const page = Math.max(Number(searchParams.get("page") || 1) || 1, 1)
  const [selected, setSelected] = useState<Product | null>(null)
  const [selectedRowKeys, setSelectedRowKeys] = useState<React.Key[]>([])
  const [form] = Form.useForm<MerchandiseForm>()
  const [stockSettingsForm] = Form.useForm<StockSettingsForm>()
  const pageSize = 50
  const updateFilters = (values: Record<string, string | number | undefined>) => {
    setSearchParams((current) => {
      const next = new URLSearchParams(current)
      Object.entries(values).forEach(([key, value]) => {
        if (value === undefined || value === "" || (key === "page" && value === 1)) next.delete(key)
        else next.set(key, String(value))
      })
      return next
    })
  }
  const query = useQuery({ queryKey: ["products", search, archived, lowStock, page], queryFn: () => apiRequest<Page<Product>>(`/products${queryString({ q: search, archived: archived || undefined, low_stock: lowStock || undefined, limit: pageSize, offset: (page - 1) * pageSize })}`) })
  const productDetails = useQuery({ queryKey: ["product", productId], queryFn: () => apiRequest<Product>(`/products/${productId}`), enabled: Boolean(productId) })
  const categories = useQuery({ queryKey: ["categories-all"], queryFn: () => apiRequest<Page<Category>>("/categories?limit=200&offset=0") })
  const stockSettings = useQuery({
    queryKey: ["catalog-stock-settings"],
    queryFn: () => apiRequest<CatalogStockSettings>("/products/stock-visibility/settings"),
  })
  useEffect(() => {
    if (!productId) {
      setSelected(null)
      return
    }
    const product = productDetails.data || query.data?.items.find((item) => item.id === productId)
    if (product && selected?.id !== product.id) setSelected(product)
  }, [productDetails.data, productId, query.data?.items, selected?.id])
  useEffect(() => {
    if (selected) {
      form.setFieldsValue({
        description: selected.description,
        usage: selected.usage,
        expiration: selected.expiration,
        priority: selected.priority,
        is_new_manual: selected.is_new_manual,
        discount_percent: Number(selected.discount_percent),
        stock_reduction_override: selected.stock_reduction_override,
        category_ids: selected.category_ids,
      })
    }
  }, [form, selected])
  useEffect(() => {
    if (stockSettings.data) {
      stockSettingsForm.setFieldsValue({
        enabled: stockSettings.data.enabled,
        reduction: stockSettings.data.reduction,
      })
    }
  }, [stockSettings.data, stockSettingsForm])
  const update = useMutation({
    mutationFn: (values: MerchandiseForm) => apiRequest<Product>(`/products/${selected?.id}/merchandise`, { method: "PATCH", body: JSON.stringify({ ...values, expected_updated_at: selected?.updated_at }) }),
    onSuccess: () => {
      setSelected(null)
      updateFilters({ product_id: undefined })
      void client.invalidateQueries({ queryKey: ["products"] })
      void client.invalidateQueries({ queryKey: ["product", productId] })
      void message.success(locale === "ru" ? "Карточка товара обновлена" : "Product updated")
    },
    onError: (error: Error) => void message.error(error.message),
  })
  const uploadImage = useMutation({
    mutationFn: ({ file, variantId }: { file: File; variantId?: number }) => {
      const body = new FormData()
      body.append("file", file)
      const path = variantId
        ? `/products/${selected?.id}/variants/${variantId}/image`
        : `/products/${selected?.id}/image`
      return apiRequest<Product>(path, { method: "POST", body })
    },
    onSuccess: (product) => {
      setSelected(product)
      void client.invalidateQueries({ queryKey: ["products"] })
      void message.success(locale === "ru" ? "Изображение загружено" : "Image uploaded")
    },
    onError: (error: Error) => void message.error(error.message),
  })
  const updateStockSettings = useMutation({
    mutationFn: (values: StockSettingsForm) => apiRequest<CatalogStockSettings>("/products/stock-visibility/settings", {
      method: "PUT",
      body: JSON.stringify(values),
    }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["catalog-stock-settings"] })
      void client.invalidateQueries({ queryKey: ["products"] })
      void message.success(locale === "ru" ? "Настройка отображаемых остатков сохранена" : "Displayed stock settings saved")
    },
    onError: (error: Error) => void message.error(error.message),
  })
  const updateVisibility = useMutation({
    mutationFn: ({ product, visible }: { product: Product; visible: boolean }) => apiRequest<Product>(`/products/${product.id}/visibility`, {
      method: "PATCH",
      body: JSON.stringify({ is_visible_in_app: visible, expected_updated_at: product.updated_at }),
    }),
    onSuccess: (product) => {
      client.setQueryData(["product", product.id], product)
      setSelected((current) => current?.id === product.id ? product : current)
      void message.success(product.is_visible_in_app
        ? locale === "ru" ? "Товар показывается в приложении" : "Product shown in app"
        : locale === "ru" ? "Товар скрыт из приложения" : "Product hidden from app")
    },
    onError: (error: Error) => void message.error(error.message),
    onSettled: async (_data, _error, { product }) => {
      await Promise.all([
        client.invalidateQueries({ queryKey: ["products"] }),
        client.invalidateQueries({ queryKey: ["product", product.id] }),
      ])
    },
  })
  const copy = locale === "ru"
    ? { title: "Товары", description: "Данные МойСклад и локальное оформление витрины", search: "Название или SKU", archived: "Показать архив", lowStock: "Только низкие остатки", product: "Товар", source: "Источник", stock: "Остаток", stockShown: "На витрине", stockActual: "Фактически", stockSettings: "Настройки каталога", stockSettingsHint: "Настройте отображаемые остатки. Данные МойСклад не изменяются.", stockEnabled: "Включить занижение", stockReduction: "Вычитать по умолчанию, шт.", stockOverride: "Индивидуально вычитать, шт.", stockOverrideHint: "Оставьте пустым, чтобы использовать общее значение. Укажите 0, чтобы отключить занижение только для этого товара.", price: "Цена", priority: "Приоритет", state: "Статус", edit: "Оформление", drawer: "Оформление товара", locked: "Название, SKU, цены и фактические остатки синхронизируются из МойСклад", descriptionField: "Описание", usage: "Применение", expiration: "Срок годности", categories: "Категории", newManual: "Пометить как «Новинка»", newManualHint: "Метка «Новинка» управляется только вручную.", discount: "Скидка на товар, %", discountHint: "Если у категории скидка выше, на витрине применяется более выгодная скидка.", save: "Сохранить", active: "Активен", out: "Нет в наличии", archivedState: "В архиве", newLabel: "Новинка", mainImage: "Основное изображение", variantImages: "Изображения вариантов", upload: "Загрузить", imageHint: "JPEG, PNG или WEBP до 10 МБ. Изображение будет сохранено в PNG." }
    : { title: "Products", description: "MoySklad data and local storefront content", search: "Name or SKU", archived: "Show archived", lowStock: "Low stock only", product: "Product", source: "Source", stock: "Stock", stockShown: "Storefront", stockActual: "Actual", stockSettings: "Catalog settings", stockSettingsHint: "Configure displayed stock. MoySklad data is not changed.", stockEnabled: "Enable reduction", stockReduction: "Default subtraction", stockOverride: "Custom subtraction, units", stockOverrideHint: "Leave empty to use the global value. Enter 0 to disable reduction for this product only.", price: "Price", priority: "Priority", state: "Status", edit: "Merchandising", drawer: "Product merchandising", locked: "Name, SKU, prices and actual stock are synchronized from MoySklad", descriptionField: "Description", usage: "Usage", expiration: "Expiration", categories: "Categories", newManual: "Mark as New", newManualHint: "The New label is controlled manually only.", discount: "Product discount, %", discountHint: "If a category discount is higher, the better discount is shown in the storefront.", save: "Save", active: "Active", out: "Out of stock", archivedState: "Archived", newLabel: "New", mainImage: "Main image", variantImages: "Variant images", upload: "Upload", imageHint: "JPEG, PNG or WEBP up to 10 MB. The image will be stored as PNG." }
  const openProduct = (product: Product) => {
    setSelected(product)
    updateFilters({ product_id: product.id })
  }
  const closeProduct = () => {
    setSelected(null)
    updateFilters({ product_id: undefined })
  }
  const visibilityCopy = locale === "ru"
    ? { title: "Показ в приложении", shown: "Показывается", hidden: "Скрыт" }
    : { title: "Shown in app", shown: "Shown", hidden: "Hidden" }
  const tableColumns = [
    { title: copy.product, key: "product", minWidth: 190, render: (_: unknown, row: Product) => <Space><Avatar shape="square" size={48} src={resolveAdminMediaUrl(row.image_url)} icon={<ProductFallback />} /><div className="table-primary"><strong>{row.name}</strong><small>{row.sku}</small><Space size={4} wrap>{row.is_new ? <Tag color="cyan">{copy.newLabel}</Tag> : null}{Number(row.effective_discount_percent) > 0 ? <Tag color="volcano">−{Number(row.effective_discount_percent)}%</Tag> : null}</Space></div></Space> },
    { title: copy.source, key: "source", render: () => <Tag bordered={false}>МойСклад</Tag> },
    { title: copy.stock, key: "stock", render: (_: unknown, row: Product) => <div className="table-primary"><strong>{copy.stockShown}: {row.variants.reduce((sum, variant) => sum + variant.display_stock, 0)}</strong><small>{copy.stockActual}: {row.variants.reduce((sum, variant) => sum + variant.stock, 0)} · −{row.effective_stock_reduction}</small></div> },
    { title: copy.price, key: "price", render: (_: unknown, row: Product) => row.variants.length ? `${money(Math.min(...row.variants.map((variant) => Number(variant.price))), "RUB", locale)} — ${money(Math.max(...row.variants.map((variant) => Number(variant.price))), "RUB", locale)}` : "—" },
    { title: copy.priority, dataIndex: "priority", key: "priority", align: "center" as const },
    { title: visibilityCopy.title, key: "visibility", render: (_: unknown, row: Product) => canManage ? <Space><Switch aria-label={`${visibilityCopy.title}: ${row.name}`} checked={row.is_visible_in_app} disabled={updateVisibility.isPending || update.isPending || uploadImage.isPending} loading={updateVisibility.isPending && updateVisibility.variables?.product.id === row.id} onChange={(visible) => updateVisibility.mutate({ product: row, visible })} /><span>{row.is_visible_in_app ? visibilityCopy.shown : visibilityCopy.hidden}</span></Space> : <Tag color={row.is_visible_in_app ? "green" : "default"}>{row.is_visible_in_app ? visibilityCopy.shown : visibilityCopy.hidden}</Tag> },
    { title: copy.state, key: "state", render: (_: unknown, row: Product) => <Space><Tag color={row.archived ? "default" : row.in_stock ? "green" : "orange"}>{row.archived ? copy.archivedState : row.in_stock ? copy.active : copy.out}</Tag></Space> },
    { title: "", key: "edit", align: "right" as const, render: (_: unknown, row: Product) => canManage ? <Button icon={<EditOutlined />} disabled={updateVisibility.isPending} onClick={() => openProduct(row)}>{copy.edit}</Button> : null },
  ]
  const columnOptions: TableColumnOption[] = [
    { key: "product", label: copy.product, exportKeys: ["sku", "name"] },
    { key: "source", label: copy.source },
    { key: "stock", label: copy.stock, exportKeys: ["stock"] },
    { key: "price", label: copy.price, exportKeys: ["price"] },
    { key: "priority", label: copy.priority, exportKeys: ["priority"] },
    { key: "visibility", label: visibilityCopy.title },
    { key: "state", label: copy.state, exportKeys: ["in_stock", "archived"] },
    { key: "edit", label: copy.edit },
  ]
  const visibleColumns = parseVisibleColumns(searchParams.get("columns"), columnOptions.map((column) => column.key))
  const viewState = Object.fromEntries(Array.from(searchParams.entries()).filter(([key]) => !["page", "product_id"].includes(key)))

  return (
    <div className="page-stack">
      <PageHeader title={copy.title} description={copy.description} />
      <Card title={copy.stockSettings} style={{ marginBottom: 16 }}>
        <Typography.Paragraph type="secondary">{copy.stockSettingsHint}</Typography.Paragraph>
        <Form form={stockSettingsForm} layout="inline" requiredMark={false}>
          <Form.Item name="enabled" valuePropName="checked" label={copy.stockEnabled}>
            <Switch checkedChildren={copy.active} unCheckedChildren={locale === "ru" ? "Выключено" : "Off"} />
          </Form.Item>
          <Form.Item name="reduction" label={copy.stockReduction} rules={[{ required: true }]}>
            <InputNumber min={0} max={1_000_000} />
          </Form.Item>
          <Form.Item>
            <Button type="primary" loading={updateStockSettings.isPending} disabled={!canManage} onClick={() => void stockSettingsForm.validateFields().then((values) => updateStockSettings.mutate(values))}>{copy.save}</Button>
          </Form.Item>
        </Form>
      </Card>
      <Card className="filter-card"><Space wrap><Input allowClear prefix={<SearchOutlined />} placeholder={copy.search} value={search} onChange={(event) => updateFilters({ q: event.target.value, page: 1 })} /><Space><Switch checked={archived} onChange={(value) => updateFilters({ archived: value ? "true" : undefined, page: 1 })} />{copy.archived}</Space><Space><Switch checked={lowStock} onChange={(value) => updateFilters({ low_stock: value ? "true" : undefined, page: 1 })} />{copy.lowStock}</Space></Space></Card>
      <TableToolbar
        resource="products"
        columns={columnOptions}
        visibleColumns={visibleColumns}
        onVisibleColumnsChange={(keys) => updateFilters({ columns: keys.length === columnOptions.length ? undefined : keys.join(","), page: 1 })}
        viewState={viewState}
        onApplyViewState={(state) => { setSelectedRowKeys([]); setSearchParams(state) }}
        exportFilters={{ q: search, archived: archived || undefined, low_stock: lowStock || undefined }}
        selectedIds={selectedRowKeys.map(Number)}
        onClearSelection={() => setSelectedRowKeys([])}
      />
      <Table<Product>
        className="catalog-products-table"
        rowKey="id"
        loading={query.isLoading}
        dataSource={query.data?.items}
        rowSelection={{ selectedRowKeys, preserveSelectedRowKeys: true, onChange: setSelectedRowKeys }}
        pagination={{ current: page, pageSize, total: query.data?.total, showSizeChanger: false, onChange: (nextPage) => updateFilters({ page: nextPage }) }}
        expandable={{
          rowExpandable: (product) => product.variants.length > 0,
          expandedRowRender: (product) => (
            // A separate container avoids Ant Design's negative margins on direct nested tables.
            <div className="catalog-variants">
              <Table<Product["variants"][number]>
                rowKey="id"
                pagination={false}
                size="small"
                scroll={{ x: 640 }}
                dataSource={product.variants}
                columns={[
                  { title: "SKU", dataIndex: "sku" },
                  { title: locale === "ru" ? "Вариант" : "Variant", dataIndex: "name" },
                  { title: copy.stockActual, dataIndex: "stock" },
                  { title: copy.stockShown, dataIndex: "display_stock" },
                  { title: copy.price, dataIndex: "price", render: (value: string) => money(value, "RUB", locale) },
                  { title: copy.state, dataIndex: "archived", render: (value: boolean) => <Tag color={value ? "default" : "green"}>{value ? copy.archivedState : copy.active}</Tag> },
                ]}
              />
            </div>
          ),
        }}
        columns={tableColumns.filter((column) => visibleColumns.includes(String(column.key)))}
      />
      <Drawer width={620} open={Boolean(selected)} onClose={closeProduct} title={copy.drawer} extra={canManage ? <Button type="primary" loading={update.isPending} onClick={() => void form.validateFields().then((values) => update.mutate(values))}>{copy.save}</Button> : null}>
        {selected ? <>
          <div className="source-lock"><LockOutlined /><div><strong>{selected.name}</strong><span>{copy.locked}</span></div></div>
          <Typography.Title level={5}>{copy.mainImage}</Typography.Title>
          <Space align="start" style={{ marginBottom: 8 }}>
            <Image width={112} height={112} style={{ objectFit: "contain", borderRadius: 10 }} src={resolveAdminMediaUrl(selected.image_url)} />
            <Upload
              disabled={!canManage}
              accept="image/jpeg,image/png,image/webp"
              maxCount={1}
              showUploadList={false}
              customRequest={({ file, onSuccess, onError }) => {
                uploadImage.mutate(
                  { file: file as File },
                  { onSuccess: () => onSuccess?.({}), onError: (error) => onError?.(error as Error) },
                )
              }}
            >
              <Button icon={<UploadOutlined />} loading={uploadImage.isPending} disabled={!canManage}>{copy.upload}</Button>
            </Upload>
          </Space>
          <Typography.Paragraph type="secondary">{copy.imageHint}</Typography.Paragraph>
          <Typography.Title level={5}>{copy.variantImages}</Typography.Title>
          <Space direction="vertical" style={{ width: "100%", marginBottom: 20 }}>
            {selected.variants.map((variant) => (
              <div key={variant.id} className="product-variant-image-row">
                <Image width={56} height={56} style={{ objectFit: "contain", borderRadius: 8 }} src={resolveAdminMediaUrl(variant.image_url)} />
                <div className="table-primary"><strong>{variant.name}</strong><small>{variant.sku || "—"}</small></div>
                <Upload
                  disabled={!canManage}
                  accept="image/jpeg,image/png,image/webp"
                  maxCount={1}
                  showUploadList={false}
                  customRequest={({ file, onSuccess, onError }) => {
                    uploadImage.mutate(
                      { file: file as File, variantId: variant.id },
                      { onSuccess: () => onSuccess?.({}), onError: (error) => onError?.(error as Error) },
                    )
                  }}
                >
                  <Button size="small" icon={<UploadOutlined />} disabled={!canManage}>{copy.upload}</Button>
                </Upload>
              </div>
            ))}
          </Space>
          <Form form={form} layout="vertical" requiredMark={false} disabled={!canManage}>
            <Form.Item name="description" label={copy.descriptionField}><Input.TextArea rows={7} /></Form.Item>
            <Form.Item name="usage" label={copy.usage}><Input.TextArea rows={5} /></Form.Item>
            <Form.Item name="expiration" label={copy.expiration}><Input.TextArea rows={3} /></Form.Item>
            <Form.Item name="priority" label={copy.priority} rules={[{ required: true }]}><InputNumber min={0} style={{ width: "100%" }} /></Form.Item>
            <Form.Item name="is_new_manual" label={copy.newManual} extra={copy.newManualHint} valuePropName="checked"><Switch /></Form.Item>
            <Form.Item name="discount_percent" label={copy.discount} extra={copy.discountHint} rules={[{ required: true }]}><InputNumber min={0} max={100} precision={2} addonAfter="%" style={{ width: "100%" }} /></Form.Item>
            <Form.Item name="stock_reduction_override" label={copy.stockOverride} extra={copy.stockOverrideHint}><InputNumber min={0} max={1_000_000} placeholder={String(selected.effective_stock_reduction)} style={{ width: "100%" }} /></Form.Item>
            <Form.Item name="category_ids" label={copy.categories}><Select mode="multiple" optionFilterProp="label" options={(categories.data?.items || []).map((category) => ({ value: category.id, label: category.name }))} /></Form.Item>
          </Form>
        </> : null}
      </Drawer>
    </div>
  )
}

function ProductFallback() {
  return <Typography.Text>P</Typography.Text>
}
