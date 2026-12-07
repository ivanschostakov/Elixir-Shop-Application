import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, expect, test, vi } from "vitest"
import { apiDownload } from "../api/client"
import type { SupportAttachment } from "../api/types"
import { SupportAttachments } from "./SupportAttachments"

vi.mock("../api/client", () => ({ apiDownload: vi.fn() }))
vi.mock("../i18n/LanguageProvider", () => ({ useLanguage: () => ({ locale: "en" }) }))

const pdf: SupportAttachment = { id: 12, original_filename: "receipt.pdf", mime_type: "application/pdf", size_bytes: 50,
  download_url: "/api/v1/admin/support/attachments/12" }
const photo: SupportAttachment = { ...pdf, id: 13, original_filename: "photo.jpg", mime_type: "image/jpeg" }

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal("matchMedia", () => ({ matches: false, addListener: vi.fn(), removeListener: vi.fn() }))
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} })
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: vi.fn(() => "blob:test") })
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test("shows image thumbnails, then opens the original image in the chat", async () => {
  vi.mocked(apiDownload).mockResolvedValue({ blob: new Blob(["image"], { type: "image/jpeg" }), fileName: null })
  render(<SupportAttachments files={[photo]} />)
  await waitFor(() => expect(apiDownload).toHaveBeenCalledWith("/support/attachments/13?preview=thumbnail"))
  fireEvent.click(screen.getByRole("button", { name: "Open attachment: photo.jpg" }))
  expect(await screen.findByRole("img", { name: "photo.jpg" })).toHaveAttribute("src", "blob:test")
  expect(apiDownload).toHaveBeenCalledWith("/support/attachments/13?preview=inline")
  expect(apiDownload).not.toHaveBeenCalledWith("/support/attachments/13")
})

test("opens a PDF inside the chat without triggering a download", async () => {
  vi.mocked(apiDownload).mockResolvedValue({ blob: new Blob(["%PDF-1.4"], { type: "application/pdf" }), fileName: null })
  render(<SupportAttachments files={[pdf]} />)
  expect(apiDownload).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole("button", { name: "Open attachment: receipt.pdf" }))
  expect(await screen.findByTitle("receipt.pdf")).toHaveAttribute("src", "blob:test")
  expect(apiDownload).toHaveBeenCalledExactlyOnceWith("/support/attachments/12?preview=inline")
  cleanup()
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:test")
})

test("does not embed an unexpected or active MIME type in the PDF viewer", async () => {
  vi.mocked(apiDownload).mockResolvedValue({ blob: new Blob(["<svg/>"], { type: "image/svg+xml" }), fileName: null })
  render(<SupportAttachments files={[pdf]} />)
  fireEvent.click(screen.getByRole("button", { name: "Open attachment: receipt.pdf" }))
  expect(await screen.findByText("Could not open attachment")).toBeInTheDocument()
  expect(screen.queryByTitle("receipt.pdf")).toBeNull()
  expect(URL.createObjectURL).not.toHaveBeenCalled()
})
