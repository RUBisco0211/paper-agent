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


async def test_designer_keeps_layout_out_of_parent_context_when_rendering_inline(
    parent,
):
    import json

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
    spec = {
        "root": "view",
        "elements": {
            "view": {
                "type": "ComparisonTable",
                "props": {"columns": ["score"]},
            }
        },
    }
    args = {
        "task": "比较准确率",
        "input": {
            "columns": [{"key": "score", "label": "准确率", "unit": "%"}],
            "rows": [{"values": {"score": 83.75}}],
        },
    }
    model = ScriptedModel(
        [
            _tool_call_response("chart", "render_ui", args),
            _text_response(json.dumps(spec)),
            _text_response("准确率为 83.75%。"),
        ]
    )
    with subagent_turn(
        scope[0], scope[2], [], store=store, agent_id=scope[1], turn_id=question.id
    ):
        agent = PaperAgent(
            name="Reader",
            system_prompt="Read",
            model=model,
            toolkit=Toolkit(tools=await build_agent_tools(*scope)),
        )
        agent.state.session_id = scope[2]
        from agentscope.event import ReplyStartEvent

        async for event in agent.reply_stream(question):
            if isinstance(event, ReplyStartEvent):
                reply = AssistantMsg(name=event.name, id=event.reply_id, content=[])
            else:
                reply.append_event(event)
    result = next(b for b in reply.content if b.type == "tool_result")
    assert result.metadata.get("ui") == {"version": 1, "spec": spec}
    assert "ComparisonTable" not in str(model.seen_messages[-1])
    assert "ComparisonTable" not in str(agent.state.context)
    (child,) = await store.list_for_parent(scope)
    assert (child["task"], child["preset"], child["calls"]) == (
        "比较准确率",
        "ui_designer",
        ["chart"],
    )
    assert "83.75" in str(child["messages"])


def ui_data():
    return {
        "columns": [
            {"key": "year", "label": "年份"},
            {"key": "score", "label": "分数", "unit": "%"},
        ],
        "rows": [
            {"values": {"year": 2025, "score": 0}},
            {"values": {"year": 2026, "score": 92}},
        ],
    }


def designer(parent, responses):
    from agentscope.state import AgentState

    from agent_service.tools.render_ui import RenderUITool
    from tests.agent_service.test_harness_middleware import ScriptedModel

    store, _, scope, question = parent
    state = AgentState(session_id=scope[2], context=[question])
    tool = RenderUITool(*scope, store)
    tool.model = ScriptedModel(responses)
    return tool, state


async def test_designer_falls_back_to_original_table_when_repair_is_invalid(parent):
    from tests.agent_service.test_harness_middleware import _text_response

    tool, state = designer(
        parent,
        [
            _text_response(
                '{"root":"cycle","elements":{"cycle":{"type":"Stack","props":{},"children":["cycle"]}}}'
            ),
            _text_response(
                '{"root":"a","elements":{"a":{"type":"ComparisonTable","props":{"columns":["fake"]}}}}'
            ),
        ],
    )
    result = await tool.call(task="比较", input=ui_data(), _agent_state=state)
    assert len(tool.model.seen_messages) == 2
    assert result.metadata["ui"]["spec"]["elements"]["table"]["props"]["columns"] == [
        "year",
        "score",
    ]
    store, _, scope, _ = parent
    (child,) = await store.list_for_parent(scope)
    assert child["status"] == "completed"
    assert "fake" not in str(child["messages"][-1])
    assert child["messages"][-1]["finished_at"]
    assert child["messages"][-1]["finished_reason"] == "completed"


