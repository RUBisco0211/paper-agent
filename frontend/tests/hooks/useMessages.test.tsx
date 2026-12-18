// @vitest-environment jsdom
import { act, renderHook, waitFor } from "@testing-library/react"
import { beforeEach, expect, it, vi } from "vitest"
import { ApiError } from "@/lib/api/agentscope/client"
import type { ToolCallBlock } from "@agentscope-ai/agentscope/message"

const api = vi.hoisted(() => ({
  messages: vi.fn(),
  interrupt: vi.fn(),
  streamEvents: vi.fn(),
  trigger: vi.fn(),
  triggerQuoted: vi.fn(),
}))

vi.mock("@/lib/api/agentscope", () => ({
  sessionApi: api,
  chatApi: { trigger: api.trigger, triggerQuoted: api.triggerQuoted },
  takeFreshlyCreated: () => false,
}))

import { useMessages } from "@/hooks/useMessages"

beforeEach(() => vi.clearAllMocks())

it("reconnects the event stream when the connection drops", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () {
    throw new Error("connection closed")
  })

  const { unmount } = renderHook(() => useMessages("agent-1", "session-1"))

  await waitFor(() => expect(api.streamEvents).toHaveBeenCalledTimes(2), {
    timeout: 2500,
  })
  unmount()
})

it("shows a reconnecting state while a transient stream failure is being retried", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () {
    throw new Error("connection closed")
  })

  const { result, unmount } = renderHook(() => useMessages("agent-1", "session-1"))
  await waitFor(() => expect(result.current.reconnecting).toBe(true))
  expect(result.current.error).toBeNull()
  unmount()
})

it("reports an unfinished answer when history ends with a user message after restart", async () => {
  api.messages.mockResolvedValue({
    messages: [{ id: "user-1", role: "user", content: [] }],
    is_running: false,
  })
  api.streamEvents.mockImplementation(async function* () {
    await new Promise(() => {})
  })

  const { result, unmount } = renderHook(() => useMessages("agent-1", "session-1"))

  await waitFor(() => expect(result.current.loading).toBe(false))
  expect(result.current.historyInterrupted).toBe(true)
  unmount()
})

it("does not retry a stream for a deleted session", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () {
    throw new ApiError(404, "Session not found")
  })

  const { unmount } = renderHook(() => useMessages("agent-1", "session-1"))
  await waitFor(() => expect(api.streamEvents).toHaveBeenCalledTimes(1))
  await new Promise((resolve) => setTimeout(resolve, 1200))
  expect(api.streamEvents).toHaveBeenCalledTimes(1)
  unmount()
})

it("returns an ask-user answer as an external result for the same reply", async () => {
  api.messages.mockResolvedValue({ messages: [{
    id: "reply-1", role: "assistant", name: "Reader", metadata: {},
    created_at: "2026-10-09T00:00:00Z", content: [{
      type: "tool_call", id: "call-1", name: "ask_user", input: "{}",
      state: "submitted", created_at: "2026-10-09T00:00:00Z",
    }],
  }], is_running: true })
  api.streamEvents.mockImplementation(async function* () {
    await new Promise(() => {})
  })
  api.trigger.mockResolvedValue({ status: "accepted" })
  const { result, unmount } = renderHook(() => useMessages("agent-1", "session-1"))
  await waitFor(() => expect(result.current.loading).toBe(false))

  await act(async () => {
    await result.current.onExternalAnswer(result.current.msgs[0].content[0] as ToolCallBlock, "reply-1", { scope: "project" })
  })

  const request = api.trigger.mock.calls[0][0]
  expect(request.session_id).toBe("session-1")
  expect(request.input.reply_id).toBe("reply-1")
  expect(request.input.type).toBe("EXTERNAL_EXECUTION_RESULT")
  expect(request.input.execution_results[0]).toMatchObject({
    id: "call-1", name: "ask_user", state: "success",
    output: JSON.stringify({ answers: { scope: "project" } }),
  })
  unmount()
})

