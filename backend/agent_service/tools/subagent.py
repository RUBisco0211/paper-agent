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
    TextBlockEndEvent,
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
_grant: ContextVar[Grant | None] = ContextVar("child_grant", default=None)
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
        if allowed
        else None
    )
    continuing_token = continuing_turn.set(continuing)
    token = _grant.set(grant)
    try:
        yield
    finally:
        _grant.reset(token)
        continuing_turn.reset(continuing_token)


class SubagentMiddleware(MiddlewareBase):
    async def on_model_call(self, agent, input_kwargs, next_handler):
        grant = _grant.get()
        if grant and grant.resume and not grant.dispatched and not grant.used:
            grant.dispatched = True
            child = grant.resume
            return ChatResponse(
                content=[
                    ToolCallBlock(
                        id=uuid4().hex,
                        name="call_subagent",
                        input=json.dumps(
                            {"preset": child.preset, "task": child.task},
                            ensure_ascii=False,
                        ),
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


def _answer(msg):
    # Exclude progress text preceding tool calls.
    parts = []
    for block in msg.content:
        if block.type in ("tool_result", "tool_call"):
            parts.clear()
        elif block.type == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()


async def _run(child: ChildSession, preset: Preset, model, user, parent, save):
    tools = preset.tools(user, parent, child.messages)
    if any(not t.is_read_only or t.name == "call_subagent" for t in tools):
        raise ValueError("invalid_child_capabilities")
    history, pending = _history(child.messages, {t.name for t in tools})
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
    reply = None
    async for event in agent.reply_stream(None):
        if isinstance(event, ReplyStartEvent):
            reply = AssistantMsg(name=event.name, id=event.reply_id, content=[])
            child.messages.append(reply)
        elif reply is not None:
            # Persist the visible conversation, never private reasoning or system hints.
            if event.type.startswith(("THINKING", "HINT")):
                continue
            reply.append_event(event)
            if isinstance(
                event, (ToolCallEndEvent, ToolResultEndEvent, TextBlockEndEvent)
            ):
                await save()
    if (
        not reply
        or reply.finished_reason != ReplyFinishedReason.COMPLETED
        or not _answer(reply)
    ):
        raise ValueError("missing_final_answer")
    if preset.complete and not preset.complete(child.messages):
        raise ValueError("incomplete_task")
    return _answer(reply)


class CallSubagentTool(PaperReadTool):
    def __init__(self, user_id: str, session_id: str):
        self.user_id = user_id
        self.session_id = session_id
        self.model = None

        async def call_subagent(
            preset: str, task: str, _agent_state: AgentState | None = None
        ) -> ToolChunk:
            """Delegate to an enabled preset and wait for its final answer."""
            grant = _grant.get()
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
            if call_id := _call_id.get():
                child.calls.append(call_id)

            async def save():
                if grant.store is not None:
                    await grant.store.save((user_id, grant.agent_id, session_id), child)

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

            if child.status == "completed":
                await save()
                return ToolChunk(content=[TextBlock(text=_answer(child.messages[-1]))])
            child.status = "running"
            try:
                await save()
                spec = PRESETS[preset]
                async with asyncio.timeout(spec.timeout):
                    answer = await _run(
                        child, spec, self.model, user_id, session_id, save
                    )
            except asyncio.CancelledError:
                await asyncio.shield(save_failure("interrupted"))
                raise
            except TimeoutError:
                response = tool_error_chunk(
                    self.name, "agent_timeout", "子任务超时，请缩小任务范围后重试"
                )
            except Exception:
                # Provider errors can include the request and credentials.
                response = tool_error_chunk(
                    self.name, "agent_unavailable", "子任务未完成，请重试"
                )
            else:
                child.finish("completed")
                await asyncio.shield(save())
                return ToolChunk(content=[TextBlock(text=answer)])
            await asyncio.shield(save_failure("failed"))
            return response

        super().__init__(
            call_subagent,
            is_read_only=True,
            is_concurrency_safe=False,
            is_state_injected=True,
        )

    @property
    def available(self):
        grant = _grant.get()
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
