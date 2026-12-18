// @vitest-environment jsdom
import { render, waitFor } from "@testing-library/react"
import { expect, it, vi } from "vitest"

import { ResearchChart } from "@/components/chat/ResearchChart"
import { createChart } from "@/components/chat/researchChartEngine"

vi.mock("@/components/chat/researchChartEngine", () => ({ createChart: vi.fn() }))

it("only resizes an existing chart when its visible dimensions change", async () => {
  let notify!: () => void
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback: () => void) { notify = callback }
    observe() {}
    disconnect() {}
  })
  const chart = { setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() }
  vi.mocked(createChart).mockReturnValue(chart as unknown as ReturnType<typeof createChart>)
  try {
    const data = {
      columns: [{ key: "x", label: "步数" }, { key: "y", label: "损失" }],
      rows: [{ values: { x: 1, y: 0.2 } }],
    }
    const { getByRole, unmount } = render(
      <ResearchChart data={data} plot={{ type: "LineChart", props: { x: "x", y: "y" } }}>
        数据
      </ResearchChart>,
    )
    const host = getByRole("img")
    let width = 360
    Object.defineProperties(host, { clientWidth: { get: () => width }, clientHeight: { value: 240 } })
    notify()
    await waitFor(() => expect(chart.setOption).toHaveBeenCalledOnce())
    width = 0
    notify()
    width = 360
    notify()
    expect(chart.resize).not.toHaveBeenCalled()
    width = 400
    notify()
    expect(chart.resize).toHaveBeenCalledOnce()
    expect(createChart).toHaveBeenCalledOnce()
    unmount()
    expect(chart.dispose).toHaveBeenCalledOnce()
  } finally {
    vi.unstubAllGlobals()
  }
})