@pytest.mark.parametrize(
    "bad", ["citation", "length", "duplicate", "empty", "reserved"]
)
async def test_designer_skips_model_when_input_is_unsafe(parent, bad):
    tool, state = designer(parent, [])
    data = ui_data()
    if bad == "citation":
        data["rows"][0]["citations"] = {"score": "cit_123456789abc"}
    elif bad == "length":
        data["rows"][0]["values"]["score"] = "a" * 1001
    elif bad == "empty":
        data["rows"][0]["values"] = {}
    elif bad == "reserved":
        data["columns"][0]["key"] = "constructor"
    else:
        data["columns"].append(data["columns"][0])
    result = await tool.call(task="比较", input=data, _agent_state=state)
    assert result.state == "error"
    assert not tool.model.seen_messages


async def test_designer_only_repairs_layout_when_model_requests_actions(parent):
    from tests.agent_service.test_harness_middleware import _text_response

    tool, state = designer(
        parent,
        [
            _text_response(
                '{"root":"a","elements":{"a":{"type":"BarChart","props":{"x":"year","y":"score"},"on":{"click":{"action":"pushState"}}}}}'
            ),
            _text_response(
                '{"root":"a","elements":{"a":{"type":"LineChart","props":{"x":"year","y":"score"}}}}'
            ),
        ],
    )
    result = await tool.call(task="画图", input=ui_data(), _agent_state=state)
    assert result.metadata["ui"]["spec"]["elements"]["a"]["type"] == "LineChart"
    assert len(tool.model.seen_messages) == 2


async def test_scheduler_can_render_registered_evidence_when_no_request_grant_exists(
    parent,
):
    from agentscope.message import ToolResultBlock

    from tests.agent_service.test_harness_middleware import _text_response

    tool, state = designer(
        parent,
        [
            _text_response(
                '{"root":"t","elements":{"t":{"type":"Timeline","props":{"x":"year","y":"score"}}}}'
            )
        ],
    )
    state.context.append(
        AssistantMsg(
            "Reader",
            [
                ToolResultBlock(
                    name="search_papers",
                    id="search",
                    output='{"evidence":[{"citation_id":"cit_123456789abc"}]}',
                    state="success",
                )
            ],
        )
    )
    data = ui_data()
    data["rows"][0]["citations"] = {"score": "cit_123456789abc"}
    result = await tool.call(task="年度数据", input=data, _agent_state=state)
    assert result.metadata["ui"]["spec"]["elements"]["t"]["type"] == "Timeline"


async def test_designer_rejects_a_sixth_task_when_service_restarts_mid_turn(parent):
    from tests.agent_service.test_harness_middleware import _text_response

    store, storage, scope, question = parent
    tool, state = designer(
        parent,
        [
            _text_response(
                '{"root":"t","elements":{"t":{"type":"BarChart","props":{"x":"year","y":"score"}}}}'
            )
        ]
        * 5,
    )
    for _ in range(5):
        assert (
            await tool.call(task="年度数据", input=ui_data(), _agent_state=state)
        ).state == "success"
    restarted = SubagentStore(storage)
    await restarted.start()
    tool, state = designer((restarted, storage, scope, question), [])
    result = await tool.call(task="再来一次", input=ui_data(), _agent_state=state)
    assert result.state == "error"
    assert len(await store.list_for_parent(scope)) == 5
    assert not tool.model.seen_messages