it("sends every rectangle in a long PDF selection", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  api.triggerQuoted.mockResolvedValue({ message_id: "quoted-1" })
  const { result, unmount } = renderHook(() => useMessages("agent-1", "session-1"))
  await waitFor(() => expect(result.current.loading).toBe(false))
  await act(async () => {
    await result.current.send([], [{ kind: "pdf_selection", user_paper_id: "paper-1", version: "v1",
      page: 1, selected_text: "选中文字", comment: "", rects: Array.from({ length: 30 }, (_, index) => [0.1, index / 40, 0.4, index / 40 + 0.01]) }])
  })
  expect(api.triggerQuoted.mock.calls[0][0].references[0].rects).toHaveLength(30)
  unmount()
})

it("sends named papers as placeholders that the service resolves in scope", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  api.triggerQuoted.mockResolvedValue({ message_id: "quoted-1" })
  const { result, unmount } = renderHook(() => useMessages("agent-1", "session-1"))
  await waitFor(() => expect(result.current.loading).toBe(false))
  await act(async () => {
    await result.current.send(
      [{
        id: "block-1", type: "text", created_at: "2026-10-30T00:00:00Z", finished_at: "2026-10-30T00:00:00Z",
        text: "对比 @Safe and Scalable Payload Transport 和正文",
      }],
      [],
      [{ user_paper_id: "paper-1", title: "Safe and Scalable Payload Transport" }],
    )
  })
  const request = api.triggerQuoted.mock.calls[0][0]
  expect(request.text).toBe("对比 @{{1}} 和正文")
  expect(request.mentions).toEqual([{ index: 1, user_paper_id: "paper-1" }])
  unmount()
})

it("shows stop immediately when a send is accepted before streaming starts", async () => {
  api.messages.mockResolvedValue({messages: [],is_running:false})
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  api.trigger.mockResolvedValue({status:"started"})
  const {result,unmount}=renderHook(()=>useMessages("a","s"))
  await waitFor(()=>expect(result.current.loading).toBe(false))
  await act(async()=>{ await result.current.send([]) })
  expect(result.current.phase).toBe("streaming")
  unmount()
})

it("continues from the interrupted tail without granting another search when resuming", async () => {
  api.messages.mockResolvedValue({messages:[{id:"tail",role:"assistant",content:[],finished_at:"2026-12-12",finished_reason:"interrupted"}],is_running:false})
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  api.trigger.mockResolvedValue({status:"started"})
  const {result,unmount}=renderHook(()=>useMessages("a","s"))
  await waitFor(()=>expect(result.current.loading).toBe(false))
  expect(result.current.historyInterrupted).toBe(true)
  await act(async()=>{ await result.current.continueReply() })
  expect(api.trigger).toHaveBeenCalledWith({agent_id:"a",session_id:"s",continue_from:"tail",input:null})
  expect(result.current.phase).toBe("streaming")
  unmount()
})

it("offers continuation from saved history when the stop event never arrives", async () => {
  const reply = { id: "reply", role: "assistant", content: [] }
  api.messages.mockResolvedValueOnce({ messages: [reply], is_running: true })
    .mockResolvedValueOnce({
      messages: [{ ...reply, finished_at: "2026-12-12", finished_reason: "interrupted" }],
      is_running: false,
    })
  api.interrupt.mockResolvedValue({ status: "accepted" })
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  const { result, unmount } = renderHook(() => useMessages("agent", "session"))
  await waitFor(() => expect(result.current.phase).toBe("streaming"))
  vi.useFakeTimers()
  try {
    await act(async () => { await result.current.interrupt() })
    expect(result.current.phase).toBe("interrupting")
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(result.current.phase).toBe("idle")
    expect(result.current.historyInterrupted).toBe(true)
  } finally {
    unmount()
    vi.useRealTimers()
  }
})

