import { createContext, useContext } from "react"

import { Button } from "@/components/ui/Button"
import { getResultText, parseInput } from "./shared"
import type { ToolCallWithResult, ToolRenderer } from "./types"

export const OpenSubagentContext = createContext<((callId: string) => void) | null>(null)

function Delegation({ pair }: { pair: ToolCallWithResult }) {
  const open = useContext(OpenSubagentContext)
  const { task, preset } = parseInput(pair.call.input)
  const state = pair.result?.state
  const answer = state === "success" && preset ? getResultText(pair.result) : ""
  return <div className="space-y-2 py-2 break-words">
    {typeof task === "string" && <p className="text-muted-foreground">{task}</p>}
    {state === "error" && <p role="alert" className="text-destructive">子任务未完成，请重试</p>}
    {state === "interrupted" && <p>已停止</p>}
    {answer && <p className="max-h-48 overflow-auto whitespace-pre-wrap">{answer}</p>}
    {open && <Button size="sm" variant="outline" onClick={() => open(pair.call.id)}>查看子会话</Button>}
  </div>
}

export const SubagentRenderer: ToolRenderer = {
  standalone: true,
  renderHeader: () => <span>调用子 Agent</span>,
  renderBody: pair => <Delegation pair={pair} />,
}
