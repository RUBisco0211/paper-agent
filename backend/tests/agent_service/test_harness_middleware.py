"""Tests for PaperHarnessMiddleware: step budget, repeat detection, and safe metrics."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from agentscope.agent import ReActConfig
from agentscope.message import (
    HintBlock,
    TextBlock,
    ToolCallBlock,
    UserMsg,
)
from agentscope.model import ChatResponse, ChatUsage
from agentscope.tool import Toolkit

from agent_service.paper_agent import PaperAgent
from agent_service.tools import build_agent_tools
from agent_service.tools.request import BusinessRequestFailed

USER_ID = str(uuid4())
SESSION_ID = str(uuid4())


class ScriptedModel:
    """Minimal deterministic model stub for testing PaperAgent ReAct loops."""

    def __init__(self, responses: list[ChatResponse]) -> None:
        self.model = "scripted-test"
        self.context_size = 128_000
        self.stream = False
        self.formatter = SimpleNamespace(supported_input_media_types=["text/plain"])
        self._responses = list(responses)
        self.seen_messages: list[list[Any]] = []

    async def count_tokens(self, *args, **kwargs) -> int:
        return 100

    async def __call__(self, messages, tools=None, tool_choice=None, **kwargs):
        self.seen_messages.append(list(messages))
        if not self._responses:
            return ChatResponse(
                content=[TextBlock(text="done")],
                usage=ChatUsage(input_tokens=10, output_tokens=5, time=0.1),
                is_last=True,
            )
        return self._responses.pop(0)


def _tool_call_response(
    call_id: str, name: str, arguments: dict[str, Any]
) -> ChatResponse:
    return ChatResponse(
        content=[
            ToolCallBlock(
                id=call_id,
                name=name,
                input=json.dumps(arguments, ensure_ascii=False),
            )
        ],
        usage=ChatUsage(
            input_tokens=100, output_tokens=20, cache_input_tokens=40, time=0.1
        ),
        is_last=True,
    )


def _text_response(text: str) -> ChatResponse:
    return ChatResponse(
        content=[TextBlock(text=text)],
        usage=ChatUsage(
            input_tokens=120, output_tokens=30, cache_input_tokens=60, time=0.1
        ),
        is_last=True,
    )


def _build_agent(
    model: object, *, max_iters: int = 10
) -> PaperAgent:
    tools = asyncio.run(build_agent_tools(USER_ID, "agent", SESSION_ID))
    agent = PaperAgent(
        name="Reader",
        system_prompt="Read papers",
        model=model,
        toolkit=Toolkit(tools=list(tools)),
        react_config=ReActConfig(max_iters=max_iters),
    )
    agent.state.session_id = SESSION_ID
    return agent


def _hint_blocks(agent: PaperAgent) -> list[HintBlock]:
    return [
        block
        for msg in agent.state.context
        for block in msg.content
        if isinstance(block, HintBlock)
    ]


def test_budget_soft_warning_injects_once_near_max_iters(monkeypatch) -> None:
    from agent_service.harness import BUDGET_HINT_SOURCE

    async def fake_request(method, path, **kwargs):
        return {"scope": "library", "total": 0, "papers": []}

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    # max_iters=6 -> threshold=2 -> triggers when remaining <= 2 (cur_iter == 4)
    model = ScriptedModel(
        [
            _tool_call_response("c1", "list_papers", {"limit": 1, "offset": 0}),
            _tool_call_response("c2", "list_papers", {"limit": 2, "offset": 0}),
            _tool_call_response("c3", "list_papers", {"limit": 3, "offset": 0}),
            _tool_call_response("c4", "list_papers", {"limit": 4, "offset": 0}),
            _tool_call_response("c5", "list_papers", {"limit": 5, "offset": 0}),
            _text_response("Final synthesis"),
        ]
    )
    agent = _build_agent(model, max_iters=6)

    asyncio.run(agent.reply(UserMsg(name="user", content="Summarize")))

    budget_hints = [b for b in _hint_blocks(agent) if b.source == BUDGET_HINT_SOURCE]
    assert len(budget_hints) == 1
    assert "search_papers" in str(budget_hints[0].hint)


def test_budget_soft_warning_does_not_trigger_for_very_low_max_iters(
    monkeypatch,
) -> None:
    from agent_service.harness import BUDGET_HINT_SOURCE

    async def fake_request(method, path, **kwargs):
        return {"scope": "library", "total": 0, "papers": []}

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    model = ScriptedModel(
        [
            _tool_call_response("c1", "list_papers", {"limit": 1, "offset": 0}),
            _text_response("Quick answer"),
        ]
    )
    agent = _build_agent(model, max_iters=2)

    asyncio.run(agent.reply(UserMsg(name="user", content="Quick check")))

    budget_hints = [b for b in _hint_blocks(agent) if b.source == BUDGET_HINT_SOURCE]
    assert budget_hints == []


def test_repeated_identical_successful_tool_calls_trigger_guardrail_hint(
    monkeypatch,
) -> None:
    from agent_service.harness import REPEAT_HINT_SOURCE

    async def fake_request(method, path, **kwargs):
        return {"scope": "library", "status": "ok", "channels": {}, "evidence": []}

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    model = ScriptedModel(
        [
            _tool_call_response("c1", "search_papers", {"query": "mamba", "limit": 5}),
            _tool_call_response("c2", "search_papers", {"limit": 5, "query": "mamba"}),
            _text_response("Adjusted strategy"),
        ]
    )
    agent = _build_agent(model, max_iters=10)

    asyncio.run(agent.reply(UserMsg(name="user", content="Find mamba")))

    repeat_hints = [b for b in _hint_blocks(agent) if b.source == REPEAT_HINT_SOURCE]
    assert len(repeat_hints) == 1
    assert "search_papers" in str(repeat_hints[0].hint)


def test_repeated_web_soft_errors_trigger_guardrail_hint(monkeypatch) -> None:
    from agent_service.harness import REPEAT_HINT_SOURCE

    async def fake_web(method, path, **kwargs):
        raise BusinessRequestFailed(
            429, {"code": "rate_limited", "message": "rate limited"}
        )

    monkeypatch.setattr("agent_service.tools.web.business_request", fake_web)

    model = ScriptedModel(
        [
            _tool_call_response("c1", "web_search", {"query": "topic A"}),
            _tool_call_response("c2", "web_search", {"query": "topic B"}),
            _text_response("Web search is rate limited"),
        ]
    )
    agent = _build_agent(model, max_iters=10)

    asyncio.run(agent.reply(UserMsg(name="user", content="Search web")))

    repeat_hints = [b for b in _hint_blocks(agent) if b.source == REPEAT_HINT_SOURCE]
    assert len(repeat_hints) == 1
    assert "web_search" in str(repeat_hints[0].hint)


def test_sequential_multi_page_reading_does_not_trigger_repeat_hint(
    monkeypatch,
) -> None:
    from agent_service.harness import REPEAT_HINT_SOURCE

    paper_id = str(uuid4())

    async def fake_request(method, path, **kwargs):
        page = kwargs["json"]["page"]
        return {
            "title": "Attention",
            "page": page,
            "total_pages": 5,
            "markdown": f"Page {page}",
            "images": [],
            "truncated": False,
            "omitted_block_ids": [],
        }

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    model = ScriptedModel(
        [
            _tool_call_response("c1", "read_paper", {"paper_id": paper_id, "page": 1}),
            _tool_call_response("c2", "read_paper", {"paper_id": paper_id, "page": 2}),
            _tool_call_response("c3", "read_paper", {"paper_id": paper_id, "page": 3}),
            _text_response("Read pages 1-3"),
        ]
    )
    agent = _build_agent(model, max_iters=10)

    asyncio.run(agent.reply(UserMsg(name="user", content="Read pages 1 to 3")))

    repeat_hints = [b for b in _hint_blocks(agent) if b.source == REPEAT_HINT_SOURCE]
    assert repeat_hints == []


def test_reply_metrics_log_counts_and_duration_without_sensitive_content(
    monkeypatch,
) -> None:
    from agent_service import harness

    logged: list[tuple[str, dict[str, Any]]] = []

    class CapturingLogger:
        def info(self, event: str, **fields: Any) -> None:
            logged.append((event, fields))

    async def fake_request(method, path, **kwargs):
        if path == "paper-page":
            raise BusinessRequestFailed(
                404, {"code": "paper_not_found", "message": "not found"}
            )
        return {"scope": "library", "status": "ok", "channels": {}, "evidence": []}

    monkeypatch.setattr(harness, "logger", CapturingLogger())
    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)

    secret_query = "SECRET_PROMPT_QUERY_TOKEN_999"
    model = ScriptedModel(
        [
            _tool_call_response("c1", "search_papers", {"query": secret_query}),
            _tool_call_response(
                "c2", "read_paper", {"paper_id": str(uuid4()), "page": 99}
            ),
            _text_response("SECRET_FINAL_ANSWER_BODY_888"),
        ]
    )
    agent = _build_agent(model, max_iters=10)

    asyncio.run(agent.reply(UserMsg(name="user", content=secret_query)))

    metric_events = [
        fields for event, fields in logged if event == "paper_agent_reply_metrics"
    ]
    assert len(metric_events) == 1
    fields = metric_events[0]
    assert fields["session_id"] == SESSION_ID
    assert fields["tool_calls"] == 2
    assert fields["tool_counts"] == {"search_papers": 1, "read_paper": 1}
    assert fields["tool_errors"] == 1
    assert fields["tool_error_codes"] == {"paper_not_found": 1}
    assert fields["finished_reason"] == "completed"
    assert fields["input_tokens"] == 320
    assert fields["output_tokens"] == 70
    assert fields["cache_input_tokens"] == 140
    assert fields["duration_ms"] >= 0

    serialized = json.dumps(fields, ensure_ascii=False)
    assert secret_query not in serialized
    assert "SECRET_FINAL_ANSWER_BODY_888" not in serialized


def test_reply_metrics_still_logged_when_model_call_raises(monkeypatch) -> None:
    import pytest

    from agent_service import harness

    logged: list[tuple[str, dict[str, Any]]] = []

    class CapturingLogger:
        def info(self, event: str, **fields: Any) -> None:
            logged.append((event, fields))

    class FailingModel:
        def __init__(self) -> None:
            self.model = "failing-test"
            self.context_size = 128_000
            self.stream = False
            self.formatter = SimpleNamespace(supported_input_media_types=["text/plain"])

        async def count_tokens(self, **kwargs) -> int:
            return 100

        async def __call__(self, messages, tools=None, tool_choice=None, **kwargs):
            raise TimeoutError("upstream secret payload")

    monkeypatch.setattr(harness, "logger", CapturingLogger())
    agent = _build_agent(FailingModel(), max_iters=5)

    with pytest.raises(TimeoutError):
        asyncio.run(agent.reply(UserMsg(name="user", content="hello")))

    metric_events = [
        fields for event, fields in logged if event == "paper_agent_reply_metrics"
    ]
    assert len(metric_events) == 1
    assert metric_events[0]["finished_reason"] == "exception:TimeoutError"
    assert "upstream secret payload" not in json.dumps(metric_events[0])
