"""Academic compression policy and deterministic index of registered evidence."""

import json
import re
from string import Formatter
from time import monotonic

import structlog
from agentscope.agent import ContextConfig
from agentscope.message import (
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
)
from agentscope.middleware import MiddlewareBase
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)


class PaperSummarySchema(BaseModel):
    research_goal: str = Field(
        description=(
            "Current user research goal, active constraints and explicit ask_user "
            "choices."
        )
    )
    papers_covered: str = Field(
        description="Papers read: explicit paper_id, title, pages and figure block_id."
    )
    verified_findings: str = Field(
        description="Verified facts, exact numbers and registered search citation IDs."
    )
    completed_actions: str = Field(
        description=(
            "Completed actions and writes in order, distinguished from pending "
            "requests."
        )
    )
    open_questions: str = Field(
        description="Unresolved questions, pending actions and next steps with owners."
    )


PAPER_COMPRESSION_PROMPT = """<system-hint>
Write an academic continuation summary in the five schema fields.
Current time: {current_time}. Merge historical summaries with new information,
keeping the latest user intent and latest verified evidence authoritative:
replace superseded goals or disproven assumptions instead of repeating them,
while briefly noting dead ends (such as missing full text) to avoid retrying them.
Preserve hard facts, numerical values, active user constraints and explicit
ask_user choices. Distinguish completed write actions from pending or proposed
actions; do not claim an unconfirmed write succeeded.
Avoid vague references: spell out paper_id, title, page numbers, figure/table
block_id, full URL and absolute dates (resolve relative dates using current time).
Only search_papers results with registered cit_xxxxxxxxxxxx IDs are citable.
Never invent citation IDs or assign them to read_paper, read_paper_image,
discover_papers or web_* results. Preserve evidence boundaries and missing page
information honestly. Do not reproduce paper-index tags: the paper and citation
index is extracted deterministically outside the summary model.
</system-hint>"""
PAPER_SUMMARY_TEMPLATE = """<system-info>
# Research goal
{research_goal}
# Papers covered
{papers_covered}
# Verified findings
{verified_findings}
# Completed actions
{completed_actions}
# Open questions
{open_questions}
</system-info>"""


def build_paper_context_config(
    model: object, base_config: ContextConfig | None = None
) -> ContextConfig:
    size = getattr(model, "context_size", None)
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        size = 128_000
    trigger = max(0.05, min(0.75, 160_000 / size))
    values = {
        "trigger_ratio": trigger,
        "reserve_ratio": min(trigger * 0.5, max(0.01, min(0.20, 30_000 / size))),
        "context_buffer_ratio": min(0.15, trigger * 0.5),
        "tool_result_limit": 16_000,
        "max_image_num": 20,
        "compression_prompt": PAPER_COMPRESSION_PROMPT,
        "summary_template": PAPER_SUMMARY_TEMPLATE,
        "summary_schema": PaperSummarySchema.model_json_schema(),
    }
    defaults = ContextConfig().model_dump()
    explicit = set() if base_config is None else base_config.model_fields_set
    overrides = (
        {}
        if base_config is None
        else {
            key: value
            for key, value in base_config.model_dump().items()
            if (
                value != defaults[key]
                if explicit == set(ContextConfig.model_fields)
                else key in explicit
            )
        }
    )
    values.update(overrides)
    dependencies = ("reserve_ratio", "context_buffer_ratio")
    max_explicit_dep = max(
        (values[k] for k in dependencies if k in overrides), default=0
    )
    if "trigger_ratio" not in overrides and values["trigger_ratio"] <= max_explicit_dep:
        values["trigger_ratio"] = min(
            0.9, max(values["trigger_ratio"], max_explicit_dep + 0.05)
        )
    for key in dependencies:
        if key not in overrides and values[key] >= values["trigger_ratio"]:
            values[key] = values["trigger_ratio"] * 0.5
        if values[key] >= values["trigger_ratio"]:
            raise ValueError(f"{key} must be less than trigger_ratio")
    fields = {
        name
        for _, name, _, _ in Formatter().parse(values["summary_template"])
        if name is not None
    }
    missing = fields - values["summary_schema"].get("properties", {}).keys()
    if missing:
        raise ValueError(
            f"summary_template fields missing from summary_schema: {sorted(missing)}"
        )
    return ContextConfig(**values)


