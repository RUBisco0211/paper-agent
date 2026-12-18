import type { EChartsOption } from "echarts"
import type { Data, Plot } from "./researchLayout"

export function label(data: Data, key: string) {
  const col = data.columns.find((c) => c.key === key)!
  return col.unit ? `${col.label} (${col.unit})` : col.label
}

export function plotFields(plot: Plot) {
  const { x, y } = plot.props
  if (plot.type === "Heatmap") return [x, plot.props.y, plot.props.value]
  if (plot.type === "ScatterChart" && plot.props.label) return [plot.props.label, x, plot.props.y]
  return [x, ...(Array.isArray(y) ? y : [y])]
}

// SVG paint attributes inherit the active theme, including in a portalled dialog.
const colors = [
  "var(--chart-1)",
  "var(--plot-secondary)",
  "var(--plot-third)",
  "var(--plot-fourth)",
  "var(--plot-fifth)",
]
// The default hover effect parses colors in JS and cannot lighten CSS variables.
const emphasis = { disabled: true }
const muted = "var(--muted-foreground)"
const border = "var(--border)"
const foreground = "var(--foreground)"
const symbols = ["circle", "diamond", "triangle", "rect", "roundRect"]

export function chartOptions(
  data: Data,
  plot: Plot,
  font?: Pick<CSSStyleDeclaration, "fontFamily" | "fontSize">,
): EChartsOption {
  const rows = data.rows.map((r) => r.values)
  const { x } = plot.props
  const fields = plotFields(plot)
  const text = {
    fontFamily: font?.fontFamily,
    fontSize: font?.fontSize ? parseFloat(font.fontSize) : undefined,
  }
  const axis = {
    axisLabel: { ...text, color: muted, hideOverlap: true, width: 86, overflow: "truncate" as const },
    axisTick: { show: false },
    axisLine: { show: true, lineStyle: { color: border } },
    splitLine: { lineStyle: { color: border, type: "dashed" as const } },
  }
  const multi = (plot.type === "LineChart" || plot.type === "BarChart") && fields.length > 2
  let visible = rows
  const options: EChartsOption = {
    animation: false,
    color: colors,
    textStyle: { ...text, color: foreground },
    grid: { left: 6, right: 14, top: multi ? 48 : 14, bottom: 6, containLabel: true },
    legend: multi
      ? {
          type: "scroll",
          top: 0,
          left: 0,
          right: 0,
          selectedMode: false,
          textStyle: { ...text, color: foreground },
          pageTextStyle: { ...text, color: muted },
          pageIconColor: foreground,
          pageIconInactiveColor: border,
        }
      : undefined,
    tooltip: {
      trigger: plot.type === "BarChart" || plot.type === "LineChart" ? "axis" : "item",
      renderMode: "richText",
      confine: true,
      transitionDuration: 0,
      backgroundColor: "var(--popover)",
      borderColor: border,
      borderWidth: 1,
      borderRadius: 0,
      textStyle: { ...text, color: "var(--popover-foreground)" },
      axisPointer: { lineStyle: { color: muted }, label: { show: false } },
      formatter: (params) => {
        const item = Array.isArray(params) ? params[0] : params
        if (!item) return ""
        const row = visible[item.dataIndex]
        if (!row) return ""
        return fields.map((k) => label(data, k) + "  " + (row[k] ?? "—")).join("\n")
      },
    },
  }
  if (plot.type === "Heatmap") {
    const { y, value } = plot.props
    const xs = [...new Set(rows.map((r) => String(r[x])))]
    const ys = [...new Set(rows.map((r) => String(r[y])))]
    visible = rows.filter((r) => r[value] != null)
    const values = visible.map((r) => Number(r[value]))
    const low = Math.min(...values),
      high = Math.max(...values)
    return {
      ...options,
      xAxis: { ...axis, type: "category", data: xs, splitArea: { show: false } },
      yAxis: { ...axis, type: "category", data: ys, inverse: true, splitArea: { show: false } },
      visualMap: {
        type: "continuous",
        show: false,
        dimension: 2,
        min: low,
        max: high,
        inRange: { opacity: [0.12, 0.52] },
      },
      series: [
        {
          type: "heatmap",
          emphasis,
          itemStyle: { color: colors[0], borderWidth: 2, borderColor: "var(--background)" },
          label: {
            ...text,
            show: true,
            opacity: 1,
            color: foreground,
            formatter: (p) => String(values[p.dataIndex]),
          },
          data: visible.map((r, i) => [xs.indexOf(String(r[x])), ys.indexOf(String(r[y])), values[i]]),
        },
      ],
    }
  }
  if (plot.type === "ScatterChart") {
    const { y, label: point } = plot.props
    visible = rows.filter((r) => r[y] != null)
    return {
      ...options,
      grid: { ...options.grid, top: point ? 30 : 14 },
      xAxis: { ...axis, type: "value", scale: true },
      yAxis: { ...axis, type: "value", scale: true },
      series: [
        {
          type: "scatter",
          emphasis,
          symbolSize: 10,
          label: {
            ...text,
            color: foreground,
            show: !!point,
            position: "top",
            formatter: (params) => params.name,
            width: 90,
            overflow: "truncate",
          },
          labelLayout: { hideOverlap: true },
          data: visible.map((r) => ({
            name: point ? String(r[point] ?? "") : "",
            value: [Number(r[x]), Number(r[y])],
          })),
        },
      ],
    }
  }
  const line = plot.type === "LineChart"
  const numeric = line && rows.every((r) => typeof r[x] === "number")
  return {
    ...options,
    xAxis: numeric
      ? { ...axis, type: "value", scale: true }
      : { ...axis, type: "category", data: rows.map((r) => String(r[x])), boundaryGap: !line },
    yAxis: { ...axis, type: "value", scale: line },
    series: fields.slice(1).map((k, i) => {
      const name = label(data, k)
      const values = rows.map((r) => r[k] as number | null)
      if (!line) return { type: "bar", emphasis, name, barMaxWidth: 44, data: values }
      return {
        type: "line",
        emphasis,
        name,
        symbol: symbols[i],
        symbolSize: 7,
        connectNulls: false,
        lineStyle: { type: (["solid", "dashed", "dotted", "solid", "dashed"] as const)[i] },
        data: numeric ? rows.map((r, j) => [Number(r[x]), values[j]]) : values,
      }
    }),
  }
}
