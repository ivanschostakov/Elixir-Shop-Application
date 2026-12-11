import { LocalDateTimeInput } from "../../components/LocalDateTimeInput"
import { BarChartOutlined, EditOutlined, PlusOutlined, UploadOutlined } from "@ant-design/icons"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Alert, Button, Card, Col, Descriptions, Form, Image, Input, InputNumber, Modal, Row, Select, Space, Statistic, Table, Tag, Upload, message } from "antd"
import { useEffect, useState } from "react"
import { apiRequest } from "../../api/client"
import type { Banner, BannerStats, BannerUpload, Page } from "../../api/types"
import { InternalLinkGuide } from "../../components/InternalLinkGuide"
import { MetricLineChart } from "../../components/MetricLineChart"
import { PageHeader } from "../../components/PageHeader"
import { useLanguage } from "../../i18n/LanguageProvider"
import { buildPromotionBannerLink, getPromotionBannerIds, internalAppLinkValidator } from "../../utils/internalLinks"
import { dateTime } from "../../utils/format"
import { resolveAdminMediaUrl } from "../../utils/media"
import { MediaThumbnail } from "../../components/MediaThumbnail"

type BannerForm = {
  image_path: string | null
  desktop_image_path: string | null
  mobile_image_path: string | null
  title: string | null
  inner_link: string | null
  outer_link: string | null
  priority: number
  archived: boolean
  status: Banner["status"]
  starts_at: string | null
  ends_at: string | null
  audience_json_text: string
}

type UploadOptions = {
  file: string | Blob
  onSuccess?: (body: unknown) => void
  onError?: (error: Error) => void
}

const emptyBanner: BannerForm = {
  image_path: "",
  desktop_image_path: "",
  mobile_image_path: "",
  title: "",
  inner_link: "",
  outer_link: "",
  priority: 0,
  archived: false,
  status: "draft",
  starts_at: null,
  ends_at: null,
  audience_json_text: "{}",
}

function toLocalInputValue(value: string | null) {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  const offset = date.getTimezoneOffset()
  return new Date(date.getTime() - offset * 60_000).toISOString().slice(0, 16)
}

