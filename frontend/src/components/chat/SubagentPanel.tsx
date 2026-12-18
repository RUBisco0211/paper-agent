import { useSubagentStream, type SubagentScope } from "@/hooks/useSubagentStream"
import { useState } from "react"
import { ArrowLeft, Bot, LoaderCircle } from "lucide-react"

import { DesignerResult } from "./toolRenderers/ResearchRenderer"
import { MessageBubble } from "@/components/chat/MessageBubble"
import { MessageTime } from "@/components/chat/MessageTime"
import { rightPanel } from "@/components/layout/rightPanelStyles"
import { Button } from "@/components/ui/Button"
import { TruncatedText } from "@/components/ui/Tooltip"
import type { ChildSession } from "@/types/agent"

const labels = { running: "执行中", interrupted: "已中断", completed: "已完成", failed: "未完成" }

function State({ status }: { status: ChildSession["status"] }) {
  return <span className={`inline-flex shrink-0 items-center gap-1 ${rightPanel.metadata}`}>
    {status === "running" && <LoaderCircle className="size-4 animate-spin" />}
    {labels[status]}
  </span>
}

export function SubagentPanel({ sessions, callId, live }: {
  sessions: ChildSession[]; callId?: string; live?: SubagentScope
}) {
  const [selected, setSelected] = useState<string | null>()
  const history = selected === undefined && callId
    ? sessions.find(s => s.calls.includes(callId))
    : sessions.find(s => s.id === selected)
  const child = useSubagentStream(history, live)
  if (!child) return <div className={rightPanel.list}>
    {!sessions.length && <p role="status" className="p-2 text-muted-foreground">暂无子任务</p>}
    {sessions.map(s => <button key={s.id} type="button" className={rightPanel.item} onClick={() => setSelected(s.id)}>
      <Bot className={rightPanel.icon} />
      <span className={rightPanel.content}>
        <TruncatedText className="line-clamp-2 break-words">{s.task}</TruncatedText>
        <span className={`flex flex-wrap items-center justify-between gap-x-2 gap-y-1 ${rightPanel.metadata}`}>
          <State status={s.status} />
          <MessageTime timestamp={s.messages[0]?.created_at} label="调用于" />
        </span>
      </span>
    </button>)}
  </div>

  return <article className={rightPanel.taskDetail}>
    <div className="sticky top-0 z-10 flex items-center justify-between gap-2 border-b bg-background px-3 py-2">
      <Button size="sm" variant="ghost" onClick={() => setSelected(null)}><ArrowLeft />全部子任务</Button>
      <State status={child.status} />
    </div>
    <div className="flex min-w-0 flex-col gap-4 p-4">
      {child.preset === "ui_designer"
        ? <DesignerMessages child={child} />
        : child.messages.map(message => <MessageBubble key={message.id} message={message} />)}
    </div>
  </article>
}

// Only the task and final visual belong in the transcript. Keep the input,
// layout drafts and repair instructions out of Markdown, copy and export.
function DesignerMessages({ child }: { child: ChildSession }) {
  const prompt = child.messages[0]
  const answer = child.messages.at(-1)
  const result = <DesignerResult child={child} />
  return <>
    {prompt?.role === "user" && prompt.content[0]?.type === "text"
      ? <MessageBubble message={{ ...prompt, content: [prompt.content[0]] }} />
      : <p>{child.task}</p>}
    {answer?.role === "assistant" && answer.finished_at && child.status === "completed"
      ? <MessageBubble message={{ ...answer, content: [] }}>{result}</MessageBubble>
      : result}
  </>
}
