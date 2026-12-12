import { EventType } from '@agentscope-ai/agentscope/event';
import type {
	AgentEvent,
	CustomEvent,
	DataBlockStartEvent,
	DataBlockDeltaEvent,
	DataBlockEndEvent,
	ReplyStartEvent,
	ExternalExecutionResultEvent,
	UserConfirmResultEvent,
} from '@agentscope-ai/agentscope/event';
import { appendEvent, AssistantMsg, UserMsg } from '@agentscope-ai/agentscope/message';
import type { Msg, ContentBlock, ToolResultBlock } from '@agentscope-ai/agentscope/message';
import type { ToolCallBlock } from '@agentscope-ai/agentscope/message';
import { useState, useCallback, useRef, useEffect } from 'react';

import { sessionApi, takeFreshlyCreated } from '@/lib/api/agentscope';
import { chatApi } from '@/lib/api/agentscope';
import { ApiError } from '@/lib/api/agentscope/client';
import { useAudioManager } from '@/components/providers/AudioProvider';
import { normalizePdfQuoteRects } from '@/components/chat/quoteReferences';
import { mentionMetadata, mentionPlaceholders, mentionRequest, type MentionCandidate } from '@/lib/mentions';
import type { QuoteReference } from '@/types/chat';

/**
 * One pending subagent HITL request, projected from a team *member*
 * session onto its *leader* session so the leader UI can render and
 * resolve it. Mirrors the Python payload written by
 * ``SubagentHitlProjector`` and pushed/replayed as a ``CustomEvent``
 * (``name="subagent_require_user_confirm"``).
 */
export type SubagentHitlEntry = {
	worker_session_id: string;
	worker_agent_id: string;
	worker_agent_name: string;
	reply_id: string;
	event_type: 'require_user_confirm' | 'require_external_execution';
	/** The original ``RequireUserConfirmEvent`` payload (serialized). */
	event: { tool_calls?: ToolCallBlock[] } & Record<string, unknown>;
	created_at: string;
};

/**
 * Return true if ``msg`` is an assistant reply currently parked on a
 * pending tool_call (awaiting user confirmation or an external
 * execution result). Used both to detect the "in-flight reply on page
 * load" case and as the SDK-gap workaround that hides the confirm
 * card once the paired tool_result lands.
 */
const hasPendingToolCall = (msg: Msg | undefined): boolean => {
	if (!msg || msg.role !== 'assistant') return false;
	for (const block of msg.content) {
		if (block.type !== 'tool_call') continue;
		const state = (block as ToolCallBlock).state;
		if (state === 'asking' || state === 'submitted') return true;
	}
	return false;
};

function canContinue(tail: Msg | undefined, running: boolean) {
	return !running && !!tail && !hasPendingToolCall(tail) && (
		tail.role === 'user' || (tail.role === 'assistant' && (!tail.finished_at || tail.finished_reason === 'interrupted'))
	);
}

const hitlKey = (e: { worker_session_id: string; reply_id: string }) =>
	`${e.worker_session_id}:${e.reply_id}`;

/**
 * Lifecycle phase of the reply currently owned by this session.
 *
 * - ``idle`` — no in-flight reply; the send button is enabled.
 * - ``streaming`` — a reply is in progress (either actively producing
 *   events or parked awaiting HITL). The send button is replaced by a
 *   Stop button. The parked-vs-generating distinction is not tracked
 *   here; HITL cards render themselves from message content when a
 *   ``RequireUserConfirmEvent`` block is present.
 * - ``interrupting`` — the user has requested a stop and we are
 *   waiting for the backend's terminating ``ReplyEndEvent``. Stop
 *   button stays disabled until the event arrives or a history
 *   refresh reconciles the server state after 10s.
 */
export type ReplyPhase = 'idle' | 'streaming' | 'interrupting';

/** Safety fallback: force phase back to idle if REPLY_END is not seen. */
const INTERRUPT_TIMEOUT_MS = 10_000;
const RECONNECT_DELAY_MS = 1000;

function waitForReconnect(signal: AbortSignal): Promise<void> {
	if (signal.aborted) return Promise.resolve();
	return new Promise((resolve) => {
		const finish = () => {
			clearTimeout(timer);
			signal.removeEventListener('abort', finish);
			resolve();
		};
		const timer = setTimeout(finish, RECONNECT_DELAY_MS);
		signal.addEventListener('abort', finish, { once: true });
	});
}

