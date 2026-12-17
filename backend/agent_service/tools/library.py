"""Read-only tools for the bound paper library."""

import json

import httpx
from agentscope.tool import ToolBase, ToolChunk

from .base import PaperImageTool, PaperReadTool
from .request import (
    BusinessRequestFailed,
    business_request,
    error_chunk_for_exception,
)

#: Keep serialized search payloads below AgentScope's 16,000-char tool_result_limit
#: so JSON is never mid-truncated and citation_ids remain parseable everywhere.
SEARCH_RESULT_MAX_CHARS = 14_000
LIGHT_LIBRARY_TIMEOUT = 10.0


def _prepare_search_result(
    result: dict, *, max_chars: int = SEARCH_RESULT_MAX_CHARS
) -> dict:
    """Strip unused internal chunk_ids and keep JSON safely under the tool limit."""
    evidence = result.get("evidence")
    if not isinstance(evidence, list):
        return result

    cleaned: list[dict] = [
        {key: value for key, value in item.items() if key != "chunk_ids"}
        if isinstance(item, dict)
        else item
        for item in evidence
    ]
    payload = {**result, "evidence": cleaned}
    if len(json.dumps(payload, ensure_ascii=False)) <= max_chars:
        return payload

    for snippet_cap in (1200, 600, 300):
        for item in cleaned:
            if not isinstance(item, dict):
                continue
            snippet = item.get("snippet")
            if isinstance(snippet, str) and len(snippet) > snippet_cap:
                item["snippet"] = snippet[:snippet_cap].rstrip() + "…"
                item["truncated"] = True
        if len(json.dumps(payload, ensure_ascii=False)) <= max_chars:
            return payload

    while len(cleaned) > 1 and len(json.dumps(payload, ensure_ascii=False)) > max_chars:
        cleaned.pop()
        payload["truncated"] = True
    return payload


async def _call(tool: str, method: str, path: str, **kwargs) -> dict | ToolChunk:
    try:
        return await business_request(method, path, **kwargs)
    except (BusinessRequestFailed, httpx.HTTPError, RuntimeError) as exc:
        return error_chunk_for_exception(tool, exc)


def build_library_tools(user_id: str, session_id: str) -> list[ToolBase]:
    async def list_papers(limit: int = 20, offset: int = 0) -> dict | ToolChunk:
        """List papers in this session's authorized library or project scope.

        Each paper includes `page_count` and capabilities: `has_parsed` says
        whether parsed pages are ready, `has_index` whether chunks are indexed,
        and `has_embedding` whether vectors are ready.
        """
        return await _call(
            "list_papers",
            "GET",
            "papers",
            timeout=LIGHT_LIBRARY_TIMEOUT,
            params={
                "user_id": user_id,
                "session_id": session_id,
                "limit": max(1, min(limit, 50)),
                "offset": max(offset, 0),
            },
        )

    async def search_papers(
        query: str,
        limit: int = 5,
        paper_ids: list[str] | None = None,
    ) -> dict | ToolChunk:
        """Search paper evidence in this session; returns registered citation IDs.

        Pass `paper_ids` to focus on one or a few specific papers once you know
        the target paper (for example when the user names a paper or compares
        selected papers). The library is indexed with a multilingual embedding
        model, so query in the user's own language and keep technical terms as
        written. If status is degraded to keyword-only recall, prefer short
        core technical terms and note that only the available channel ran. If
        2-3 focused queries still return no relevant evidence, stop repeating
        broad searches and either inspect a page with `read_paper` or state
        that the paper does not mention it.
        """
        payload: dict[str, object] = {
            "user_id": user_id,
            "session_id": session_id,
            "query": query,
            "limit": max(1, min(limit, 20)),
        }
        if paper_ids:
            payload["paper_ids"] = paper_ids
        result = await _call(
            "search_papers",
            "POST",
            "search",
            json=payload,
        )
        if isinstance(result, ToolChunk):
            return result
        return _prepare_search_result(result)

    async def get_paper_outline(paper_id: str) -> dict | ToolChunk:
        """Inspect a paper's metadata, section headings, and figure/table list.

        Use this before `read_paper` when you need to find which page holds a
        specific section, table, or figure, or when you want the paper's full
        metadata and abstract. Outline output carries no citation IDs.
        """
        return await _call(
            "get_paper_outline",
            "POST",
            "paper-outline",
            timeout=LIGHT_LIBRARY_TIMEOUT,
            json={
                "user_id": user_id,
                "session_id": session_id,
                "paper_id": paper_id,
            },
        )

    async def read_paper(
        paper_id: str,
        page: int,
        start_block_id: int | None = None,
    ) -> dict | ToolChunk:
        """Read one page of a paper's parsed full text.

        Use this only when a search does not answer the question, when you need
        continuous context around an excerpt, or when the user names a specific
        paper or page. If `truncated` is true and `next_block_id` is present,
        pass `start_block_id=next_block_id` to continue reading the rest of the
        same page. The page text is for understanding: it carries no citation
        ID, so never cite it directly and never invent one. Cite only evidence
        returned by search_papers. Figures on the page are listed with their
        block ids; read one with read_paper_image.
        """
        payload: dict[str, object] = {
            "user_id": user_id,
            "session_id": session_id,
            "paper_id": paper_id,
            "page": page,
        }
        if start_block_id is not None:
            payload["start_block_id"] = start_block_id
        return await _call(
            "read_paper",
            "POST",
            "paper-page",
            json=payload,
        )

    async def read_paper_image(paper_id: str, block_id: int) -> dict | ToolChunk:
        """Read one figure or chart that a page read listed.

        Pass the paper id and the block id printed in the page text. You get
        the caption and page, and the picture itself when the current model can
        view images. Read one image at a time unless the user asks for more.
        """
        return await _call(
            "read_paper_image",
            "POST",
            "paper-image",
            json={
                "user_id": user_id,
                "session_id": session_id,
                "paper_id": paper_id,
                "block_id": block_id,
            },
        )

    return [
        PaperReadTool(func, is_read_only=True, is_concurrency_safe=True)
        for func in (list_papers, search_papers, get_paper_outline, read_paper)
    ] + [
        PaperImageTool(
            read_paper_image, is_read_only=True, is_concurrency_safe=True
        )
    ]
