import { DownloadOutlined, FileOutlined } from "@ant-design/icons"
import { Button, Modal, Spin } from "antd"
import { useEffect, useRef, useState } from "react"
import { apiDownload } from "../api/client"
import type { SupportAttachment } from "../api/types"
import { useLanguage } from "../i18n/LanguageProvider"

type Copy = { open: string; download: string; failed: string; retry: string; unsupported: string }
const imageTypes = new Set(["image/gif", "image/heic", "image/heif", "image/jpeg", "image/png", "image/webp"])

function supportFilePath(id: number, preview?: "inline" | "thumbnail") {
  return `/support/attachments/${id}${preview ? `?preview=${preview}` : ""}`
}

function useSupportPreview(id: number | null, variant: "inline" | "thumbnail", pdf = false, attempt = 0) {
  const [state, setState] = useState({ url: "", error: false })
  useEffect(() => {
    if (id === null) return
    let active = true
    let url = ""
    setState({ url: "", error: false })
    void apiDownload(supportFilePath(id, variant)).then(({ blob }) => {
      if (!active) return
      if (pdf ? blob.type !== "application/pdf" : !imageTypes.has(blob.type)) throw new Error("Unsupported preview type")
      url = URL.createObjectURL(blob)
      setState({ url, error: false })
    }).catch(() => { if (active) setState({ url: "", error: true }) })
    return () => {
      active = false
      if (url) URL.revokeObjectURL(url)
    }
  }, [id, variant, pdf, attempt])
  return state
}

function SupportTile({ file, open, copy }: { file: SupportAttachment; open: () => void; copy: Copy }) {
  const button = useRef<HTMLButtonElement>(null)
  const [visible, setVisible] = useState(false)
  const [invalidImage, setInvalidImage] = useState(false)
  const isImage = imageTypes.has(file.mime_type)
  const preview = useSupportPreview(isImage && visible ? file.id : null, "thumbnail")
  useEffect(() => {
    if (!isImage || !button.current) return
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true)
      return
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) {
        setVisible(true)
        observer.disconnect()
      }
    })
    observer.observe(button.current)
    return () => observer.disconnect()
  }, [isImage])

  return <button ref={button} type="button" className={`support-file-tile${isImage ? " support-image-tile" : ""}`}
    aria-label={`${copy.open}: ${file.original_filename}`} onClick={open}>
    {isImage && !preview.error && !invalidImage
      ? preview.url ? <img src={preview.url} alt="" onError={() => setInvalidImage(true)} /> : <Spin size="small" />
      : <><FileOutlined /><span>{file.original_filename}</span></>}
  </button>
}

function SupportPreviewDialog({ file, copy, close }: { file: SupportAttachment; copy: Copy; close: () => void }) {
  const image = imageTypes.has(file.mime_type)
  const pdf = file.mime_type === "application/pdf"
  const supported = image || pdf && navigator.pdfViewerEnabled !== false
  const [attempt, setAttempt] = useState(0)
  const [renderError, setRenderError] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState(false)
  const preview = useSupportPreview(supported ? file.id : null, "inline", pdf, attempt)

  async function save() {
    setSaving(true)
    setSaveError(false)
    try {
      const { blob, fileName } = await apiDownload(supportFilePath(file.id))
      const url = URL.createObjectURL(blob)
      const link = document.createElement("a")
      link.href = url
      link.download = fileName || file.original_filename
      link.click()
      setTimeout(() => URL.revokeObjectURL(url), 30_000)
    } catch {
      setSaveError(true)
    } finally {
      setSaving(false)
    }
  }

  return <Modal open centered title={<span className="support-preview-title">{file.original_filename}</span>}
    width={860} onCancel={close}
    footer={<Button icon={<DownloadOutlined />} loading={saving} onClick={() => void save()}>{copy.download}</Button>}>
    <div className="support-preview-content">
      {!supported ? <p>{copy.unsupported}</p>
        : preview.error || renderError ? <div className="support-preview-error" role="alert">
          <p>{copy.failed}</p>
          <Button onClick={() => { setRenderError(false); setAttempt(value => value + 1) }}>{copy.retry}</Button>
        </div>
        : !preview.url ? <Spin />
        : image ? <img src={preview.url} alt={file.original_filename} onError={() => setRenderError(true)} />
        : <iframe src={preview.url} title={file.original_filename} onError={() => setRenderError(true)} />}
    </div>
    {saveError ? <p role="alert">{copy.failed}</p> : null}
  </Modal>
}

export function SupportAttachments({ files }: { files: SupportAttachment[] }) {
  const { locale } = useLanguage()
  const [selected, setSelected] = useState<number | null>(null)
  const copy = locale === "ru"
    ? { open: "Открыть вложение", download: "Скачать", failed: "Не удалось открыть вложение", retry: "Повторить", unsupported: "Предпросмотр этого файла недоступен." }
    : { open: "Open attachment", download: "Download", failed: "Could not open attachment", retry: "Retry", unsupported: "Preview is unavailable for this file." }
  if (!files.length) return null
  const attachment = files.find(file => file.id === selected)
  return <>
    <div className="support-file-stack">
      {files.map(file => <SupportTile key={file.id} file={file} open={() => setSelected(file.id)} copy={copy} />)}
    </div>
    {attachment ? <SupportPreviewDialog key={attachment.id} file={attachment} copy={copy} close={() => setSelected(null)} /> : null}
  </>
}
