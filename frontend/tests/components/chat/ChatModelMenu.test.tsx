// @vitest-environment jsdom
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { expect, it, vi } from "vitest"

import { ChatModelMenu } from "@/components/chat/ChatModelMenu"

const models = [
  { type: "alpha_credential", credential_id: "a", model: "flash", parameters: {} },
  { type: "beta_credential", credential_id: "b", model: "flash", parameters: {} },
]

function setup(efforts: string[], effort = "default") {
  const onModelChange = vi.fn()
  const onEffortChange = vi.fn()
  render(<ChatModelMenu models={models} current={models[0]} efforts={efforts} effort={effort}
    onModelChange={onModelChange} onEffortChange={onEffortChange} />)
  return { user: userEvent.setup(), trigger: screen.getByRole("button"), onModelChange, onEffortChange }
}

it("keeps provider names in the menu when different providers offer the same model", async () => {
  const { user, trigger, onModelChange } = setup([])
  expect(trigger.textContent).toBe("flash")
  await user.click(trigger)
  expect(screen.queryByText("思考强度")).toBeNull()
  await user.click(screen.getByRole("menuitemradio", { name: /flash.*beta/ }))
  expect(onModelChange).toHaveBeenCalledWith("b:flash")
})

it("offers reasoning choices in the model menu when the selected model supports them", async () => {
  const { user, trigger, onEffortChange, onModelChange } = setup(["low", "high"])
  expect(trigger.textContent).toContain("默认思考")
  await user.click(trigger)
  expect(screen.getByRole("menuitemradio", { name: "默认思考", checked: true })).toBeTruthy()
  await user.click(screen.getByRole("menuitemradio", { name: "high" }))
  expect(onEffortChange).toHaveBeenCalledWith("high")
  expect(onModelChange).not.toHaveBeenCalled()
})

it("keeps the original effort label on the button when a level is selected", () => {
  const { trigger } = setup(["low", "high"], "high")
  expect(trigger.textContent).toBe("flashhigh")
})
