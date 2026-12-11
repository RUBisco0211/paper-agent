"""Tests for shared business HTTP client, per-endpoint timeouts, and tool errors."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from agentscope.message import ToolResultState

from agent_service.tools import build_agent_tools
from agent_service.tools.request import BusinessRequestFailed, business_request

USER_ID = str(uuid4())
SESSION_ID = str(uuid4())


def _tool(name: str):
    tools = asyncio.run(build_agent_tools(USER_ID, "agent", SESSION_ID))
    return next(item for item in tools if item.name == name)


def _payload(chunk) -> dict:
    return json.loads(chunk.content[0].text)


def test_business_request_reuses_shared_client_and_forwards_custom_timeout(
    monkeypatch,
) -> None:
    from agent_service.tools import request as request_module
    from app.platform.config import settings

    created: list[dict] = []
    sent_timeouts: list[object] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.is_closed = False
            self.kwargs = kwargs
            created.append(kwargs)

        async def request(self, method: str, url: str, **kwargs):
            sent_timeouts.append(kwargs.get("timeout"))
            req = httpx.Request(method, f"http://business.test{url}")
            return httpx.Response(200, json={"ok": True}, request=req)

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(settings, "agent_internal_key", "test-internal-key")
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    async def run() -> None:
        first = await business_request("GET", "papers")
        second = await business_request("POST", "discover-papers", timeout=25.0)
        assert first == {"ok": True}
        assert second == {"ok": True}
        await request_module.close_shared_clients()
        third = await business_request("GET", "papers", timeout=10.0)
        assert third == {"ok": True}
        await request_module.close_shared_clients()

    asyncio.run(run())

    # First two calls reuse one client; after close_shared_clients a fresh one is built.
    assert len(created) == 2
    assert sent_timeouts == [None, 25.0, 10.0]


def test_library_and_discovery_tools_use_appropriate_endpoint_timeouts(
    monkeypatch,
) -> None:
    recorded: list[tuple[str, float | None]] = []

    async def fake_request(method, path, **kwargs):
        recorded.append((path, kwargs.get("timeout")))
        if path == "papers":
            return {"scope": "library", "total": 0, "papers": []}
        if path == "discover-papers":
            return {"papers": [], "failed_sources": []}
        return {"status": "ok", "results": []}

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)
    monkeypatch.setattr("agent_service.tools.discovery.business_request", fake_request)
    monkeypatch.setattr("agent_service.tools.web.business_request", fake_request)

    asyncio.run(_tool("list_papers")())
    asyncio.run(_tool("discover_papers")(query="diffusion"))
    asyncio.run(_tool("web_search")(query="diffusion"))

    by_path = dict(recorded)
    assert by_path["papers"] == 10.0
    assert by_path["discover-papers"] >= 25.0
    assert by_path["web-search"] >= 35.0


@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("list_papers", {}),
        ("search_papers", {"query": "attention"}),
        ("get_paper_outline", {"paper_id": str(uuid4())}),
        ("read_paper", {"paper_id": str(uuid4()), "page": 1}),
        ("read_paper_image", {"paper_id": str(uuid4()), "block_id": 2}),
        ("discover_papers", {"query": "attention"}),
        ("import_selected_papers", {}),
    ],
)
def test_library_and_discovery_tools_return_error_chunk_on_business_failure(
    monkeypatch,
    tool_name: str,
    kwargs: dict,
) -> None:
    async def fake_request(method, path, **req_kwargs):
        raise BusinessRequestFailed(
            404,
            {"code": "paper_not_found", "message": "文献不在当前会话范围"},
        )

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)
    monkeypatch.setattr("agent_service.tools.discovery.business_request", fake_request)

    chunk = asyncio.run(_tool(tool_name)(**kwargs))

    assert chunk.state == ToolResultState.ERROR
    payload = _payload(chunk)
    assert payload == {
        "status": "error",
        "code": "paper_not_found",
        "message": "文献不在当前会话范围",
        "tool": tool_name,
    }


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (httpx.ReadTimeout(""), "upstream_timeout"),
        (
            httpx.ConnectError(
                "All connection attempts failed to http://127.0.0.1:8000/v1/internal/search"
            ),
            "upstream_unavailable",
        ),
        (
            RuntimeError("AGENT_INTERNAL_KEY is required for agent tools"),
            "tool_unavailable",
        ),
    ],
)
def test_library_tools_sanitize_transport_and_runtime_errors_without_leaking_internals(
    monkeypatch,
    exc: Exception,
    expected_code: str,
) -> None:
    async def fake_request(method, path, **req_kwargs):
        raise exc

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    chunk = asyncio.run(_tool("search_papers")(query="attention"))

    assert chunk.state == ToolResultState.ERROR
    raw = chunk.content[0].text
    assert "internal" not in raw.lower()
    assert "127.0.0.1" not in raw
    assert "AGENT_INTERNAL_KEY" not in raw
    payload = _payload(chunk)
    assert payload["status"] == "error"
    assert payload["code"] == expected_code
    assert payload["message"]
    assert payload["tool"] == "search_papers"


def test_schedule_tool_hides_internals_when_business_request_fails(monkeypatch) -> None:
    from agent_service.tools import schedules

    async def failed_request(*_args, **_kwargs):
        raise BusinessRequestFailed(
            409,
            {"code": "conflict", "message": "unattended_run"},
        )

    monkeypatch.setattr(schedules, "business_request", failed_request)
    tool = schedules.build_schedule_tool(USER_ID, "agent", SESSION_ID)
    with pytest.raises(RuntimeError, match="定时任务创建失败") as error:
        asyncio.run(tool(name="问候", prompt="问好", time="12:30"))
    assert "internal" not in str(error.value).lower()


def test_chat_entry_maps_business_request_failed_to_422_and_404(monkeypatch) -> None:
    from types import SimpleNamespace

    from fastapi import HTTPException

    from agent_service import chat_entry

    class FakeStorage:
        async def get_session(self, user_id, agent_id, session_id):
            return SimpleNamespace(
                user_id=user_id,
                agent_id=agent_id,
                config=SimpleNamespace(chat_model_config=None),
            )

    async def fail_with(status_code: int):
        async def fake_request(*_args, **_kwargs):
            raise BusinessRequestFailed(
                status_code, {"code": "validation_error", "message": "stale"}
            )

        monkeypatch.setattr(chat_entry, "business_request", fake_request)
        req = chat_entry.ChatEntryRequest(
            agent_id="agent-1",
            session_id=SESSION_ID,
            text="@{{1}} 讲了什么",
            mentions=[{"index": 1, "user_paper_id": str(uuid4())}],
        )
        with pytest.raises(HTTPException) as exc_info:
            await chat_entry.chat(
                request=req,
                user_id=USER_ID,
                storage=FakeStorage(),
                chat_service=object(),
                registry=object(),
                message_bus=object(),
                access=object(),
            )
        return exc_info.value.status_code

    assert asyncio.run(fail_with(422)) == 422
    assert asyncio.run(fail_with(404)) == 404