async def test_designer_resumes_the_same_task_when_stopped_during_repair(parent):
    import asyncio

    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from agent_service.tools.subagent import subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
    )

    _, storage, scope, question = parent
    started = asyncio.Event()

    class StopOnRepair(ScriptedModel):
        async def __call__(self, *args, **kwargs):
            if self.seen_messages:
                started.set()
                await asyncio.Future()
            return await super().__call__(*args, **kwargs)

    tool, state = designer(parent, [])
    tool.model = StopOnRepair([_text_response("invalid")])
    async with asyncio.timeout(5):
        task = asyncio.create_task(
            tool.call(task="年度数据", input=ui_data(), _agent_state=state)
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    restarted = SubagentStore(storage)
    await restarted.start()
    turn_id, child = await restarted.continuation(scope, question.id)
    assert child.status == "interrupted"
    model = ScriptedModel([_text_response("invalid again"), _text_response("done")])
    with subagent_turn(
        scope[0],
        scope[2],
        [],
        store=restarted,
        agent_id=scope[1],
        turn_id=turn_id,
        resume=child,
        continuing=True,
    ):
        agent = PaperAgent(
            name="Reader",
            system_prompt="Read",
            model=model,
            toolkit=Toolkit(tools=await build_agent_tools(*scope)),
        )
        agent.state.session_id = scope[2]
        agent.state.context.append(question)
        await agent.reply(None)
    (saved,) = await restarted.list_for_parent(scope)
    assert saved["id"] == child.id and saved["status"] == "completed"
    assert len(model.seen_messages) == 2
    assert "年度数据" in str(model.seen_messages[0])
    assert "已改用原始数据表" in str(model.seen_messages[1])
    assert "ComparisonTable" not in str(model.seen_messages[1])
    assert "ComparisonTable" in str(saved["messages"][-1])


async def test_designer_rejects_wrong_turn_scope_when_the_session_id_is_reused(parent):
    from agent_service.tools.subagent import subagent_turn

    store, _, scope, question = parent
    tool, state = designer(parent, [])
    with subagent_turn(
        str(uuid4()), scope[2], [], store=store, agent_id=scope[1], turn_id=question.id
    ):
        result = await tool.call(task="图表", input=ui_data(), _agent_state=state)
    assert result.state == "error"
    assert not tool.model.seen_messages


async def test_designer_falls_back_when_both_replies_are_empty(parent):
    from tests.agent_service.test_harness_middleware import _text_response

    tool, state = designer(parent, [_text_response(" "), _text_response(" ")])
    result = await tool.call(task="图表", input=ui_data(), _agent_state=state)
    assert result.metadata["ui"]["spec"]["root"] == "table"


async def test_scheduled_render_resumes_when_the_inbox_has_no_user_message(
    parent,
):
    from agentscope.app.storage import ScheduleOrigin
    from agentscope.message import HintBlock

    from tests.agent_service.test_harness_middleware import _text_response

    store, storage, (user, agent, _), _ = parent
    run = await storage.upsert_session(
        user,
        agent,
        SessionConfig(workspace_id=""),
        origin=ScheduleOrigin(schedule_id=uuid4().hex),
    )
    scope = (user, agent, run.id)
    hint = AssistantMsg(
        "Reader",
        [HintBlock(hint="<scheduled-task>图表</scheduled-task>", source="schedule")],
        finished_reason=ReplyFinishedReason.INTERRUPTED,
    )
    await storage.upsert_message(user, run.id, hint)
    tool, state = designer(
        (store, storage, scope, hint),
        [
            _text_response(
                '{"root":"v","elements":{"v":{"type":"BarChart","props":{"x":"year","y":"score"}}}}'
            )
        ],
    )
    result = await tool.call(task="年度数据", input=ui_data(), _agent_state=state)
    assert "ui" in result.metadata
    turn_id, undelivered = await store.continuation(scope, hint.id)
    assert turn_id == run.id and undelivered.preset == "ui_designer"


@pytest.mark.parametrize("missing_braces", [False, True])
async def test_chart_replays_correct_rows_when_citations_are_inside_values(
    parent, missing_braces
):
    import json

    from agentscope.event import ReplyStartEvent
    from agentscope.message import ToolResultBlock
    from agentscope.model import ChatResponse
    from agentscope.tool import Toolkit

    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
        _tool_call_response,
    )

    store, _, scope, question = parent
    cid = "cit_123456789abc"
    evidence = ToolResultBlock(
        name="search_papers",
        id="lookup",
        state="success",
        output=json.dumps({"evidence": [{"citation_id": cid}]}),
    )
    expected = ui_data()
    expected["rows"][1]["citations"] = {"score": cid}
    expected["rows"].append({"values": {"year": 2027, "score": None}, "citations": {}})
    raw = json.dumps({"task": "年度数据", "input": expected})
    raw = raw.replace('}, "citations":', ', "citations":')
    if not missing_braces:
        raw = raw.replace('"}}, {"values"', '"}}}, {"values"').replace("{}}]", "{}}}]")
    call = _tool_call_response("table", "render_ui", {})
    call.content[0].input = raw

    class StreamingModel(ScriptedModel):
        async def __call__(self, *args, **kwargs):
            response = await super().__call__(*args, **kwargs)
            if not missing_braces or response is not call:
                return response

            async def stream():
                for part in (raw[:17], raw[17:81], raw[81:]):
                    delta = call.content[0].model_copy(update={"input": part})
                    yield ChatResponse(content=[delta], is_last=False)
                yield call

            return stream()

    model = StreamingModel(
        [
            call,
            _text_response(
                '{"root":"v","elements":{"v":{"type":"ComparisonTable",'
                '"props":{"columns":["year","score"]}}}}'
            ),
            _text_response("done"),
        ]
    )
    tools = await build_agent_tools(*scope, store=store)
    agent = PaperAgent(
        name="Reader", system_prompt="Read", model=model, toolkit=Toolkit(tools=tools)
    )
    agent.state.session_id = scope[2]
    agent.state.context.append(AssistantMsg("Reader", [evidence]))
    async for event in agent.reply_stream(question):
        if isinstance(event, ReplyStartEvent):
            reply = AssistantMsg(name=event.name, id=event.reply_id, content=[])
        else:
            reply.append_event(event)
    result = next(b for b in reply.content if b.type == "tool_result")
    assert result.state == "success" and "ui" in result.metadata
    saved = next(b for b in reply.content if b.type == "tool_call")
    assert json.loads(saved.input)["input"] == expected
    (child,) = await store.list_for_parent(scope)
    assert child["status"] == "completed"


