// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { expect, it, vi } from "vitest"

import { DiscoveryImportContext, PaperDiscoveryRenderer } from "@/components/chat/toolRenderers/PaperDiscoveryRenderer"
import type { ToolCallWithResult } from "@/components/chat/toolRenderers/types"

it("submits only checked discovery candidates when the user confirms", async () => {
  const approve = vi.fn(async () => undefined)
  const pair = {
    call: { id: "call-1", name: "discover_papers" },
    result: { state: "success", output: JSON.stringify({ papers: [
      { source_id: "https://openalex.org/W1", title: "Selected paper", candidate_token: "signed-1" },
      { source_id: "https://openalex.org/W2", title: "Other paper", candidate_token: "signed-2" },
    ] }) },
  } as ToolCallWithResult
  render(<DiscoveryImportContext.Provider value={approve}>
    {PaperDiscoveryRenderer.renderBody!(pair, (key) => key)}
  </DiscoveryImportContext.Provider>)
  fireEvent.click(screen.getByLabelText(/Selected paper/))
  fireEvent.click(screen.getByRole("button", { name: "选择入库（1）" }))
  fireEvent.click(screen.getByRole("button", { name: "确认导入" }))
  await waitFor(() => expect(approve).toHaveBeenCalledWith(["signed-1"]))
})

it("restores grouped papers and abstracts from display metadata when the model saw only a brief", () => {
  const pair = {
    call: { type: "tool_call", id: "review", name: "deep_research_papers", input: "{}", state: "finished", created_at: "2026-12-12T00:00:00Z" },
    result: { type: "tool_result", id: "review", name: "deep_research_papers", created_at: "2026-12-12T00:00:01Z", state: "success", output: "{}", metadata: { discovery: { total: 25, summary: "检索概览", papers: [
      { source_id: "https://openalex.org/W2", title: "Graph retrieval", group: "检索方法", reason: "对比两类图检索", abstract: "Full abstract", cited_by_count: 0 },
    ] } } },
  } as ToolCallWithResult
  render(<>{PaperDiscoveryRenderer.renderBody!(pair, (key) => key)}</>)
  expect(screen.getByText("检索方法")).toBeTruthy()
  expect(screen.getByText("对比两类图检索")).toBeTruthy()
  fireEvent.click(screen.getByText("摘要"))
  expect(screen.getByText("Full abstract")).toBeTruthy()
})

it("identifies the timed out source when another database returned no matches", () => {
  const pair = {
    call: { type: "tool_call", id: "review", name: "deep_research_papers", input: "{}", state: "finished", created_at: "2026-12-12T00:00:00Z" },
    result: { type: "tool_result", id: "review", name: "deep_research_papers", created_at: "2026-12-12T00:00:01Z", state: "success", output: "{}", metadata: { discovery: {
      papers: [], searched_sources: ["openalex"], failed_sources: ["semantic_scholar"], source_errors: { semantic_scholar: "timeout" },
    } } },
  } as ToolCallWithResult
  render(<>{PaperDiscoveryRenderer.renderBody!(pair, (key) => key)}</>)
  expect(screen.getByText(/已检索 OpenAlex/)).toBeTruthy()
  expect(screen.getByText(/Semantic Scholar 响应超时/)).toBeTruthy()
})
