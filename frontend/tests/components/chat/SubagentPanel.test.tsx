// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react"
import { expect, it, vi } from "vitest"
import { SubagentPanel } from "@/components/chat/SubagentPanel"
import { DiscoveryImportContext } from "@/components/chat/toolRenderers/PaperDiscoveryRenderer"
import type { ChildSession } from "@/types/agent"
import i18n from "@/i18n"

const child = {
  id: "child", preset: "editor", calls: ["tool"], task: "校对摘要", status: "completed",
  messages: [
    { id: "u", name: "user", role: "user", content: [{type:"text",text:"校对摘要"}], created_at:"2026-12-12T00:00:00Z", finished_at:"2026-12-12T00:00:00Z" },
    { id: "a", name: "Editor", role: "assistant", content: [{type:"text",text:"**校对完成**"}], created_at:"2026-12-12T00:00:01Z", finished_at:"2026-12-12T00:00:02Z", finished_reason:"completed" },
  ],
} as unknown as ChildSession

it("uses the inset paper list layout when showing child sessions", () => {
  render(<SubagentPanel sessions={[child]} />)
  const row = screen.getByRole("button", { name: /校对摘要/ })
  expect(row.parentElement?.classList.contains("p-2")).toBe(true)
  expect(row.className.split(" ")).toEqual(expect.arrayContaining(["px-2", "py-2", "items-start", "hover:bg-muted"]))
})

it("shows the first invocation date and time when a task has resumed", () => {
  const resumed = structuredClone(child)
  resumed.calls.push("retry")
  const started = new Date(2026, 11, 11, 23, 58).toISOString()
  resumed.messages[0].created_at = started
  resumed.messages[0].finished_at = started
  render(<SubagentPanel sessions={[resumed]} />)
  expect(screen.getByText("2026/12/11 23:58").getAttribute("datetime")).toBe(started)
})

it("renders standard read-only messages when a delegation opens from the parent", () => {
  void i18n.changeLanguage("zh")
  render(<SubagentPanel sessions={[{...child,id:"other",calls:["other"]},child]} callId="tool" />)
  expect(screen.getByText("校对摘要")).toBeTruthy()
  expect(screen.getByText("校对完成").closest('[data-streamdown="strong"]')).toBeTruthy()
  expect(screen.queryByRole("textbox")).toBeNull()
  expect(screen.queryByRole("button", {name:"继续"})).toBeNull()
  fireEvent.click(screen.getByText("全部子任务"))
  expect(screen.queryByText(/检索|推荐/)).toBeNull()
})

it("allows selection only on the reading list when a child created a list", () => {
  const review=structuredClone(child)
  review.preset="literature_research"
  const paper={title:"Graph theory",source_id:"W1",candidate_token:"signed"}
  review.messages[1].content=[
    {type:"tool_call",id:"search",name:"search_openalex",state:"finished",input:'{"query":"graphs"}'},
    {type:"tool_result",id:"search",name:"search_openalex",state:"success",output:"{}",metadata:{discovery:{papers:[paper]}}},
    {type:"tool_call",id:"list",name:"create_reading_list",state:"finished",input:"{}"},
    {type:"tool_result",id:"list",name:"create_reading_list",state:"success",output:"done",metadata:{discovery:{total:3,papers:[{...paper,group:"Graphs",reason:"Relevant"}]}}},
  ] as unknown as ChildSession["messages"][number]["content"]
  render(<DiscoveryImportContext.Provider value={vi.fn()}><SubagentPanel sessions={[review]} callId="tool" /></DiscoveryImportContext.Provider>)
  expect(screen.getByText("找到 3 篇文献 · 推荐 1 篇")).toBeTruthy()
  expect(screen.getByText("Relevant")).toBeTruthy()
  fireEvent.click(screen.getByRole("checkbox",{name:"Graph theory"}))
  expect(screen.getByText("选择入库（1）")).toBeTruthy()
})