@pytest.mark.parametrize("conflict", ["unregistered", "duplicate", "misplaced"])
async def test_chart_rejects_ambiguous_or_unverified_citations_when_repairing(
    parent, conflict
):
    import json

    from agent_service.tools.ui_layout import normalize_chart_input

    tool, state = designer(parent, [])
    data = ui_data()
    row = data["rows"][0]
    row["values"]["citations"] = {"score": "cit_0123456789ab"}
    if conflict == "duplicate":
        row["citations"] = {}
    if conflict == "misplaced":
        row["values"]["citations"] = {"unknown": "cit_0123456789ab"}
    raw = json.dumps({"task": "比较", "input": data})
    args = json.loads(normalize_chart_input(raw))
    result = await tool.call(**args, _agent_state=state)
    assert result.state == "error"
    assert not tool.model.seen_messages


@pytest.mark.parametrize(
    ("kind", "props"),
    [
        ("LineChart", {"x": "step", "y": ["base", "ours"]}),
        ("BarChart", {"x": "step", "y": ["base", "ours"]}),
        ("ScatterChart", {"x": "step", "y": "ours", "label": "method"}),
        ("Heatmap", {"x": "step", "y": "method", "value": "ours"}),
    ],
)
async def test_designer_preserves_column_bindings_when_rendering_experiments(
    parent, kind, props
):
    import json

    from tests.agent_service.test_harness_middleware import _text_response

    spec = {"root": "a", "elements": {"a": {"type": kind, "props": props}}}
    tool, state = designer(parent, [_text_response(json.dumps(spec))])
    result = await tool.call(
        task="实验结果",
        input={
            "columns": [
                {"key": "step", "label": "步数"},
                {"key": "base", "label": "基线", "unit": "%"},
                {"key": "ours", "label": "改进", "unit": "%"},
                {"key": "method", "label": "方法"},
            ],
            "rows": [
                {"values": {"step": 1, "base": 0, "ours": -2, "method": "A"}},
                {"values": {"step": 4, "base": None, "ours": 7, "method": "B"}},
            ],
        },
        _agent_state=state,
    )
    assert result.metadata["ui"]["spec"] == spec


