from uuid import uuid4

import pytest
from agentscope.app.storage import SessionConfig
from agentscope.message import AssistantMsg, UserMsg
from agentscope.types import ReplyFinishedReason
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from agent_service.credential_storage import EncryptedCredentialStorage
from agent_service.subagents import ChildSession, SubagentStore
from app.platform.config import settings
from tests.conftest import _ensure_database, _truncate_all


@pytest.fixture
async def parent():
    url = (
        make_url(settings.resolved_test_database_url)
        .set(database="paper_agent_children_test")
        .render_as_string(hide_password=False)
    )
    _ensure_database(url)
    engine = create_engine(url)
    _truncate_all(engine)
    engine.dispose()
    async with EncryptedCredentialStorage(
        url, key_provider=lambda: "a" * 64, create_tables=False, auto_migrate=True
    ) as storage:
        store = SubagentStore(storage)
        await store.start()
        user, agent = str(uuid4()), uuid4().hex
        session = await storage.upsert_session(
            user, agent, SessionConfig(workspace_id="")
        )
        question = UserMsg("user", "review")
        await storage.upsert_message(user, session.id, question)
        yield store, storage, (user, agent, session.id), question


def saved_search(child, *, pending=False):
    from agentscope.message import ToolCallBlock, ToolResultBlock

    blocks = [
        ToolCallBlock(
            name="search_openalex",
            id="a",
            input='{"query":"graphs"}',
            state="finished",
            finished_at="2026-12-12",
        ),
        ToolResultBlock(
            name="search_openalex",
            id="a",
            output="P1 Graph study",
            state="success",
            metadata={
                "discovery": {
                    "papers": [
                        {
                            "title": "Graph study",
                            "source_id": "W1",
                            "sources": ["openalex"],
                            "candidate_token": "secret",
                        }
                    ]
                }
            },
        ),
    ]
    if pending:
        blocks.append(
            ToolCallBlock(
                name="search_crossref",
                id="b",
                input='{"query":"pending","year_from":2024}',
                state="finished",
                finished_at="2026-12-12",
            )
        )
    child.messages.append(
        AssistantMsg(
            "LiteratureResearcher",
            blocks,
            finished_reason=ReplyFinishedReason.INTERRUPTED,
        )
    )


async def test_child_keeps_completed_searches_when_process_restarts(parent):
    store, storage, scope, question = parent
    child = ChildSession(question.id, "literature_research", "review")
    saved_search(child)
    await store.save(scope, child)
    restarted = SubagentStore(storage)
    await restarted.start()
    _, restored = await restarted.continuation(scope, question.id)
    assert restored.status == "interrupted"
    assert restored.messages[-1].content == child.messages[-1].content
    public = await restarted.list_for_parent(scope)
    assert "secret" not in str(public)
    assert (
        public[0]["messages"][-1]["content"][1]["metadata"]["discovery"]["papers"][0][
            "title"
        ]
        == "Graph study"
    )


async def test_other_user_cannot_read_child_when_parent_id_is_known(parent):
    store, _, scope, question = parent
    await store.save(scope, ChildSession(question.id, "literature_research", "private"))
    assert not await store.list_for_parent((str(uuid4()), *scope[1:]))


async def test_new_question_does_not_resume_the_previous_child_when_it_is_interrupted(
    parent,
):
    store, storage, scope, question = parent
    await store.save(scope, ChildSession(question.id, "literature_research", "old"))
    latest = UserMsg("user", "new question")
    await storage.upsert_message(scope[0], scope[2], latest)
    _, child = await store.continuation(scope, latest.id)
    assert child is None


async def test_old_continue_click_is_rejected_when_a_reply_has_finished(parent):
    store, storage, scope, question = parent
    msg = AssistantMsg("Reader", "done", finished_reason=ReplyFinishedReason.COMPLETED)
    await storage.upsert_message(scope[0], scope[2], msg)
    with pytest.raises(ValueError):
        await store.continuation(scope, question.id)


