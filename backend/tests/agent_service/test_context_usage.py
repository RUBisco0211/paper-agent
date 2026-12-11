"""Behavioral tests for session context usage breakdown endpoint."""

import asyncio
from uuid import uuid4

from agentscope.message import (
    AssistantMsg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)
from agentscope.state import AgentState

from agent_service.context_usage import compute_context_usage


class FakeModel:
    context_size = 100_000

    async def count_tokens(self, messages, tools=None) -> int:
        total = 0
        for msg in messages:
            for block in msg.content:
                if isinstance(block, TextBlock):
                    total += max(1, len(block.text) // 4)
                elif isinstance(block, ToolCallBlock):
                    total += max(1, len(str(block.input)) // 4) + 10
                elif isinstance(block, ToolResultBlock):
                    total += max(1, len(str(block.output)) // 4) + 10
        if tools:
            total += len(tools) * 50
        return total


def test_context_usage_breaks_down_all_five_active_categories_when_populated() -> None:
    state = AgentState(
        session_id=uuid4().hex,
        summary="Prior summary text " * 20,
        context=[
            UserMsg("user", [TextBlock(text="Explain sparse attention " * 10)]),
            AssistantMsg(
                "assistant",
                [
                    ToolCallBlock(
                        id="c1",
                        name="search_papers",
                        input='{"query": "sparse attention"}',
                    ),
                    ToolResultBlock(
                        id="c1",
                        name="search_papers",
                        output='{"evidence": [{"snippet": "result"}]}',
                        state="success",
                    ),
                    TextBlock(text="Here is the explanation " * 10),
                ],
            ),
        ],
    )

    usage = asyncio.run(
        compute_context_usage(
            system_prompt="You are a paper reading assistant.",
            state=state,
            model=FakeModel(),
        )
    )

    by_key = {item.key: item.tokens for item in usage.segments}
    assert list(by_key) == [
        "system_prompt",
        "tools",
        "summary",
        "messages",
        "tool_results",
    ]
    assert all(tokens > 0 for tokens in by_key.values())
    assert usage.used_tokens == sum(by_key.values())
    assert usage.context_size == 100_000
    assert usage.trigger_tokens == 75_000
    assert 0 < usage.ratio < 1


def test_context_usage_handles_empty_session_and_missing_model_gracefully() -> None:
    usage = asyncio.run(
        compute_context_usage(
            system_prompt="Read papers",
            state=AgentState(session_id=uuid4().hex),
            model=None,
        )
    )

    by_key = {item.key: item.tokens for item in usage.segments}
    assert usage.context_size == 128_000
    assert usage.trigger_tokens == 96_000
    assert by_key["system_prompt"] > 0
    assert by_key["tools"] > 0
    assert by_key["summary"] == 0
    assert by_key["messages"] == 0
    assert by_key["tool_results"] == 0


def test_context_usage_route_rejects_unknown_session_with_404(tmp_path) -> None:
    from agentscope.app.deps import get_current_user_id
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from agent_service.main import create_agent_service_app
    from app.platform.config import settings
    from tests.conftest import _ensure_database, _truncate_all

    database_url = (
        make_url(settings.resolved_test_database_url)
        .set(database="paper_agent_chat_entry_test")
        .render_as_string(hide_password=False)
    )
    _ensure_database(database_url)
    engine = create_engine(database_url)
    _truncate_all(engine)
    engine.dispose()

    owner_id = str(uuid4())
    app = create_agent_service_app(database_url, tmp_path / "ws")
    app.dependency_overrides[get_current_user_id] = lambda: owner_id
    with TestClient(app) as client:
        response = client.get(
            f"/sessions/{uuid4().hex}/context-usage",
            params={"agent_id": str(uuid4())},
        )
    assert response.status_code == 404
    assert response.json()["detail"] == "session_not_found"


def test_context_usage_route_returns_200_for_existing_agent_and_session(
    tmp_path,
) -> None:
    from agentscope.app.deps import get_current_user_id
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from agent_service.main import create_agent_service_app
    from app.platform.config import settings
    from tests.conftest import _ensure_database, _truncate_all

    database_url = (
        make_url(settings.resolved_test_database_url)
        .set(database="paper_agent_chat_entry_test")
        .render_as_string(hide_password=False)
    )
    _ensure_database(database_url)
    engine = create_engine(database_url)
    _truncate_all(engine)
    engine.dispose()

    owner_id = str(uuid4())
    app = create_agent_service_app(database_url, tmp_path / "ws")
    app.dependency_overrides[get_current_user_id] = lambda: owner_id
    with TestClient(app) as client:
        created_agent = client.post(
            "/agent/",
            json={"name": "Paper Reader", "system_prompt": "Read academic papers."},
        )
        assert created_agent.status_code in (200, 201), created_agent.text
        agent_id = created_agent.json()["agent_id"]

        created_session = client.post(
            "/sessions/",
            json={"agent_id": agent_id},
        )
        assert created_session.status_code in (200, 201), created_session.text
        session_id = created_session.json()["session_id"]

        response = client.get(
            f"/sessions/{session_id}/context-usage",
            params={"agent_id": agent_id},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["context_size"] == 128_000
    assert body["used_tokens"] > 0
    assert [item["key"] for item in body["segments"]] == [
        "system_prompt",
        "tools",
        "summary",
        "messages",
        "tool_results",
    ]