function isTerminalSessionError(error: unknown): boolean {
	return error instanceof ApiError && [400, 401, 403, 404, 422].includes(error.status);
}

/**
 * Manages messages for a single ``(agentId, sessionId)`` pair.
 *
 * Event delivery has two independent channels:
 *
 * - **History** — ``GET /sessions/{sid}/messages`` fetches persisted
 *   ``Msg`` objects (each a complete reply).
 * - **Live stream** — ``GET /sessions/{sid}/stream`` is a long-lived
 *   SSE connection that pushes ``AgentEvent`` deltas as they are
 *   produced by any chat run on this session (user-triggered,
 *   background retrigger, team member message, …).
 *
 * The hook opens the SSE connection immediately after fetching
 * history. User input and human-in-the-loop confirmations are sent
 * via ``POST /chat/`` (fire-and-forget); the resulting events arrive
 * through the already-open SSE connection.
 *
 * ``phase`` is driven by event content, not HTTP lifecycle: it moves
 * to ``streaming`` on ``ReplyStartEvent`` and back to ``idle`` on
 * ``ReplyEndEvent``. Calling ``interrupt()`` moves it to
 * ``interrupting`` until the terminating ``ReplyEndEvent`` arrives (or
 * a 10s safety timeout fires).
 *
 * @param agentId - The agent whose session to subscribe. ``null`` to
 *   skip.
 * @param sessionId - The session to subscribe. ``null`` to skip.
 * @returns Object with ``msgs``, ``loading``, ``phase``, ``error``,
 *   ``send``, ``onUserConfirm``, and ``abort``. ``loading`` stays true
 *   until the history for the *current* ``(agentId, sessionId)`` has
 *   landed, so ``msgs`` must not be rendered while it is set.
 */
