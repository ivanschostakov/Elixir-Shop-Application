import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { apiRequest } from "../../api/client"
import { CustomerFinanceCards } from "./CustomerFinanceCards"

vi.mock("../../api/client", async (importOriginal) => ({
  ...await importOriginal<typeof import("../../api/client")>(),
  apiRequest: vi.fn(),
}))

beforeEach(() => {
  vi.mocked(apiRequest).mockReset()
  vi.stubGlobal("matchMedia", vi.fn((media: string) => ({
    media, matches: false, addListener: vi.fn(), removeListener: vi.fn(),
  })))
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} })
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function renderFinance(counterpartyId: string | null = null, canManage = true) {
  const client = new QueryClient()
  render(<QueryClientProvider client={client}>
    <CustomerFinanceCards customerId={5} locale="ru" counterpartyId={counterpartyId}
      expectedUpdatedAt={stamp} canManage={canManage} />
  </QueryClientProvider>)
}

const stamp = "2026-12-02T12:00:00Z"
const id = "00000000-0000-4000-8000-000000000001"
const counterparty = `https://online.moysklad.ru/app/#company/edit?id=${id}`
const financePath = "/customers/5/finance/moysklad"
const lookupPath = "/customers/5/moysklad/counterparties"
const linkPath = "/customers/5/moysklad/counterparty"
const candidate = { id, name: "Клиент из МойСклада", email: "buyer@example.test", phone: null,
  url: counterparty, matched_by: ["email"], linked_to_another_customer: false }

describe("MoySklad customer panel", () => {
  it("shows MoySklad only and labels stale data", async () => {
    vi.mocked(apiRequest).mockResolvedValue({
      counterparty_url: counterparty,
      account: { status: "stale", balance_rubles: "-20.00", total_purchases_rubles: "900.00", loyalty_program: 2, personal_discount_percent: "9.5", own_promo_code: null, referrer_promo_code: null, fetched_at: null },
    })
    renderFinance(id)

    const link = await screen.findByRole("link", { name: "Открыть контрагента" })
    expect(link).toHaveAttribute("href", counterparty)
    expect(link).toHaveAttribute("target", "_blank")
    expect(screen.getByText("Данные из последнего успешного обновления")).toBeInTheDocument()
    expect(screen.getByText("9,5%")).toBeInTheDocument()
    expect(screen.queryByText("amoCRM")).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Привязать вручную" })).not.toBeInTheDocument()
    expect(vi.mocked(apiRequest).mock.calls.map(([path]) => path)).toEqual([financePath])
  })

  it("does not expose search and link controls to read-only staff", async () => {
    vi.mocked(apiRequest).mockResolvedValue({ account: { status: "unlinked" }, counterparty_url: null })
    renderFinance(null, false)
    expect(await screen.findByText("Карточка не привязана")).toBeVisible()
    expect(screen.queryByRole("button", { name: "Найти контрагента" })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Привязать вручную" })).not.toBeInTheDocument()
  })

  it("searches from the profile and only links after a reason and confirmation", async () => {
    let linked = false
    vi.mocked(apiRequest).mockImplementation(async (path) => {
      if (path === lookupPath) return { candidates: [candidate], truncated: false }
      if (path === linkPath) { linked = true; return { counterparty_id: id, updated_at: stamp } }
      return { account: { status: linked ? "unavailable" : "unlinked" }, counterparty_url: linked ? counterparty : null }
    })
    renderFinance()
    fireEvent.click(screen.getByRole("button", { name: "Найти контрагента" }))
    expect(await screen.findByRole("radio", { name: candidate.name })).toBeChecked()
    const confirm = screen.getByRole("button", { name: "Подтвердить привязку" })
    expect(confirm).toBeDisabled()
    fireEvent.change(screen.getByLabelText(/Причина привязки/), { target: { value: "Сверена почта клиента" } })
    expect(linked).toBe(false)
    fireEvent.click(confirm)
    await waitFor(() => expect(apiRequest).toHaveBeenCalledWith(linkPath, {
      method: "PATCH", body: JSON.stringify({ counterparty_id: id, expected_updated_at: stamp, reason: "Сверена почта клиента" }),
    }))
    expect(await screen.findByRole("link", { name: "Открыть контрагента" })).toHaveAttribute("href", counterparty)
  })

  it("previews a pasted MoySklad link and blocks an occupied counterparty", async () => {
    vi.mocked(apiRequest).mockImplementation(async (path) => path.startsWith(lookupPath) ?
      { candidates: [{ ...candidate, linked_to_another_customer: true }], truncated: false } :
      { account: { status: "unlinked" }, counterparty_url: null })
    renderFinance()
    fireEvent.click(screen.getByRole("button", { name: "Привязать вручную" }))
    fireEvent.change(screen.getByRole("textbox", { name: "UUID или ссылка на карточку МойСклада" }), { target: { value: counterparty } })
    fireEvent.click(screen.getByRole("button", { name: "Проверить" }))
    expect(await screen.findByRole("radio", { name: candidate.name })).toBeDisabled()
    expect(screen.getByRole("button", { name: "Подтвердить привязку" })).toBeDisabled()
    expect(vi.mocked(apiRequest).mock.calls.map(([path]) => path)).toContain(`${lookupPath}?reference=${encodeURIComponent(counterparty)}`)
  })
})