function toIsoOrNull(value: string | null | undefined) {
  if (!value) return null
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

function parseJsonObject(value: string, invalidMessage: string) {
  try {
    const parsed = JSON.parse(value || "{}") as unknown
    if (!parsed || Array.isArray(parsed) || typeof parsed !== "object") throw new Error(invalidMessage)
    return parsed as Record<string, unknown>
  } catch {
    throw new Error(invalidMessage)
  }
}

export function BannersPage() {
  const { locale } = useLanguage()
  const client = useQueryClient()
  const [editing, setEditing] = useState<Banner | "new" | null>(null)
  const [statusFilter, setStatusFilter] = useState<string | undefined>()
  const [uploading, setUploading] = useState(0)
  const [statsBanner, setStatsBanner] = useState<Banner | null>(null)
  const [form] = Form.useForm<BannerForm>()
  const values = Form.useWatch([], form)
  const promotionOptions = useQuery({
    queryKey: ["banner-promotion-options"],
    queryFn: () => apiRequest<{ value: number; label: string }[]>("/banners/promotion-options"),
    enabled: editing !== null,
  })
  const copy = locale === "ru"
    ? {
      title: "Баннеры", description: "Промо-блоки витрины: черновики, расписание, предпросмотр, показы и клики.", add: "Добавить", image: "Основное изображение",
      desktop: "Изображение для компьютера", mobile: "Изображение для телефона", upload: "Загрузить", bannerTitle: "Заголовок", inner: "Внутренняя ссылка", outer: "Внешняя ссылка",
      priority: "Приоритет", state: "Статус", updated: "Обновлено", edit: "Редактировать", save: "Сохранить", schedule: "Расписание", starts: "Старт", ends: "Финиш",
      audience: "Правила аудитории (JSON)", clicks: "Клики", impressions: "Показы", preview: "Предпросмотр", all: "Все статусы", saved: "Баннер сохранён", draft: "Черновик",
      scheduled: "Запланирован", published: "Опубликован", archived: "Архив",
      guideTitle: "Как задавать внутренние ссылки", guide: "Используйте путь внутри приложения, начиная с одного символа /. Укажите только одну ссылку: внутреннюю или внешнюю.", carouselHint: "Для свайпа и автопрокрутки нужно минимум 2 опубликованных баннера с действующим расписанием. В приложении используется изображение для телефона, а на широком экране — изображение для компьютера.", statistics: "Статистика", ctr: "CTR", statsExplanation: "Показы — сколько раз баннер появился на экране. Клики — переходы по баннеру. CTR — доля кликов от показов.", noStats: "За выбранный период событий нет", invalidAudience: "Правила аудитории должны быть объектом JSON",
    }
    : {
      title: "Banners", description: "Minimal storefront promos: draft state, scheduling, preview and click tracking.", add: "Add", image: "Main image",
      desktop: "Desktop image", mobile: "Mobile image", upload: "Upload", bannerTitle: "Title", inner: "Internal link", outer: "External link",
      priority: "Priority", state: "Status", updated: "Updated", edit: "Edit", save: "Save", schedule: "Schedule", starts: "Start", ends: "End",
      audience: "Audience JSON", clicks: "Clicks", impressions: "Impressions", preview: "Preview", all: "All statuses", saved: "Banner saved", draft: "Draft",
      scheduled: "Scheduled", published: "Published", archived: "Archived",
      guideTitle: "Internal link guide", guide: "Use an in-app path beginning with a single /. Set either an internal or an external link, not both.", carouselHint: "Swipe and autoplay require at least 2 published banners within their active schedule. The app uses Mobile image; wide screens use Desktop.", statistics: "Statistics", ctr: "CTR", statsExplanation: "Impressions is how often the banner appeared on screen. Clicks is banner navigation. CTR is clicks as a share of impressions.", noStats: "No events in this period", invalidAudience: "Audience rules must be a JSON object",
    }

  const query = useQuery({ queryKey: ["banners"], queryFn: () => apiRequest<Page<Banner>>("/banners?limit=100"), refetchInterval: 30_000 })
  const stats = useQuery({
    queryKey: ["banner-stats", statsBanner?.id],
    queryFn: () => apiRequest<BannerStats>(`/banners/${statsBanner?.id}/stats?days=30`),
    enabled: Boolean(statsBanner),
  })
  useEffect(() => {
    if (editing === "new") form.setFieldsValue(emptyBanner)
    else if (editing) {
      form.setFieldsValue({
        image_path: editing.image_path,
        desktop_image_path: editing.desktop_image_path,
        mobile_image_path: editing.mobile_image_path,
        title: editing.title,
        inner_link: editing.inner_link,
        outer_link: editing.outer_link,
        priority: editing.priority,
        archived: editing.archived,
        status: editing.status,
        starts_at: toLocalInputValue(editing.starts_at),
        ends_at: toLocalInputValue(editing.ends_at),
        audience_json_text: JSON.stringify(editing.audience_json || {}, null, 2),
      })
    }
  }, [editing, form])

  const uploadImage = (field: "image_path" | "desktop_image_path" | "mobile_image_path") => async (options: UploadOptions) => {
    const body = new FormData()
    body.append("file", options.file as File)
    setUploading(count => count + 1)
    try {
      const result = await apiRequest<BannerUpload>("/banners/upload", { method: "POST", body })
      form.setFieldValue(field, result.image_path)
      options.onSuccess?.(result)
    } catch (error) {
      options.onError?.(error as Error)
      void message.error((error as Error).message)
    } finally {
      setUploading(count => count - 1)
    }
  }

  const mutation = useMutation({
    mutationFn: (rawValues: BannerForm) => {
      const audience_json = parseJsonObject(rawValues.audience_json_text, copy.invalidAudience)
      const payload = {
        image_path: rawValues.image_path || rawValues.desktop_image_path || rawValues.mobile_image_path,
        desktop_image_path: rawValues.desktop_image_path || null,
        mobile_image_path: rawValues.mobile_image_path || null,
        title: rawValues.title || null,
        inner_link: rawValues.inner_link || null,
        outer_link: rawValues.outer_link || null,
        priority: rawValues.priority ?? 0,
        archived: rawValues.status === "archived",
        status: rawValues.status,
        starts_at: toIsoOrNull(rawValues.starts_at),
        ends_at: toIsoOrNull(rawValues.ends_at),
        audience_json,
      }
      return apiRequest<Banner>(editing === "new" ? "/banners" : `/banners/${editing?.id}`, {
        method: editing === "new" ? "POST" : "PUT",
        body: JSON.stringify(editing === "new" ? payload : { ...payload, expected_updated_at: editing?.updated_at }),
      })
    },
    onSuccess: () => {
      setEditing(null)
      void client.invalidateQueries({ queryKey: ["banners"] })
      void message.success(copy.saved)
    },
    onError: (error: Error) => void message.error(error.message),
  })

  const statusLabels = { draft: copy.draft, scheduled: copy.scheduled, published: copy.published, archived: copy.archived }
  const statusColors = { draft: "default", scheduled: "blue", published: "green", archived: "default" }
  const previewSource = resolveAdminMediaUrl(values?.desktop_image_path || values?.image_path || values?.mobile_image_path)
  const bannerItems = query.data?.items || []
  const now = Date.now()
  const activeBannerCount = bannerItems.filter((banner) => (
    banner.status === "published"
    && !banner.archived
    && (!banner.starts_at || new Date(banner.starts_at).getTime() <= now)
    && (!banner.ends_at || new Date(banner.ends_at).getTime() >= now)
  )).length
  const filteredBannerItems = statusFilter
    ? bannerItems.filter((banner) => banner.status === statusFilter)
    : bannerItems

  return <div className="page-stack">
    <PageHeader title={copy.title} description={copy.description} actions={<Button type="primary" icon={<PlusOutlined />} onClick={() => setEditing("new")}>{copy.add}</Button>} />
    <Alert type={activeBannerCount >= 2 ? "success" : "warning"} showIcon message={copy.carouselHint} style={{ marginBottom: 16 }} />
    <Card className="filter-card">
      <Select allowClear value={statusFilter} placeholder={copy.all} style={{ width: 210 }} options={Object.entries(statusLabels).map(([value, label]) => ({ value, label }))} onChange={setStatusFilter} />
    </Card>
    <Table<Banner> rowKey="id" loading={query.isLoading} dataSource={filteredBannerItems} pagination={false} columns={[
      { title: copy.preview, dataIndex: "image_path", render: (_: string, row) => <MediaThumbnail src={row.desktop_image_path || row.image_path || row.mobile_image_path} size={96} height={54} alt={row.title || copy.preview} /> },
      { title: copy.bannerTitle, dataIndex: "title", render: (value: string | null, row) => <div className="table-primary"><strong>{value || row.image_path}</strong><small>{row.inner_link || row.outer_link || "—"}</small></div> },
      { title: copy.priority, dataIndex: "priority", align: "center" },
      { title: copy.state, dataIndex: "status", render: (value: Banner["status"]) => <Tag color={statusColors[value]}>{statusLabels[value]}</Tag> },
      { title: copy.schedule, render: (_: unknown, row) => <span>{row.starts_at ? dateTime(row.starts_at, locale) : "—"} → {row.ends_at ? dateTime(row.ends_at, locale) : "—"}</span> },
      { title: copy.impressions, dataIndex: "impression_count", align: "center" },
      { title: copy.clicks, dataIndex: "click_count", align: "center", render: (value: number, row) => <Button type="link" icon={<BarChartOutlined />} onClick={() => setStatsBanner(row)}>{value}</Button> },
      { title: copy.updated, dataIndex: "updated_at", render: (value: string) => dateTime(value, locale) },
      { title: "", align: "right", render: (_: unknown, row) => <Button icon={<EditOutlined />} onClick={() => setEditing(row)}>{copy.edit}</Button> },
    ]} scroll={{ x: 1120 }} />
    <Modal width={980} styles={{ body: { maxHeight: "calc(100vh - 190px)", overflowY: "auto", overflowX: "hidden" } }} open={Boolean(editing)} title={editing === "new" ? copy.add : copy.edit} okText={copy.save} confirmLoading={mutation.isPending || uploading > 0} cancelButtonProps={{ disabled: uploading > 0 }} onCancel={() => { if (!uploading) setEditing(null) }} onOk={() => { if (!uploading) void form.validateFields().then((nextValues) => mutation.mutate(nextValues)) }}>
      <Form form={form} layout="vertical" disabled={uploading > 0 || mutation.isPending}>
        <Alert
          type="info"
          showIcon
          message={copy.guideTitle}
          description={(
            <Space direction="vertical" size={4}>
              <span>{copy.guide}</span>
              <InternalLinkGuide
                locale={locale}
                onSelect={(link) => {
                  form.setFieldValue("inner_link", link)
                  form.setFieldValue("outer_link", "")
                }}
              />
            </Space>
          )}
          style={{ marginBottom: 16 }}
        />
        <div className="banner-form-grid">
          <div>
            <Form.Item name="title" label={copy.bannerTitle}><Input /></Form.Item>
            <Form.Item name="image_path" label={copy.image}>
              <Input addonAfter={<Upload showUploadList={false} accept="image/*" customRequest={uploadImage("image_path")}><Button size="small" icon={<UploadOutlined />}>{copy.upload}</Button></Upload>} />
            </Form.Item>
            <Form.Item name="desktop_image_path" label={copy.desktop}>
              <Input addonAfter={<Upload showUploadList={false} accept="image/*" customRequest={uploadImage("desktop_image_path")}><Button size="small" icon={<UploadOutlined />}>{copy.upload}</Button></Upload>} />
            </Form.Item>
            <Form.Item name="mobile_image_path" label={copy.mobile}>
              <Input addonAfter={<Upload showUploadList={false} accept="image/*" customRequest={uploadImage("mobile_image_path")}><Button size="small" icon={<UploadOutlined />}>{copy.upload}</Button></Upload>} />
            </Form.Item>
            <Form.Item label={locale === "ru" ? "Акции для баннера" : "Banner promotions"}>
              <Select mode="multiple" maxCount={5} optionFilterProp="label"
                value={getPromotionBannerIds(values?.inner_link)} options={promotionOptions.data ?? []}
                loading={promotionOptions.isFetching} status={promotionOptions.isError ? "error" : undefined}
                onChange={(ids: number[]) => {
                  form.setFieldValue("inner_link", buildPromotionBannerLink(ids))
                  if (ids.length) form.setFieldValue("outer_link", "")
                }} />
            </Form.Item>
            <Form.Item name="inner_link" label={copy.inner} rules={[{ validator: internalAppLinkValidator(locale) }]}><Input placeholder="/discover?tab=products" /></Form.Item>
            <Form.Item name="outer_link" label={copy.outer} rules={[{ type: "url" }]}><Input placeholder="https://…" /></Form.Item>
          </div>
          <div>
            <Card size="small" title={copy.preview} className="banner-preview-card">
              {previewSource ? <Image src={previewSource} /> : <div className="empty-preview">{copy.preview}</div>}
            </Card>
            <div className="banner-form-pair">
              <Form.Item name="priority" label={copy.priority} style={{ flex: 1 }}><InputNumber min={0} style={{ width: "100%" }} /></Form.Item>
              <Form.Item name="status" label={copy.state} style={{ flex: 1 }}><Select options={Object.entries(statusLabels).map(([value, label]) => ({ value, label }))} /></Form.Item>
            </div>
            <div className="banner-form-pair">
              <Form.Item name="starts_at" label={copy.starts} style={{ flex: 1 }}><LocalDateTimeInput /></Form.Item>
              <Form.Item name="ends_at" label={copy.ends} style={{ flex: 1 }}><LocalDateTimeInput /></Form.Item>
            </div>
            <Form.Item name="audience_json_text" label={copy.audience} rules={[{ validator: async (_, value) => { parseJsonObject(value || "{}", copy.invalidAudience) } }]}><Input.TextArea rows={7} /></Form.Item>
          </div>
        </div>
      </Form>
    </Modal>
    <Modal width={820} open={Boolean(statsBanner)} title={`${copy.statistics}: ${statsBanner?.title || `#${statsBanner?.id || ""}`}`} footer={null} onCancel={() => setStatsBanner(null)}>
      {stats.data ? <>
        <Row gutter={[16, 16]}>
          <Col span={8}><Statistic title={copy.impressions} value={stats.data.impressions} /></Col>
          <Col span={8}><Statistic title={copy.clicks} value={stats.data.clicks} /></Col>
          <Col span={8}><Statistic title={copy.ctr} value={stats.data.ctr_percent} suffix="%" /></Col>
        </Row>
        <Card size="small" style={{ marginTop: 16 }}>
          <MetricLineChart
            ariaLabel={`${copy.statistics}: ${copy.impressions}, ${copy.clicks}, ${copy.ctr}`}
            emptyText={copy.noStats}
            description={copy.statsExplanation}
            data={stats.data.daily.some((point) => point.impressions || point.clicks) ? stats.data.daily.map((point) => ({ key: point.day, label: point.day.slice(5), tooltipLabel: point.day, values: { impressions: point.impressions, clicks: point.clicks, ctr: Number(point.ctr_percent) } })) : []}
            series={[
              { key: "impressions", label: copy.impressions, color: "#6366f1" },
              { key: "clicks", label: copy.clicks, color: "#0f766e" },
              { key: "ctr", label: copy.ctr, color: "#d97706", axis: "right", formatValue: (value) => `${value.toLocaleString(locale === "ru" ? "ru-RU" : "en-US", { maximumFractionDigits: 2 })}%` },
            ]}
            rightAxisFormatter={(value) => `${value.toLocaleString(locale === "ru" ? "ru-RU" : "en-US", { maximumFractionDigits: 1 })}%`}
          />
        </Card>
        <Descriptions style={{ marginTop: 16 }} column={1}>
          <Descriptions.Item label={copy.guideTitle}>{statsBanner?.inner_link || statsBanner?.outer_link || "—"}</Descriptions.Item>
        </Descriptions>
      </> : null}
    </Modal>
  </div>
}
