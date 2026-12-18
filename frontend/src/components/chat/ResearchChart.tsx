import { useEffect, useRef, useState, type ReactNode } from "react"
import type { ECharts } from "echarts/core"
import type { Data, Plot } from "./researchLayout"
import { chartOptions, label, plotFields } from "./researchChartOptions"

const titles = { BarChart: "柱状图", LineChart: "折线图", ScatterChart: "散点图", Heatmap: "热力图" }

export function ResearchChart({ data, plot, children }: { data: Data; plot: Plot; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  const [failed, setFailed] = useState(false)
  const { x, y } = plot.props
  const metrics = plot.type === "Heatmap" ? [plot.props.value] : Array.isArray(y) ? y : [y]
  const title = metrics.map((k) => label(data, k)).join(" / ")
  const horizontal = label(data, x)
  const vertical = plot.type === "Heatmap" ? label(data, plot.props.y) : null
  const count = (key: string) => new Set(data.rows.map((r) => r.values[key])).size
  const matrix = plot.type === "Heatmap"
  const aspectRatio =
    plot.props.aspectRatio ?? (matrix ? undefined : plot.type === "ScatterChart" ? "4/3" : "16/9")
  const matrixHeight = matrix ? Math.max(aspectRatio ? 0 : 204, count(plot.props.y) * 36 + 56) : undefined
  // Cap both dimensions together. Dense matrices still need room for every row.
  const maxWidth = aspectRatio ? `calc(var(--plot-max-height) * ${aspectRatio})` : undefined
  const minWidth = matrix
    ? count(x) * 70 + 92
    : plot.type === "BarChart"
      ? Math.min(4800, data.rows.length * (metrics.length * 10 + 18) + 60)
      : undefined

  useEffect(() => {
    const host = ref.current!
    let chart: ECharts | undefined
    let active = true
    let loading = false
    let width = 0
    let height = 0
    function resize() {
      if (!active || !host.clientWidth || !host.clientHeight || loading) return
      if (chart) {
        if (width === host.clientWidth && height === host.clientHeight) return
        width = host.clientWidth
        height = host.clientHeight
        chart.resize()
        return
      }
      loading = true
      void import("./researchChartEngine")
        .then(({ createChart }) => {
          if (!active || !host.clientWidth || !host.clientHeight) return
          width = host.clientWidth
          height = host.clientHeight
          chart = createChart(host)
          chart.setOption(chartOptions(data, plot, getComputedStyle(host)))
        })
        .catch(() => {
          if (active) setFailed(true)
        })
        .finally(() => {
          loading = false
        })
    }
    const observer = new ResizeObserver(resize)
    observer.observe(host)
    resize()
    return () => {
      active = false
      observer.disconnect()
      chart?.dispose()
    }
  }, [data, plot])

  const cited = plotFields(plot).some((k) => data.rows.some((r) => r.citations?.[k]))
  return (
    <figure className="min-w-0 space-y-2">
      <figcaption className="flex flex-wrap items-baseline justify-between gap-1">
        <span className="font-medium">{metrics.length > 1 ? horizontal : title}</span>
        {metrics.length === 1 && (
          <span className="text-meta text-muted-foreground">
            {vertical ? vertical + " × " : ""}
            {horizontal}
          </span>
        )}
      </figcaption>
      <div className="overflow-x-auto" hidden={failed}>
        <div
          ref={ref}
          role="img"
          aria-label={titles[plot.type] + " · " + title}
          className="research-chart mx-auto w-full font-sans text-meta"
          style={{
            aspectRatio,
            minWidth,
            maxWidth,
            height: aspectRatio ? undefined : matrixHeight,
            minHeight: matrixHeight,
          }}
        />
      </div>
      {failed ? <span role="alert">图表加载失败，请刷新重试</span> : null}
      <details open={failed || undefined}>
        <summary className="cursor-pointer text-meta text-muted-foreground hover:text-foreground">
          {cited ? "数据与来源" : "数据"}
        </summary>
        {children}
      </details>
    </figure>
  )
}