MAX_PAPER_INDEX_CHARS = 6_000
MAX_SNIPPET_CHARS = 80
_INDEX_HEADER = (
    "Index of papers and registered citations from earlier turns "
    "(only `[cit_xxxx]` IDs are citable; read pages and figures are "
    "for understanding only):"
)
_PAPER_INDEX = re.compile(r"<paper-index>(.*?)</paper-index>", re.S)
_HEADING = re.compile(r"^### (?:(.*?) )?\(`([^`]+)`\)$")
_FIGURE = re.compile(r"^block (\d+)(?: \(p\.(\d+)\))?$")
_CITATION = re.compile(
    r'^  - `\[(cit_[^\]]+)\]`(?: \((.+?)\))?(?=: "[^"]*"$|$)(?:: "([^"]*)")?$'
)
_PAGE_RANGE = re.compile(r"^pages=(?:(\d+)(?:-(\d+|\?))?|\?-(\d+))$")
_CITATION_MARKER = re.compile(r"\[(cit_[0-9a-f]{12})\]")
_CODE_SPAN = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)")


def extract_cited_ids(msg: object) -> list[str]:
    """Extract unique citation ids referenced in an assistant message's prose."""
    if getattr(msg, "role", None) != "assistant":
        return []
    seen: set[str] = set()
    cited: list[str] = []
    for block in getattr(msg, "content", None) or []:
        if not isinstance(block, TextBlock) or "cit_" not in block.text:
            continue
        for index, part in enumerate(_CODE_SPAN.split(block.text)):
            if index % 2 == 1:
                continue
            for match in _CITATION_MARKER.finditer(part):
                cid = match.group(1)
                if cid not in seen:
                    seen.add(cid)
                    cited.append(cid)
    return cited


def attach_cited_ids(msg):
    """Persist structured cited_ids on a terminal assistant message's metadata."""
    if (
        getattr(msg, "role", None) != "assistant"
        or getattr(msg, "finished_reason", None) is None
    ):
        return msg
    cited = extract_cited_ids(msg)
    if not cited:
        return msg
    metadata = dict(getattr(msg, "metadata", None) or {})
    paper_agent = metadata.get("paper_agent")
    paper_meta = dict(paper_agent) if isinstance(paper_agent, dict) else {}
    if paper_meta.get("cited_ids") == cited:
        return msg
    paper_meta["cited_ids"] = cited
    metadata["paper_agent"] = paper_meta
    return msg.model_copy(update={"metadata": metadata})


def _clean_inline(text: str, *, limit: int | None = None) -> str:
    cleaned = (
        " ".join(text.split())
        .replace("`", "'")
        .replace('"', "'")
        .replace("</paper-index>", "</paper_index>")
    )
    if limit is not None and len(cleaned) > limit:
        return cleaned[: max(1, limit - 3)].rstrip() + "..."
    return cleaned


def _format_pages(page_start: object, page_end: object) -> str | None:
    start = (
        page_start
        if isinstance(page_start, int)
        and not isinstance(page_start, bool)
        and page_start > 0
        else None
    )
    end = (
        page_end
        if isinstance(page_end, int)
        and not isinstance(page_end, bool)
        and page_end > 0
        else None
    )
    if start is not None and end is not None and end != start:
        return f"pages={start}-{end}"
    if start is not None and end is not None:
        return f"pages={start}"
    if start is not None:
        return f"pages={start}-?"
    if end is not None:
        return f"pages=?-{end}"
    return None


