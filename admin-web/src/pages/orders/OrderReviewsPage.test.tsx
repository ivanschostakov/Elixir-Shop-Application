import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeEach, expect, test, vi } from "vitest"
import { apiRequest } from "../../api/client"
import { OrderReviewsPage } from "./OrderReviewsPage"

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  apiRequest: vi.fn(),
}))
vi.mock("../../auth/AuthProvider", () => ({
  useAuth: () => ({ hasPermission: (name: string) => name === "customers.read" }),
}))
vi.mock("../../i18n/LanguageProvider", () => ({ useLanguage: () => ({ locale: "ru" }) }))

beforeEach(() => {
  vi.stubGlobal("matchMedia", () => ({ matches: false, addListener: vi.fn(), removeListener: vi.fn() }))
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test("links the order, customer and candidates without offering payment actions", async () => {
  const candidate = "aaecfdcb-3061-44f6-9a02-6b90d07588e9"
  vi.mocked(apiRequest).mockResolvedValue({
    total: 1,
    items: [{
      id: 1, kind: "identity", order_id: 421, order_code: "EP-EXAMPLE", customer_id: 50, customer_name: "Тестовый клиент",
      counterparty_ids: [candidate], payment_invoice_id: null, amocrm_url: null, moysklad_customerorder_id: null,
      moysklad_customerorder_number: null, title_ru: "Две карточки", message: "Проверьте контрагента",
      last_occurred_at: "2026-12-05T09:00:00Z",
    }],
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(<QueryClientProvider client={client}><MemoryRouter><OrderReviewsPage /></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole("link", { name: /EP-EXAMPLE/ })).toHaveAttribute("href", "/sales/orders/421")
  expect(screen.getByRole("link", { name: "Тестовый клиент" })).toHaveAttribute("href", "/customers/50")
  expect(screen.getByRole("link", { name: /aaecfdcb/ })).toHaveAttribute("href",
    `https://online.moysklad.ru/app/#company/edit?id=${candidate}`)
  expect(screen.queryByRole("button", { name: /оплати|закрыть/i })).not.toBeInTheDocument()
  const search = screen.getByPlaceholderText("Заказ, код EP или покупатель")
  fireEvent.change(search, { target: { value: "EP-EXAMPLE" } })
  fireEvent.keyDown(search, { key: "Enter" })
  await waitFor(() => expect(apiRequest).toHaveBeenCalledWith(expect.stringContaining("q=EP-EXAMPLE")))
  view.unmount()
  client.clear()
})
