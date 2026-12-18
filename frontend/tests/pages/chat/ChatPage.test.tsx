// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useContext, useEffect, useState } from "react";
import { QueryClientProvider, useQueryClient } from "@tanstack/react-query";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useOutletContext,
} from "react-router-dom";
import { expect, it, vi } from "vitest";

import { createQueryClient } from "@/app/query";
import {
  ChatSidebarProvider,
  useChatSidebarVisibility,
} from "@/components/providers/ChatSidebarProvider";
import { ChatPage, type ChatWorkspaceContext } from "@/pages/chat/ChatPage";
import { MessageBubble } from "@/components/chat/MessageBubble";
import type { Msg } from "@agentscope-ai/agentscope/message";
import { OpenSubagentContext } from "@/components/chat/toolRenderers/SubagentRenderer";

const subagents = vi.hoisted(() => vi.fn().mockResolvedValue([]))
const streamSubagent = vi.hoisted(() => vi.fn())
vi.mock("@/lib/api/agentscope/chat", () => ({ chatApi: { subagents, streamSubagent } }));
vi.mock("@/components/providers/ApiProvider", () => ({ useApi: () => ({ api: {} }) }));
vi.mock("@/lib/agentSessions", () => ({
  listBoundSessions: async () => [
    {
      agentId: "agent-1",
      session: {
        session: {
          id: "session-1",
          config: { name: "测试会话" },
          created_at: "2026-10-10T00:00:00Z",
        },
      },
      binding: { project_id: null },
    },
  ],
}));
vi.mock("@/components/ui/Sidebar", () => ({
  SidebarProvider: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
}));
vi.mock("@/components/ui/Resizable", () => ({
  ResizablePanelGroup: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  ResizablePanel: ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  ),
  ResizableHandle: () => null,
}));
vi.mock("@/components/chat/ChatSidebar", () => ({
  ChatSidebar: () => {
    const { toggle } = useChatSidebarVisibility()
    return <aside>会话侧栏<button aria-label="收起会话侧栏" onClick={toggle} /></aside>
  },
}));
vi.mock("@/components/chat/ConversationPapersPanel", () => ({
  ConversationPapersPanel: () => <aside>项目文献</aside>,
}));

function Path() {
  return <span data-testid="path">{useLocation().pathname}</span>;
}
function Navigation() {
  const client = useQueryClient()
  const navigate = useNavigate();
  const openChild = useContext(OpenSubagentContext)
  const { registerReply } = useOutletContext<ChatWorkspaceContext>()
  const [replying, setReplying] = useState(false)
  useEffect(() => {
    if (replying) return registerReply?.("agent-1", "session-1")
  }, [replying, registerReply])
  return (
    <div>
      <button onClick={() => void client.invalidateQueries({queryKey:["subagents", "agent-1", "session-1"]})}>任务变更</button>
      <button onClick={() => setReplying(!replying)}>{replying ? "结束回答" : "开始回答"}</button>
      {openChild && <button onClick={() => openChild("call")}>查看子会话</button>}
      <button onClick={() => navigate("/chat/new")}>新会话</button>
      <button onClick={() => navigate("/chat/agent-1/session-1")}>
        已有会话
      </button>
    </div>
  );
}

const task = { id: "child", task: "校对", calls: ["call"], preset: "editor", status: "completed", messages: [] }

it("reopens the same delegation when returning to the list and clicking its card again", async () => {
  subagents.mockResolvedValueOnce([task])
  renderChat("/chat/agent-1/session-1")
  const open = await screen.findByRole("button", { name: "查看子会话" })
  fireEvent.click(open)
  fireEvent.click(await screen.findByRole("button", { name: "全部子任务" }))
  expect(screen.getByText(task.task)).toBeTruthy()
  fireEvent.click(open)
  expect(screen.getByRole("button", { name: "全部子任务" })).toBeTruthy()
})

function sessionPanel() {
  return screen.getByText("会话侧栏").parentElement!;
}