def _format_citation_line(cid: str, item: dict) -> str:
    meta: list[str] = []
    pages = _format_pages(item.get("page_start"), item.get("page_end"))
    if pages:
        meta.append(pages)
    title_path = item.get("title_path")
    if isinstance(title_path, str) and title_path.strip():
        meta.append(_clean_inline(title_path))
    line = f"  - `[{cid}]`"
    if meta:
        line += f" ({', '.join(meta)})"
    snippet = item.get("snippet")
    if isinstance(snippet, str) and snippet.strip():
        line += f': "{_clean_inline(snippet, limit=MAX_SNIPPET_CHARS)}"'
    return line


def _format_paper_index(papers: dict, citations: dict) -> str:
    grouped_citations: dict[str | None, list[tuple[str, dict]]] = {}
    for cid, item in citations.items():
        pid = item.get("paper_id")
        key = pid if isinstance(pid, str) and pid else None
        grouped_citations.setdefault(key, []).append((cid, item))

    ordered_pids = list(papers.keys())
    for pid in grouped_citations:
        if pid is not None and pid not in papers:
            ordered_pids.append(pid)

    sections: list[str] = []
    for pid in ordered_pids:
        paper = papers.get(pid) or {"title": None, "pages": [], "images": []}
        title = paper.get("title")
        heading = (
            f"### {_clean_inline(title)} (`{pid}`)"
            if isinstance(title, str) and title.strip()
            else f"### (`{pid}`)"
        )
        lines = [heading]
        if paper.get("pages"):
            lines.append(
                "- Read pages: " + ", ".join(str(p) for p in paper["pages"])
            )
        if paper.get("images"):
            figures = [
                f"block {img['block_id']} (p.{img['page']})"
                if img.get("page")
                else f"block {img['block_id']}"
                for img in paper["images"]
            ]
            lines.append("- Viewed figures: " + ", ".join(figures))
        cites = grouped_citations.get(pid)
        if cites:
            lines.append("- Citations:")
            lines.extend(_format_citation_line(cid, item) for cid, item in cites)
        sections.append("\n".join(lines))

    if None in grouped_citations:
        lines = ["### Unlinked citations", "- Citations:"]
        lines.extend(
            _format_citation_line(cid, item) for cid, item in grouped_citations[None]
        )
        sections.append("\n".join(lines))

    body = _INDEX_HEADER + "\n\n" + "\n\n".join(sections)
    return f"<paper-index>\n{body}\n</paper-index>"


