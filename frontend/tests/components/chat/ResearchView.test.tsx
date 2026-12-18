// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react"
import { expect, it } from "vitest"

import { chartOptions } from "@/components/chat/researchChartOptions"
import { ResearchView } from "@/components/chat/ResearchView"

const input = {
  columns: [
    { key: "method", label: "方法" },
    { key: "score", label: "准确率", unit: "%" },
  ],
  rows: [{ values: { method: "Baseline", score: 83.75 } }],
}
const table = { type: "ComparisonTable", props: { columns: ["method", "score"] } }
const spec = { root: "main", elements: { main: table } }

it("binds a comparison table to the supplied values when enlarged", () => {
  render(<ResearchView input={input} spec={spec} />)
  expect(screen.getByRole("columnheader", { name: /准确率.*%/ })).toBeTruthy()
  fireEvent.click(screen.getByRole("button", { name: "放大" }))
  expect(screen.getByRole("dialog").textContent).toContain("83.75")
})

it("rejects the entire layout when a node can trigger actions", () => {
  const unsafe = { ...table, on: { press: { action: "navigate", params: { url: "/" } } } }
  render(<ResearchView input={input} spec={{ ...spec, elements: { main: unsafe } }} />)
  expect(screen.queryByRole("table")).toBeNull()
  expect(screen.getByRole("alert")).toBeTruthy()
})

it("shows missing data as a gap and preserves zero when charts share a timeline", () => {
  const data = {
    ...input,
    rows: [...input.rows, { values: { method: "B", score: null } }, { values: { method: "C", score: 0 } }],
  }
  const props = { x: "method", y: "score" }
  render(
    <ResearchView
      input={data}
      spec={{
        root: "v",
        elements: {
          v: { type: "Stack", props: {}, children: ["line", "bar", "time"] },
          line: { type: "LineChart", props },
          bar: { type: "BarChart", props },
          time: { type: "Timeline", props },
        },
      }}
    />,
  )
  expect(screen.getByRole("img", { name: /折线图.*准确率.*%/ })).toBeTruthy()
  expect(screen.getByRole("img", { name: /柱状图/ })).toBeTruthy()
  // ECharts renders paths. Check the samples and gap policy at its input boundary.
  expect(chartOptions(data, { type: "LineChart", props }).series).toMatchObject([
    { type: "line", data: [83.75, null, 0], connectNulls: false },
  ])
  expect(chartOptions(data, { type: "BarChart", props }).series).toMatchObject([
    { type: "bar", data: [83.75, null, 0] },
  ])
  expect(screen.getByRole("list").textContent).toContain("0")
})

it.each(["cycle", "unknown", "expression"])("rejects %s without executing DSL", (kind) => {
  const main =
    kind === "cycle"
      ? { type: "Stack", props: {}, children: ["main"] }
      : kind === "expression"
        ? { type: "ComparisonTable", props: { columns: [{ $state: "/score" }] } }
        : { type: "HTML", props: { html: "<img>" } }
  render(<ResearchView input={input} spec={{ root: "main", elements: { main } }} />)
  expect(screen.getByRole("alert")).toBeTruthy()
})

const experiment = {
  columns: [...input.columns, { key: "step", label: "步数" }, { key: "base", label: "基线", unit: "%" }],
  rows: [
    { values: { method: "A", step: 1, score: -2, base: 0 } },
    { values: { method: "B", step: 2, score: null, base: 4 } },
    { values: { method: "C", step: 16, score: 7, base: 9 } },
  ],
}

it.each([
  ["LineChart", { x: "step", y: ["score", "base"] }, /折线图/],
  ["BarChart", { x: "method", y: ["score", "base"] }, /柱状图/],
  ["ScatterChart", { x: "step", y: "score", label: "method" }, /散点图/],
  ["Heatmap", { x: "method", y: "step", value: "score" }, /热力图/],
] as const)("renders %s with accessible original values when data is sparse", (type, props, title) => {
  render(<ResearchView input={experiment} spec={{ root: "v", elements: { v: { type, props } } }} />)
  const figure = screen.getByRole("figure")
  expect(screen.getByRole("img", { name: title })).toBeTruthy()
  expect(figure.textContent).toContain("-2")
  expect(figure.textContent).toContain("—")
})