function renderChat(initialPath: string, content?: React.ReactNode) {
  render(
    <QueryClientProvider client={createQueryClient()}>
      <MemoryRouter initialEntries={[initialPath]}>
        <ChatSidebarProvider>

          <Routes>
            <Route path="/chat" element={<ChatPage />}>
              <Route
                path="new"
                element={
                  <>
                    <Path />
                    新会话页面
                    <Navigation />
                  </>
                }
              />
              <Route
                path=":agentId/:sessionId"
                element={
                  <>
                    <Path />
                    会话页面
                    {content}
                    <Navigation />
                  </>
                }
              />
            </Route>
          </Routes>
        </ChatSidebarProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("shows the conversation without a page toolbar of its own", async () => {
  renderChat("/chat/agent-1/session-1");
  await screen.findByText("会话侧栏");

  expect(screen.queryByRole("banner")).toBeNull();
  expect(screen.queryByRole("tablist")).toBeNull();
  expect(screen.getByTestId("path").textContent).toBe(
    "/chat/agent-1/session-1",
  );
});

it("keeps the papers panel on screen instead of offering a toggle", async () => {
  renderChat("/chat/agent-1/session-1");
  await screen.findByText("项目文献");

  expect(screen.queryByRole("button", { name: "收起文献侧栏" })).toBeNull();
  expect(screen.queryByRole("button", { name: "展开文献侧栏" })).toBeNull();
});

it("shows an empty workspace when no conversation is selected", async () => {
  renderChat("/chat");
  await screen.findByText("会话侧栏");

  expect(screen.queryByTestId("path")).toBeNull();
  expect(screen.queryByRole("banner")).toBeNull();
});

it("folds the session list from the sidebar header while staying on the conversation", async () => {
  renderChat("/chat/new");
  await screen.findByText("会话侧栏");
  expect(sessionPanel().hasAttribute("inert")).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: "收起会话侧栏" }));
  expect(sessionPanel().hasAttribute("inert")).toBe(true);
  expect(screen.getByTestId("path").textContent).toBe("/chat/new");

  fireEvent.click(screen.getByRole("button", { name: "展开会话侧栏" }));
  expect(sessionPanel().hasAttribute("inert")).toBe(false);
});

it("switches conversations through the route", async () => {
  renderChat("/chat/new");
  await screen.findByText("会话侧栏");

  fireEvent.click(screen.getByRole("button", { name: "已有会话" }));

  await waitFor(() =>
    expect(screen.getByTestId("path").textContent).toBe(
      "/chat/agent-1/session-1",
    ),
  );
});

it("returns to the empty workspace when a requested session is unavailable", async () => {
  renderChat("/chat/agent-1/deleted");

  await waitFor(() => expect(screen.queryByTestId("path")).toBeNull());
  expect(screen.getByText("会话侧栏")).toBeTruthy();
});

it("keeps the literature panel mounted when switching to read-only child sessions", async () => {
  renderChat("/chat/agent-1/session-1")
  const papers = await screen.findByText("项目文献")
  fireEvent.click(await screen.findByRole("button",{name:"子任务"}))
  expect(papers.closest("[hidden]")).toBeTruthy()
  expect(screen.queryByRole("textbox")).toBeNull()
  fireEvent.click(screen.getByRole("button",{name:"文献"}))
  expect(screen.getByText("项目文献")).toBe(papers)
  expect(papers.closest("[hidden]")).toBeNull()
})

it("refreshes running tasks only when notified even if the parent is idle", async () => {
  subagents.mockClear()
  subagents.mockResolvedValueOnce([{ ...task, status: "running" }]).mockResolvedValueOnce([task])
  renderChat("/chat/agent-1/session-1")
  const open = await screen.findByRole("button", { name: "子任务" })
  vi.useFakeTimers()
  try {
    fireEvent.click(open)
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(subagents).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText("任务变更"))
    await act(async () => { await vi.advanceTimersByTimeAsync(100) })
    expect(screen.getByText("已完成")).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(6000) })
    expect(subagents).toHaveBeenCalledTimes(2)
  } finally {
    vi.useRealTimers()
  }
})

it("finds new tasks on notification and refreshes once more when the parent finishes", async () => {
  subagents.mockClear()
  subagents.mockResolvedValueOnce([]).mockResolvedValueOnce([task])
    .mockResolvedValueOnce([task, { ...task, id: "second", task: "润色" }])
  renderChat("/chat/agent-1/session-1")
  fireEvent.click(await screen.findByRole("button", { name: "子任务" }))
  await screen.findByText("暂无子任务")
  vi.useFakeTimers()
  try {
    fireEvent.click(screen.getByText("开始回答"))
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(subagents).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByText("任务变更"))
    await act(async () => { await vi.advanceTimersByTimeAsync(100) })
    expect(screen.getByText(task.task)).toBeTruthy()
    fireEvent.click(screen.getByText("结束回答"))
    await act(async () => { await vi.advanceTimersByTimeAsync(100) })
    expect(screen.getByText("润色")).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(4100) })
    expect(subagents).toHaveBeenCalledTimes(3)
  } finally {
    vi.useRealTimers()
  }
})

