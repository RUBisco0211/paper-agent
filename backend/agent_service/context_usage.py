"""Estimate per-category context window usage for an AgentScope session."""

import json
from typing import Annotated, Literal

import structlog
from agentscope.app._service import ResourceAccessService, get_model
from agentscope.app.deps import (
    get_current_user_id,
    get_resource_access_service,
    get_storage,
)
from agentscope.app.storage import StorageBase
from agentscope.message import (
    DataBlock,
    Msg,
    SystemMsg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)
from agentscope.state import AgentState
from agentscope.tool import Toolkit
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from .compaction import build_paper_context_config
from .paper_agent import READING_GUIDANCE, PaperAgent
from .tools import build_agent_tools

router = APIRouter(prefix="/sessions", tags=["sessions"])
logger = structlog.get_logger(__name__)

UserId = Annotated[str, Depends(get_current_user_id)]
StorageDep = Annotated[StorageBase, Depends(get_storage)]
AccessDep = Annotated[ResourceAccessService, Depends(get_resource_access_service)]

SegmentKey = Literal[
    "system_prompt",
    "tools",
    "summary",
    "messages",
    "tool_results",
]

_CACHED_TOOL_SCHEMAS: list[dict] | None = None


class ContextUsageSegment(BaseModel):
    key: SegmentKey
    tokens: int


class ContextUsageResponse(BaseModel):
    context_size: int
    trigger_tokens: int
    used_tokens: int
    ratio: float
    segments: list[ContextUsageSegment]


async def _project_tool_schemas() -> list[dict]:
    """Build the fixed PaperAgent tool schema list once for token estimation."""
    global _CACHED_TOOL_SCHEMAS
    if _CACHED_TOOL_SCHEMAS is not None:
        return _CACHED_TOOL_SCHEMAS
    placeholder = "00000000-0000-0000-0000-000000000000"
    tools = await build_agent_tools(placeholder, "schema", placeholder)
    agent = PaperAgent(
        name="SchemaCounter",
        system_prompt="",
        model=object(),
        toolkit=Toolkit(tools=list(tools)),
    )
    _CACHED_TOOL_SCHEMAS = await agent.toolkit.get_tool_schemas()
    return _CACHED_TOOL_SCHEMAS


def _fallback_tokens(messages: list[Msg], tools: list[dict] | None = None) -> int:
    """Deterministic char-based fallback when no live model counter is available."""
    chars = 0
    image_tokens = 0
    for msg in messages:
        for block in msg.content:
            if isinstance(block, TextBlock):
                chars += len(block.text)
            elif isinstance(block, ToolCallBlock):
                chars += len(block.name) + len(str(block.input))
            elif isinstance(block, ToolResultBlock):
                chars += len(block.name) + len(str(block.output))
            elif isinstance(block, DataBlock):
                image_tokens += 800
            else:
                extra = getattr(block, "text", "") or getattr(block, "thinking", "")
                chars += len(str(extra))
    if tools:
        chars += len(json.dumps(tools, ensure_ascii=False))
    if chars == 0 and image_tokens == 0:
        return 0
    return image_tokens + (max(1, chars // 4) if chars > 0 else 0)


async def _count_tokens(
    model: object | None,
    messages: list[Msg],
    tools: list[dict] | None = None,
) -> int:
    if not messages and not tools:
        return 0
    counter = getattr(model, "count_tokens", None)
    if callable(counter):
        try:
            count = await counter(messages=messages, tools=tools)
            if isinstance(count, (int, float)) and count >= 0:
                return int(count)
        except Exception as exc:
            logger.warning(
                "agent_service.context_usage.counter_failed",
                error_type=type(exc).__name__,
            )
    return _fallback_tokens(messages, tools)


def _split_context_messages(
    context: list[Msg],
) -> tuple[list[Msg], list[Msg]]:
    """Separate prose/thinking blocks from tool calls, results, and images."""
    prose_msgs: list[Msg] = []
    tool_msgs: list[Msg] = []
    for msg in context:
        prose_blocks = []
        tool_blocks = []
        for block in msg.content:
            if isinstance(block, (ToolCallBlock, ToolResultBlock, DataBlock)):
                tool_blocks.append(block)
            else:
                prose_blocks.append(block)
        if prose_blocks:
            prose_msgs.append(msg.model_copy(update={"content": prose_blocks}))
        if tool_blocks:
            tool_msgs.append(msg.model_copy(update={"content": tool_blocks}))
    return prose_msgs, tool_msgs


async def compute_context_usage(
    *,
    system_prompt: str,
    state: AgentState,
    model: object | None,
) -> ContextUsageResponse:
    size = getattr(model, "context_size", None)
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        size = 128_000
    config = build_paper_context_config(model)
    trigger_tokens = int(size * config.trigger_ratio)

    full_prompt = (system_prompt or "") + (READING_GUIDANCE if system_prompt else "")
    prompt_msgs = [SystemMsg(name="system", content=full_prompt)] if full_prompt else []
    tool_schemas = await _project_tool_schemas()

    summary_msgs: list[Msg] = []
    if (isinstance(state.summary, str) and state.summary.strip()) or (
        isinstance(state.summary, list) and state.summary
    ):
        summary_msgs = [UserMsg(name="summary", content=state.summary)]

    prose_msgs, tool_msgs = _split_context_messages(list(state.context or []))

    system_tokens = await _count_tokens(model, prompt_msgs)
    tools_tokens = await _count_tokens(model, [], tools=tool_schemas)
    summary_tokens = await _count_tokens(model, summary_msgs)
    messages_tokens = await _count_tokens(model, prose_msgs)
    tool_results_tokens = await _count_tokens(model, tool_msgs)

    segments = [
        ContextUsageSegment(key="system_prompt", tokens=system_tokens),
        ContextUsageSegment(key="tools", tokens=tools_tokens),
        ContextUsageSegment(key="summary", tokens=summary_tokens),
        ContextUsageSegment(key="messages", tokens=messages_tokens),
        ContextUsageSegment(key="tool_results", tokens=tool_results_tokens),
    ]
    used_tokens = sum(segment.tokens for segment in segments)
    ratio = round(min(1.0, used_tokens / size), 4) if size > 0 else 0.0
    return ContextUsageResponse(
        context_size=size,
        trigger_tokens=trigger_tokens,
        used_tokens=used_tokens,
        ratio=ratio,
        segments=segments,
    )


@router.get("/{session_id}/context-usage", response_model=ContextUsageResponse)
async def get_context_usage(
    session_id: str,
    user_id: UserId,
    storage: StorageDep,
    access: AccessDep,
    agent_id: Annotated[str, Query(min_length=1)],
) -> ContextUsageResponse:
    session = await storage.get_session(user_id, agent_id, session_id)
    if (
        session is None
        or session.user_id != user_id
        or session.agent_id != agent_id
    ):
        raise HTTPException(status_code=404, detail="session_not_found")

    agent = await storage.get_agent(user_id, agent_id)
    system_prompt = agent.data.system_prompt if agent is not None else ""

    model = None
    model_config = session.config.chat_model_config
    if model_config is not None:
        try:
            model = await get_model(user_id, model_config, access)
        except Exception as exc:
            logger.warning(
                "agent_service.context_usage.model_unavailable",
                error_type=type(exc).__name__,
            )
            model = None

    return await compute_context_usage(
        system_prompt=system_prompt,
        state=session.state,
        model=model,
    )
