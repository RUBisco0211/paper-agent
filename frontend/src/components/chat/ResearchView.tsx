import {
  JSONUIProvider,
  Renderer,
  type ComponentRenderProps,
  type ComponentRegistry,
} from "@json-render/react"
import { Bot, Maximize2 } from "lucide-react"
import { useContext } from "react"

import { Button } from "@/components/ui/Button"
import { Dialog, DialogContent, DialogTitle, DialogTrigger } from "@/components/ui/Dialog"
import { TruncatedText } from "@/components/ui/Tooltip"
import { OpenSubagentContext } from "./toolRenderers/SubagentRenderer"
import { CitationBadge } from "./CitationBadge"
import { parseView, type Data, type Plot, type Table, type Timeline } from "./researchLayout"

import { ResearchChart } from "./ResearchChart"
import { label, plotFields } from "./researchChartOptions"

function registryFor(data: Data, hasChart: boolean, citations?: ReadonlySet<string>): ComponentRegistry {
  function cell(row: Data["rows"][number], key: string) {
    const id = row.citations?.[key]
    const value = row.values[key] ?? "—"
    return (
      <>
        {value}
        {id && citations?.has(id) && <CitationBadge citationId={id}>来源</CitationBadge>}
      </>
    )
  }

  function renderTable(columns: string[]) {
    return (
      <div className="@container min-w-0 overflow-x-auto">
        <table className="w-full text-left tabular-nums">
          <thead className="bg-muted">
            <tr>
              {columns.map((k) => (
                <th key={k} scope="col" className="whitespace-nowrap px-1 py-2 font-medium @lg:px-3">
                  {label(data, k)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {data.rows.map((row, i) => (
              <tr key={i} className="border-t">
                {columns.map((k) => (
                  <td key={k} className="max-w-80 min-w-14 px-1 py-2 align-top break-words @lg:px-3">
                    {cell(row, k)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }

  function Chart({ element }: ComponentRenderProps<Plot["props"]>) {
    const plot = element as Plot
    return (
      <ResearchChart data={data} plot={plot}>
        {renderTable(plotFields(plot))}
      </ResearchChart>
    )
  }

  return {
    Stack: ({ children }) => <div className="flex min-w-0 flex-col gap-5">{children}</div>,
    Grid: ({ children }) => (
      <div className="@container">
        <div className="grid gap-5 @2xl:grid-cols-2">{children}</div>
      </div>
    ),
    BarChart: Chart,
    LineChart: Chart,
    ScatterChart: Chart,
    Heatmap: Chart,
    Timeline: ({
      element: {
        props: { x, y },
      },
    }: ComponentRenderProps<Timeline["props"]>) => (
      <ol aria-label={label(data, x)} className="ml-1 border-l">
        {data.rows.map((r, i) => (
          <li key={i} className="relative pl-5 pb-4 last:pb-0">
            <span className="absolute top-2 -left-1 size-2 rounded-full bg-primary" />
            <div className="font-medium tabular-nums">
              {cell(r, x)} {data.columns.find((c) => c.key === x)?.unit}
            </div>
            <div className="break-words text-muted-foreground">
              {cell(r, y)} {data.columns.find((c) => c.key === y)?.unit}
            </div>
          </li>
        ))}
      </ol>
    ),
    ComparisonTable: ({ element }: ComponentRenderProps<Table["props"]>) => {
      const table = renderTable(element.props.columns)
      if (!hasChart) return table
      return (
        <details className="min-w-0">
          <summary className="cursor-pointer text-meta text-muted-foreground hover:text-foreground">
            对比表
          </summary>
          {table}
        </details>
      )
    },
  }
}

export function ResearchView({
  input,
  spec,
  citations,
  title,
  callId,
}: {
  input: unknown
  spec: unknown
  citations?: ReadonlySet<string>
  title?: string
  callId?: string
}) {
  const openChild = useContext(OpenSubagentContext)
  const parsed = parseView(input, spec)
  if (!parsed) return <span role="alert">图表无法显示，请重新生成</span>
  const hasChart = Object.values(parsed.view.elements).some((node) =>
    ["LineChart", "BarChart", "ScatterChart", "Heatmap"].includes(node.type),
  )
  const registry = registryFor(parsed.data, hasChart, citations)
  const content = (
    <JSONUIProvider registry={registry}>
      <Renderer registry={registry} spec={parsed.view} />
    </JSONUIProvider>
  )
  return (
    <section
      data-slot="research-view"
      className="min-w-0 w-full max-w-full space-y-3 overflow-hidden border-y py-3"
    >
      <Dialog>
        <div className="flex items-center justify-between gap-2">
          <TruncatedText className="min-w-0 truncate font-medium">{title ?? "研究结果"}</TruncatedText>
          <div className="flex shrink-0 items-center gap-1">
            {callId && openChild && (
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label="查看子任务"
                tooltip="查看子任务"
                onClick={() => openChild(callId)}
              >
                <Bot />
              </Button>
            )}
            <DialogTrigger asChild>
              <Button variant="ghost" size="icon-sm" aria-label="放大" tooltip="放大">
                <Maximize2 />
              </Button>
            </DialogTrigger>
          </div>
        </div>
        <DialogContent className="max-h-[90dvh] overflow-auto sm:max-w-[92vw]" aria-describedby={undefined}>
          <DialogTitle className="min-w-0 pr-8">
            <TruncatedText className="block truncate">{title ?? "研究结果"}</TruncatedText>
          </DialogTitle>
          {content}
        </DialogContent>
      </Dialog>
      {content}
    </section>
  )
}
