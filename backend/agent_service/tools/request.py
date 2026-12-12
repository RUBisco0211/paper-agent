"""Authenticated calls into the business service's narrow internal APIs."""

import asyncio
import json
from weakref import WeakKeyDictionary

import httpx
from agentscope.message import TextBlock, ToolResultState
from agentscope.tool import ToolChunk

from app.platform.config import settings

DEFAULT_BUSINESS_TIMEOUT = 20.0
_LOOP_CLIENTS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[object, str], httpx.AsyncClient]
] = WeakKeyDictionary()


class BusinessRequestFailed(Exception):
    """The business service answered with a client-visible error code."""

    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code = status_code
        details = body.get("details")
        self.source_errors = (
            details.get("source_errors", {}) if isinstance(details, dict) else {}
        )
        self.code = str(body.get("code") or "internal_error")
        self.message = str(body.get("message") or "")
        super().__init__(f"{self.code}: {self.message}")


def _shared_client(base_url: str) -> httpx.AsyncClient:
    """Return a loop-scoped AsyncClient, isolating monkeypatched client types."""
    loop = asyncio.get_running_loop()
    cache = _LOOP_CLIENTS.get(loop)
    if cache is None:
        cache = {}
        _LOOP_CLIENTS[loop] = cache
    key = (httpx.AsyncClient, base_url)
    client = cache.get(key)
    if client is None or getattr(client, "is_closed", False):
        client = httpx.AsyncClient(base_url=base_url, timeout=DEFAULT_BUSINESS_TIMEOUT)
        cache[key] = client
    return client


async def close_shared_clients() -> None:
    """Close shared business HTTP clients bound to the current event loop."""
    loop = asyncio.get_running_loop()
    cache = _LOOP_CLIENTS.pop(loop, None)
    if not cache:
        return
    for client in cache.values():
        if not getattr(client, "is_closed", False):
            await client.aclose()


async def business_request(
    method: str,
    path: str,
    *,
    timeout: float | None = None,
    **kwargs,
) -> dict:
    if not settings.agent_internal_key:
        raise RuntimeError("AGENT_INTERNAL_KEY is required for agent tools")
    base_url = settings.business_api_url.rstrip("/")
    client = _shared_client(base_url)
    request_kwargs = dict(kwargs)
    if timeout is not None:
        request_kwargs["timeout"] = timeout
    response = await client.request(
        method,
        f"{settings.api_prefix}/internal/{path}",
        headers={"X-Agent-Internal-Key": settings.agent_internal_key},
        **request_kwargs,
    )
    if response.is_success:
        return response.json()
    raise BusinessRequestFailed(response.status_code, _body(response))


def tool_error_chunk(tool: str, code: str, message: str) -> ToolChunk:
    """Build a sanitized error ToolChunk that preserves ToolResultState.ERROR."""
    return ToolChunk(
        content=[
            TextBlock(
                text=json.dumps(
                    {
                        "status": "error",
                        "code": code,
                        "message": message,
                        "tool": tool,
                    },
                    ensure_ascii=False,
                )
            )
        ],
        state=ToolResultState.ERROR,
    )


def error_chunk_for_exception(tool: str, exc: Exception) -> ToolChunk:
    """Translate business/transport/runtime errors into a safe error ToolChunk."""
    if isinstance(exc, BusinessRequestFailed):
        return tool_error_chunk(tool, exc.code, exc.message or exc.code)
    if isinstance(exc, httpx.TimeoutException):
        return tool_error_chunk(tool, "upstream_timeout", "request timed out")
    if isinstance(exc, httpx.HTTPError):
        return tool_error_chunk(tool, "upstream_unavailable", "upstream unavailable")
    return tool_error_chunk(tool, "tool_unavailable", "tool service unavailable")


def _body(response: httpx.Response) -> dict:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}
