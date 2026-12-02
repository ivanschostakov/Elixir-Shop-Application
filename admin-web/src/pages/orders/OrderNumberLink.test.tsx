import { render, within } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { describe, expect, it } from "vitest"
import { OrderNumberLink } from "./OrderNumberLink"

describe("order number link", () => {
  const order = { id: 22, order_code: "EP-EXAMPLE" }

  it("links the MoySklad number and labels the EP code separately", () => {
    const { container } = render(<MemoryRouter><OrderNumberLink order={{ ...order, moysklad_customerorder_number: "01-P58DS8" }} locale="ru" /></MemoryRouter>)
    const view = within(container)
    expect(view.getByRole("link", { name: "01-P58DS8" })).toHaveAttribute("href", "/sales/orders/22")
    expect(view.getByText("Системный код: EP-EXAMPLE").closest("a")).toBeNull()
  })

  it("keeps unsynced orders reachable by their labeled system code", () => {
    const { container } = render(<MemoryRouter><OrderNumberLink order={{ ...order, moysklad_customerorder_number: null }} locale="en" /></MemoryRouter>)
    expect(within(container).getByRole("link", { name: "System code: EP-EXAMPLE" })).toHaveAttribute("href", "/sales/orders/22")
  })
})
