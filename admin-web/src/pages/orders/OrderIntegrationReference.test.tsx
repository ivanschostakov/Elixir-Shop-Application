import { render, within } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { OrderIntegrationReference } from "./OrderIntegrationReference"

describe("order integration reference", () => {
  it("opens the matched record in a new tab without showing its raw ID as the link text", () => {
    const href = "https://tenant.amocrm.ru/leads/detail/34940382"
    const { container } = render(<OrderIntegrationReference label="amoCRM" reference={34940382} href={href} linkText="Открыть сделку" />)
    const view = within(container)

    const link = view.getByRole("link", { name: "Открыть сделку" })
    expect(link).toHaveAttribute("href", href)
    expect(link).toHaveAttribute("target", "_blank")
    expect(link).toHaveAttribute("rel", "noopener noreferrer")
    expect(view.queryByText("34940382")).not.toBeInTheDocument()
  })

  it("keeps internal delivery references and missing records non-clickable", () => {
    const { container, rerender } = render(<OrderIntegrationReference label="Доставка" reference="cdek:EP-EXAMPLE" linkText="Отследить доставку" />)
    const view = within(container)
    expect(view.getByText("cdek:EP-EXAMPLE")).toBeInTheDocument()
    expect(view.queryByRole("link")).not.toBeInTheDocument()

    rerender(<OrderIntegrationReference label="Доставка" reference={null} href={null} linkText="Отследить доставку" />)
    expect(view.getByText("—")).toBeInTheDocument()
    expect(view.queryByRole("link")).not.toBeInTheDocument()
  })
})
