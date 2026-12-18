import { streamEvents } from './stream';
import { client } from './client';
import type { ChatRequest, ChildSession } from '@/types/agent';

/**
 * Chat API — fire-and-forget trigger for chat runs.
 *
 * Events produced by the run are delivered via the session's SSE
 * stream endpoint (``GET /sessions/{sid}/stream``), not in the
 * response body of this POST.
 */
export const chatApi = {
	subagents: (agentId: string, sessionId: string) =>
		client.get<ChildSession[]>(`/chat/${sessionId}/subagents`, { agent_id: agentId }, { silent: true }),
	streamSubagent: (agentId: string, sessionId: string, childId: string, signal: AbortSignal) =>
		streamEvents(`/chat/${sessionId}/subagents/${childId}/stream`, agentId, signal),
	triggerQuoted: (body: {
		subagent_presets?: string[];
		agent_id: string; session_id: string; text: string;
		references: import('@/types/chat').QuoteReference[];
		mentions?: { index: number; user_paper_id: string }[];
	}) => client.post<{ status: string; session_id: string; message_id: string }>('/chat/', body),
	/**
	 * Trigger a chat run for the specified session.
	 *
	 * Accepts user messages, human-in-the-loop confirmation events,
	 * or ``null`` (continue from current state). Returns immediately;
	 * the caller should already be subscribed to the session's SSE
	 * stream to receive the resulting events.
	 *
	 * @param body - The chat request payload.
	 * @returns A confirmation object ``{ status, session_id }``.
	 */
	trigger: (body: ChatRequest) =>
		client.post<{ status: string; session_id: string }>('/chat/', body),
};
