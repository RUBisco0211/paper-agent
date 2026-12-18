"""Blocking, parent-controlled delegation to a turn-authorized preset."""

import asyncio
import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from agentscope.agent import Agent, ReActConfig
from agentscope.event import (
    ReplyStartEvent,
    TextBlockDeltaEvent,
    TextBlockEndEvent,
    TextBlockStartEvent,
    ToolCallEndEvent,
    ToolResultEndEvent,
)
from agentscope.message import (
    AssistantMsg,
    Msg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
)
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatResponse
from agentscope.state import AgentState
from agentscope.tool import ToolChunk, Toolkit
from agentscope.types import ReplyFinishedReason

from ..subagents import ChildSession, SubagentStore
from .base import PaperReadTool
from .presets import PRESETS, Preset
from .request import tool_error_chunk

logger = logging.getLogger(__name__)


@dataclass
class Grant:
    user_id: str
    session_id: str
    agent_id: str
    turn_id: str
    store: SubagentStore | None
    resume: ChildSession | None
    presets: tuple[str, ...]
    used: set[str] = field(default_factory=set)
    dispatched: bool = False


continuing_turn = ContextVar("continuing_turn", default=False)
current_grant: ContextVar[Grant | None] = ContextVar("child_grant", default=None)
_call_id = ContextVar("child_call_id", default="")


@contextmanager
def subagent_turn(
    user_id,
    session_id,
    presets,
    *,
    store=None,
    agent_id="",
    turn_id="",
    resume=None,
    continuing=False,
):
    allowed = (resume.preset,) if resume else tuple(presets)
    grant = (
        Grant(user_id, session_id, agent_id, turn_id, store, resume, allowed)
        if allowed or store is not None
        else None
    )
    continuing_token = continuing_turn.set(continuing)
    token = current_grant.set(grant)
    try:
        yield
    finally:
        current_grant.reset(token)
        continuing_turn.reset(continuing_token)


class SubagentMiddleware(MiddlewareBase):
    def __init__(self, resume_handlers=None):
        self.resume_handlers = resume_handlers or {}

    async def on_model_call(self, agent, input_kwargs, next_handler):
        grant = current_grant.get()
        if grant and grant.resume and not grant.dispatched and not grant.used:
            grant.dispatched = True
            child = grant.resume
            if restore := self.resume_handlers.get(child.preset):
                name, arguments = restore(child)
            else:
                name = "call_subagent"
                arguments = {"preset": child.preset, "task": child.task}
            return ChatResponse(
                content=[
                    ToolCallBlock(
                        id=uuid4().hex,
                        name=name,
                        input=json.dumps(arguments, ensure_ascii=False),
                    )
                ],
                is_last=True,
            )
        return await next_handler(**input_kwargs)

    async def on_acting(self, agent, input_kwargs, next_handler):
        token = _call_id.set(input_kwargs["tool_call"].id)
        try:
            async for item in next_handler(**input_kwargs):
                yield item
        finally:
            _call_id.reset(token)


def _model_blocks(blocks):
    # Replay UI metadata never enters the model context or compaction.
    return [
        b.model_copy(update={"metadata": {}}) if isinstance(b, ToolResultBlock) else b
        for b in blocks
    ]


class _ChildAgent(Agent):
    def _save_to_context(self, blocks, usage=None):
        super()._save_to_context(_model_blocks(blocks), usage)


class _ResumeReads(MiddlewareBase):
    """Only retry unfinished, still-authorized reads on explicit continuation."""

    def __init__(self, calls):
        self.calls = calls

    async def on_model_call(self, agent, input_kwargs, next_handler):
        if self.calls:
            calls, self.calls = self.calls, []
            return ChatResponse(content=calls, is_last=True)
        return await next_handler(**input_kwargs)


def _history(messages: list[Msg], allowed: set[str]):
    history = []
    pending = []
    for msg in messages:
        finished = {
            b.id
            for b in msg.content
            if b.type == "tool_result" and b.state not in ("running", "interrupted")
        }
        blocks = []
        for b in msg.content:
            if isinstance(b, ToolCallBlock) and b.id not in finished:
                if msg is messages[-1] and b.name in allowed and b.finished_at:
                    pending.append(
                        ToolCallBlock(id=uuid4().hex, name=b.name, input=b.input)
                    )
                continue
            if isinstance(b, ToolResultBlock) and b.id not in finished:
                continue
            blocks.append(b)
        if blocks:
            history.append(msg.model_copy(update={"content": _model_blocks(blocks)}))
    return history, pending


def final_answer(msg):
    # Exclude progress text preceding tool calls.
    parts = []
    for block in msg.content:
        if block.type in ("tool_result", "tool_call"):
            parts.clear()
        elif block.type == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()


