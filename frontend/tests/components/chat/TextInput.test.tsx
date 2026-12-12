// @vitest-environment jsdom
import { StrictMode } from "react"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { expect, it, vi } from "vitest"

import { TextInput } from "@/components/chat/TextInput"
import { TooltipProvider } from "@/components/ui/Tooltip"

it("keeps the text editable while sending is unavailable", async () => {
  const user = userEvent.setup()
  const send = vi.fn()
  render(<StrictMode><TooltipProvider><TextInput onSend={send} sendDisabled fileProcessor={async () => null} allowedInputTypes={[]} /></TooltipProvider></StrictMode>)
  const input = screen.getByRole("textbox")
  await user.click(input)
  await user.type(input, "请总结这篇文献")
  expect(input.textContent).toBe("请总结这篇文献")
  const submit = screen.getAllByRole("button")[1] as HTMLButtonElement
  expect(submit.disabled).toBe(true)
  await user.keyboard("{Enter}")
  expect(send).not.toHaveBeenCalled()
  expect(input.textContent).toBe("请总结这篇文献")
})

it("enables deep literature search for only one accepted message when toggled", async () => {
  const user = userEvent.setup()
  const send = vi.fn(async () => true)
  render(<TooltipProvider><TextInput enableResearch onSend={send} fileProcessor={async () => null} allowedInputTypes={[]} /></TooltipProvider>)
  const toggle = screen.getByRole("button", { name: "深度文献检索" })
  await user.click(toggle)
  await user.type(screen.getByRole("textbox"), "比较图检索方法{Enter}")
  expect(send).toHaveBeenCalledWith(expect.any(Array), ["literature_research"])
  expect(toggle.getAttribute("aria-pressed")).toBe("false")
})

it("shows the research state beside the send controls when deep search is available", async () => {
  const user = userEvent.setup()
  render(<TooltipProvider><TextInput enableResearch headerSlot={<span>选择模型</span>} onSend={vi.fn()} fileProcessor={async () => null} /></TooltipProvider>)
  const toggle = screen.getByRole("button", { name: "深度文献检索", pressed: false })
  expect(toggle.closest('[data-slot="composer-actions"]')).toBeTruthy()
  expect(toggle.closest('[data-slot="composer-input-shell"]')).toBeTruthy()
  expect(toggle.textContent).toBe("深度文献检索")
  await user.click(toggle)
  expect(toggle.getAttribute("aria-pressed")).toBe("true")
  expect(toggle.textContent).toBe("深度文献检索")
  expect(toggle.getAttribute("data-variant")).toBe("default")
  await user.click(toggle)
  expect(toggle.textContent).toBe("深度文献检索")
  expect(toggle.getAttribute("data-variant")).toBe("outline")
})

it("explains how deep search differs when the user hovers over the button", async () => {
  const user = userEvent.setup()
  render(<TooltipProvider><TextInput enableResearch onSend={vi.fn()} fileProcessor={async () => null} /></TooltipProvider>)
  const toggle = screen.getByRole("button", { name: "深度文献检索" })
  await user.hover(toggle)
  expect((await screen.findByRole("tooltip")).textContent).toBe("自动调整关键词，多轮检索并筛选文献")
  expect(toggle.hasAttribute("title")).toBe(false)
})

it("offers continuation only when an interrupted chat has no new draft", async () => {
  const user = userEvent.setup()
  const resume = vi.fn()
  render(<TooltipProvider><TextInput onContinue={resume} onSend={vi.fn()} fileProcessor={async () => null} /></TooltipProvider>)
  await user.click(screen.getByRole("button", {name:"继续"}))
  expect(resume).toHaveBeenCalledOnce()
  await user.type(screen.getByRole("textbox"),"新提问")
  expect(screen.queryByRole("button",{name:"继续"})).toBeNull()
})

it("stops the active reply without sending typed text when generating", async () => {
  const user = userEvent.setup()
  const stop = vi.fn()
  const send = vi.fn()
  render(<TooltipProvider><TextInput phase="streaming" onInterrupt={stop} onSend={send} fileProcessor={async () => null} /></TooltipProvider>)
  await user.type(screen.getByRole("textbox"),"草稿{Enter}")
  expect(send).not.toHaveBeenCalled()
  await user.click(screen.getByRole("button", {name:"停止生成"}))
  expect(stop).toHaveBeenCalledOnce()
})
