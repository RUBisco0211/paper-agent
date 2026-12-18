import { EventType } from "@agentscope-ai/agentscope/event"
import { appendEvent } from "@agentscope-ai/agentscope/message"
import { useEffect, useState } from "react"
import { chatApi } from "@/lib/api/agentscope/chat"
import { isTerminalSessionError, waitForReconnect } from "@/lib/api/agentscope/stream"
import type { ChildSession } from "@/types/agent"

export type SubagentScope = { agentId: string; sessionId: string }

export function useSubagentStream(history?: ChildSession, scope?: SubagentScope) {
  const [live, setLive] = useState<ChildSession>()
  const agentId = scope?.agentId
  const sessionId = scope?.sessionId
  const childId = history?.status === "running" ? history.id : undefined

  useEffect(() => {
    setLive(undefined)
    if (!agentId || !sessionId || !childId) return
    const controller = new AbortController()
    const { signal } = controller
    async function listen(agent: string, parent: string, id: string) {
      while (!signal.aborted) {
        const seen = new Set<string>()
        let current: ChildSession | undefined
        try {
          for await (const event of chatApi.streamSubagent(agent, parent, id, signal)) {
            if (signal.aborted) return
            if (event.type === EventType.CUSTOM) {
              if (event.name !== "subagent_snapshot") continue
              const snapshot = event.value as unknown as ChildSession
              if (snapshot.id !== id) continue
              current = snapshot
              setLive(snapshot)
              if (snapshot.status !== "running") return
              continue
            }
            const reply = current?.messages.at(-1)
            if (!current || reply?.role !== "assistant" || !("reply_id" in event) || reply.id !== event.reply_id) continue
            if (seen.has(event.id)) continue
            seen.add(event.id)
            // appendEvent mutates the message. Keep React state and cached history immutable.
            const next = { ...reply, content: reply.content.map(block => block.type === "text" ? {...block} : block) }
            appendEvent(next, event)
            current = { ...current, messages: [...current.messages.slice(0, -1), next] }
            setLive(current)
          }
        } catch (error) {
          if (signal.aborted || isTerminalSessionError(error)) return
        }
        await waitForReconnect(signal)
      }
    }
    void listen(agentId, sessionId, childId).finally(() => controller.abort())
    return () => controller.abort()
  }, [agentId, sessionId, childId])

  return childId && live?.id === childId ? live : history
}
