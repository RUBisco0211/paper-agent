"""Parent-scoped child sessions in AgentScope's SQL storage."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from agentscope.app.storage import SessionRecord
from agentscope.app.storage._sql._mappers import _from_record, _to_record
from agentscope.app.storage._sql._tables import MessageRow, SessionRow
from agentscope.message import Msg, UserMsg
from agentscope.state import AgentState
from agentscope.types import ReplyFinishedReason
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert

Scope = tuple[str, str, str]  # authenticated user, agent and parent session
_marker = SessionRow.payload["state"]["middle_context"]["subagent"]
_parent = _marker["parent_session_id"].as_string()


def _owned(scope: Scope):
    user, agent, parent = scope
    return select(SessionRow).where(
        SessionRow.id == parent,
        SessionRow.user_id == user,
        SessionRow.agent_id == agent,
        _parent.is_(None),
    )


def _children(scope: Scope):
    return select(SessionRow).where(
        SessionRow.user_id == scope[0],
        SessionRow.agent_id == scope[1],
        _parent == scope[2],
    )


class ParentSessions:
    """Ordinary session routes never resolve a child, even for its owner."""

    async def get_session(self, user_id, agent_id, session_id):
        record = await super().get_session(user_id, agent_id, session_id)
        if record and "subagent" in record.state.middle_context:
            return None
        return record

    async def list_sessions(self, user_id, agent_id):
        sessions = await super().list_sessions(user_id, agent_id)
        return [s for s in sessions if "subagent" not in s.state.middle_context]

    async def _delete_session_impl(self, sess, user_id, agent_id, session_id):
        row = await sess.scalar(
            select(SessionRow)
            .where(SessionRow.id == session_id, SessionRow.user_id == user_id)
            .with_for_update()
        )
        if not row or "subagent" in row.payload["state"].get("middle_context", {}):
            return False
        ids = list(
            await sess.scalars(
                _children((user_id, row.agent_id, session_id)).with_only_columns(
                    SessionRow.id
                )
            )
        )
        if ids:
            await sess.execute(delete(MessageRow).where(MessageRow.session_id.in_(ids)))
            await sess.execute(delete(SessionRow).where(SessionRow.id.in_(ids)))
        return await super()._delete_session_impl(sess, user_id, agent_id, session_id)


@dataclass
class ChildSession:
    turn_id: str
    preset: str
    task: str
    id: str = field(default_factory=lambda: uuid4().hex)
    status: str = "running"
    calls: list[str] = field(default_factory=list)
    messages: list[Msg] = field(default_factory=list)

    def __post_init__(self):
        if not self.messages:
            self.messages.append(UserMsg("user", self.task))

    def public(self):
        from .tools.presets import PRESETS

        messages = [m.model_dump(mode="json") for m in self.messages]
        spec = PRESETS.get(self.preset)
        if spec and spec.project:
            messages = spec.project(messages)
        return {
            "id": self.id,
            "preset": self.preset,
            "task": self.task,
            "status": self.status,
            "calls": self.calls,
            "messages": messages,
        }

    def finish(self, status: str):
        self.status = status
        msg = self.messages[-1]
        if msg.role == "assistant" and not msg.finished_at:
            msg.finished_at = datetime.now(UTC).isoformat()
            msg.finished_reason = (
                ReplyFinishedReason.INTERRUPTED
                if status == "interrupted"
                else ReplyFinishedReason.ERROR
            )
            for block in msg.content:
                if block.type == "tool_result" and block.state == "running":
                    block.state = "interrupted"


async def _load(db, row: SessionRow):
    info = row.payload["state"]["middle_context"]["subagent"]
    history = await db.scalars(
        select(MessageRow.payload)
        .where(MessageRow.session_id == row.id)
        .order_by(MessageRow.created_at, MessageRow.msg_id)
    )
    messages = [Msg.model_validate(m) for m in history]
    return ChildSession(
        info["turn_id"],
        info["preset"],
        messages[0].get_text_content() or "",
        row.id,
        info["status"],
        info["calls"],
        messages,
    )


class SubagentStore:
    def __init__(self, storage):
        self.storage = storage

    async def is_child(self, user_id, session_id):
        async with self.storage._session() as db:
            return bool(
                await db.scalar(
                    select(SessionRow.id).where(
                        SessionRow.id == session_id,
                        SessionRow.user_id == user_id,
                        _parent.is_not(None),
                    )
                )
            )

    async def start(self):
        # No active execution survives a restart in the single-process service.
        async with self.storage._session() as db:
            rows = list(
                await db.scalars(
                    select(SessionRow).where(
                        _parent.is_not(None), _marker["status"].as_string() == "running"
                    )
                )
            )
            stopped = [
                (
                    (
                        r.user_id,
                        r.agent_id,
                        r.payload["state"]["middle_context"]["subagent"][
                            "parent_session_id"
                        ],
                    ),
                    await _load(db, r),
                )
                for r in rows
            ]
        for scope, child in stopped:
            child.finish("interrupted")
            await self.save(scope, child)

    async def save(self, scope: Scope, child: ChildSession):
        # One transaction for the native session marker and its message checkpoint.
        async with self.storage._session() as db, db.begin():
            parent = await db.scalar(_owned(scope).with_for_update())
            if not parent:
                raise LookupError("parent_not_found")
            row = await db.get(SessionRow, child.id)
            marker = {
                "parent_session_id": scope[2],
                "turn_id": child.turn_id,
                "calls": child.calls,
                "preset": child.preset,
                "status": child.status,
            }
            if row:
                prior = row.payload["state"]["middle_context"].get("subagent", {})
                if (
                    row.user_id,
                    row.agent_id,
                    prior.get("parent_session_id"),
                ) != scope or prior.get("turn_id") != child.turn_id:
                    raise LookupError("child_not_found")
                record = _to_record(row, SessionRecord)
                record.state.middle_context["subagent"] = marker
                row.payload = _from_record(SessionRow, record).payload
                row.updated_at = datetime.now(UTC).replace(tzinfo=None)
            else:
                config = _to_record(parent, SessionRecord).config.model_copy(
                    update={"name": child.preset}
                )
                record = SessionRecord(
                    id=child.id,
                    user_id=scope[0],
                    agent_id=scope[1],
                    config=config,
                    state=AgentState(
                        session_id=child.id, middle_context={"subagent": marker}
                    ),
                )
                db.add(_from_record(SessionRow, record))
            for msg in child.messages if not row else child.messages[-1:]:
                stmt = insert(MessageRow).values(
                    session_id=child.id,
                    msg_id=msg.id,
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                    payload=msg.model_dump(mode="json"),
                )
                await db.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["session_id", "msg_id"],
                        set_={"payload": stmt.excluded.payload},
                    )
                )

    async def _history(self, db, scope: Scope, turn_id=None):
        if not await db.scalar(_owned(scope)):
            return []
        stmt = _children(scope)
        if turn_id:
            stmt = stmt.where(_marker["turn_id"].as_string() == turn_id)
        rows = await db.scalars(stmt.order_by(SessionRow.created_at.desc()))
        children = [await _load(db, row) for row in rows]
        # Read old data only. Fresh installations never create this table.
        if await db.scalar(text("SELECT to_regclass('paper_subagents') IS NOT NULL")):
            from .legacy_subagents import read_legacy

            children.extend(
                await read_legacy(db, scope[2], turn_id, {c.id for c in children})
            )
        return children

    async def list_for_parent(self, scope: Scope) -> list[dict]:
        async with self.storage._session() as db:
            return [c.public() for c in await self._history(db, scope)]

    async def continuation(self, scope: Scope, expected: str):
        """Only the interrupted tail can authorize continuing the same work."""
        async with self.storage._session() as db:
            history = (
                select(MessageRow)
                .where(
                    MessageRow.session_id.in_(
                        _owned(scope).with_only_columns(SessionRow.id)
                    )
                )
                .order_by(MessageRow.created_at.desc(), MessageRow.msg_id.desc())
            )
            tail = await db.scalar(history.limit(1))
            if (
                not tail
                or tail.msg_id != expected
                or (
                    tail.payload["role"] != "user"
                    and tail.payload.get("finished_reason") != "interrupted"
                    and tail.payload.get("finished_at") is not None
                )
            ):
                raise ValueError("stale_continuation")
            question = await db.scalar(
                history.where(MessageRow.payload["role"].as_string() == "user").limit(1)
            )
            if not question:
                raise ValueError("missing_question")
            replies = await db.scalars(
                history.where(MessageRow.created_at >= question.created_at)
            )
            delivered = {
                b.get("id")
                for r in replies
                for b in r.payload.get("content", [])
                if b.get("type") == "tool_result"
                and b.get("state") == "success"
                and b.get("name") == "call_subagent"
            }
            for child in await self._history(db, scope, question.msg_id):
                if child.status in ("interrupted", "running") or (
                    child.status == "completed"
                    and not delivered.intersection(child.calls)
                ):
                    return question.msg_id, child
            return question.msg_id, None
