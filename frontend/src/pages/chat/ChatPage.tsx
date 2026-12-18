import { ExpandSidebar, SectionSidebar } from "@/components/layout/SectionSidebar";
import { rightPanel } from "@/components/layout/rightPanelStyles";
import { OpenSubagentContext } from "@/components/chat/toolRenderers/SubagentRenderer";
import { DiscoveryImportContext, RegisterImportContext, type ImportSelection } from "@/components/chat/toolRenderers/PaperDiscoveryRenderer";
import { SubagentPanel } from "@/components/chat/SubagentPanel";
import { chatApi } from "@/lib/api/agentscope/chat";
import { Library, ListTree } from "lucide-react";
import { Button } from "@/components/ui/Button";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { usePanelRef } from "react-resizable-panels";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useLocation, useNavigate, useOutlet } from "react-router-dom";

import { useApi } from "@/components/providers/ApiProvider";
import { useChatSidebarVisibility } from "@/components/providers/ChatSidebarProvider";
import { listBoundSessions } from "@/lib/agentSessions";
import { SidebarProvider } from "@/components/ui/Sidebar";
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/Resizable";
import { ChatSidebar } from "@/components/chat/ChatSidebar";
import {
  ChatQuoteContext,
  type ChatQuoteReceiver,
  type PaperQuoteOpener,
} from "@/components/chat/chatQuoteContext";
import type { PaperOpen, PaperQuote, QuoteReference } from "@/types/chat";
import { ConversationPapersPanel } from "@/components/chat/ConversationPapersPanel";
import { chatPath } from "@/components/chat/chatView";

export interface ChatWorkspaceContext {
  registerReply: (agentId: string, sessionId: string) => () => void;
  draftQuoteKey: string;
  draftProjectId: string;
  setDraftProjectId: (projectId: string) => void;
}