it("sends authorized preset keys when a message delegates a task", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  api.trigger.mockResolvedValue({status:"started"})
  const { result, unmount } = renderHook(() => useMessages("agent", "session"))
  await waitFor(() => expect(result.current.loading).toBe(false))
  await act(async () => { await result.current.send([], [], [], ["editor"]) })
  expect(api.trigger.mock.calls[0][0].subagent_presets).toEqual(["editor"])
  expect(api.trigger.mock.calls[0][0]).not.toHaveProperty("deep_research")
  unmount()
})

it("ignores a stop request when the session is idle", async () => {
  api.messages.mockResolvedValue({ messages: [], is_running: false })
  api.streamEvents.mockImplementation(async function* () { await new Promise(() => {}) })
  const { result, unmount } = renderHook(() => useMessages("agent", "session"))
  await waitFor(() => expect(result.current.loading).toBe(false))
  vi.useFakeTimers()
  try {
    await act(async () => { await result.current.interrupt() })
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(api.messages).toHaveBeenCalledTimes(1)
    expect(api.interrupt).not.toHaveBeenCalled()
  } finally {
    unmount()
    vi.useRealTimers()
  }
})

it.each(["send", "continue"])("keeps a new %s active when reconnect has already confirmed a stop", async (action) => {
  const reply = { id: "tail", role: "assistant", content: [] }
  api.messages.mockResolvedValueOnce({ messages: [reply], is_running: true })
    .mockResolvedValue({ messages: [{ ...reply, finished_at: "2026-12-12", finished_reason: "interrupted" }], is_running: false })
  api.streamEvents.mockImplementationOnce(async function* () { throw new Error("closed") })
    .mockImplementation(async function* () { await new Promise(() => {}) })
  api.interrupt.mockResolvedValue({ status: "accepted" })
  api.trigger.mockResolvedValue({ status: "started" })
  vi.useFakeTimers()
  const { result, unmount } = renderHook(() => useMessages("agent", "session"))
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    await act(async () => { await result.current.interrupt() })
    await act(async () => { await vi.advanceTimersByTimeAsync(1000) })
    expect(result.current.historyInterrupted).toBe(true)
    await act(async () => {
      if (action === "send") await result.current.send([])
      else await result.current.continueReply()
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(result.current.phase).toBe("streaming")
  } finally {
    unmount()
    vi.useRealTimers()
  }
})

it.each([
  { state: "finished", running: true, expected: "2026-12-11" },
  { state: "asking", running: false, expected: "2026-12-12" },
  { state: "submitted", running: false, expected: "2026-12-12" },
])("routes events to the correct reply when reconnecting with a $state tool call", async ({state, running, expected}) => {
  const tail = {
    id: "reply", role: "assistant", finished_at: "2026-12-11",
    content: [{ type: "tool_call", id: "call", state }],
  }
  api.messages.mockResolvedValueOnce({ messages: [], is_running: false })
    .mockResolvedValue({ messages: [tail], is_running: running })
  api.streamEvents.mockImplementationOnce(async function* () { throw new Error("closed") })
    .mockImplementation(async function* () {
      yield { type: "REPLY_END", reply_id: "reply", created_at: "2026-12-12", finished_reason: "completed" }
      await new Promise(() => {})
    })
  vi.useFakeTimers()
  const { result, unmount } = renderHook(() => useMessages("agent", "session"))
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(1100) })
    expect(result.current.msgs[0].finished_at).toBe(expected)
  } finally {
    unmount()
    vi.useRealTimers()
  }
})

it("refreshes the child list without appending a message when a lifecycle notice arrives", async () => {
  const onSubagentsChanged = vi.fn()
  api.messages.mockResolvedValue({messages: [], is_running: false})
  api.streamEvents.mockImplementation(async function* () {
    yield {type: "CUSTOM", name: "subagents_changed", value: {}}
    await new Promise(() => {})
  })
  const {result} = renderHook(() => useMessages("agent", "session", {onSubagentsChanged}))
  await waitFor(() => expect(onSubagentsChanged).toHaveBeenCalledOnce())
  expect(result.current.msgs).toEqual([])
  expect(result.current.phase).toBe("idle")
})
