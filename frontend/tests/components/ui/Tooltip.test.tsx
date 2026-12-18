// @vitest-environment jsdom
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { expect, it } from "vitest"

import { TooltipProvider, TruncatedText } from "@/components/ui/Tooltip"

it.each(["width", "height"])("shows the full text only when its %s overflows", async (axis) => {
  const user = userEvent.setup()
  render(<TooltipProvider><TruncatedText>完整文献标题</TruncatedText></TooltipProvider>)
  const label = screen.getByText("完整文献标题")
  expect(label.hasAttribute("title")).toBe(false)
  await user.hover(label)
  expect(screen.queryByRole("tooltip")).toBeNull()
  await user.unhover(label)
  Object.defineProperty(label, axis === "width" ? "scrollWidth" : "scrollHeight", { value: 60 })
  await user.hover(label)
  expect((await screen.findByRole("tooltip")).textContent).toBe("完整文献标题")
  await user.keyboard("{Escape}")
  expect(screen.queryByRole("tooltip")).toBeNull()
})
