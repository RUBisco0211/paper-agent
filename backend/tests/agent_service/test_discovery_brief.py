import asyncio
import json
from uuid import uuid4

from agent_service.tools.discovery import build_discovery_tools


def test_quick_discovery_keeps_full_records_out_of_model_output_when_metadata_is_large(
    monkeypatch,
):
    async def request(method, path, **kwargs):
        assert kwargs["json"]["sort"] == "citations"
        return {
            "papers": [
                {
                    "source_id": f"https://example.org/{i}",
                    "title": "示例" * 220,
                    "abstract": "abstract" * 500,
                    "candidate_token": "private-token",
                    "year": 2026,
                }
                for i in range(10)
            ],
            "failed_sources": [],
        }

    monkeypatch.setattr("agent_service.tools.discovery.business_request", request)
    tool = build_discovery_tools(str(uuid4()), str(uuid4()))[0]
    result = asyncio.run(tool(query="query", sort="citations"))
    brief = result.content[0].text
    assert len(brief) <= 14000 and "private-token" not in brief
    assert len(json.loads(brief)["papers"]) == 10
    assert (
        result.metadata["discovery"]["papers"][0]["candidate_token"] == "private-token"
    )


def test_deep_discovery_denies_a_model_request_when_user_has_not_enabled_it():
    from agent_service.tools import build_agent_tools

    tools = asyncio.run(build_agent_tools(str(uuid4()), "agent", str(uuid4())))
    deep = next(tool for tool in tools if tool.name == "call_subagent")
    result = asyncio.run(deep(preset="literature_research", task="review"))
    assert json.loads(result.content[0].text)["code"] == "subagent_disabled"


def test_research_excludes_unknown_papers_when_the_model_invents_ids(
    monkeypatch,
):
    from agentscope.message import AssistantMsg, ToolResultBlock, UserMsg

    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        SESSION_ID,
        USER_ID,
        ScriptedModel,
        _build_agent,
        _text_response,
        _tool_call_response,
    )

    async def request(method, path, **kwargs):
        assert kwargs["json"]["source"] == "openalex"
        return {
            "papers": [
                {
                    "source_id": "https://openalex.org/W1",
                    "doi": "10.1234/x",
                    "title": "Actual",
                    "sources": ["openalex"],
                    "abstract": "Detail " * 500,
                    "candidate_token": "private-token",
                }
            ],
            "failed_sources": [],
        }

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)
    model = ScriptedModel(
        [
            _tool_call_response(
                "1",
                "call_subagent",
                {"preset": "literature_research", "task": "review graphs"},
            ),
            _tool_call_response("2", "search_openalex", {"query": "graphs"}),
            _tool_call_response(
                "3",
                "create_reading_list",
                {
                    "groups": [
                        {
                            "name": "Methods",
                            "papers": [
                                {"ref": "P1", "reason": "Baseline"},
                                {"ref": "P44", "reason": "Unknown"},
                            ],
                        }
                    ]
                },
            ),
            _text_response("Overview"),
            _tool_call_response(
                "4",
                "call_subagent",
                {"preset": "literature_research", "task": "review again"},
            ),
            _text_response("done"),
        ]
    )
    from unittest.mock import AsyncMock

    store = AsyncMock()
    with subagent_turn(USER_ID, SESSION_ID, ["literature_research"], store=store):
        agent = _build_agent(model)

        async def run():
            from agentscope.event import ReplyStartEvent

            async for event in agent.reply_stream(UserMsg("user", "review graphs")):
                if isinstance(event, ReplyStartEvent):
                    msg = AssistantMsg(name=event.name, id=event.reply_id, content=[])
                else:
                    msg.append_event(event)
            return msg

        msg = asyncio.run(run())
    results = [b for b in msg.content if isinstance(b, ToolResultBlock)]
    assert not results[0].metadata and "Overview" in str(results[0].output)
    saved = store.save.await_args.args[1].messages[-1]
    card = next(
        b
        for b in saved.content
        if b.type == "tool_result" and b.name == "create_reading_list"
    )
    assert [p["title"] for p in card.metadata["discovery"]["papers"]] == ["Actual"]
    assert "private-token" in str(card.metadata)
    assert "private-token" not in str(model.seen_messages) + str(agent.state.context)
    assert "subagent_disabled" in str(results[1].output)