async def test_parent_finishes_the_original_child_before_reasoning_when_resumed(
    parent, monkeypatch
):
    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
        _tool_call_response,
    )

    store, _, scope, question = parent
    child = ChildSession(
        question.id, "literature_research", "review", status="interrupted"
    )
    saved_search(child)
    await store.save(scope, child)
    calls = []

    async def request(*args, **kwargs):
        calls.append(kwargs)
        return {"papers": []}

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)
    model = ScriptedModel(
        [
            _tool_call_response(
                "select",
                "create_reading_list",
                {
                    "groups": [
                        {
                            "name": "Graphs",
                            "papers": [{"ref": "P1", "reason": "Relevant"}],
                        }
                    ]
                },
            ),
            _text_response("Child finished"),
            _text_response("final"),
        ]
    )
    tools = await build_agent_tools(*scope)
    with subagent_turn(
        scope[0],
        scope[2],
        ["literature_research"],
        store=store,
        agent_id=scope[1],
        turn_id=question.id,
        resume=child,
    ):
        agent = PaperAgent(
            name="Reader",
            system_prompt="Read",
            model=model,
            toolkit=Toolkit(tools=tools),
        )
        agent.state.session_id = scope[2]
        await agent.reply(UserMsg("user", "继续"))
    assert not calls
    assert "Graph study" in str(model.seen_messages[0])
    assert "Child finished" in str(model.seen_messages[2])
    assert "secret" not in str(model.seen_messages)
    (saved,) = await store.list_for_parent(scope)
    assert saved["status"] == "completed"
    assert saved["id"] == child.id
    assert len(saved["calls"]) == 1


async def test_saved_result_skips_search_when_parent_stopped_before_delivery(
    parent,
):
    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
    )

    store, storage, scope, question = parent
    child = ChildSession(
        question.id,
        "literature_research",
        "review",
        status="completed",
    )
    child.messages.append(
        AssistantMsg(
            "Reader",
            "Saved report",
            metadata={"card": "only-in-card"},
            finished_reason=ReplyFinishedReason.COMPLETED,
        )
    )
    await store.save(scope, child)
    prior = AssistantMsg(
        "Reader", "partial", finished_reason=ReplyFinishedReason.INTERRUPTED
    )
    await storage.upsert_message(scope[0], scope[2], prior)
    turn_id, restored = await store.continuation(scope, prior.id)
    model = ScriptedModel([_text_response("done")])
    tools = await build_agent_tools(*scope)
    with subagent_turn(
        scope[0],
        scope[2],
        ["literature_research"],
        store=store,
        agent_id=scope[1],
        turn_id=turn_id,
        resume=restored,
        continuing=True,
    ):
        agent = PaperAgent(
            name="Reader",
            system_prompt="Read",
            model=model,
            toolkit=Toolkit(tools=tools),
        )
        agent.state.session_id = scope[2]
        agent.state.context.extend([question, prior])
        await agent.reply(None)
    assert len(model.seen_messages) == 1
    assert "Saved report" in str(model.seen_messages[0])
    assert "only-in-card" not in str(model.seen_messages[0])


async def test_stopping_parent_retains_child_progress_when_a_later_request_is_pending(
    parent, monkeypatch
):
    import asyncio

    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _tool_call_response,
    )

    store, _, scope, question = parent
    started = asyncio.Event()

    async def request(*args, **kwargs):
        if kwargs["json"]["query"] == "second":
            started.set()
            await asyncio.Future()
        return {
            "papers": [
                {"title": "First paper", "source_id": "W1", "sources": ["openalex"]}
            ]
        }

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)
    model = ScriptedModel(
        [
            _tool_call_response(
                "original",
                "call_subagent",
                {"preset": "literature_research", "task": "graphs"},
            ),
            _tool_call_response("one", "search_openalex", {"query": "first"}),
            _tool_call_response("two", "search_openalex", {"query": "second"}),
        ]
    )
    tools = await build_agent_tools(*scope)
    with subagent_turn(
        scope[0],
        scope[2],
        ["literature_research"],
        store=store,
        agent_id=scope[1],
        turn_id=question.id,
    ):
        agent = PaperAgent(
            name="Reader",
            system_prompt="Read",
            model=model,
            toolkit=Toolkit(tools=tools),
        )
        agent.state.session_id = scope[2]
        task = asyncio.create_task(agent.reply(question))
        async with asyncio.timeout(4):
            await started.wait()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    (saved,) = await store.list_for_parent(scope)
    assert saved["status"] == "interrupted"
    assert saved["calls"] == ["original"]
    results = [
        b for b in saved["messages"][-1]["content"] if b["type"] == "tool_result"
    ]
    assert [b["state"] for b in results] == ["success", "interrupted"]
    assert results[0]["metadata"]["discovery"]["papers"][0]["title"] == "First paper"


