"""Runtime guardrails and structured reply metrics for PaperAgent."""

import asyncio
import json
import re
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic

import structlog
from agentscope.event import ModelCallEndEvent, ReplyEndEvent, ReplyStartEvent
from agentscope.message import (
    HintBlock,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
)
from agentscope.middleware import MiddlewareBase
from agentscope.tool import ToolResponse

logger = structlog.get_logger(__name__)

BUDGET_HINT_SOURCE = '{"label": "System", "sublabel": "Iteration Budget"}'
REPEAT_HINT_SOURCE = '{"label": "System", "sublabel": "Repeated Tool Call"}'
_SAFE_ERROR_CODE = re.compile(r"^[a-z0-9_.-]{1,64}$")


@dataclass
class _ReplyMetrics:
    reply_id: str | None = None
    tool_calls: int = 0
    tool_counts: Counter[str] = field(default_factory=Counter)
    tool_errors: int = 0
    tool_error_codes: Counter[str] = field(default_factory=Counter)
    guardrail_hints: list[str] = field(default_factory=list)
    finished_reason: str = "awaiting_input"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_input_tokens: int = 0


_CURRENT_METRICS: ContextVar[_ReplyMetrics | None] = ContextVar(
    "paper_agent_reply_metrics", default=None
)


def _normalize_args(raw: str | None) -> str:
    text = raw or ""
    try:
        return json.dumps(json.loads(text), sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return text.strip()


def _parse_error_payload(output: object) -> tuple[bool, str | None]:
    """Detect structured tool error payloads without logging raw messages."""
    texts: list[str] = []
    if isinstance(output, str):
        texts.append(output)
    elif isinstance(output, list):
        for block in output:
            if isinstance(block, TextBlock) and isinstance(block.text, str):
                texts.append(block.text)
    for text in texts:
        stripped = text.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("status") == "error":
            code = parsed.get("code")
            safe_code = (
                code
                if isinstance(code, str) and _SAFE_ERROR_CODE.fullmatch(code)
                else None
            )
            return True, safe_code
    return False, None


def _current_reply_msg(agent) -> object | None:
    context = getattr(getattr(agent, "state", None), "context", None) or []
    if not context:
        return None
    last_msg = context[-1]
    if (
        getattr(last_msg, "role", None) == "assistant"
        and getattr(last_msg, "name", None) == agent.name
        and getattr(last_msg, "id", None) == getattr(agent.state, "reply_id", None)
    ):
        return last_msg
    return None


def _budget_warning_threshold(max_iters: int) -> int:
    return max(2, min(4, max_iters // 5))


def _maybe_build_budget_hint(agent, last_msg) -> HintBlock | None:
    max_iters = getattr(getattr(agent, "react_config", None), "max_iters", 0)
    cur_iter = getattr(getattr(agent, "state", None), "cur_iter", 0)
    if not isinstance(max_iters, int) or max_iters < 3:
        return None
    remaining = max_iters - cur_iter
    if not (1 <= remaining <= _budget_warning_threshold(max_iters)):
        return None
    if last_msg is not None and any(
        isinstance(block, HintBlock) and block.source == BUDGET_HINT_SOURCE
        for block in last_msg.content
    ):
        return None
    return HintBlock(
        source=BUDGET_HINT_SOURCE,
        hint=(
            f"<system-reminder>You have {remaining} reasoning-acting step(s) "
            f"left before reaching the iteration limit ({max_iters}). Start "
            f"wrapping up now: synthesize your verified findings, call "
            f"`search_papers` only if you still need registered citation IDs "
            f"for uncited claims, and provide your final answer.</system-reminder>"
        ),
    )


def _maybe_build_repeat_hint(last_msg) -> tuple[HintBlock, str] | None:
    if last_msg is None:
        return None
    if (
        last_msg.content
        and isinstance(last_msg.content[-1], HintBlock)
        and last_msg.content[-1].source == REPEAT_HINT_SOURCE
    ):
        return None

    calls = {
        block.id: _normalize_args(block.input)
        for block in last_msg.content
        if isinstance(block, ToolCallBlock)
    }
    results = [
        block for block in last_msg.content if isinstance(block, ToolResultBlock)
    ]
    if len(results) < 2:
        return None

    latest = results[-1]
    latest_args = calls.get(latest.id, "")
    latest_is_error = (
        latest.state == ToolResultState.ERROR
        or _parse_error_payload(latest.output)[0]
    )

    same_call_streak = 0
    for result in reversed(results):
        if result.name != latest.name or calls.get(result.id, "") != latest_args:
            break
        same_call_streak += 1

    if same_call_streak >= 2:
        hint = HintBlock(
            source=REPEAT_HINT_SOURCE,
            hint=(
                f"<system-reminder>You just called `{latest.name}` with the "
                f"same arguments {same_call_streak} times in a row. Avoid "
                f"repeating identical calls: use the results you already have, "
                f"adjust your query/arguments, try a different tool, or "
                f"explain what is unavailable.</system-reminder>"
            ),
        )
        return hint, "repeated_tool_call"

    if latest_is_error:
        same_error_streak = 0
        for result in reversed(results):
            is_err = (
                result.state == ToolResultState.ERROR
                or _parse_error_payload(result.output)[0]
            )
            if result.name != latest.name or not is_err:
                break
            same_error_streak += 1
        if same_error_streak >= 2:
            hint = HintBlock(
                source=REPEAT_HINT_SOURCE,
                hint=(
                    f"<system-reminder>`{latest.name}` failed "
                    f"{same_error_streak} times in a row. Stop retrying the "
                    f"failing tool blindly: inspect the error code, switch "
                    f"strategy, or tell the user clearly why this step could "
                    f"not be completed.</system-reminder>"
                ),
            )
            return hint, "repeated_tool_error"

    return None


class PaperHarnessMiddleware(MiddlewareBase):
    """Inject soft iteration/loop guardrails and emit safe reply metrics."""

    async def on_reply(self, agent, input_kwargs, next_handler):
        started = monotonic()
        metrics = _ReplyMetrics(reply_id=getattr(agent.state, "reply_id", None))
        token = _CURRENT_METRICS.set(metrics)
        try:
            async for item in next_handler():
                if isinstance(item, ReplyStartEvent):
                    metrics.reply_id = item.reply_id
                elif isinstance(item, ModelCallEndEvent):
                    metrics.input_tokens += item.input_tokens or 0
                    metrics.output_tokens += item.output_tokens or 0
                    metrics.cache_input_tokens += item.cache_input_tokens or 0
                elif isinstance(item, ReplyEndEvent):
                    reason = item.finished_reason
                    metrics.finished_reason = (
                        reason.value if hasattr(reason, "value") else str(reason)
                    )
                yield item
        except asyncio.CancelledError:
            metrics.finished_reason = "cancelled"
            raise
        except Exception as exc:
            metrics.finished_reason = f"exception:{type(exc).__name__}"
            raise
        finally:
            _CURRENT_METRICS.reset(token)
            logger.info(
                "paper_agent_reply_metrics",
                agent_name=agent.name,
                session_id=getattr(agent.state, "session_id", None),
                reply_id=metrics.reply_id,
                iters=getattr(agent.state, "cur_iter", 0),
                tool_calls=metrics.tool_calls,
                tool_counts=dict(metrics.tool_counts),
                tool_errors=metrics.tool_errors,
                tool_error_codes=dict(metrics.tool_error_codes),
                guardrail_hints=metrics.guardrail_hints,
                finished_reason=metrics.finished_reason,
                input_tokens=metrics.input_tokens,
                output_tokens=metrics.output_tokens,
                cache_input_tokens=metrics.cache_input_tokens,
                duration_ms=round((monotonic() - started) * 1000, 2),
            )

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        last_msg = _current_reply_msg(agent)
        hints: list[HintBlock] = []
        metrics = _CURRENT_METRICS.get()

        budget_hint = _maybe_build_budget_hint(agent, last_msg)
        if budget_hint is not None:
            hints.append(budget_hint)
            if metrics is not None:
                metrics.guardrail_hints.append("budget_warning")

        repeat = _maybe_build_repeat_hint(last_msg)
        if repeat is not None:
            repeat_hint, reason = repeat
            hints.append(repeat_hint)
            if metrics is not None:
                metrics.guardrail_hints.append(reason)

        if hints:
            agent.state.append_context(agent.name, hints)

        async for event in next_handler():
            yield event

    async def on_acting(self, agent, input_kwargs, next_handler):
        metrics = _CURRENT_METRICS.get()
        tool_call = input_kwargs.get("tool_call")
        tool_name = getattr(tool_call, "name", None) or "unknown"
        if metrics is not None:
            metrics.tool_calls += 1
            metrics.tool_counts[tool_name] += 1

        async for chunk in next_handler():
            if metrics is not None and isinstance(chunk, ToolResponse):
                is_soft_error, error_code = _parse_error_payload(chunk.content)
                if chunk.state == ToolResultState.ERROR or is_soft_error:
                    metrics.tool_errors += 1
                    if error_code:
                        metrics.tool_error_codes[error_code] += 1
            yield chunk