def _render_paper_index(papers: dict, citations: dict, budget: int) -> str:
    while True:
        block = _format_paper_index(papers, citations)
        if len(block) <= budget:
            return block
        # Dict insertion order tracks recency. Evict citations before papers.
        records = citations if citations else papers
        if not records:
            return ""
        oldest = next(iter(records))
        if not citations and len(papers) == 1:
            paper = papers[oldest]
            # Bound a single large record without discarding its recent reads.
            if paper["title"]:
                paper["title"] = paper["title"][: len(paper["title"]) // 2]
                continue
            if paper["pages"]:
                paper["pages"].pop(0)
                continue
            if paper["images"]:
                paper["images"].pop(0)
                continue
        records.pop(oldest)


def _parse_paper_index(body: str, papers: dict, citations: dict) -> None:
    current_pid: str | None = None
    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        if line == "### Unlinked citations":
            current_pid = None
            continue
        heading = _HEADING.match(line)
        if heading:
            title, current_pid = heading.groups()
            if title:
                _collect(
                    papers,
                    citations,
                    "list_papers",
                    {},
                    {"papers": [{"paper_id": current_pid, "title": title}]},
                )
            continue
        if line.startswith("- Read pages: ") and current_pid:
            for token in line[len("- Read pages: ") :].split(","):
                token = token.strip()
                if token.isdigit():
                    _collect(
                        papers,
                        citations,
                        "read_paper",
                        {},
                        {"paper_id": current_pid, "page": int(token)},
                    )
            continue
        if line.startswith("- Viewed figures: ") and current_pid:
            for token in line[len("- Viewed figures: ") :].split(","):
                fig = _FIGURE.match(token.strip())
                if fig:
                    block_id, page = fig.groups()
                    _collect(
                        papers,
                        citations,
                        "read_paper_image",
                        {},
                        {
                            "paper_id": current_pid,
                            "block_id": int(block_id),
                            "page": int(page) if page else None,
                        },
                    )
            continue
        cite = _CITATION.match(line)
        if cite:
            cid, meta, snippet = cite.groups()
            page_start = None
            page_end = None
            title_path = None
            if meta:
                parts = [part.strip() for part in meta.split(", ", 1)]
                page_match = _PAGE_RANGE.match(parts[0])
                if page_match:
                    start_tok, end_tok, only_end = page_match.groups()
                    if only_end is not None:
                        page_start = None
                        page_end = int(only_end)
                    else:
                        page_start = int(start_tok)
                        if end_tok is None:
                            page_end = page_start
                        elif end_tok == "?":
                            page_end = None
                        else:
                            page_end = int(end_tok)
                    if len(parts) > 1:
                        title_path = parts[1]
                else:
                    title_path = meta
            _collect(
                papers,
                citations,
                "search_papers",
                {},
                {
                    "evidence": [
                        {
                            "citation_id": cid,
                            "paper_id": current_pid,
                            "title_path": title_path,
                            "page_start": page_start,
                            "page_end": page_end,
                            "snippet": snippet,
                        }
                    ]
                },
            )


def _text(value):
    return (
        value
        if isinstance(value, str)
        else "\n".join(
            block.text for block in (value or []) if isinstance(block, TextBlock)
        )
    )


def _object(value):
    if isinstance(value, list):
        for block in value:
            if isinstance(block, TextBlock):
                parsed = _object(block.text)
                if parsed:
                    return parsed
        return {}
    if not isinstance(value, str):
        return {}
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _collect(papers, citations, name, args, data):
    if name == "search_papers":
        evidence = data.get("evidence", [])
        for item in evidence if isinstance(evidence, list) else []:
            if not isinstance(item, dict):
                continue
            cid = item.get("citation_id")
            if isinstance(cid, str) and cid.startswith("cit_"):
                pid = item.get("paper_id")
                paper_title = item.get("paper_title")
                if (
                    isinstance(pid, str)
                    and pid
                    and isinstance(paper_title, str)
                    and paper_title.strip()
                ):
                    paper = papers.pop(
                        pid, {"title": None, "pages": [], "images": []}
                    )
                    paper["title"] = paper_title
                    papers[pid] = paper
                citations.pop(cid, None)
                snippet = item.get("snippet")
                citations[cid] = {
                    "paper_id": pid,
                    "title_path": item.get("title_path"),
                    "page_start": item.get("page_start"),
                    "page_end": item.get("page_end"),
                    "snippet": _clean_inline(snippet, limit=MAX_SNIPPET_CHARS)
                    if isinstance(snippet, str) and snippet.strip()
                    else None,
                }
        return
    if name == "list_papers":
        items = data.get("papers", [])
        items = items if isinstance(items, list) else []
    elif name in ("get_paper_outline", "read_paper", "read_paper_image"):
        items = [{**args, **data}]
    else:
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = item.get("paper_id", item.get("id"))
        if not isinstance(pid, str) or not pid:
            continue
        paper = papers.pop(pid, {"title": None, "pages": [], "images": []})
        papers[pid] = paper
        if isinstance(item.get("title"), str) and item["title"].strip():
            paper["title"] = item["title"]
        page = item.get("page")
        if (
            name == "read_paper"
            and isinstance(page, int)
            and not isinstance(page, bool)
            and page > 0
        ):
            paper["pages"] = sorted(set(paper["pages"]) | {page})
        block = item.get("block_id")
        if (
            name == "read_paper_image"
            and isinstance(block, int)
            and not isinstance(block, bool)
            and block >= 0
        ):
            image = {
                "block_id": block,
                "page": page
                if isinstance(page, int) and not isinstance(page, bool) and page > 0
                else None,
            }
            if image not in paper["images"]:
                paper["images"].append(image)
                paper["images"].sort(key=lambda i: (i["block_id"], i["page"] or 0))


class PaperCompactionMiddleware(MiddlewareBase):
    async def on_compress_context(self, agent, input_kwargs, next_handler):
        started = monotonic()
        previous = agent.state.summary
        snapshots = [(msg, list(msg.content)) for msg in agent.state.context]
        calls = {
            block.id: (block.name, _object(block.input))
            for _, blocks in snapshots
            for block in blocks
            if isinstance(block, ToolCallBlock)
        }
        result = await next_handler()
        # Boundary messages are deep copies; block value equality is intentional.
        remaining = [block for msg in agent.state.context for block in msg.content]
        removed = []
        for _, blocks in snapshots:
            for block in blocks:
                match = next(
                    (i for i, candidate in enumerate(remaining) if candidate == block),
                    None,
                )
                if match is None:
                    removed.append(block)
                else:
                    remaining.pop(match)
        if (
            agent.state.summary == previous
            and sum(len(msg.content) for msg in agent.state.context)
            >= sum(len(blocks) for _, blocks in snapshots)
            and len(agent.state.context) >= len(snapshots)
        ):
            return result
        papers, citations = {}, {}
        for match in _PAPER_INDEX.finditer(_text(previous)):
            _parse_paper_index(match.group(1), papers, citations)
        for block in removed:
            if (
                isinstance(block, ToolResultBlock)
                and block.id in calls
                and block.state == ToolResultState.SUCCESS
            ):
                name, args = calls[block.id]
                data = _object(block.output)
                page = data.get("page")
                valid_page = (
                    isinstance(page, int) and not isinstance(page, bool) and page > 0
                )
                valid = {
                    "get_paper_outline": isinstance(data.get("sections"), list)
                    and data.get("status") != "error",
                    "read_paper": valid_page and isinstance(data.get("markdown"), str),
                    "read_paper_image": valid_page and data.get("status") != "error",
                    "search_papers": isinstance(data.get("evidence"), list)
                    and data.get("status") != "error",
                    "list_papers": isinstance(data.get("papers"), list)
                    and data.get("status") != "error",
                }
                if valid.get(name, False):
                    _collect(papers, citations, name, args, data)
        for msg, _ in snapshots:
            if getattr(msg, "role", None) != "assistant":
                continue
            paper_meta = (getattr(msg, "metadata", None) or {}).get("paper_agent")
            cited_ids = (
                paper_meta.get("cited_ids") if isinstance(paper_meta, dict) else None
            )
            if not isinstance(cited_ids, list):
                continue
            for cid in cited_ids:
                if isinstance(cid, str) and cid in citations:
                    citations[cid] = citations.pop(cid)
        size = getattr(getattr(agent, "model", None), "context_size", 128_000)
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            size = 128_000
        budget = min(MAX_PAPER_INDEX_CHARS, max(1_000, int(size * 0.05) * 4))
        paper_index = (
            _render_paper_index(papers, citations, budget)
            if papers or citations
            else ""
        )
        summary = agent.state.summary
        if isinstance(summary, str) or summary is None:
            agent.state.summary = _PAPER_INDEX.sub("", summary or "").rstrip()
            if paper_index:
                agent.state.summary += "\n" + paper_index
        else:
            agent.state.summary = [
                block.model_copy(update={"text": _PAPER_INDEX.sub("", block.text)})
                if isinstance(block, TextBlock)
                else block
                for block in summary
            ]
            if paper_index:
                agent.state.summary.append(TextBlock(text=paper_index))
        logger.info(
            "paper_context_compressed",
            agent_name=agent.name,
            session_id=getattr(agent.state, "session_id", None),
            messages_before=len(snapshots),
            messages_after=len(agent.state.context),
            indexed_papers=len(papers),
            indexed_citations=len(citations),
            duration_ms=round((monotonic() - started) * 1000, 2),
        )
        return result
