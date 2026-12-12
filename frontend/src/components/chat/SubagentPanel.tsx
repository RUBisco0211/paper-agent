import { useState } from "react"
import { ArrowLeft, Bot, LoaderCircle } from "lucide-react"

import { MessageBubble } from "@/components/chat/MessageBubble"
import { MessageTime } from "@/components/chat/MessageTime"
import { rightPanel } from "@/components/layout/rightPanelStyles"
import { Button } from "@/components/ui/Button"
import type { ChildSession } from "@/types/agent"

const labels = { running: "执行中", interrupted: "已中断", completed: "已完成", failed: "未完成" }

function State({ status }: { status: ChildSession["status"] }) {
  return <span className="inline-flex shrink-0 items-center gap-1 text-muted-foreground">
    {status === "running" && <LoaderCircle className="size-4 animate-spin" />}
    {labels[status]}
  </span>
}

export function SubagentPanel({ sessions, callId }: { sessions: ChildSession[]; callId?: string }) {
  const [selected, setSelected] = useState<string | null>()
  const child = selected === undefined && callId
    ? sessions.find(s => s.calls.includes(callId))
    : sessions.find(s => s.id === selected)
  if (!child) return <div className={rightPanel.list}>
    {!sessions.length && <p role="status" className="p-2 text-muted-foreground">暂无子任务</p>}
    {sessions.map(s => <button key={s.id} type="button" className={rightPanel.item} onClick={() => setSelected(s.id)}>
      <Bot className={rightPanel.icon} />
      <span className={rightPanel.content}>
        <span className="line-clamp-2 break-words" title={s.task}>{s.task}</span>
        <span className={`flex flex-wrap items-center justify-between gap-x-2 gap-y-1 ${rightPanel.metadata}`}>
          <State status={s.status} />
          <MessageTime timestamp={s.messages[0]?.created_at} label="调用于" />
        </span>
      </span>
    </button>)}
  </div>

  return <article className="min-w-0 break-words">
    <div className="sticky top-0 z-10 flex items-center justify-between gap-2 border-b bg-background px-3 py-2">
      <Button size="sm" variant="ghost" onClick={() => setSelected(null)}><ArrowLeft />全部子任务</Button>
      <State status={child.status} />
    </div>
    <div className="flex min-w-0 flex-col gap-4 p-4">
      {child.messages.map(message => <MessageBubble key={message.id} message={message} />)}
    </div>
  </article>
}
