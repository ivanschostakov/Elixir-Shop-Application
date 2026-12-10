import { render, within } from "@testing-library/react"
import { describe, expect, it } from "vitest"
import { IntegrationRunStatus } from "./IntegrationRunStatus"

describe("integration run status", () => {
  it("shows a skipped export and its reason when the worker finished without sending it", () => {
    const { container } = render(<IntegrationRunStatus locale="ru" run={{ status: "success", counters_json: { skipped: "manager_owns_collection" } }} />)
    const view = within(container)

    expect(view.getByText("Пропущено")).toBeInTheDocument()
    expect(view.getByText("Заказ оставлен на ручную обработку.")).toBeInTheDocument()
    expect(view.queryByText("Успешно")).not.toBeInTheDocument()
  })

  it("does not confuse the number of skipped batch items with a skipped run", () => {
    const { container } = render(<IntegrationRunStatus locale="ru" run={{ status: "success", counters_json: { executed: 2, skipped: 3 } }} />)
    expect(within(container).getByText("Успешно")).toBeInTheDocument()
  })

  it("displays the reason supplied for a skipped run by the API", () => {
    const { container } = render(<IntegrationRunStatus locale="ru" run={{ status: "skipped", counters_json: { skipped: "closed" } }} />)
    const view = within(container)

    expect(view.getByText("Пропущено")).toBeInTheDocument()
    expect(view.getByText("Заказ уже закрыт.")).toBeInTheDocument()
  })

  it("does not mask an error or a retry with a skip marker", () => {
    const counters_json = { skipped: "identity_review" }
    const { container, rerender } = render(<IntegrationRunStatus locale="en" run={{ status: "error", counters_json }} />)
    expect(within(container).getByText("Error")).toBeInTheDocument()

    rerender(<IntegrationRunStatus locale="en" run={{ status: "retrying", counters_json }} />)
    expect(within(container).getByText("Retrying")).toBeInTheDocument()
  })
})