export function ChatPage() {
  const { api } = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const initialDraftProjectId =
    (location.state as { initialProjectId?: string | null } | null)
      ?.initialProjectId ?? "";
  const [draftScope, setDraftScope] = useState({
    key: location.key,
    projectId: initialDraftProjectId,
  });
  const draftProjectId =
    draftScope.key === location.key
      ? draftScope.projectId
      : initialDraftProjectId;
  const draftQuoteKey = `draft:${location.key}:${draftProjectId || "global"}`;
  const queryClient = useQueryClient();
  const registerReply = useCallback((agentId: string, sessionId: string) => {
    return () => {
      // Recover any missed lifecycle notifications at the end of the turn.
      void queryClient.invalidateQueries({ queryKey: ["subagents", agentId, sessionId] });
    };
  }, [queryClient]);
  const outlet = useOutlet({
    registerReply,
    draftQuoteKey,
    draftProjectId,
    setDraftProjectId: (projectId: string) =>
      setDraftScope({ key: location.key, projectId }),
  } satisfies ChatWorkspaceContext);
  const mainRef = useRef<HTMLDivElement>(null);
  const previousPath = useRef<string | null>(null);
  const { open: leftOpen, toggle } = useChatSidebarVisibility();
  const [childPanel, setChildPanel] = useState<{
    path: string;
    visible: boolean;
    callId?: string;
    revision: number;
  } | null>(null);
  const [importAction, setImportAction] = useState<{session: string; handler: ImportSelection} | null>(null);
  const registerImport = useCallback((session: string, handler: ImportSelection) => {
    setImportAction({ session, handler });
    return () => setImportAction(current => current?.handler === handler ? null : current);
  }, []);
  const showPapers = useCallback(() => {
    setChildPanel(previous => previous?.visible ? { ...previous, visible: false } : previous);
  }, []);
  const [readingPaper, setReadingPaper] = useState(false);
  const papersPanelRef = usePanelRef();
  const listPanelWidth = useRef<number | null>(null);
  const previousPaperProject = useRef<string | null>(null);
  const quoteReceivers = useRef(new Map<string, ChatQuoteReceiver>());
  const paperOpeners = useRef(new Map<string, PaperQuoteOpener>());
  // One sidebar reader serves quoted blocks and tool-clicked entries alike.
  const entryOpeners = useRef(new Set<PaperOpen>());
  const quoteBridge = useRef({
    register: (sessionId: string, receiver: ChatQuoteReceiver) => {
      quoteReceivers.current.set(sessionId, receiver);
      return () => {
        if (quoteReceivers.current.get(sessionId) === receiver)
          quoteReceivers.current.delete(sessionId);
      };
    },
    add: (sessionId: string, reference: QuoteReference) =>
      quoteReceivers.current.get(sessionId)?.(reference) ?? false,
    registerPaperOpener: (sessionId: string, opener: PaperQuoteOpener) => {
      paperOpeners.current.set(sessionId, opener);
      return () => {
        if (paperOpeners.current.get(sessionId) === opener)
          paperOpeners.current.delete(sessionId);
      };
    },
    openPaper: (
      sessionId: string,
      reference: PaperQuote,
    ) => {
      showPapers();
      return paperOpeners.current.get(sessionId)?.(reference) ?? false;
    },
  }).current;
  // Exposed through the bridge so tool renderers and the citation dialog can
  // reuse the same sidebar reader that quoted blocks already open.
  const registerEntryOpener = useCallback((opener: PaperOpen) => {
    const reveal: PaperOpen = (...args) => { showPapers(); return opener(...args); };
    entryOpeners.current.add(reveal);
    return () => {
      entryOpeners.current.delete(reveal);
    };
  }, [showPapers]);
  const bridge = useMemo(
    () => ({ ...quoteBridge, openEntry: registerEntryOpener }),
    [quoteBridge, registerEntryOpener],
  );
  const sessions = useQuery({
    queryKey: ["bound-sessions"],
    queryFn: () => listBoundSessions(api),
  });

  useEffect(() => {
    if (!sessions.isSuccess) return;
    const path = location.pathname;
    if (
      /^\/chat\/[^/]+\/[^/]+$/.test(path) &&
      !path.startsWith("/chat/project/") &&
      !sessions.data.some((session) => chatPath(session) === path)
    ) {
      navigate("/chat", { replace: true });
    }
  }, [location.pathname, sessions.isSuccess, sessions.data, navigate]);

  const projectRouteId = location.pathname.startsWith("/chat/project/")
    ? location.pathname.split("/")[3]
    : null;
  const activeSession = sessions.data?.find(
    (item) => chatPath(item) === location.pathname,
  );
  const panel = activeSession && childPanel?.path === location.pathname ? childPanel : null;
  const viewingTasks = panel?.visible ?? false;
  const openChild = useCallback((callId?: string) => {
    setChildPanel(previous => {
      // A tab switch restores the selection. An explicit jump must work
      // even after the user returned to the list from this same call.
      if (callId === undefined && previous?.path === location.pathname) {
        return previous.visible ? previous : { ...previous, visible: true };
      }
      return {
        path: location.pathname, visible: true, callId, revision: (previous?.revision ?? 0) + 1,
      };
    });
  }, [location.pathname]);
  const children = useQuery({
    queryKey: ["subagents", activeSession?.agentId, activeSession?.session.session.id],
    enabled: viewingTasks,
    queryFn: () => chatApi.subagents(activeSession!.agentId, activeSession!.session.session.id),
    staleTime: 0,
    retry: false,
  });
  const isNewChat = location.pathname === "/chat/new";
  const projectId = isNewChat
    ? draftProjectId || null
    : (projectRouteId ?? activeSession?.binding.project_id ?? null);
  const papersScope =
    projectId ?? (activeSession || isNewChat ? "global" : null);

  useEffect(() => {
    if (previousPaperProject.current !== papersScope) {
      previousPaperProject.current = papersScope;
      listPanelWidth.current = null;
      setReadingPaper(false);
      return;
    }
    if (!papersScope) {
      listPanelWidth.current = null;
      setReadingPaper(false);
      return;
    }
    const frame = requestAnimationFrame(() => {
      const panel = papersPanelRef.current;
      if (!panel) return;
      if (readingPaper) {
        if (listPanelWidth.current === null)
          listPanelWidth.current = panel.getSize().inPixels;
        panel.resize("58%");
      } else if (listPanelWidth.current !== null) {
        panel.resize(listPanelWidth.current);
        listPanelWidth.current = null;
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [readingPaper, papersScope, papersPanelRef]);

  useLayoutEffect(() => {
    if (previousPath.current === null) {
      previousPath.current = location.pathname;
      return;
    }
    if (previousPath.current === location.pathname) return;
    previousPath.current = location.pathname;
    setChildPanel(null);
    const node = mainRef.current;
    if (!node) return;
    node.classList.remove("route-page-enter");
    void node.offsetWidth;
    node.classList.add("route-page-enter");
    return () => node.classList.remove("route-page-enter");
  }, [location.pathname]);

  const main = (
    <div ref={mainRef} className="relative h-full min-w-0 overflow-hidden bg-background">
      {!leftOpen && <ExpandSidebar name="会话" onToggle={toggle} />}
      <OpenSubagentContext.Provider value={activeSession ? openChild : null}>
        <RegisterImportContext.Provider value={registerImport}>{outlet}</RegisterImportContext.Provider>
      </OpenSubagentContext.Provider>
    </div>
  );

  return (
    <ChatQuoteContext.Provider value={bridge}>
      <SidebarProvider className="min-h-0 flex-1">
        <div className="flex h-full min-h-0 min-w-0 flex-1">
          <SectionSidebar open={leftOpen} width="w-(--chat-sidebar-width)">
            <ChatSidebar />
          </SectionSidebar>
          <ResizablePanelGroup
            orientation="horizontal"
            className="min-w-0 flex-1"
          >
            <ResizablePanel minSize="24rem">{main}</ResizablePanel>
            {papersScope && (
              <>
                <ResizableHandle withHandle />
                <ResizablePanel
                  panelRef={papersPanelRef}
                  defaultSize="24rem"
                  minSize="18rem"
                  maxSize="75%"
                >
                  <div className="flex h-full min-h-0 flex-col bg-background">
                    {activeSession && <div role="group" aria-label="右侧栏" className={rightPanel.toolbar}>
                      <Button {...rightPanel.tab(!viewingTasks)} aria-pressed={!viewingTasks} onClick={showPapers}><Library />文献</Button>
                      <Button {...rightPanel.tab(viewingTasks)} aria-pressed={viewingTasks} onClick={() => openChild()}><ListTree />子任务</Button>
                    </div>}
                    <div hidden={viewingTasks} className="min-h-0 flex-1">
                      <ConversationPapersPanel
                        key={papersScope}
                        projectId={projectId}
                        sessionId={
                          isNewChat
                            ? draftQuoteKey
                            : (activeSession?.session.session.id ?? null)
                        }
                        onReadingChange={setReadingPaper}
                      />
                    </div>
                    {panel && <aside hidden={!viewingTasks} aria-label="子任务记录" className="min-h-0 flex-1 overflow-auto">
                      {children.isPending ? <p className="p-4 text-muted-foreground">加载中…</p> :
                        children.isError ? <Button className="m-3" variant="outline" onClick={() => void children.refetch()}>重新加载</Button> :
                        <DiscoveryImportContext.Provider value={importAction && importAction.session === activeSession?.session.session.id ? importAction.handler : null}>
                          <SubagentPanel key={panel.revision} sessions={children.data} callId={panel.callId}
                            live={viewingTasks && activeSession ? {agentId: activeSession.agentId, sessionId: activeSession.session.session.id} : undefined} />
                        </DiscoveryImportContext.Provider>}
                    </aside>}
                  </div>
                </ResizablePanel>
              </>
            )}
          </ResizablePanelGroup>
        </div>
      </SidebarProvider>
    </ChatQuoteContext.Provider>
  );
}
