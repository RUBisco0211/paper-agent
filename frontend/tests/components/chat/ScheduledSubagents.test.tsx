// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query"
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react"
import { expect, it, vi } from "vitest"
import { createQueryClient } from "@/app/query"
import { ScheduledSubagents } from "@/components/chat/ScheduledSubagents"

const subagents = vi.hoisted(() => vi.fn())
const streamSubagent = vi.hoisted(() => vi.fn())
vi.mock("@/lib/api/agentscope/chat", () => ({ chatApi: { subagents, streamSubagent } }))

it("refreshes the open list when the reply finishes", async () => {
  subagents.mockResolvedValueOnce([]).mockResolvedValue([{
    id: "child", task: "年度指标", messages: [], status: "completed", preset: "ui_designer", calls: [],
  }])
  const client = createQueryClient()
  const page = (replying: boolean) => <QueryClientProvider client={client}>
    <ScheduledSubagents sessionId="session" agentId="reader" replying={replying} />
  </QueryClientProvider>
  const { rerender } = render(page(true))
  fireEvent.click(screen.getByRole("button", {name:"子任务"}))
  await screen.findByText("暂无子任务")
  rerender(page(false))
  expect(await screen.findByText("年度指标")).toBeTruthy()
})

it("opens the matching child from a resumed chart and resets to the list on close", async () => {
  const child = { id: "chart", task: "年度指标", messages: [], status: "completed", preset: "ui_designer", calls: ["initial", "resumed"] }
  subagents.mockResolvedValue([child, { ...child, id: "other", task: "其他任务", calls: ["other"] }])
  const client = createQueryClient()
  const close = vi.fn()
  const page = (callId?: string) => <QueryClientProvider client={client}>
    <ScheduledSubagents sessionId="run" agentId="agent" replying={false} callId={callId} onDismiss={close} />
  </QueryClientProvider>
  const { rerender } = render(page("resumed"))
  await screen.findByRole("button", { name: "全部子任务" })
  expect(screen.getByText("年度指标")).toBeTruthy()
  expect(screen.queryByText("其他任务")).toBeNull()
  fireEvent.click(screen.getByRole("button", { name: "Close" }))
  expect(close).toHaveBeenCalledOnce()
  rerender(page())
  fireEvent.click(screen.getByRole("button", { name: "子任务" }))
  expect(await screen.findByText("其他任务")).toBeTruthy()
})

it("rebases a scheduled child on reconnect and closes the stream when it finishes", async () => {
  const child = {id:"one", task:"校对", preset:"editor", status:"running", calls:["a"], messages:[]}
  const snapshot = (status: string, text: string) => ({
    type:"CUSTOM", name:"subagent_snapshot", value:{ ...child, status, messages:[
      {id:"reply", name:"Editor", role:"assistant", content:[{type:"text", id:"b", text}]},
    ]},
  })
  subagents.mockClear().mockResolvedValue([child])
  streamSubagent.mockImplementationOnce(async function* () {
    yield snapshot("running", "草稿")
    throw new Error("connection lost")
  }).mockImplementationOnce(async function* () {
    yield snapshot("completed", "校对完成")
  })
  render(<QueryClientProvider client={createQueryClient()}>
    <ScheduledSubagents sessionId="run" agentId="agent" replying callId="a" />
  </QueryClientProvider>)
  await screen.findByText("草稿")
  await waitFor(() => expect(screen.getByText("校对完成")).toBeTruthy(), { timeout: 2500 })
  expect(screen.queryByText("草稿")).toBeNull()
  expect(streamSubagent.mock.calls[1][3].aborted).toBe(true)
  vi.useFakeTimers()
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(6200) })
    expect(streamSubagent).toHaveBeenCalledTimes(2)
    expect(subagents).toHaveBeenCalledOnce()
  } finally {
    vi.useRealTimers()
  }
})