async def test_resume_retries_only_the_unfinished_search_when_a_request_was_interrupted(
    parent, monkeypatch
):
    from agent_service.tools.subagent import CallSubagentTool, subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
        _tool_call_response,
    )

    store, _, scope, question = parent
    child = ChildSession(
        question.id, "literature_research", "topic", status="interrupted"
    )
    saved_search(child, pending=True)
    await store.save(scope, child)
    _, child = await store.continuation(scope, question.id)
    calls = []

    async def request(*args, **kwargs):
        calls.append(kwargs["json"]["query"])
        return {
            "papers": [{"title": "Second", "sources": ["crossref"], "source_id": "C1"}]
        }

    monkeypatch.setattr("agent_service.tools.deep_research.business_request", request)
    model = ScriptedModel(
        [
            _tool_call_response(
                "select",
                "create_reading_list",
                {
                    "groups": [
                        {
                            "name": "Topic",
                            "papers": [{"ref": "P2", "reason": "Matched"}],
                        }
                    ]
                },
            ),
            _text_response("done"),
        ]
    )
    tool = CallSubagentTool(scope[0], scope[2])
    tool.model = model
    with subagent_turn(
        scope[0],
        scope[2],
        [],
        store=store,
        agent_id=scope[1],
        turn_id=question.id,
        resume=child,
    ):
        result = await tool(preset=child.preset, task=child.task)
    assert calls == ["pending"]
    assert result.content[0].text == "done"
    card = next(
        b
        for b in child.messages[-1].content
        if b.type == "tool_result" and b.name == "create_reading_list"
    )
    assert card.metadata["discovery"]["papers"][0]["title"] == "Second"


async def test_non_research_preset_saves_a_hidden_native_conversation_when_delegated(
    parent, monkeypatch
):
    from agent_service.tools.presets import PRESETS, Preset
    from agent_service.tools.subagent import CallSubagentTool, subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
    )

    store, storage, scope, question = parent
    user, agent, session = scope
    monkeypatch.setitem(
        PRESETS, "editor", Preset("Editor", "Edit text", "Proofread.", lambda *_: [])
    )
    tool = CallSubagentTool(user, session)
    tool.model = ScriptedModel([_text_response("Revised")])
    with subagent_turn(
        user, session, ["editor"], store=store, agent_id=agent, turn_id=question.id
    ):
        result = await tool(preset="editor", task="Check grammar")
    assert result.content[0].text == "Revised"
    assert not result.metadata
    (saved,) = await store.list_for_parent(scope)
    assert set(saved) == {"id", "preset", "task", "calls", "status", "messages"}
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant"]
    assert saved["messages"][-1]["content"][-1]["text"] == "Revised"
    assert [s.id for s in await storage.list_sessions(user, agent)] == [session]
    assert await storage.get_session(user, agent, saved["id"]) is None
    assert await storage.delete_session(user, agent, saved["id"]) is False
    assert not await store.list_for_parent((user, "wrong", session))
    await storage.delete_session(*scope)
    from agentscope.app.storage._sql._tables import MessageRow, SessionRow
    from sqlalchemy import select

    async with storage._session() as db:
        assert not await db.get(SessionRow, saved["id"])
        assert not await db.scalar(
            select(MessageRow).where(MessageRow.session_id == saved["id"])
        )


@pytest.mark.parametrize("outcome", ["cancel", "agent_timeout", "agent_unavailable"])
async def test_delegation_preserves_its_outcome_when_parent_is_deleted_during_execution(
    parent, monkeypatch, outcome
):
    import asyncio
    import json

    from agent_service.tools.presets import PRESETS, Preset
    from agent_service.tools.subagent import CallSubagentTool, subagent_turn
    from tests.agent_service.test_harness_middleware import ScriptedModel

    store, storage, scope, question = parent
    user, agent, session = scope
    started = asyncio.Event()
    release = asyncio.Event()

    class PendingModel(ScriptedModel):
        async def __call__(self, *args, **kwargs):
            started.set()
            await release.wait()
            if outcome == "agent_timeout":
                raise TimeoutError()
            raise RuntimeError("provider failure")

    monkeypatch.setitem(
        PRESETS, "editor", Preset("Editor", "Edit text", "Proofread.", lambda *_: [])
    )
    tool = CallSubagentTool(user, session)
    tool.model = PendingModel([])
    with subagent_turn(
        user, session, ["editor"], store=store, agent_id=agent, turn_id=question.id
    ):
        async with asyncio.timeout(5):
            task = asyncio.create_task(tool(preset="editor", task="Check grammar"))
            await started.wait()
            await storage.delete_session(*scope)
            if outcome == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                release.set()
                result = await task
                assert json.loads(result.content[0].text)["code"] == outcome