def test_research_keeps_its_own_results_when_another_review_is_cancelled(
    monkeypatch,
):
    import pytest

    from agent_service.tools.subagent import CallSubagentTool, subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _tool_call_response,
    )

    async def run():
        pending = asyncio.Event()
        cancelled = asyncio.Event()
        owner, other = str(uuid4()), str(uuid4())
        session = str(uuid4())

        async def request(method, path, **kwargs):
            data = kwargs["json"]
            if data["user_id"] == other and data["query"] == "more":
                pending.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return {
                "papers": [
                    {
                        "title": data["user_id"],
                        "source_id": "https://example.org/1",
                        "sources": [data["source"]],
                        "doi": "10.1234/same",
                        "candidate_token": data["user_id"],
                    }
                ]
            }

        monkeypatch.setattr(
            "agent_service.tools.deep_research.business_request", request
        )

        from unittest.mock import AsyncMock

        store = AsyncMock()

        def start(user_id, source):
            tool = CallSubagentTool(user_id, session)
            responses = [
                _tool_call_response("first", "search_" + source, {"query": "start"})
            ]
            if user_id == other:
                responses.append(
                    _tool_call_response("next", "search_" + source, {"query": "more"})
                )
            responses.append(
                _tool_call_response(
                    "final",
                    "create_reading_list",
                    {
                        "groups": [
                            {
                                "name": "Group",
                                "papers": [{"ref": "P1", "reason": "Relevant"}],
                            }
                        ]
                    },
                )
            )
            from tests.agent_service.test_harness_middleware import _text_response

            responses.append(_text_response("done"))
            tool.model = ScriptedModel(responses)
            with subagent_turn(user_id, session, ["literature_research"], store=store):
                return asyncio.create_task(
                    tool(preset="literature_research", task="review")
                )

        other_task = start(other, "crossref")
        async with asyncio.timeout(5):
            await pending.wait()
            own_task = start(owner, "semantic_scholar")
            other_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await other_task
            assert cancelled.is_set()
            result = await own_task
        assert not result.metadata
        child = next(
            call.args[1]
            for call in store.save.await_args_list
            if call.args[0][0] == owner
        )
        data = next(
            b.metadata["discovery"]
            for b in child.messages[-1].content
            if b.type == "tool_result" and b.name == "create_reading_list"
        )
        assert [paper["candidate_token"] for paper in data["papers"]] == [owner]
        assert data["searched_sources"] == ["semantic_scholar"]

    asyncio.run(run())


def test_research_keeps_the_same_citation_source_when_search_order_changes():
    from app.platform.scholar_fields import CandidatePool

    paper = {
        "source_id": "https://doi.org/10.1234/abc",
        "doi": "10.1234/abc",
        "title": "A",
    }
    pool = CandidatePool()
    ref = pool.add({**paper, "sources": ["crossref"], "cited_by_count": 80})
    pool.add({**paper, "sources": ["openalex"], "cited_by_count": 0})
    assert (
        pool.papers[ref]["citation_source"],
        pool.papers[ref]["cited_by_count"],
    ) == ("openalex", 0)


