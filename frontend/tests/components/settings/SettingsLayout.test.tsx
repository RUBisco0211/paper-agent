// @vitest-environment jsdom
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, Route, Routes } from "react-router-dom"
import { expect, it } from "vitest"

import { SettingsLayout } from "@/components/settings/SettingsLayout"

function renderSettings() {
  render(<MemoryRouter initialEntries={["/settings/models"]}>
    <Routes>
      <Route path="/settings" element={<SettingsLayout />}>
        <Route path="models" element={<p>模型内容</p>} />
        <Route path="general" element={<p>通用内容</p>} />
      </Route>
    </Routes>
  </MemoryRouter>)
}

it("animates only the settings content when another section opens", async () => {
  renderSettings()
  expect(await screen.findByText("模型内容")).toBeTruthy()

  await userEvent.setup().click(screen.getByRole("link", { name: "通用" }))

  const content = document.querySelector('[data-slot="settings-content"]')
  const sidebar = document.querySelector('[data-slot="sidebar"]')
  expect(await screen.findByText("通用内容")).toBeTruthy()
  expect(content?.classList.contains("route-page-enter")).toBe(true)
  expect(sidebar?.classList.contains("route-page-enter")).toBe(false)
})

it("keeps the current section mounted when the settings sidebar closes and reopens", async () => {
  const user = userEvent.setup()
  renderSettings()
  await user.click(screen.getByRole("link", { name: "通用" }))
  const content = await screen.findByText("通用内容")
  await user.click(screen.getByRole("button", { name: "收起设置侧栏" }))
  expect(screen.queryByRole("link", { name: "模型" })).toBeNull()
  await user.click(screen.getByRole("button", { name: "展开设置侧栏" }))
  expect(screen.getByRole("link", { name: "通用" }).getAttribute("aria-current")).toBe("page")
  expect(screen.getByText("通用内容")).toBe(content)
})