export function useMessages(
	agentId: string | null,
	sessionId: string | null,
	options?: {
		/**
		 * Called when a ``CUSTOM`` event with ``name="team_updated"``
		 * arrives — the team membership has changed (TeamCreate /
		 * AgentCreate / TeamDelete ran). The typical response is to
		 * refetch the session list so the team sidebar updates.
		 */
		onTeamUpdated?: () => void;
		/**
		 * Called when a ``CUSTOM`` event with ``name="state_updated"``
		 * arrives — agent state (tasks / permission) changed during a
		 * tool call. The ``value`` payload contains the latest
		 * ``tasks_context`` and ``permission_context``.
		 */
		onStateUpdated?: (value: Record<string, unknown>) => void;
	},
) {
	const [msgs, setMsgs] = useState<Msg[]>([]);
	// The (agent, session) pair `msgs` actually belongs to. Loading is
	// derived from it rather than set inside the fetch effect: an effect
	// runs *after* the render that changed `sessionId`, so a flag it owns
	// is still `false` for one frame — long enough to paint the empty
	// state over a session that does have messages.
	const [loadedKey, setLoadedKey] = useState<string | null>(null);
	const [phase, setPhase] = useState<ReplyPhase>('idle');
	const [error, setError] = useState<Error | null>(null);
	const [reconnecting, setReconnecting] = useState(false);
	const [historyInterrupted, setHistoryInterrupted] = useState(false);
	// Pending subagent HITL cards projected onto this (leader) session.
	const [subagentHitl, setSubagentHitl] = useState<SubagentHitlEntry[]>([]);

	const msgsRef = useRef<Msg[]>([]);
	const currentReplyRef = useRef<Msg | null>(null);
	const abortRef = useRef<AbortController | null>(null);
	const rafRef = useRef<number | null>(null);
	// Reconcile with stored history if the terminating REPLY_END is lost.
	const interruptTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

	const clearInterruptTimer = useCallback(() => {
		if (interruptTimerRef.current !== null) {
			clearTimeout(interruptTimerRef.current);
			interruptTimerRef.current = null;
		}
	}, []);

	const audioManager = useAudioManager();

	const optionsRef = useRef(options);
	useEffect(() => {
		optionsRef.current = options;
	}, [options]);
	const scheduleUpdate = useCallback(() => {
		if (rafRef.current !== null) return;
		rafRef.current = requestAnimationFrame(() => {
			rafRef.current = null;
			setMsgs([...msgsRef.current]);
		});
	}, []);

	/** Apply a single AgentEvent to the in-progress reply. */
	const processEvent = useCallback(
		(event: AgentEvent) => {
			// Custom events are service-layer notifications, not agent
			// reply content — route them to callbacks and skip appendEvent.
			if (event.type === EventType.CUSTOM) {
				const custom = event as CustomEvent;
				if (custom.name === 'team_updated') {
					optionsRef.current?.onTeamUpdated?.();
				} else if (custom.name === 'state_updated' && custom.value) {
					optionsRef.current?.onStateUpdated?.(custom.value as Record<string, unknown>);
				} else if (custom.name === 'subagent_require_user_confirm') {
					// A team member is asking for confirmation; show (or
					// refresh) its card on this leader view. Dedup by
					// (worker_session_id, reply_id).
					const e = custom.value as unknown as SubagentHitlEntry;
					setSubagentHitl((prev) => [
						...prev.filter((x) => hitlKey(x) !== hitlKey(e)),
						e,
					]);
				} else if (custom.name === 'subagent_user_confirm_result') {
					// The member resolved (or its run ended); clear the card.
					const v = custom.value as { worker_session_id: string; reply_id: string };
					setSubagentHitl((prev) => prev.filter((x) => hitlKey(x) !== hitlKey(v)));
				}
				return;
			}
			if (event.type === EventType.REPLY_START) {
				setHistoryInterrupted(false);
				const e = event as ReplyStartEvent;
				// A continuation (the run resuming after a confirmation or an
				// external execution result) re-emits REPLY_START with the
				// *same* reply_id. Re-point at the existing reply instead of
				// appending a second msg under that id: a duplicate would
				// collide on React keys, strand the original bubble in its
				// running state, and hide any still-pending confirmation card
				// — those are read off the tail msg, which would be the empty
				// duplicate.
				const existing = msgsRef.current.find((m) => m.id === e.reply_id);
				if (existing) {
					currentReplyRef.current = existing;
				} else {
					audioManager?.stopAllPlayback();
					const msg = AssistantMsg({ id: e.reply_id, name: e.name, content: [] });
					msgsRef.current = [...msgsRef.current, msg];
					currentReplyRef.current = msg;
				}
				clearInterruptTimer();
				setPhase('streaming');
			} else if (event.type === EventType.REPLY_END) {
				if (currentReplyRef.current) {
					appendEvent(currentReplyRef.current, event);
				}
				clearInterruptTimer();
				setPhase('idle');
				setHistoryInterrupted(currentReplyRef.current?.finished_reason === 'interrupted');
				currentReplyRef.current = null;
			} else if (currentReplyRef.current) {
				appendEvent(currentReplyRef.current, event);
			}

			// Route streaming audio DataBlocks to the audio manager. They still
			// flow through `appendEvent` above (which builds up `source.data`
			// in the Msg), but MessageBubble reads playback state from the
			// manager so it can show progress and autoplay on completion.
			if (audioManager) {
				if (event.type === EventType.DATA_BLOCK_START) {
					const e = event as DataBlockStartEvent;
					if (e.media_type.startsWith('audio/')) {
						audioManager.start(e.block_id, e.media_type);
					}
				} else if (event.type === EventType.DATA_BLOCK_DELTA) {
					const e = event as DataBlockDeltaEvent;
					if (e.media_type.startsWith('audio/')) {
						audioManager.append(e.block_id, e.data);
					}
				} else if (event.type === EventType.DATA_BLOCK_END) {
					const e = event as DataBlockEndEvent;
					// `end` is a no-op when the block isn't being tracked, so
					// we can call it unconditionally.
					audioManager.end(e.block_id);
				}
			}

			scheduleUpdate();
		},
		[scheduleUpdate, audioManager, clearInterruptTimer],
	);

	// ── Lifecycle: fetch history + open SSE stream ──────────────────
	useEffect(() => {
		msgsRef.current = [];
		currentReplyRef.current = null;
		setMsgs([]);
		setError(null);
		setReconnecting(false);
		setHistoryInterrupted(false);
		clearInterruptTimer();
		setPhase('idle');
		setSubagentHitl([]);
		audioManager?.disposeAll();

		if (!agentId || !sessionId) return;

		const controller = new AbortController();
		abortRef.current = controller;
		let cancelled = false;

		function restoreHistory(messages: Msg[], running: boolean) {
			const tail = messages.at(-1);
			const pending = hasPendingToolCall(tail);
			const active = running || pending;
			if (!active) clearInterruptTimer();
			msgsRef.current = messages;
			currentReplyRef.current = tail?.role === 'assistant' && (pending || (running && !tail.finished_at))
				? tail : null;
			setMsgs([...messages]);
			setHistoryInterrupted(canContinue(tail, running));
			setPhase(!active ? 'idle' : interruptTimerRef.current !== null ? 'interrupting' : 'streaming');
		}

		(async () => {
			// A new draft already triggered its first message before navigation.
			if (takeFreshlyCreated(sessionId)) setPhase('streaming');
			try {
				const { messages, is_running } = await sessionApi.messages(sessionId, agentId);
				if (cancelled) return;
				restoreHistory(messages, is_running);
			} catch (e) {
				if (!cancelled) setError(e as Error);
			} finally {
				if (!cancelled) setLoadedKey(`${agentId}:${sessionId}`);
			}

			// 2. Open SSE long connection for live events
			while (!cancelled && !controller.signal.aborted) {
				try {
					for await (const event of sessionApi.streamEvents(
						sessionId,
						agentId,
						controller.signal,
					)) {
						if (cancelled) break;
						processEvent(event);
					}
				} catch (e) {
					if ((e as Error).name === 'AbortError' || cancelled) break;
					if (isTerminalSessionError(e)) {
						setError(e as Error);
						break;
					}
					setReconnecting(true);
				}
				if (cancelled || controller.signal.aborted) break;
				setReconnecting(true);
				await waitForReconnect(controller.signal);
				if (cancelled || controller.signal.aborted) break;
				try {
					const { messages, is_running } = await sessionApi.messages(sessionId, agentId);
					if (cancelled) break;
					restoreHistory(messages, is_running);
					setError(null);
					setReconnecting(false);
				} catch (e) {
					if (!cancelled) setError(e as Error);
					if (isTerminalSessionError(e)) break;
				}
			}
		})();

		return () => {
			cancelled = true;
			controller.abort();
			abortRef.current = null;
			clearInterruptTimer();
		};
	}, [agentId, sessionId, scheduleUpdate, processEvent, audioManager, clearInterruptTimer]);

	/**
	 * Send a user message. Appends the message to the local list
	 * optimistically, then fires a ``POST /chat/`` trigger. Events
	 * arrive via the already-open SSE connection.
	 *
	 * @param content - The message content blocks.
	 * @param references - Quoted passages to send with the message.
	 * @param mentions - Mentioned papers, in document order.
	 */
	const send = useCallback(
		async (
			content: ContentBlock[],
			references: QuoteReference[] = [],
			mentions: MentionCandidate[] = [],
			presets: string[] = [],
		): Promise<boolean> => {
			if (!agentId || !sessionId || phase !== 'idle') return false;
			clearInterruptTimer();
			setError(null);
			setPhase('streaming');
			const boundedReferences = references.map((reference) => reference.kind === 'pdf_selection'
				? { ...reference, rects: normalizePdfQuoteRects(reference.rects ?? []) }
				: reference);
			const body = content.filter((block) => block.type === 'text').map((block) => block.text).join('\n\n');
			// Chips read as `@标题` on screen; the service replaces `@{{n}}` after
			// checking that each paper is in this session's scope.
			const rendered = mentionPlaceholders(body, mentions);
			const mentionPayload = mentionRequest(rendered.mentions);

			const userMsg = UserMsg({ name: 'user', content });
			if (boundedReferences.length || mentionPayload.length) userMsg.metadata = { paper_agent: {
				body,
				references: boundedReferences,
				mentions: mentionMetadata(rendered.mentions),
			} };
			setHistoryInterrupted(false);
			msgsRef.current = [...msgsRef.current, userMsg];
			scheduleUpdate();

			try {
				if (boundedReferences.length || mentionPayload.length) {
					const accepted = await chatApi.triggerQuoted({
						...(presets.length > 0 && { subagent_presets: presets }),
						agent_id: agentId, session_id: sessionId,
						text: rendered.text,
						references: boundedReferences,
						mentions: mentionPayload,
					});
					userMsg.id = accepted.message_id;
					scheduleUpdate();
				} else await chatApi.trigger({
					...(presets.length > 0 && { subagent_presets: presets }),
					agent_id: agentId,
					session_id: sessionId,
					input: userMsg,
				});
				return true;
			} catch (e) {
				setPhase('idle');
				setHistoryInterrupted(historyInterrupted);
				msgsRef.current = msgsRef.current.filter((item) => item.id !== userMsg.id);
				scheduleUpdate();
				setError(e as Error);
				return false;
			}
		},
		[agentId, sessionId, scheduleUpdate, phase, historyInterrupted, clearInterruptTimer],
	);

	const continueReply = useCallback(async () => {
		const tail = msgsRef.current.at(-1);
		if (!agentId || !sessionId || phase !== 'idle' || !historyInterrupted || !tail) return;
		clearInterruptTimer();
		setPhase('streaming');
		setHistoryInterrupted(false);
		setError(null);
		try {
			await chatApi.trigger({agent_id: agentId, session_id: sessionId, input: null, continue_from: tail.id});
		} catch (cause) {
			setPhase('idle');
			setHistoryInterrupted(true);
			setError(cause as Error);
		}
	}, [agentId, sessionId, phase, historyInterrupted, clearInterruptTimer]);

	/**
	 * Confirm or deny a tool call (human-in-the-loop). Fires a
	 * ``POST /chat/`` with a ``UserConfirmResultEvent``; events
	 * arrive via SSE.
	 *
	 * @param toolCall - The tool call block to confirm/deny.
	 * @param confirm - Whether the user confirmed.
	 * @param replyId - The reply id the tool call belongs to.
	 * @param rules - Optional permission rules to attach.
	 */
	const onUserConfirm = useCallback(
		async (
			toolCall: ToolCallBlock,
			confirm: boolean,
			replyId: string,
			rules?: ToolCallBlock['suggested_rules'],
		) => {
			if (!agentId || !sessionId) return;

			// Restore the ref so continuation events (no REPLY_START)
			// have a target.
			currentReplyRef.current = msgsRef.current.find((m) => m.id === replyId) ?? null;

			const event: UserConfirmResultEvent = {
				type: EventType.USER_CONFIRM_RESULT,
				id: crypto.randomUUID(),
				created_at: new Date().toISOString(),
				reply_id: replyId,
				confirm_results: [
					{ confirmed: confirm, tool_call: toolCall, rules: rules ?? null },
				],
			};

			try {
				await chatApi.trigger({
					agent_id: agentId,
					session_id: sessionId,
					input: event,
				});
			} catch (e) {
				setError(e as Error);
				throw e;
			}
		},
		[agentId, sessionId],
	);

	const onExternalAnswer = useCallback(
		async (toolCall: ToolCallBlock, replyId: string, answer: Record<string, string | string[] | null>) => {
			if (!agentId || !sessionId) return;
			currentReplyRef.current = msgsRef.current.find((m) => m.id === replyId) ?? null;
			const now = new Date().toISOString();
			const result: ToolResultBlock = {
				type: 'tool_result', id: toolCall.id, name: toolCall.name,
				output: JSON.stringify({ answers: answer }), state: 'success', created_at: now,
			};
			const event: ExternalExecutionResultEvent = {
				type: EventType.EXTERNAL_EXECUTION_RESULT,
				id: crypto.randomUUID(), created_at: now, reply_id: replyId,
				execution_results: [result],
			};
			try {
				await chatApi.trigger({ agent_id: agentId, session_id: sessionId, input: event });
			} catch (e) {
				setError(e as Error);
				throw e;
			}
		},
		[agentId, sessionId],
	);

	/** Abort the current SSE connection. */
	const abort = useCallback(() => {
		abortRef.current?.abort();
	}, []);

	/**
	 * Request interruption of the in-progress reply (running or parked
	 * on HITL). Optimistically moves ``phase`` to ``interrupting`` so
	 * the UI can disable the Stop button; the phase reverts to
	 * ``idle`` when the backend's terminating ``ReplyEndEvent``
	 * arrives via SSE or history confirms that generation has stopped.
	 *
	 * Backend contract:
	 * - 202: interrupt was accepted (cancel signal broadcast for a
	 *   running reply, or wakeup enqueued for a parked one). The
	 *   resulting ``ReplyEndEvent`` arrives through the SSE stream and
	 *   drives the phase transition.
	 * - Idle sessions are a silent no-op at the agent layer, so
	 *   spamming this callback is safe.
	 */
	const interrupt = useCallback(async () => {
		if (!agentId || !sessionId || phase !== 'streaming' || interruptTimerRef.current !== null) return;
		setPhase('interrupting');
		const timer = setTimeout(async () => {
			try {
				const { messages, is_running } = await sessionApi.messages(sessionId, agentId);
				// A late SSE event or route change supersedes this snapshot.
				if (interruptTimerRef.current !== timer) return;
				const tail = messages.at(-1);
				if (is_running || hasPendingToolCall(tail)) {
					setPhase('streaming');
					return;
				}
				msgsRef.current = messages;
				currentReplyRef.current = null;
				setMsgs([...messages]);
				setHistoryInterrupted(canContinue(tail, false));
				setPhase('idle');
			} catch (e) {
				if (interruptTimerRef.current !== timer) return;
				setPhase('streaming');
				setError(e as Error);
			} finally {
				if (interruptTimerRef.current === timer) interruptTimerRef.current = null;
			}
		}, INTERRUPT_TIMEOUT_MS);
		interruptTimerRef.current = timer;
		try {
			await sessionApi.interrupt(sessionId, agentId);
		} catch (e) {
			if (interruptTimerRef.current !== timer) return;
			clearInterruptTimer();
			setPhase((prev) => (prev === 'interrupting' ? 'streaming' : prev));
			setError(e as Error);
		}
	}, [agentId, sessionId, phase, clearInterruptTimer]);

	/**
	 * Confirm or deny a tool call that a *team member* is awaiting,
	 * from this leader view (design §3.6 — backend routing).
	 *
	 * The result is POSTed to the **leader** session (the
	 * ``(agentId, sessionId)`` this hook is bound to), NOT the worker.
	 * The backend resolves ``reply_id`` → worker session via the
	 * leader's pending hash and forwards the event to the worker's
	 * continuation. The client never addresses the worker directly —
	 * ``entry.worker_*`` ids are used only for local dedup / clearing.
	 *
	 * @param entry - The pending subagent HITL entry being resolved.
	 * @param toolCall - The tool call block to confirm/deny.
	 * @param confirm - Whether the user confirmed.
	 * @param rules - Optional permission rules to attach.
	 */
	const onSubagentConfirm = useCallback(
		async (
			entry: SubagentHitlEntry,
			toolCall: ToolCallBlock,
			confirm: boolean,
			rules?: ToolCallBlock['suggested_rules'],
		) => {
			if (!agentId || !sessionId) return;

			const event: UserConfirmResultEvent = {
				type: EventType.USER_CONFIRM_RESULT,
				id: crypto.randomUUID(),
				created_at: new Date().toISOString(),
				reply_id: entry.reply_id, // worker's reply_id; backend maps it
				confirm_results: [
					{ confirmed: confirm, tool_call: toolCall, rules: rules ?? null },
				],
			};

			try {
				// Post to the leader front door — backend routes to the
				// worker session (§3.6). Do NOT address the worker here.
				await chatApi.trigger({
					agent_id: agentId,
					session_id: sessionId,
					input: event,
				});
			} catch (e) {
				setError(e as Error);
				// Rethrow so the card can re-enable itself and be retried.
				throw e;
			}

			// Drop only the call just answered — an entry can carry several
			// pending tool calls, and clearing the whole entry would take the
			// unanswered siblings' cards down with it. The backend's clear
			// event removes whatever is left.
			setSubagentHitl((prev) =>
				prev.flatMap((x) => {
					if (hitlKey(x) !== hitlKey(entry)) return [x];
					const remaining = (x.event.tool_calls ?? []).filter(
						(tc) => tc.id !== toolCall.id,
					);
					return remaining.length > 0
						? [{ ...x, event: { ...x.event, tool_calls: remaining } }]
						: [];
				}),
			);
		},
		[agentId, sessionId],
	);

	// True from the very first render after `sessionId` changes, because
	// it compares props against what was fetched rather than tracking a
	// flag an effect has yet to flip. `msgs` is still the previous
	// session's until the effect clears it, so consumers must render the
	// loading state in preference to `msgs`.
	const loading =
		agentId !== null && sessionId !== null && loadedKey !== `${agentId}:${sessionId}`;

	return {
		msgs,
		loading,
		phase,
		error,
		reconnecting,
		historyInterrupted,
		continueReply,
		send,
		onUserConfirm,
		onExternalAnswer,
		onSubagentConfirm,
		subagentHitl,
		abort,
		interrupt,
	};
}
