// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { ContextUsageWidget } from '@/components/chat/ContextUsageWidget';
import type { ContextUsageResponse } from '@/types/agent';

const SAMPLE_USAGE: ContextUsageResponse = {
	context_size: 128_000,
	trigger_tokens: 96_000,
	used_tokens: 23_040,
	ratio: 0.18,
	segments: [
		{ key: 'system_prompt', tokens: 1_200 },
		{ key: 'tools', tokens: 2_800 },
		{ key: 'summary', tokens: 3_040 },
		{ key: 'messages', tokens: 6_000 },
		{ key: 'tool_results', tokens: 10_000 },
	],
};

describe('ContextUsageWidget', () => {
	it('renders nothing when usage data is unavailable', () => {
		const { container } = render(<ContextUsageWidget usage={null} />);
		expect(container.innerHTML).toBe('');
	});

	it('renders compact percentage and opens breakdown dialog on click', () => {
		render(<ContextUsageWidget usage={SAMPLE_USAGE} />);

		const trigger = screen.getByRole('button', { name: /查看上下文占用详情/ });
		expect(trigger.textContent).toContain('18%');

		fireEvent.click(trigger);

		expect(screen.getByRole('dialog')).toBeTruthy();
		expect(screen.getByText('上下文占用')).toBeTruthy();
		expect(screen.getByText(/23k \/ 128k tokens/)).toBeTruthy();
		expect(screen.getByText(/自动压缩阈值 96k/)).toBeTruthy();
		expect(screen.getByText('系统提示词')).toBeTruthy();
		expect(screen.getByText('工具定义')).toBeTruthy();
		expect(screen.getByText('压缩摘要')).toBeTruthy();
		expect(screen.getByText('对话消息')).toBeTruthy();
		expect(screen.getByText('工具结果')).toBeTruthy();
	});
});