async def run_child(child: ChildSession, preset: Preset, model, user, parent, save):
    tools = preset.tools(user, parent, child.messages)
    if any(
        not t.is_read_only or t.name in ("call_subagent", "render_ui") for t in tools
    ):
        raise ValueError("invalid_child_capabilities")
    history, pending = _history(child.messages, {t.name for t in tools})
    if not tools:
        # Tool-free delegates can restart from the last completed exchange.
        history = [
            m
            for m in history
            if m.role == "user" or m.finished_reason == ReplyFinishedReason.COMPLETED
        ]
    agent = _ChildAgent(
        name=preset.name,
        model=model,
        system_prompt=preset.prompt,
        toolkit=Toolkit(tools=tools),
        middlewares=[_ResumeReads(pending)],
        react_config=ReActConfig(
            max_iters=preset.max_iters, interruption_raise_cancelled_error=True
        ),
    )
    agent.state.session_id = child.id
    agent.state.context.extend(history)
    stream_visible = child.preset in PRESETS
    reply = None
    async for event in agent.reply_stream(None):
        if isinstance(event, ReplyStartEvent):
            reply = AssistantMsg(name=event.name, id=event.reply_id, content=[])
            child.messages.append(reply)
            if stream_visible:
                child.publish()
        elif reply is not None:
            # Persist the visible conversation, never private reasoning or system hints.
            if event.type.startswith(("THINKING", "HINT")):
                continue
            reply.append_event(event)
            if stream_visible:
                if isinstance(
                    event, (TextBlockStartEvent, TextBlockDeltaEvent, TextBlockEndEvent)
                ):
                    child.publish(event)
                elif isinstance(event, (ToolCallEndEvent, ToolResultEndEvent)):
                    # Tool blocks must use the same public projection as history.
                    child.publish()
            if isinstance(
                event, (ToolCallEndEvent, ToolResultEndEvent, TextBlockEndEvent)
            ):
                await save()
    if not reply or reply.finished_reason != ReplyFinishedReason.COMPLETED:
        raise ValueError("missing_final_answer")
    if preset.complete and not preset.complete(child.messages):
        raise ValueError("incomplete_task")
    return final_answer(reply)


async def execute_child(name, grant: Grant, child: ChildSession, timeout, execute):
    """One checkpoint and cancellation lifecycle for all blocking delegates."""
    if call_id := _call_id.get():
        child.calls.append(call_id)

    async def save():
        if grant.store is not None:
            await grant.store.save(
                (grant.user_id, grant.agent_id, grant.session_id), child
            )

    async def save_failure(status: str):
        child.finish(status)
        try:
            await save()
        except Exception as exc:
            # Preserve the outcome. DB errors may contain message payloads.
            logger.warning(
                "subagent_checkpoint_failed status=%s error_type=%s",
                status,
                type(exc).__name__,
            )

    try:
        if child.status != "completed":
            child.status = "running"
        await save()
        async with asyncio.timeout(timeout):
            result = await execute(save)
        child.finish("completed")
        await save()
        return result
    except asyncio.CancelledError:
        status = "completed" if child.status == "completed" else "interrupted"
        await asyncio.shield(save_failure(status))
        raise
    except TimeoutError:
        response = tool_error_chunk(
            name, "agent_timeout", "子任务超时，请缩小任务范围后重试"
        )
    except Exception:
        # Provider errors can include the request and credentials.
        response = tool_error_chunk(name, "agent_unavailable", "子任务未完成，请重试")
    await asyncio.shield(save_failure("failed"))
    return response


class CallSubagentTool(PaperReadTool):
    def __init__(self, user_id: str, session_id: str):
        self.user_id = user_id
        self.session_id = session_id
        self.model = None

        async def call_subagent(
            preset: str, task: str, _agent_state: AgentState | None = None
        ) -> ToolChunk:
            """Delegate to an enabled preset and wait for its final answer."""
            grant = current_grant.get()
            if (
                not grant
                or preset not in self.available
                or self.model is None
                or not task.strip()
                or (_agent_state is not None and _agent_state.session_id != session_id)
            ):
                return tool_error_chunk(
                    "call_subagent", "subagent_disabled", "本轮无法使用该子任务"
                )
            grant.used.add(preset)
            child = grant.resume or ChildSession(grant.turn_id, preset, task[:4000])
            spec = PRESETS[preset]

            async def execute(save):
                if child.status == "completed":
                    answer = final_answer(child.messages[-1])
                else:
                    answer = await run_child(
                        child, spec, self.model, user_id, session_id, save
                    )
                if not answer:
                    raise ValueError("missing_final_answer")
                return ToolChunk(content=[TextBlock(text=answer)])

            return await execute_child(self.name, grant, child, spec.timeout, execute)

        super().__init__(
            call_subagent,
            is_read_only=True,
            is_concurrency_safe=False,
            is_state_injected=True,
        )

    @property
    def available(self):
        grant = current_grant.get()
        if not grant or (grant.user_id, grant.session_id) != (
            self.user_id,
            self.session_id,
        ):
            return {}
        return {
            key: PRESETS[key].description
            for key in grant.presets
            if key in PRESETS and key not in grant.used
        }

    @property
    def enabled(self):
        return bool(self.available)
