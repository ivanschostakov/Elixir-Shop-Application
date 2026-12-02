import { LinkOutlined, SearchOutlined } from "@ant-design/icons"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import { Alert, Button, Form, Input, Modal, Radio, Space, Typography } from "antd"
import { useState } from "react"
import { apiRequest, queryString } from "../../api/client"
import type { CustomerCounterpartySearch, CustomerDetail, Locale } from "../../api/types"

const copy = {
  ru: {
    search: "Найти контрагента", manual: "Привязать вручную", lookup: "Проверить",
    reference: "UUID или ссылка на карточку МойСклада", reason: "Причина привязки",
    link: "Подтвердить привязку", cancel: "Отмена", none: "Совпадений по почте и телефону нет",
    more: "Показаны не все совпадения. Нужную карточку можно проверить по ссылке.",
    phone: "Телефон", noMatch: "Почта и телефон не совпадают с профилем. Сверьте владельца перед привязкой.",
    occupied: "Привязан к другому клиенту", referenceLink: "Открыть карточку",
  },
  en: {
    search: "Find counterparty", manual: "Link manually", lookup: "Verify",
    reference: "MoySklad card URL or UUID", reason: "Reason for linking",
    link: "Confirm link", cancel: "Cancel", none: "No exact email or phone matches",
    more: "Not all matches are shown. Verify the desired record using its link.",
    phone: "Phone", noMatch: "Email and phone differ from the profile. Verify the owner before linking.",
    occupied: "Linked to another customer", referenceLink: "Open record",
  },
}

type Props = { customerId: number; expectedUpdatedAt: string; locale: Locale }

export function CustomerMoySkladLink({ customerId, expectedUpdatedAt, locale }: Props) {
  const t = copy[locale]
  const cache = useQueryClient()
  const path = `/customers/${customerId}/moysklad`
  const [mode, setMode] = useState<"search" | "manual" | null>(null)
  const [reference, setReference] = useState("")
  const [selected, setSelected] = useState<string>()
  const [reason, setReason] = useState("")
  const lookup = useMutation({
    mutationFn: (value: string) => apiRequest<CustomerCounterpartySearch>(`${path}/counterparties${queryString({ reference: value || undefined })}`),
  })
  const link = useMutation({
    mutationFn: (id: string) => apiRequest<{ counterparty_id: string; updated_at: string }>(`${path}/counterparty`, {
      method: "PATCH",
      body: JSON.stringify({ counterparty_id: id, expected_updated_at: expectedUpdatedAt, reason: reason.trim() }),
    }),
    onSuccess: (result) => {
      cache.setQueryData<CustomerDetail>(["customer", String(customerId)], (old) => old && {
        ...old, moysklad_counterparty_id: result.counterparty_id, updated_at: result.updated_at,
      })
      void cache.invalidateQueries({ queryKey: ["customer", String(customerId)] })
      void cache.invalidateQueries({ queryKey: ["customer-finance", customerId, "moysklad"] })
      close()
    },
  })
  const reset = () => {
    lookup.reset()
    link.reset()
    setReference("")
    setSelected(undefined)
    setReason("")
  }
  const close = () => {
    setMode(null)
    reset()
  }
  const open = (next: "search" | "manual") => {
    reset()
    setMode(next)
    if (next === "search") lookup.mutate("")
  }
  const result = mode === "search" || lookup.variables === reference.trim() ? lookup.data : undefined
  const candidates = result?.candidates ?? []
  const selectedId = selected || (candidates.length === 1 && !candidates[0].linked_to_another_customer ? candidates[0].id : undefined)
  const chosen = candidates.find((item) => item.id === selectedId && !item.linked_to_another_customer)
  const runManualLookup = () => {
    if (!reference.trim() || lookup.isPending) return
    setSelected(undefined)
    link.reset()
    lookup.mutate(reference.trim())
  }

  return <>
    <Space wrap>
      <Button icon={<SearchOutlined aria-hidden="true" />} onClick={() => open("search")}>{t.search}</Button>
      <Button icon={<LinkOutlined aria-hidden="true" />} onClick={() => open("manual")}>{t.manual}</Button>
    </Space>
    <Modal
      title={mode === "search" ? t.search : t.manual}
      open={mode !== null}
      destroyOnHidden
      closable={!link.isPending}
      mask={{ closable: false }}
      keyboard={!link.isPending}
      onCancel={() => { if (!link.isPending) close() }}
      cancelText={t.cancel}
      cancelButtonProps={{ disabled: link.isPending }}
      okText={t.link}
      confirmLoading={link.isPending}
      okButtonProps={{ disabled: !chosen || reason.trim().length < 8 || lookup.isPending }}
      onOk={() => { if (chosen) link.mutate(chosen.id) }}
    >
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        {mode === "manual" ? <Space.Compact style={{ width: "100%" }}>
          <Input aria-label={t.reference} placeholder={t.reference} value={reference} maxLength={250} disabled={link.isPending}
            onChange={(event) => { setReference(event.target.value); setSelected(undefined); link.reset() }}
            onPressEnter={runManualLookup} />
          <Button icon={<SearchOutlined aria-hidden="true" />} onClick={runManualLookup} loading={lookup.isPending} disabled={!reference.trim() || link.isPending}>{t.lookup}</Button>
        </Space.Compact> : null}
        {mode === "search" && lookup.isPending ? <Typography.Text type="secondary">{locale === "ru" ? "Ищем…" : "Searching…"}</Typography.Text> : null}
        {lookup.isError && (mode === "search" || lookup.variables === reference.trim()) ? <Alert type="error" title={lookup.error.message} /> : null}
        {link.isError ? <Alert type="error" title={link.error.message} /> : null}
        {result?.truncated ? <Alert type="warning" title={t.more} /> : null}
        {result && candidates.length === 0 ? <Typography.Text type="secondary">{t.none}</Typography.Text> : null}
        {candidates.length ? <Radio.Group value={selectedId} disabled={link.isPending} onChange={(event) => setSelected(event.target.value)}>
          <Space orientation="vertical" size="middle">
            {candidates.map((candidate) => <div key={candidate.id}>
              <Radio value={candidate.id} disabled={candidate.linked_to_another_customer}><strong>{candidate.name}</strong></Radio>
              <div><Typography.Text type="secondary">{[candidate.email, candidate.phone].filter(Boolean).join(" · ")}</Typography.Text></div>
              <Space wrap>
                <Typography.Link href={candidate.url} target="_blank" rel="noopener noreferrer">{t.referenceLink}</Typography.Link>
                {candidate.matched_by.length ? <Typography.Text type="secondary">
                  {candidate.matched_by.map((match) => match === "email" ? "Email" : t.phone).join(" · ")}
                </Typography.Text> : null}
                {candidate.linked_to_another_customer ? <Typography.Text type="danger">{t.occupied}</Typography.Text> : null}
              </Space>
            </div>)}
          </Space>
        </Radio.Group> : null}
        {chosen && chosen.matched_by.length === 0 ? <Alert type="warning" title={t.noMatch} /> : null}
        {chosen ? <Form layout="vertical"><Form.Item label={t.reason} htmlFor="ms-counterparty-reason" required>
          <Input.TextArea id="ms-counterparty-reason" rows={2} maxLength={500} value={reason} disabled={link.isPending}
            onChange={(event) => setReason(event.target.value)} />
        </Form.Item></Form> : null}
      </Space>
    </Modal>
  </>
}
