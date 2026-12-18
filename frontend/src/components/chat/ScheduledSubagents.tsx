import { useQuery } from "@tanstack/react-query"
import { ListTree } from "lucide-react"
import { useEffect, useRef, useState } from "react"
import { Button } from "@/components/ui/Button"
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetTrigger } from "@/components/ui/Sheet"
import { chatApi } from "@/lib/api/agentscope/chat"
import { SubagentPanel } from "./SubagentPanel"

export function ScheduledSubagents({ agentId, sessionId, replying, callId, onDismiss }: {
  agentId: string; sessionId: string; replying: boolean
  callId?: string; onDismiss?: () => void
}) {
  const [listOpen, setListOpen] = useState(false)
  const open = listOpen || Boolean(callId)
  const tasks = useQuery({
    queryKey: ["subagents", agentId, sessionId],
    enabled: open,
    queryFn: () => chatApi.subagents(agentId, sessionId),
    staleTime: 0,
    retry: false,
  })
  const wasReplying = useRef(replying)
  const { refetch } = tasks
  useEffect(() => {
    if (open && wasReplying.current && !replying) void refetch()
    wasReplying.current = replying
  }, [open, replying, refetch])

  return <Sheet open={open} onOpenChange={next => {
    setListOpen(next)
    if (!next) onDismiss?.()
  }}>
    <SheetTrigger asChild><Button size="sm" variant="ghost"><ListTree />子任务</Button></SheetTrigger>
    <SheetContent aria-describedby={undefined} className="gap-0">
      <SheetHeader className="border-b"><SheetTitle>子任务</SheetTitle></SheetHeader>
      <div className="min-h-0 flex-1 overflow-auto">
        {tasks.isPending ? <p className="p-4 text-muted-foreground">加载中…</p>
          : tasks.isError ? <Button variant="ghost" onClick={() => void tasks.refetch()}>重新加载</Button>
          : <SubagentPanel key={callId} sessions={tasks.data} callId={callId} live={open ? {agentId, sessionId} : undefined} />}
      </div>
    </SheetContent>
  </Sheet>
}
