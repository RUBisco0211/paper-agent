import type { AgentEvent } from '@/types/agent';
import { ApiError, client } from './client';

const RECONNECT_DELAY_MS = 1000;

export function waitForReconnect(signal: AbortSignal): Promise<void> {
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

export function isTerminalSessionError(error: unknown): boolean {
	return error instanceof ApiError && [400, 401, 403, 404, 422].includes(error.status);
}

export async function* streamEvents(
	path: string,
	agentId: string,
	signal?: AbortSignal,
	onOpen?: () => void,
): AsyncGenerator<AgentEvent> {
	const res = await client.stream(path, {
		method: 'GET',
		params: { agent_id: agentId },
		signal,
		silent: true,
	});

	onOpen?.();
	const reader = res.body!.getReader();
	const decoder = new TextDecoder();
	let buffer = '';

	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done) break;

			buffer += decoder.decode(value, { stream: true });
			const lines = buffer.split('\n');
			buffer = lines.pop() ?? '';

			for (const line of lines) {
				if (line.startsWith('data: ')) {
					const json = line.slice(6).trim();
					if (json) yield JSON.parse(json) as AgentEvent;
				}
				// SSE comment frames (`:...\n`) are silently skipped
				// (used for heartbeats).
			}
		}
	} finally {
		reader.releaseLock();
	}
}
