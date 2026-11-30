import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { cleanup, render, waitFor, within } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { apiRequest } from "../../api/client"
import { CustomerFinanceCards } from "./CustomerFinanceCards"

vi.mock("../../api/client", () => ({ apiRequest: vi.fn() }))

beforeEach(() => {
  vi.stubGlobal("matchMedia", vi.fn((media: string) => ({
    media, matches: false, addListener: vi.fn(), removeListener: vi.fn(),
  })))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

function renderFinance() {
  const client = new QueryClient()
  const { container, unmount } = render(<QueryClientProvider client={client}>
    <CustomerFinanceCards customerId={5} locale="ru" />
  </QueryClientProvider>)
  return { view: within(container), unmount }
}

const counterparty = "https://online.moysklad.ru/app/#company/edit?id=00000000-0000-4000-8000-000000000001"
const contact = "https://tenant.amocrm.ru/contacts/detail/42"

describe("customer finance sources", () => {
  it("opens the contact, not a deal, and labels stale MoySklad data", async () => {
    vi.mocked(apiRequest).mockImplementation(async (path) => path.endsWith("moysklad") ? {
      counterparty_url: counterparty,
      account: { status: "stale", balance_rubles: "-20.00", total_purchases_rubles: "900.00", loyalty_program: 2, personal_discount_percent: "9.5", own_promo_code: null, referrer_promo_code: null, fetched_at: null },
    } : {
      status: "fresh", contact_url: contact, updated_at: null, balance: "0", sales_total: "1250",
      bonus_points: "25", loyalty_program: null, own_promo_code: null, referrer_promo_code: null,
    })
    const { view, unmount } = renderFinance()

    expect(await view.findByRole("link", { name: "Открыть контакт" })).toHaveAttribute("href", contact)
    const link = await view.findByRole("link", { name: "Открыть контрагента" })
    expect(link).toHaveAttribute("href", counterparty)
    expect(link).toHaveAttribute("target", "_blank")
    expect(view.getByText("Данные из последнего успешного обновления")).toBeInTheDocument()
    expect(view.getByText("9,5%")).toBeInTheDocument()
    expect(view.getByText("0")).toBeInTheDocument()
    expect(view.queryByRole("link", { name: "Открыть сделку" })).not.toBeInTheDocument()
    unmount()
  })

  it("retains the contact link and does not invent amounts during an outage", async () => {
    vi.mocked(apiRequest).mockImplementation(async (path) => {
      if (path.endsWith("moysklad")) throw Error("Unavailable")
      return { status: "unavailable", contact_url: contact }
    })
    const { view, unmount } = renderFinance()

    expect(await view.findByRole("link", { name: "Открыть контакт" })).toHaveAttribute("href", contact)
    await waitFor(() => expect(view.getAllByText("Не удалось загрузить данные")).toHaveLength(2))
    expect(view.queryByText("0")).not.toBeInTheDocument()
    unmount()
  })
})
