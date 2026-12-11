"""External scholarly discovery and pre-approved imports."""

import httpx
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


def build_discovery_tools(
    user_id: str, session_id: str, *, always_allow_import: bool = False
) -> list[ToolBase]:
    async def discover_papers(query: str, limit: int = 8) -> dict | ToolChunk:
        """Find external paper candidates; results have no registered citation IDs."""
        return await _call(
            "discover_papers",
            "POST",
            "discover-papers",
            timeout=DISCOVERY_TIMEOUT,
            json={
                "user_id": user_id,
                "session_id": session_id,
                "query": query,
                "limit": max(1, min(limit, 10)),
            },
        )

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