@pytest.mark.parametrize(
    ("kind", "props", "error"),
    [
        ("LineChart", {"x": "label", "y": ["score", "year"]}, "mixed_units"),
        ("ScatterChart", {"x": "label", "y": "score"}, "numeric_x"),
        ("Heatmap", {"x": "label", "y": "year", "value": "score"}, "duplicate_cell"),
    ],
)
def test_layout_rejects_misleading_charts_when_bindings_are_valid_keys(
    kind, props, error
):
    import json

    from agent_service.tools.ui_layout import DisplayData, parse_view

    raw = ui_data()
    raw["columns"].append({"key": "label", "label": "方法"})
    for row in raw["rows"]:
        row["values"].update(label="A", year=2026)
    spec = {"root": "a", "elements": {"a": {"type": kind, "props": props}}}
    with pytest.raises(ValueError, match=error):
        parse_view(json.dumps(spec), DisplayData.model_validate(raw))


def test_tool_explains_per_chart_presets_when_delegating_layout():
    from agent_service.tools.render_ui import DESIGNER, RenderUITool

    tool = RenderUITool("user", "agent", "session")
    for instructions in (tool.description, DESIGNER.prompt):
        assert all(
            word in instructions for word in ("aspectRatio", "1/1", "4/3", "16/9")
        )
    assert "task" in tool.description and "props.aspectRatio" in tool.description


@pytest.mark.parametrize(
    ("kind", "ratio"),
    [
        ("LineChart", "4/3"),
        ("BarChart", "1/1"),
        ("ScatterChart", "16/9"),
        ("Heatmap", "4/3"),
    ],
)
def test_layout_preserves_explicit_ratio_when_chart_uses_a_preset(kind, ratio):
    import json

    from agent_service.tools.ui_layout import DisplayData, parse_view

    props = {"x": "year", "y": "score", "aspectRatio": ratio}
    raw = ui_data()
    if kind == "Heatmap":
        props["value"] = "hits"
        raw["columns"].append({"key": "hits", "label": "次数"})
        for row in raw["rows"]:
            row["values"]["hits"] = 1
    spec = {"root": "a", "elements": {"a": {"type": kind, "props": props}}}
    assert parse_view(json.dumps(spec), DisplayData.model_validate(raw)) == spec
    props["aspectRatio"] = "100/1"
    with pytest.raises(ValueError):
        parse_view(json.dumps(spec), DisplayData.model_validate(raw))


async def open_stream(storage, scope, child_id):
    from agent_service.chat_entry import stream_subagent

    user, agent, session = scope
    response = await stream_subagent(session, child_id, agent, user, storage)
    assert response.media_type == "text/event-stream"
    return response.body_iterator


async def next_frame(stream):
    import asyncio
    import json

    return json.loads((await asyncio.wait_for(anext(stream), 2)).removeprefix("data: "))


async def test_child_stream_is_private_when_user_agent_or_parent_differs(parent):
    from fastapi import HTTPException

    store, storage, scope, question = parent
    child = ChildSession(question.id, "literature_research", "review")
    await store.save(scope, child)
    user, agent, session = scope
    other = await storage.upsert_session(user, agent, SessionConfig(workspace_id=""))
    for wrong in [
        (str(uuid4()), agent, session),
        (user, "other", session),
        (user, agent, other.id),
    ]:
        with pytest.raises(HTTPException) as error:
            await open_stream(storage, wrong, child.id)
        assert error.value.status_code == 404


async def test_child_stream_replays_only_public_history_when_it_finished_before_open(
    parent,
):
    store, storage, scope, question = parent
    child = ChildSession(question.id, "literature_research", "review")
    saved_search(child)
    child.finish("interrupted")
    await store.save(scope, child)
    stream = await open_stream(storage, scope, child.id)
    frame = await next_frame(stream)
    assert frame["value"] == child.public()
    assert "secret" not in str(frame)
    with pytest.raises(StopAsyncIteration):
        await next_frame(stream)


