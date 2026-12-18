import { memo } from "react"
import { LoaderCircle } from "lucide-react"

import type { ChildSession } from "@/types/agent"
import { ResearchView } from "../ResearchView"
import { getResultText, parseInput } from "./shared"
import type { ToolCallWithResult } from "./types"

function Progress() {
  return <span role="status" className="inline-flex items-center gap-2 text-muted-foreground">
    <LoaderCircle className="size-4 animate-spin" />正在生成图表
  </span>
}

function Failure() {
  return <span role="alert" className="text-destructive">图表未生成，请重试</span>
}

export function renderResearch(pair: ToolCallWithResult, citations?: ReadonlySet<string>, finished?: boolean) {
  const result = pair.result
  if (!result || result.state === "running") return finished ? null : <Progress />
  if (result.state === "error") {
    const code = parseInput(getResultText(result)).code
    if (code === "ui_limit") return <span role="alert">本轮已达上限，请分轮展示</span>
    if (code === "ui_input") return <span role="alert">请核对数据和引用后重试</span>
  }
  if (result.state === "interrupted") return <span className="text-muted-foreground">已停止</span>
  const ui = result.metadata?.ui
  if (result.state !== "success" || !ui || typeof ui !== "object" || !("version" in ui)
    || ui.version !== 1 || !("spec" in ui)) return <Failure />
  return <InlineResearch callId={pair.call.id} args={pair.call.input} spec={ui.spec} citations={citations} />
}

// Keep the memo boundary before JSON parsing. Rebuilding the json-render
// registry on every workspace update would remount all of its chart components.
const InlineResearch = memo(function InlineResearch({ callId, args, spec, citations }: {
  callId: string
  args: string
  spec: unknown
  citations?: ReadonlySet<string>
}) {
  const { task, input } = parseInput(args)
  return <ResearchView callId={callId} input={input} spec={spec} title={typeof task === "string" ? task : undefined} citations={citations} />
})

export const DesignerResult = memo(function DesignerResult({ child }: { child: ChildSession }) {
  if (child.status === "running") return <Progress />
  if (child.status === "interrupted") return null
  const source = child.messages[0]?.content[1]
  const answer = child.messages.at(-1)
  if (child.status !== "completed" || source?.type !== "text" || answer?.role !== "assistant") return <Failure />
  const layout = answer.content.filter(block => block.type === "text").map(block => block.text).join("\n")
  return <ResearchView input={parseInput(source.text)} spec={parseInput(layout)} />
})