def test_review_returns_the_text_in_the_original_reply_when_offload_deadline_expires(
    monkeypatch,
):
    from agentscope.app._manager import BackgroundTaskManager
    from agentscope.app.message_bus import InMemoryMessageBus
    from agentscope.app.middleware import ToolOffloadMiddleware
    from agentscope.event import ReplyStartEvent
    from agentscope.message import AssistantMsg, ToolResultBlock, UserMsg
    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        SESSION_ID,
        USER_ID,
        ScriptedModel,
        _text_response,
        _tool_call_response,
    )

    async def request(method, path, **kwargs):
        return {
            "papers": [
                {
                    "source_id": "https://openalex.org/W1",
                    "sources": ["openalex"],
                    "title": "Selected study",
                    "candidate_token": "display-only-token",
                }
            ]
        }

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)

    async def run():
        bus = InMemoryMessageBus()
        # Force the framework's ten-second boundary without a wall-clock race.
        middleware = ToolOffloadMiddleware(
            BackgroundTaskManager(bus), bus, USER_ID, "agent", timeout_secs=0
        )
        model = ScriptedModel(
            [
                _tool_call_response(
                    "review",
                    "call_subagent",
                    {"preset": "literature_research", "task": "review"},
                ),
                _tool_call_response("search", "search_openalex", {"query": "topic"}),
                _tool_call_response(
                    "selection",
                    "create_reading_list",
                    {
                        "groups": [
                            {
                                "name": "Methods",
                                "papers": [{"ref": "P1", "reason": "Relevant"}],
                            }
                        ]
                    },
                ),
                _text_response("Completed review"),
                _text_response("final answer"),
            ]
        )
        tools = await build_agent_tools(USER_ID, "agent", SESSION_ID)
        with subagent_turn(USER_ID, SESSION_ID, ["literature_research"]):
            agent = PaperAgent(
                name="Reader",
                system_prompt="Read papers",
                model=model,
                toolkit=Toolkit(tools=list(tools)),
                middlewares=[middleware],
            )
            agent.state.session_id = SESSION_ID
            async for event in agent.reply_stream(UserMsg("user", "review")):
                if isinstance(event, ReplyStartEvent):
                    msg = AssistantMsg(name=event.name, id=event.reply_id, content=[])
                else:
                    msg.append_event(event)
        result = next(b for b in msg.content if isinstance(b, ToolResultBlock))
        assert "running in background" not in str(result.output)
        assert not result.metadata
        assert "Completed review" in str(result.output)
        assert "Completed review" in str(model.seen_messages[-1])
        assert "display-only-token" not in str(model.seen_messages[-1])

    asyncio.run(run())


def test_review_rejects_another_live_session_when_the_grant_matches_only_the_tool():
    from agentscope.state import AgentState

    from agent_service.tools.subagent import CallSubagentTool, subagent_turn

    owner, session = str(uuid4()), str(uuid4())
    tool = CallSubagentTool(owner, session)
    tool.model = object()
    assert set(tool.input_schema["properties"]) == {"preset", "task"}
    with subagent_turn(owner, session, ["literature_research"]):
        result = asyncio.run(
            tool(
                preset="literature_research",
                task="review",
                _agent_state=AgentState(session_id=str(uuid4())),
            )
        )
        assert json.loads(result.content[0].text)["code"] == "subagent_disabled"
        assert tool.enabled


async def test_reading_list_counts_unique_results_when_two_sources_overlap(monkeypatch):
    from agent_service.tools.deep_research import build_research_tools

    async def request(*args, **kwargs):
        source = kwargs["json"]["source"]
        return {
            "papers": [
                {
                    "title": "Same paper",
                    "source_id": source,
                    "doi": "10.1234/abc",
                    "sources": [source],
                    "candidate_token": "signed",
                }
            ]
        }

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)
    tools = {t.name: t for t in build_research_tools("owner", "session", [])}
    first = await tools["search_openalex"](query="graphs")
    assert "signed" not in str(first.content)
    await tools["search_crossref"](query="graphs")
    result = await tools["create_reading_list"](
        groups=[
            {
                "name": "Group",
                "papers": [
                    {"ref": "P1", "reason": "Relevant"},
                    {"ref": "P100", "reason": "Fake"},
                ],
            }
        ]
    )
    data = result.metadata["discovery"]
    assert data["total"] == 1
    assert data["papers"][0]["sources"] == ["openalex", "crossref"]
    assert len(data["papers"]) == 1
    assert "signed" not in str(result.content)
