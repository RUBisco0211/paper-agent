"""Read pre-native task snapshots without modifying or inventing old dialogue."""

import json

from agentscope.message import (
    AssistantMsg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)
from agentscope.types import ReplyFinishedReason
from sqlalchemy import text

from .subagents import ChildSession


def from_snapshot(p, created_at):
    child = ChildSession(
        p["turn_id"], p["preset"], p["task"], p["id"], p["status"], p["calls"]
    )
    child.messages = [
        UserMsg(
            "user",
            child.task,
            id=child.turn_id,
            created_at=created_at,
            finished_at=created_at,
        )
    ]
    if child.status == "running":
        child.status = "interrupted"
    blocks = []
    for i, step in enumerate(p["steps"]):
        name = "search_" + step["source"]
        args = {
            k: step[k]
            for k in ("query", "year_from", "year_to", "min_citations")
            if k in step
        }
        call_id = f"search-{i}"
        blocks.append(
            ToolCallBlock(
                name=name,
                id=call_id,
                input=json.dumps(args, ensure_ascii=False),
                state="finished",
                created_at=created_at,
                finished_at=created_at,
            )
        )
        data = {"papers": step.get("papers", [])}
        if step.get("error"):
            data["source_errors"] = {step["source"]: step["error"]}
        state = {"completed": "success", "failed": "error"}.get(
            step["status"], "interrupted"
        )
        blocks.append(
            ToolResultBlock(
                name=name,
                id=call_id,
                output=step["query"],
                metadata={"discovery": data},
                state=state,
                created_at=created_at,
                finished_at=created_at,
            )
        )
    result = p.get("result")
    if result:
        blocks.append(
            ToolCallBlock(
                name="deep_research_papers",
                id="legacy",
                input="{}",
                state="finished",
                created_at=created_at,
                finished_at=created_at,
            )
        )
        blocks.append(
            ToolResultBlock(
                name="deep_research_papers",
                id="legacy",
                output="",
                metadata={"discovery": result},
                state="success",
                created_at=created_at,
                finished_at=created_at,
            )
        )
        if result.get("summary"):
            blocks.append(TextBlock(text=result["summary"]))
    reason = {
        "completed": ReplyFinishedReason.COMPLETED,
        "interrupted": ReplyFinishedReason.INTERRUPTED,
        "failed": ReplyFinishedReason.ERROR,
    }
    child.messages.append(
        AssistantMsg(
            "LiteratureResearcher",
            blocks,
            id=child.id,
            created_at=created_at,
            finished_at=created_at,
            finished_reason=reason[child.status],
        )
    )
    return child


async def read_legacy(db, parent, turn_id, exclude):
    rows = await db.execute(
        text("""
        SELECT c.payload,m.created_at FROM paper_subagents c
        JOIN messages m ON m.session_id=c.session_id AND m.msg_id=c.turn_id
        WHERE c.session_id=:parent ORDER BY m.created_at DESC
    """),
        {"parent": parent},
    )
    return [
        from_snapshot(p, created.isoformat())
        for p, created in rows
        if p["id"] not in exclude and (not turn_id or p["turn_id"] == turn_id)
    ]