async def test_child_stream_sends_text_only_to_child_when_parent_is_waiting(
    parent, monkeypatch
):
    import asyncio

    from agentscope.app.message_bus import InMemoryMessageBus, MessageBusKeys

    from agent_service.tools.presets import PRESETS, Preset
    from agent_service.tools.subagent import CallSubagentTool, subagent_turn
    from tests.agent_service.test_harness_middleware import (
        ScriptedModel,
        _text_response,
    )

    _, storage, scope, question = parent
    user, agent, session = scope
    bus = InMemoryMessageBus()
    store = SubagentStore(storage, bus)
    started, release = asyncio.Event(), asyncio.Event()
    notices = bus.subscribe(
        MessageBusKeys.session_events(session), on_ready=started.set
    )
    first = asyncio.create_task(anext(notices))

    class WaitingModel(ScriptedModel):
        async def __call__(self, *args, **kwargs):
            await release.wait()
            return await super().__call__(*args, **kwargs)

    monkeypatch.setitem(
        PRESETS, "editor", Preset("Editor", "Edit", "Revise", lambda *_: [])
    )
    tool = CallSubagentTool(user, session)
    tool.model = WaitingModel([_text_response("Edited paragraph")])
    async with asyncio.timeout(5):
        await started.wait()
        with subagent_turn(
            user, session, ["editor"], store=store, agent_id=agent, turn_id=question.id
        ):
            run = asyncio.create_task(tool(preset="editor", task="Check"))
            notice = await first
            assert notice["name"] == "subagents_changed" and notice["value"] == {}
            (saved,) = await store.list_for_parent(scope)
            stream = await open_stream(storage, scope, saved["id"])
            assert (await next_frame(stream))["value"]["status"] == "running"
            await stream.aclose()
            assert not run.done()
            stream = await open_stream(storage, scope, saved["id"])
            await next_frame(stream)
            release.set()
            events = [await next_frame(stream)]
            while events[-1].get("value", {}).get("status") != "completed":
                events.append(await next_frame(stream))
            assert (
                "".join(e["delta"] for e in events if e["type"] == "TEXT_BLOCK_DELTA")
                == "Edited paragraph"
            )
            assert events[-1]["value"] == (await store.list_for_parent(scope))[0]
            with pytest.raises(StopAsyncIteration):
                await next_frame(stream)
            notice = await anext(notices)
            assert notice["name"] == "subagents_changed" and notice["value"] == {}
            await notices.aclose()
            assert (await run).content[0].text == "Edited paragraph"


async def test_child_stream_withholds_drafts_when_designer_is_repairing(parent):
    store, storage, scope, question = parent
    child = ChildSession(question.id, "ui_designer", "Chart")
    child.messages.append(AssistantMsg("UIDesigner", "invalid draft"))
    await store.save(scope, child)
    stream = await open_stream(storage, scope, child.id)
    assert "invalid draft" not in str(await next_frame(stream))
    child.finish("failed")
    await store.save(scope, child)
    assert "invalid draft" not in str(await next_frame(stream))
    await stream.aclose()


async def test_stream_does_not_report_success_when_final_checkpoint_is_lost(parent):
    store, storage, scope, question = parent
    child = ChildSession(question.id, "literature_research", "review")
    await store.save(scope, child)
    stream = await open_stream(storage, scope, child.id)
    await next_frame(stream)
    await storage.delete_session(*scope)
    child.finish("completed")
    with pytest.raises(LookupError):
        await store.save(scope, child)
    with pytest.raises(StopAsyncIteration):
        await next_frame(stream)


async def test_child_history_keeps_prior_tool_steps_when_a_preset_is_retired(parent):
    store, _, scope, question = parent
    child = ChildSession(question.id, "retired", "review")
    child.messages.extend(
        [AssistantMsg("Editor", "step one"), AssistantMsg("Editor", "step two")]
    )
    child.finish("completed")
    await store.save(scope, child)
    (saved,) = await store.list_for_parent(scope)
    assert len(saved["messages"]) == 3
