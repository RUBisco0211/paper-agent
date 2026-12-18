import { LabelLayout } from "echarts/features"
import { init, use } from "echarts/core"
import { BarChart, HeatmapChart, LineChart, ScatterChart } from "echarts/charts"
import {
  GridComponent,
  LegendComponent,
  TooltipComponent,
  VisualMapContinuousComponent,
} from "echarts/components"
import { SVGRenderer } from "echarts/renderers"

use([
  LabelLayout,
  SVGRenderer,
  GridComponent,
  LegendComponent,
  TooltipComponent,
  VisualMapContinuousComponent,
  BarChart,
  LineChart,
  ScatterChart,
  HeatmapChart,
])

export function createChart(host: HTMLElement) {
  return init(host, undefined, { renderer: "svg" })
}
