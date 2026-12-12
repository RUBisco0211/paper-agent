// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { expect, it, vi } from "vitest"

import { createQueryClient } from "@/app/query"
import { PaperCalendarPage } from "@/pages/schedule/PaperCalendarPage"

vi.mock("@/components/providers/AuthProvider", () => ({
  useAuth: () => ({ preferences: { timezone: "Asia/Shanghai", notify_email_default: false } }),
}))

vi.mock("@/components/providers/ApiProvider", () => ({ useApi: () => ({ api: { projects: { list: async () => ({ items: [
  { id: "project-a", name: "甲项目" },
  { id: "project-b", name: "乙项目" },
], total: 2 }) } } }) }))
vi.mock("@/components/schedule/CalendarTabPage", () => ({ CalendarTabPage: () => <div>日历网格</div> }))

it("shows the scheduled task page and groups tasks by project when no tasks exist", async () => {
  render(<QueryClientProvider client={createQueryClient()}><PaperCalendarPage /></QueryClientProvider>)
  expect(screen.getByText("定时任务")).toBeTruthy()
  expect(screen.getByRole("button", { name: "新建定时任务" })).toBeTruthy()
  expect(await screen.findByText("甲项目")).toBeTruthy()
  expect(screen.getByText("乙项目")).toBeTruthy()
  expect(screen.getAllByText("暂无定时任务")).toHaveLength(2)
})

it("preserves project expansion when the calendar sidebar closes and reopens", async () => {
  const user = userEvent.setup()
  render(<QueryClientProvider client={createQueryClient()}><PaperCalendarPage /></QueryClientProvider>)
  await user.click(await screen.findByRole("button", { name: "甲项目" }))
  await user.click(screen.getByRole("button", { name: "收起定时任务侧栏" }))
  expect(screen.queryByRole("button", { name: "甲项目" })).toBeNull()
  expect(screen.getByRole("button", { name: "新建定时任务" })).toBeTruthy()
  await user.click(screen.getByRole("button", { name: "展开定时任务侧栏" }))
  expect(screen.getByRole("button", { name: "甲项目" }).getAttribute("aria-expanded")).toBe("false")
})
