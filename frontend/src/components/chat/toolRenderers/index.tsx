import type { ToolCallBlock } from '@agentscope-ai/agentscope/message';
import type { ReactNode } from 'react';

import { ToolCallRow } from '@/components/chat/toolRenderers/shared';
import { renderResearch } from './ResearchRenderer';
import { SubagentRenderer } from './SubagentRenderer';
import { BashRenderer } from './BashRenderer';
import {
	defaultGetDisplayName,
	defaultRenderBody,
	defaultRenderConfirmBody,
	defaultRenderHeader,
} from './defaultRenderer';
import { EditRenderer } from './EditRenderer';
import { GlobRenderer } from './GlobRenderer';
import { GrepRenderer } from './GrepRenderer';
import { ReadRenderer } from './ReadRenderer';
import { TaskCreateRenderer } from './TaskCreateRenderer';
import { ListPapersRenderer } from './ListPapersRenderer';
import { PaperSearchRenderer } from './PaperSearchRenderer';
import { PaperPageRenderer, PaperImageRenderer } from './PaperReadRenderer';
import { WebSearchRenderer } from './WebSearchRenderer';
import { WebFetchRenderer, WebExcerptRenderer } from './WebPageRenderer';
import { candidatesOf, PaperDiscoveryRenderer, SourceRenderer } from './PaperDiscoveryRenderer';
import { AskUserRenderer } from './AskUserRenderer';
import type { TFunction, ToolCallWithResult, ToolRenderer } from './types';
import { WriteRenderer } from './WriteRenderer';

const renderers: Record<string, ToolRenderer> = {
	Bash: BashRenderer,
	Read: ReadRenderer,
	Write: WriteRenderer,
	Edit: EditRenderer,
	Glob: GlobRenderer,
	Grep: GrepRenderer,
	TaskCreate: TaskCreateRenderer,
	list_papers: ListPapersRenderer,
	search_papers: PaperSearchRenderer,
	read_paper: PaperPageRenderer,
	read_paper_image: PaperImageRenderer,
	discover_papers: PaperDiscoveryRenderer,
	deep_research_papers: { ...PaperDiscoveryRenderer, standalone: true },
	create_reading_list: { ...PaperDiscoveryRenderer, standalone: true },
	search_openalex: SourceRenderer,
	search_semantic_scholar: SourceRenderer,
	search_crossref: SourceRenderer,
	call_subagent: SubagentRenderer,
	render_ui: { standalone: true },
	web_search: WebSearchRenderer,
	web_fetch: WebFetchRenderer,
	web_extract_excerpt: WebExcerptRenderer,
	ask_user: AskUserRenderer,
};

function getRenderer(toolName: string): ToolRenderer {
	return renderers[toolName] ?? {};
}

export function isStandalone(toolName: string) {
	return getRenderer(toolName).standalone === true;
}

export function getDisplayName(call: ToolCallBlock, t: TFunction): string {
	const r = getRenderer(call.name);
	return r.getDisplayName?.(call, t) ?? defaultGetDisplayName(call);
}

export function renderConfirmBody(call: ToolCallBlock, t: TFunction): ReactNode {
	const r = getRenderer(call.name);
	return r.renderConfirmBody?.(call, t) ?? defaultRenderConfirmBody(call);
}

/**
 * Render a single tool call as one collapsible row. The tool's renderer only
 * supplies the trigger-line `header` and the expandable `body`; the shared
 * `ToolCallRow` owns the collapsible shell, state icon and chevron. Falls back
 * to the `Default*` implementations for tools without a dedicated renderer.
 */
export function renderToolCall(pair: ToolCallWithResult, t: TFunction, citations?: ReadonlySet<string>, finished?: boolean): ReactNode {
	if (pair.call.name === 'render_ui') return renderResearch(pair, citations, finished);
	const r = getRenderer(pair.call.name);
	const header = r.renderHeader?.(pair, t) ?? defaultRenderHeader(pair, t);
	const body = r.renderBody?.(pair, t) ?? defaultRenderBody(pair, t);
	// Older reviews can contain a successful offload receipt without a list.
	const row: ToolCallWithResult =
		r.renderBody === PaperDiscoveryRenderer.renderBody && pair.result?.state === 'success' && !candidatesOf(pair)
			? { ...pair, result: { ...pair.result, state: 'error' } }
			: pair;
	return <ToolCallRow defaultOpen={r.standalone} key={pair.call.id} pair={row} header={header} body={body} />;
}
