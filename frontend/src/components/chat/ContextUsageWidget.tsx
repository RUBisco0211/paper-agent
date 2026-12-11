import { useState } from 'react';
import type { ContextUsageResponse, ContextUsageSegmentKey } from '@/types/agent';
import { Button } from '@/components/ui/Button';
import {
	Dialog,
	DialogContent,
	DialogHeader,
	DialogTitle,
} from '@/components/ui/Dialog';

const SEGMENT_META: Record<
	ContextUsageSegmentKey,
	{ label: string; barClass: string }
> = {
	system_prompt: { label: '系统提示词', barClass: 'bg-context-system' },
	tools: { label: '工具定义', barClass: 'bg-context-tools' },
	summary: { label: '压缩摘要', barClass: 'bg-context-summary' },
	messages: { label: '对话消息', barClass: 'bg-context-messages' },
	tool_results: { label: '工具结果', barClass: 'bg-context-tool-results' },
};

function formatTokens(tokens: number): string {
	if (tokens >= 1000) {
		const value = tokens / 1000;
		return value >= 100 ? `${Math.round(value)}k` : `${value.toFixed(1).replace(/\.0$/, '')}k`;
	}
	return String(tokens);
}

function formatPercent(ratio: number): string {
	const pct = Math.min(100, Math.max(0, ratio * 100));
	if (pct > 0 && pct < 1) return '<1%';
	return `${Math.round(pct)}%`;
}

export interface ContextUsageWidgetProps {
	usage: ContextUsageResponse | null;
}

export function ContextUsageWidget({ usage }: ContextUsageWidgetProps) {
	const [open, setOpen] = useState(false);

	if (!usage || usage.context_size <= 0) {
		return null;
	}

	const percentLabel = formatPercent(usage.ratio);
	const triggerPercent = Math.min(
		100,
		Math.max(0, (usage.trigger_tokens / usage.context_size) * 100),
	);

	return (
		<>
			<Button
				type="button"
				variant="ghost"
				size="sm"
				className="ml-auto h-7 gap-2 px-2 text-xs text-muted-foreground hover:text-foreground"
				aria-label={`查看上下文占用详情（当前 ${percentLabel}）`}
				onClick={() => setOpen(true)}
			>
				<span
					className="flex h-1.5 w-16 overflow-hidden bg-context-track"
					aria-hidden="true"
				>
					{usage.segments.map((segment) => {
						if (segment.tokens <= 0) return null;
						const width = Math.min(
							100,
							(segment.tokens / usage.context_size) * 100,
						);
						const meta = SEGMENT_META[segment.key];
						return (
							<span
								key={segment.key}
								className={meta.barClass}
								style={{ width: `${Math.max(width, 1.5)}%` }}
							/>
						);
					})}
				</span>
				<span className="tabular-nums">{percentLabel}</span>
			</Button>

			<Dialog open={open} onOpenChange={setOpen}>
				<DialogContent className="sm:max-w-md">
					<DialogHeader>
						<DialogTitle>上下文占用</DialogTitle>
					</DialogHeader>
					<div className="space-y-4">
						<div className="flex items-baseline justify-between text-sm">
							<span className="tabular-nums font-medium">
								{formatTokens(usage.used_tokens)} / {formatTokens(usage.context_size)} tokens
							</span>
							<span className="tabular-nums text-muted-foreground">
								{percentLabel}
							</span>
						</div>

						<div className="space-y-1.5">
							<div className="relative flex h-2.5 w-full overflow-hidden bg-context-track">
								{usage.segments.map((segment) => {
									if (segment.tokens <= 0) return null;
									const width = Math.min(
										100,
										(segment.tokens / usage.context_size) * 100,
									);
									const meta = SEGMENT_META[segment.key];
									return (
										<span
											key={segment.key}
											className={meta.barClass}
											style={{ width: `${Math.max(width, 0.8)}%` }}
										/>
									);
								})}
								{triggerPercent > 0 && triggerPercent < 100 && (
									<span
										className="pointer-events-none absolute top-0 bottom-0 w-px bg-foreground/50"
										style={{ left: `${triggerPercent}%` }}
										aria-hidden="true"
									/>
								)}
							</div>
							<div className="flex justify-between text-xs text-muted-foreground tabular-nums">
								<span>已用 {formatTokens(usage.used_tokens)}</span>
								<span>自动压缩阈值 {formatTokens(usage.trigger_tokens)}</span>
							</div>
						</div>

						<ul className="space-y-2 border-t border-border pt-3 text-sm">
							{usage.segments.map((segment) => {
								const meta = SEGMENT_META[segment.key];
								const share = usage.context_size > 0
									? formatPercent(segment.tokens / usage.context_size)
									: '0%';
								return (
									<li
										key={segment.key}
										className="flex items-center justify-between gap-3"
									>
										<span className="flex items-center gap-2">
											<span
												className={`inline-block size-2.5 shrink-0 ${meta.barClass}`}
												aria-hidden="true"
											/>
											<span>{meta.label}</span>
										</span>
										<span className="tabular-nums text-muted-foreground">
											{formatTokens(segment.tokens)}（{share}）
										</span>
									</li>
								);
							})}
						</ul>
					</div>
				</DialogContent>
			</Dialog>
		</>
	);
}
