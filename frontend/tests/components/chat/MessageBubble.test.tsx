// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react"
import type { Msg } from "@agentscope-ai/agentscope/message"
import { ReplyFinishedReason } from "@agentscope-ai/agentscope/event"
import { expect, it, vi } from "vitest"

import i18n from "@/i18n"
import { OpenSubagentContext } from "@/components/chat/toolRenderers/SubagentRenderer"
import { MessageBubble } from "@/components/chat/MessageBubble"
import { messageQuoteKey } from "@/components/chat/quoteReferences"

it("marks a retained assistant reply as stopped when its finish reason is interrupted", () => {
  void i18n.changeLanguage("zh")
  const message = {
    id: "reply-1",
    role: "assistant",
    content: [],
    created_at: "2026-10-06T00:00:00Z",
    finished_at: "2026-10-06T00:00:04Z",
    finished_reason: ReplyFinishedReason.INTERRUPTED,
  } as unknown as Msg

  render(<MessageBubble message={message} onUserConfirm={() => {}} />)

  expect(screen.getByText("已停止")).toBeTruthy()
})

it("copies the assistant reply text when its copy action is clicked", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } })
  render(<MessageBubble message={{ id: "reply-2", role: "assistant", content: [{ type: "text", text: "**Answer**" }], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:04Z" } as unknown as Msg} onUserConfirm={() => {}} />)
  fireEvent.click(screen.getByRole("button", { name: "复制消息" }))
  expect(writeText).toHaveBeenCalledWith("**Answer**")
})

it("shows only a copy action for a user message", () => {
  render(<MessageBubble message={{ id: "user-1", role: "user", content: [{ type: "text", text: "Hello" }], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:00Z" } as unknown as Msg} onUserConfirm={() => {}} />)
  expect(screen.getByRole("button", { name: "复制消息" })).toBeTruthy()
  expect(screen.queryByRole("button", { name: "导出 Markdown" })).toBeNull()
})

it("shows the local completion date and time when an assistant reply finishes", () => {
  render(<MessageBubble message={{ id: "reply-3", role: "assistant", content: [{ type: "text", text: "Done" }], created_at: new Date(2026, 9, 6, 8, 0).toISOString(), finished_at: new Date(2026, 9, 6, 8, 3).toISOString() } as unknown as Msg} onUserConfirm={() => {}} />)
  expect(screen.getByText("2026/10/06 08:03")).toBeTruthy()
})

it("shows the local send date and time when a user message has a later completion time", () => {
  render(<MessageBubble message={{ id: "user-2", role: "user", content: [{ type: "text", text: "Hello" }], created_at: new Date(2026, 9, 6, 8, 0).toISOString(), finished_at: new Date(2026, 9, 6, 8, 2).toISOString() } as unknown as Msg} onUserConfirm={() => {}} />)
  expect(screen.getByText("2026/10/06 08:00")).toBeTruthy()
})

it("shows only the selected historical inline comment", async () => {
  const message = { id: "reply-quote", role: "assistant", content: [{ type: "text", text: "**same** text and same text", id: "block-1" }], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:04Z" } as unknown as Msg
  const annotations = [{ kind: "message" as const, source_message_id: "reply-quote", block_index: 0, start: 14, end: 18, selected_text: "same", comment: "第二次出现" }]
  const { rerender } = render(<MessageBubble message={message} annotations={annotations} onUserConfirm={() => {}} />)
  expect(screen.queryByLabelText("引用评论")).toBeNull()
  rerender(<MessageBubble message={message} annotations={annotations} activeAnnotationKey={messageQuoteKey(annotations[0])} onUserConfirm={() => {}} />)
  expect((await screen.findByLabelText("引用评论")).textContent).toBe("第二次出现")
  rerender(<MessageBubble message={message} annotations={annotations} activeAnnotationKey={null} onUserConfirm={() => {}} />)
  expect(screen.queryByLabelText("引用评论")).toBeNull()
})

it.each([
  { shortcut: 'Ctrl+Enter', modifier: { ctrlKey: true } },
  { shortcut: 'Meta+Enter', modifier: { metaKey: true } },
])("opens focused comment editing and submits with $shortcut after comment is chosen", async ({ modifier }) => {
  const message = { id: "reply-menu", role: "assistant", content: [{ type: "text", text: "hello world", id: "block-menu" }], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:04Z" } as unknown as Msg
  const onQuote = vi.fn().mockReturnValue(true)
  const { container } = render(<MessageBubble message={message} onUserConfirm={() => {}} onQuote={onQuote} />)
  const root = container.querySelector<HTMLElement>('[data-quote-block-index="0"]')!
  const walker = document.createTreeWalker(root.querySelector('p')!, NodeFilter.SHOW_TEXT)
  const nodes: Text[] = []
  while (walker.nextNode()) nodes.push(walker.currentNode as Text)
  const text = nodes.at(-1)!
  const range = document.createRange()
  range.setStart(text, text.length - 5)
  range.setEnd(text, text.length)
  window.getSelection()?.removeAllRanges()
  window.getSelection()?.addRange(range)
  expect(screen.queryByLabelText('引用评论')).toBeNull()
  fireEvent.contextMenu(root)
  expect(screen.getByRole('menuitem', { name: '复制' }).querySelector('svg')).toBeTruthy()
  fireEvent.click(screen.getByRole('menuitem', { name: '评论' }))
  const input = await screen.findByLabelText('引用评论')
  expect(document.activeElement).toBe(input)
  fireEvent.change(input, { target: { value: '为什么？' } })
  fireEvent.keyDown(input, { key: 'Enter' })
  expect(onQuote).not.toHaveBeenCalled()
  fireEvent.keyDown(input, { key: 'Enter', ...modifier })
  expect(onQuote).toHaveBeenCalledWith({ kind: 'message', source_message_id: 'reply-menu', block_index: 0, start: 6, end: 11, selected_text: 'world', comment: '为什么？' })
})

it("shows the recommended papers without opening nested tool logs when a review completes", () => {
  const message = { id: "reply-review", role: "assistant", content: [
    { type: "tool_call", id: "t1", name: "deep_research_papers", input: "{}", state: "finished" },
    { type: "tool_result", id: "t1", name: "deep_research_papers", state: "success", output: "{}", metadata: {
      discovery: { total: 20, papers: [{ source_id: "https://openalex.org/W2", title: "A verified paper", group: "方法" }] },
    } },
  ], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:04Z" } as unknown as Msg
  render(<MessageBubble message={message} onUserConfirm={() => {}} />)
  expect(screen.getByText("A verified paper")).toBeTruthy()
})

it("does not mark a review as successful when history only contains a background receipt", () => {
  const message = { id: "reply-receipt", role: "assistant", content: [
    { type: "tool_call", id: "t1", name: "deep_research_papers", input: "{}", state: "finished" },
    { type: "tool_result", id: "t1", name: "deep_research_papers", state: "success", output: [
      { type: "text", text: "<system-reminder>Tool 'deep_research_papers' is running in background (id=task) for over 10.0s.</system-reminder>" },
    ] },
  ], created_at: "2026-10-06T00:00:00Z", finished_at: "2026-10-06T00:00:14Z" } as unknown as Msg
  const { container } = render(<MessageBubble message={message} onUserConfirm={() => {}} />)
  expect(container.querySelector(".text-success")).toBeNull()
  expect(screen.getByText("未收到文献列表，请重新检索")).toBeTruthy()
})

it("shows the child session link while a generic delegation is running", () => {
  const message = {id:"reply-child",role:"assistant",content:[
    {type:"tool_call",id:"child",name:"call_subagent",state:"finished",input:"{}"},
  ],created_at:"2026-12-12T00:00:00Z"} as unknown as Msg
  render(<MessageBubble message={message} onUserConfirm={()=>{}} />)
  expect(screen.getByText("调用子 Agent")).toBeTruthy()
  expect(screen.queryByText(/检索文献/)).toBeNull()
})

it("shows the delegated answer without a discovery card when a non-literature preset finishes", () => {
  const message = {id:"edit",role:"assistant",content:[
    {type:"tool_call",id:"child",name:"call_subagent",state:"finished",input:JSON.stringify({preset:"editor",task:"校对段落"})},
    {type:"tool_result",id:"child",name:"call_subagent",state:"success",output:"修订完成"},
  ],created_at:"2026-12-12T00:00:00Z",finished_at:"2026-12-12T00:00:05Z"} as unknown as Msg
  render(<MessageBubble message={message} onUserConfirm={()=>{}} />)
  expect(screen.getByText("调用子 Agent")).toBeTruthy()
  expect(screen.getByText("修订完成")).toBeTruthy()
  expect(screen.queryByText(/文献/)).toBeNull()
})

it("shows one themed tooltip when focusing the copy button", async () => {
  render(<MessageBubble message={{ id: "copy", role: "user", content: [{ type: "text", text: "Hello" }], created_at: "2026-10-06T00:00:00Z" } as unknown as Msg} />)
  const copy = screen.getByRole("button", { name: "复制消息" })
  expect(copy.hasAttribute("title")).toBe(false)
  fireEvent.focus(copy)
  expect((await screen.findByRole("tooltip")).textContent).toBe("复制消息")
})

it("replays a completed visual inline with registered evidence only when streaming finishes", () => {
  const input = {
    columns: [{ key: "year", label: "年份" }],
    rows: [
      { values: {year: 2025}, citations: {year: "cit_abcdef012345"} },
      { values: {year: 2026}, citations: {year: "cit_123456789abc"} },
    ],
  }
  const call = { type: "tool_call", id: "draw", name: "render_ui", input: JSON.stringify({task:"年份对比", input}) }
  const result = { type: "tool_result", id: "draw", name: "render_ui", state: "success", output:"图表已展示",
    metadata: { ui: { version: 1, spec: {root:"v", elements:{v:{type:"ComparisonTable",props:{columns:["year"]}}}} } } }
  const bubble = (content: unknown[]) => <MessageBubble registeredCitations={new Set(["cit_abcdef012345"])}
    message={{ id:"a", role:"assistant", content } as unknown as Msg} />
  const {rerender} = render(bubble([call]))
  expect(screen.getByText("正在生成图表")).toBeTruthy()
  rerender(bubble([call,result]))
  expect(screen.getByRole("table").textContent).toContain("2026")
  expect(screen.getAllByRole("button", { name:"来源" })).toHaveLength(1)
  expect(document.body.textContent).not.toMatch(/ComparisonTable|render_ui|cit_/)
  rerender(bubble([call, {...result, state:"interrupted"}]))
  expect(screen.queryByRole("table")).toBeNull()
  expect(screen.getByText("已停止")).toBeTruthy()
})

it("stops showing chart progress when the reply ends before the tool result", () => {
  const message = {
    id:"stopped",role:"assistant",content:[{type:"tool_call", name:"render_ui", id:"chart", input:"{}"}],
    created_at:"2026-12-12T00:00:00Z",finished_at:"2026-12-12T00:00:02Z",
    finished_reason:ReplyFinishedReason.INTERRUPTED,
  } as unknown as Msg
  render(<MessageBubble message={message} />)
  expect(screen.queryByText("正在生成图表")).toBeNull()
})

it("opens the matching designer task when two saved charts have the same title", () => {
  const open = vi.fn()
  const input = { columns: [{ key: "x", label: "年份" }], rows: [{ values: { x: 2026 } }] }
  const spec = { root: "v", elements: { v: { type: "ComparisonTable", props: { columns: ["x"] } } } }
  const content = ["first", "resumed"].flatMap(id => [
    { type: "tool_call", name: "render_ui", id, input: JSON.stringify({ task: "年份", input }) },
    { type: "tool_result", name: "render_ui", id, state: "success", metadata: { ui: { version: 1, spec } } },
  ])
  render(<OpenSubagentContext.Provider value={open}>
    <MessageBubble message={{ role: "assistant", content, finished_at: "2026-12-13T01:00:00Z" } as unknown as Msg} />
  </OpenSubagentContext.Provider>)
  const buttons = screen.getAllByRole("button", { name: "查看子任务" })
  fireEvent.click(buttons[1])
  expect(open).toHaveBeenCalledWith("resumed")
  expect(screen.queryByRole("dialog")).toBeNull()
})
