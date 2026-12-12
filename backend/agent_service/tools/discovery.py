"""External scholarly discovery and pre-approved imports."""

import json
from typing import Literal

import httpx
from agentscope.message import TextBlock
from agentscope.tool import ToolBase, ToolChunk

from .base import ApprovedImportTool, PaperReadTool
from .request import (
    BusinessRequestFailed,
    business_request,
    error_chunk_for_exception,
)

DISCOVERY_TIMEOUT = 25.0


async def _call(tool: str, method: str, path: str, **kwargs) -> dict | ToolChunk:
    try:
        return await business_request(method, path, **kwargs)
    except (BusinessRequestFailed, httpx.HTTPError, RuntimeError) as exc:
        return error_chunk_for_exception(tool, exc)


def discovery_result(data: dict) -> ToolChunk:
    """Keep the full display records and signed candidates off the model wire."""
    brief = {
        k: v
        for k, v in data.items()
        if k
        in ("summary", "failed_sources", "source_errors", "total", "searched_sources")
    }
    brief["papers"] = []
    for paper in data["papers"]:
        entry = {
            k: paper[k]
            for k in (
                "title",
                "year",
                "venue",
                "cited_by_count",
                "citation_source",
                "group",
                "reason",
            )
            if paper.get(k) is not None
        }
        if not entry.get("reason"):
            entry["abstract_excerpt"] = (paper.get("abstract") or "")[:300]
        brief["papers"].append(entry)

    def encode():
        return json.dumps(brief, ensure_ascii=False)

    for cap in (350, 180, 80):
        if len(encode()) <= 14_000:
            break
        for entry in brief["papers"]:
            for key, value in entry.items():
                if isinstance(value, str):
                    entry[key] = value[:cap]
    while brief["papers"] and len(encode()) > 14_000:
        brief["papers"].pop()
        brief["truncated"] = True
    return ToolChunk(content=[TextBlock(text=encode())], metadata={"discovery": data})


def build_discovery_tools(
    user_id: str, session_id: str, *, always_allow_import: bool = False
) -> list[ToolBase]:
    async def discover_papers(
        query: str,
        limit: int = 8,
        year_from: int | None = None,
        year_to: int | None = None,
        min_citations: int | None = None,
        sort: Literal["relevance", "year", "citations"] = "relevance",
    ) -> ToolChunk:
        """Quick external paper search with inclusive years and minimum citations.

        Sort by relevance, newest year or most citations. No registered citation IDs.
        """
        result = await _call(
            "discover_papers",
            "POST",
            "discover-papers",
            timeout=DISCOVERY_TIMEOUT,
            json={
                "user_id": user_id,
                "session_id": session_id,
                "query": query,
                "year_from": year_from,
                "year_to": year_to,
                "min_citations": min_citations,
                "sort": sort,
                "limit": max(1, min(limit, 10)),
            },
        )

        return result if isinstance(result, ToolChunk) else discovery_result(result)

    async def import_selected_papers() -> dict | ToolChunk:
        """Start only the batch explicitly selected and approved in this session."""
        return await _call(
            "import_selected_papers",
            "POST",
            "import-approved",
            json={"user_id": user_id, "session_id": session_id},
        )

    return [
        PaperReadTool(discover_papers, is_read_only=True, is_concurrency_safe=True),
        ApprovedImportTool(
            import_selected_papers,
            is_read_only=False,
            is_concurrency_safe=False,
            always_allow=always_allow_import,
        ),
    ]