const data = {
  columns: [{key:"step",label:"步数"}, {key:"loss",label:"损失"}],
  rows: [{values:{step:1,loss:0.2}}, {values:{step:2,loss:0.1}}],
}
const layout = {root:"v", elements:{v:{type:"LineChart",props:{x:"step",y:"loss"}}}}
const chartMessage = {
  id:"m",role:"assistant",created_at:"2026-12-13T01:00:00Z",finished_at:"2026-12-13T01:00:02Z",
  content:[
    {type:"tool_call",id:"call",name:"render_ui",input:JSON.stringify({task:"训练损失",input:data})},
    {type:"tool_result",id:"call",name:"render_ui",state:"success",metadata:{ui:{version:1,spec:layout}}},
  ],
} as unknown as Msg

function ChartConversation() {
  // The chat page reads the reply registration from the outlet on every tab change.
  useOutletContext<ChatWorkspaceContext>()
  return <MessageBubble message={chartMessage} />
}

it("keeps the inline chart and expanded data when the right sidebar changes tabs", async () => {
  renderChat("/chat/agent-1/session-1", <ChartConversation />)
  const tasks = await screen.findByRole("button", {name:"子任务"})
  const chart = screen.getByRole("img", {name:/折线图/})
  fireEvent.click(screen.getByText("数据"))
  fireEvent.click(tasks)
  await screen.findByText("暂无子任务")
  fireEvent.click(screen.getByRole("button", {name:"文献"}))
  expect(screen.getByRole("img", {name:/折线图/})).toBe(chart)
  expect(screen.getByText("数据").closest("details")?.open).toBe(true)
})

it("keeps the selected child chart mounted when returning from the literature tab", async () => {
  const designer = {
    ...task, preset:"ui_designer", task:"训练损失",
    messages:[
      {id:"u",role:"user",content:[{type:"text",text:"训练损失"},{type:"text",text:JSON.stringify(data)}]},
      {id:"a",role:"assistant",content:[{type:"text",text:JSON.stringify(layout)}],finished_at:"2026-12-13T01:00:02Z"},
    ],
  }
  subagents.mockResolvedValueOnce([designer]).mockResolvedValueOnce([designer])
  renderChat("/chat/agent-1/session-1")
  fireEvent.click(await screen.findByRole("button",{name:"查看子会话"}))
  const chart = await screen.findByRole("img",{name:/折线图/})
  fireEvent.click(screen.getByRole("button",{name:"文献"}))
  expect(screen.queryByRole("img",{name:/折线图/})).toBeNull()
  fireEvent.click(screen.getByRole("button",{name:"子任务"}))
  expect(screen.getByRole("img",{name:/折线图/})).toBe(chart)
})

it("streams only the selected running child and detaches when the panel is hidden", async () => {
  const running = { ...task, status: "running", messages: [{
    id:"reply", name:"Editor", role:"assistant", content:[{type:"text", id:"b", text:"校对"}],
  }] }
  subagents.mockResolvedValueOnce([running]).mockResolvedValueOnce([running])
  streamSubagent.mockClear()
  streamSubagent.mockImplementation(async function* (_agent, _session, _child, signal: AbortSignal) {
    yield {type:"CUSTOM", name:"subagent_snapshot", value:structuredClone(running)}
    const event = {id:"one",type:"TEXT_BLOCK_DELTA", reply_id:"reply", block_id:"b", delta:"正文"}
    yield event
    yield event
    await new Promise(resolve => signal.addEventListener("abort", resolve))
  })
  renderChat("/chat/agent-1/session-1")
  fireEvent.click(await screen.findByRole("button", {name:"子任务"}))
  fireEvent.click((await screen.findByText(task.task)).closest("button")!)
  expect(await screen.findByText("校对正文")).toBeTruthy()
  expect(streamSubagent).toHaveBeenCalledWith("agent-1", "session-1", "child", expect.any(AbortSignal))
  fireEvent.click(screen.getByRole("button", {name:"文献"}))
  expect(streamSubagent.mock.calls[0][3].aborted).toBe(true)
  fireEvent.click(screen.getByRole("button", {name:"子任务"}))
  await waitFor(() => expect(streamSubagent).toHaveBeenCalledTimes(2))
  fireEvent.click(screen.getByRole("button", {name:"全部子任务"}))
  expect(streamSubagent.mock.calls[1][3].aborted).toBe(true)
  expect(running.messages[0].content[0].text).toBe("校对")
})