it("spaces numeric samples by coordinate and retains gaps when multiple methods share an axis", () => {
  const option = chartOptions(experiment, { type: "LineChart", props: { x: "step", y: ["score", "base"] } })
  expect(option.xAxis).toMatchObject({ type: "value" })
  expect(option.series).toMatchObject([
    {
      type: "line",
      connectNulls: false,
      data: [
        [1, -2],
        [2, null],
        [16, 7],
      ],
    },
    {
      type: "line",
      data: [
        [1, 0],
        [2, 4],
        [16, 9],
      ],
    },
  ])
})

it("uses distinct cells and keeps missing heat values blank when coordinates are numeric", () => {
  const option = chartOptions(experiment, {
    type: "Heatmap",
    props: { x: "method", y: "step", value: "score" },
  })
  expect(option.series).toMatchObject([
    {
      type: "heatmap",
      data: [
        [0, 0, -2],
        [2, 2, 7],
      ],
    },
  ])
})

it("keeps CSS theme colors on hover when the pointer highlights a series", () => {
  const option = chartOptions(experiment, { type: "LineChart", props: { x: "step", y: "score" } })
  expect(option.color).toContain("var(--chart-1)")
  expect(option.series).toMatchObject([{ emphasis: { disabled: true } }])
  expect(option.tooltip).toMatchObject({ renderMode: "richText", trigger: "axis" })
})

it("keeps an accompanying table collapsed when a chart already presents the results", () => {
  render(
    <ResearchView
      input={input}
      spec={{
        root: "v",
        elements: {
          v: { type: "Stack", props: {}, children: ["line", "table"] },
          line: { type: "LineChart", props: { x: "method", y: "score" } },
          table,
        },
      }}
    />,
  )
  const summary = screen.getByText("对比表")
  expect(summary.closest("details")?.open).toBe(false)
  fireEvent.click(summary)
  expect(summary.closest("details")?.open).toBe(true)
  expect(summary.closest("details")?.textContent).toContain("83.75")
})

it("shows supplied point names when a scatter chart has a label column", () => {
  const options = chartOptions(experiment, {
    type: "ScatterChart",
    props: { x: "step", y: "score", label: "method" },
  })
  expect(options.series).toMatchObject([
    {
      type: "scatter",
      label: { show: true },
      data: [
        { name: "A", value: [1, -2] },
        { name: "C", value: [16, 7] },
      ],
    },
  ])
})

it("retains each preset in the enlarged view when a grid mixes chart ratios", () => {
  const elements = {
    root: { type: "Grid", props: {}, children: ["a", "b", "c", "d"] },
    a: { type: "ScatterChart", props: { x: "step", y: "score", aspectRatio: "1/1" } },
    b: { type: "LineChart", props: { x: "step", y: "score", aspectRatio: "4/3" } },
    c: { type: "BarChart", props: { x: "step", y: "score", aspectRatio: "16/9" } },
    d: { type: "Heatmap", props: { x: "method", y: "step", value: "score", aspectRatio: "1/1" } },
  }
  render(<ResearchView input={experiment} spec={{ root: "root", elements }} />)
  const ratios = () => screen.getAllByRole("img").map((el) => el.style.aspectRatio.replaceAll(" ", ""))
  expect(ratios()).toEqual(["1/1", "4/3", "16/9", "1/1"])
  fireEvent.click(screen.getByRole("button", { name: "放大" }))
  expect(ratios()).toEqual(["1/1", "4/3", "16/9", "1/1"])
})

it("uses responsive defaults when old chart messages have no preset", () => {
  const props = { x: "step", y: "score" }
  const elements = {
    root: { type: "Stack", props: {}, children: ["a", "b", "c", "d"] },
    a: { type: "ScatterChart", props },
    b: { type: "LineChart", props },
    c: { type: "BarChart", props },
    d: { type: "Heatmap", props: { x: "method", y: "step", value: "score" } },
  }
  render(<ResearchView input={experiment} spec={{ root: "root", elements }} />)
  expect(screen.getAllByRole("img").map((el) => el.style.aspectRatio.replaceAll(" ", ""))).toEqual([
    "4/3",
    "16/9",
    "16/9",
    "",
  ])
})
