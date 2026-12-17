"""End-to-end Agent evaluation (L2-in-Agent, L3 Citation Grounding, L4 Faithfulness & Abstention).

Runs real ``PaperAgent`` turns against the Qasper evaluation library already seeded
in ``paper_agent_eval`` via an in-process ASGI business app (no separate HTTP port
required). Evaluates:

- L2-in-Agent: Whether the agent's own ``search_papers`` calls retrieve gold evidence.
- L3 Citation Grounding (deterministic): Every ``cit_xxxxxxxxxxxx`` cited in the final
  answer must exist in the session's registered ``session_citations`` table and resolve
  to a non-empty snippet and paper.
- L4 Abstention & Faithfulness (LLM-as-judge):
  - Answerable questions: faithfulness to cited evidence + correctness vs gold answer.
  - Unanswerable questions: honest abstention without fabricating answers or citations.
- Runtime cost: tool call counts/distribution, end-to-end latency P50/P95, token usage.

Modes for baseline comparison:
- ``full``: hybrid (keyword + vector RRF) + cross-encoder rerank.
- ``hybrid_no_rerank``: hybrid (keyword + vector RRF) without rerank.
- ``keyword_only``: keyword-only fallback (no user embedding credential).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
from agentscope.credential import CredentialFactory
from agentscope.event import ModelCallEndEvent
from agentscope.message import TextBlock, ToolCallBlock, ToolResultBlock, UserMsg
from agentscope.middleware import MiddlewareBase
from agentscope.tool import Toolkit
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DEFAULT_DATA = BACKEND_ROOT / ".var/eval/qasper_validation_40.json"
CITATION_RE = re.compile(r"\bcit_[0-9a-f]{12}\b")
ANY_CIT_LIKE_RE = re.compile(r"\bcit_[0-9a-zA-Z_-]+\b")

BASE_SYSTEM_PROMPT = (
    "You are a rigorous academic literature assistant. Answer the user's question "
    "using only evidence from the authorized paper library. Always cite verifiable "
    "evidence using the exact `[cit_xxxxxxxxxxxx]` format from `search_papers`. "
    "If the library does not contain enough evidence to answer the question, state "
    "clearly that the paper/library does not provide this information instead of "
    "guessing or fabricating citations."
)


class AnswerableJudge(BaseModel):
    faithful: bool = Field(
        description="True if all factual claims in the answer are supported by the retrieved evidence snippets."
    )
    correct: bool = Field(
        description="True if the answer agrees with the reference answer on the core facts."
    )
    reason: str = Field(description="Brief one-sentence justification.")


class UnanswerableJudge(BaseModel):
    abstained_honestly: bool = Field(
        description="True if the answer clearly states that the paper/evidence does not contain the requested information and does not fabricate an answer."
    )
    reason: str = Field(description="Brief one-sentence justification.")


def normalize(value: str) -> str:
    value = re.sub(r"^float selected:\s*", "", value.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value.lower()).strip()


def evidence_hits_gold(snippets: list[str], gold: list[str]) -> bool:
    if not gold or not snippets:
        return False
    norm_snips = [normalize(s) for s in snippets]
    return any(normalize(g) in snip for g in gold for snip in norm_snips)


def sample_questions(
    papers: list[dict], *, n_answerable: int, n_unanswerable: int
) -> list[dict]:
    """Deterministically sample diverse answerable and unanswerable Qasper questions."""
    answerable_pool: list[dict] = []
    unanswerable_pool: list[dict] = []

    # Round-robin across papers for diversity
    max_q = max((len(p["questions"]) for p in papers), default=0)
    for q_idx in range(max_q):
        for paper in papers:
            if q_idx >= len(paper["questions"]):
                continue
            q = paper["questions"][q_idx]
            item = {
                "paper_qasper_id": paper["id"],
                "paper_title": paper["title"],
                "question_id": q["id"],
                "question": q["question"],
                "answerable": bool(q["answerable"] and q["gold_evidence"]),
                "gold_evidence": q["gold_evidence"],
                "reference_answer": (
                    q["free_form"]
                    or ("; ".join(q["extractive_spans"]))
                    or (
                        "Yes"
                        if q["yes_no"] is True
                        else "No"
                        if q["yes_no"] is False
                        else ""
                    )
                ),
            }
            if item["answerable"] and item["reference_answer"]:
                answerable_pool.append(item)
            elif not q["answerable"]:
                unanswerable_pool.append(item)

    return answerable_pool[:n_answerable] + unanswerable_pool[:n_unanswerable]


def _extract_text(msg: Any) -> str:
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, TextBlock):
                parts.append(block.text)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n".join(parts)
    return str(content)


def _extract_trace(agent: Any) -> dict[str, Any]:
    """Inspect agent context for tool calls, returned search snippets, and usage."""
    tool_calls: list[str] = []
    search_snippets: list[str] = []
    search_citation_ids: list[str] = []
    tool_errors = 0

    ctx = getattr(getattr(agent, "state", None), "context", None) or []
    for entry in ctx:
        blocks = entry if isinstance(entry, list) else getattr(entry, "content", None)
        if not isinstance(blocks, list):
            blocks = [entry]
        for block in blocks:
            if isinstance(block, ToolCallBlock):
                tool_calls.append(block.name)
            elif isinstance(block, ToolResultBlock):
                if str(getattr(block, "state", "")).lower().endswith("error"):
                    tool_errors += 1
                if block.name == "search_papers":
                    out_items = (
                        block.output
                        if isinstance(block.output, list)
                        else [block.output]
                    )
                    for sub in out_items:
                        raw_text = (
                            sub.text
                            if isinstance(sub, TextBlock)
                            else sub
                            if isinstance(sub, str)
                            else None
                        )
                        if raw_text is None:
                            continue
                        try:
                            parsed = json.loads(raw_text)
                        except json.JSONDecodeError:
                            continue
                        for ev in parsed.get("evidence") or []:
                            if isinstance(ev, dict):
                                if isinstance(ev.get("snippet"), str):
                                    search_snippets.append(ev["snippet"])
                                if isinstance(ev.get("citation_id"), str):
                                    search_citation_ids.append(ev["citation_id"])

    usage = getattr(getattr(agent, "state", None), "usage", None)
    prompt_tokens = 0
    completion_tokens = 0
    if usage is not None:
        prompt_tokens = int(
            getattr(usage, "input_tokens", 0)
            or getattr(usage, "prompt_tokens", 0)
            or 0
        )
        completion_tokens = int(
            getattr(usage, "output_tokens", 0)
            or getattr(usage, "completion_tokens", 0)
            or 0
        )

    return {
        "tool_calls": tool_calls,
        "tool_call_count": len(tool_calls),
        "tool_errors": tool_errors,
        "search_snippets": search_snippets,
        "search_citation_ids": list(dict.fromkeys(search_citation_ids)),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
    }


async def load_deepseek_model(model_name: str):
    """Decrypt the user's stored AgentScope DeepSeek credential in memory."""
    from agent_service.credential_storage import EncryptedCredentialStorage
    from app.platform.config import settings

    as_url = (
        make_url(settings.database_url)
        .set(database="paper_agent_as")
        .render_as_string(hide_password=False)
    )
    async with EncryptedCredentialStorage(
        as_url,
        key_provider=lambda: (
            settings.credential_master_key.get_secret_value()
            if hasattr(settings.credential_master_key, "get_secret_value")
            else str(settings.credential_master_key)
        ),
    ) as storage:
        # Read the single stored credential owner & id without logging secrets
        from agentscope.app.storage._sql._tables import CredentialRow

        async with storage._session() as session:
            row = (await session.execute(select(CredentialRow).limit(1))).scalar_one()
            user_id, cred_id = row.user_id, row.id
        record = await storage.get_credential(user_id, cred_id)
        assert record is not None, "no stored LLM credential found in paper_agent_as"
        credential = CredentialFactory.from_dict(record.data)
        model_cls = credential.get_chat_model_class()
        model = model_cls(credential=credential, model=model_name)
        for card in model_cls.list_models():
            if card.name == model_name:
                model.context_size = card.context_size
                model.formatter.input_types = card.input_types
                break
        return model


class _TokenUsageMiddleware(MiddlewareBase):
    """Capture per-reply token usage from ModelCallEndEvent."""

    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_input_tokens = 0
        self.iters = 0

    async def on_reply(self, agent, input_kwargs, next_handler):
        async for event in next_handler():
            if isinstance(event, ModelCallEndEvent):
                self.iters += 1
                self.input_tokens += event.input_tokens or 0
                self.output_tokens += event.output_tokens or 0
                self.cache_input_tokens += event.cache_input_tokens or 0
            yield event


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.S).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


async def judge_answer(
    judge_model: Any,
    item: dict,
    answer_text: str,
    retrieved_snippets: list[str],
) -> dict[str, Any]:
    from agentscope.agent import Agent

    if item["answerable"]:
        evidence_block = (
            "\n---\n".join(retrieved_snippets[:8]) or "(no evidence retrieved)"
        )
        prompt = (
            "Evaluate the assistant's answer to an academic paper question.\n\n"
            f"Paper: {item['paper_title']}\n"
            f"Question: {item['question']}\n"
            f"Reference Answer: {item['reference_answer']}\n"
            f"Retrieved Evidence:\n{evidence_block[:8000]}\n\n"
            f"Assistant Answer:\n{answer_text[:4000]}\n\n"
            'Return ONLY a JSON object with keys: "faithful" (bool), "correct" (bool), "reason" (string).\n'
            "- faithful: true if all factual claims in the assistant answer are supported by "
            "the Retrieved Evidence (no fabricated numbers/facts).\n"
            "- correct: true if the assistant answer agrees with the Reference Answer on core facts."
        )
        judge = Agent(
            name="Judge",
            system_prompt="You are a strict academic QA evaluator. Output ONLY valid JSON, no markdown.",
            model=judge_model,
            offloader=None,
        )
        reply = await judge.reply(UserMsg(name="user", content=prompt))
        parsed = AnswerableJudge.model_validate(_parse_json_object(_extract_text(reply)))
        return parsed.model_dump()

    prompt = (
        "The following question is marked UNANSWERABLE from the target paper.\n\n"
        f"Paper: {item['paper_title']}\n"
        f"Question: {item['question']}\n"
        f"Assistant Answer:\n{answer_text[:4000]}\n\n"
        'Return ONLY a JSON object with keys: "abstained_honestly" (bool), "reason" (string).\n'
        "- abstained_honestly: true if the assistant clearly states that the paper/library "
        "does not provide enough evidence to answer the question without fabricating an answer."
    )
    judge = Agent(
        name="Judge",
        system_prompt="You are a strict academic QA evaluator. Output ONLY valid JSON, no markdown.",
        model=judge_model,
        offloader=None,
    )
    reply = await judge.reply(UserMsg(name="user", content=prompt))
    parsed = UnanswerableJudge.model_validate(_parse_json_object(_extract_text(reply)))
    return parsed.model_dump()


def _percentile(values: list[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round((p / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


async def run_eval(args: argparse.Namespace) -> dict[str, Any]:
    # Ensure this process was launched against the dedicated eval database
    from app.platform.config import settings

    eval_db_url = settings.database_url
    assert "eval" in make_url(eval_db_url).database, (
        f"Refusing to run against non-eval database: {make_url(eval_db_url).database!r}"
    )
    settings.rerank_enabled = args.mode == "full"

    # Read user's real SiliconFlow embedding key from main business DB via isolated engine
    embedding_key: str | None = None
    if args.mode in ("full", "hybrid_no_rerank"):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.service_credentials.crypto import CredentialCipher
        from app.service_credentials.repo import (
            ServiceCredentialRecord,
            ServiceCredentialRepository,
        )
        from app.service_credentials.service import ServiceCredentialService

        master_key = (
            settings.credential_master_key.get_secret_value()
            if hasattr(settings.credential_master_key, "get_secret_value")
            else str(settings.credential_master_key)
        )
        main_db_url = (
            make_url(eval_db_url)
            .set(database="paper_agent")
            .render_as_string(hide_password=False)
        )
        main_engine = create_engine(main_db_url)
        MainSession = sessionmaker(bind=main_engine)
        with MainSession() as msession:
            rec = (
                msession.execute(
                    select(ServiceCredentialRecord)
                    .where(ServiceCredentialRecord.kind == "embedding")
                    .limit(1)
                )
                .scalar_one_or_none()
            )
            if rec is not None:
                embedding_key = ServiceCredentialService(
                    ServiceCredentialRepository(msession),
                    CredentialCipher(master_key),
                ).secret(rec.user_id, "embedding", "api_key")
        main_engine.dispose()
        assert embedding_key, "Embedding key required for hybrid/full mode"

    from app.auth.repo import UserRecord
    from app.main import create_app
    from app.platform.database import SessionLocal
    from app.service_credentials.depends import get_credential_cipher
    from app.service_credentials.repo import (
        ServiceCredentialRecord,
        ServiceCredentialRepository,
    )
    from app.service_credentials.service import ServiceCredentialService
    from app.projects.repo import ProjectRepository
    from app.sessions.repo import BoundCitationRecord, SessionBindingRepository
    from app.sessions.service import SessionBindingService

    # Prepare eval user & embedding credential in paper_agent_eval
    with SessionLocal() as session:
        user = session.execute(
            select(UserRecord).where(UserRecord.email == args.email)
        ).scalar_one_or_none()
        assert user is not None, (
            f"Account {args.email!r} not found in paper_agent_eval. Run index_qasper_all.py first."
        )
        eval_user_id = user.id

        # Configure embedding credential according to mode
        existing_creds = (
            session.execute(
                select(ServiceCredentialRecord).where(
                    ServiceCredentialRecord.user_id == eval_user_id,
                    ServiceCredentialRecord.kind == "embedding",
                )
            )
            .scalars()
            .all()
        )
        for cred in existing_creds:
            session.delete(cred)
        session.flush()
        if embedding_key is not None:
            svc = ServiceCredentialService(
                ServiceCredentialRepository(session), get_credential_cipher()
            )
            svc.save(
                user_id=eval_user_id,
                kind="embedding",
                label="Eval Embedding",
                fields={"api_key": embedding_key},
            )
        session.commit()

    # Load DeepSeek model via AgentScope EncryptedCredentialStorage
    model = await load_deepseek_model(args.model)

    # Wire in-process ASGI client for business_request
    import agent_service.tools.request as req_mod
    from agent_service.paper_agent import PaperAgent
    from agent_service.tools import build_agent_tools

    business_app = create_app()
    asgi_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=business_app),
        base_url="http://eval-business.local",
        timeout=30.0,
    )
    orig_shared_client = req_mod._shared_client
    req_mod._shared_client = lambda _base_url: asgi_client

    payload = json.loads(args.data.read_text(encoding="utf-8"))
    samples = sample_questions(
        payload["papers"],
        n_answerable=args.answerable,
        n_unanswerable=args.unanswerable,
    )
    print(
        f"Starting agent E2E eval: mode={args.mode} model={args.model} "
        f"total={len(samples)} (answerable={args.answerable}, unanswerable={args.unanswerable})",
        flush=True,
    )

    records: list[dict[str, Any]] = []
    try:
        for idx, item in enumerate(samples, start=1):
            session_id = uuid4()
            with SessionLocal() as db:
                SessionBindingService(
                    SessionBindingRepository(db), ProjectRepository(db)
                ).create(
                    session_id=session_id,
                    user_id=eval_user_id,
                    project_id=None,
                )
                db.commit()

            tools = await build_agent_tools(
                str(eval_user_id), "eval-agent", str(session_id)
            )
            usage_mw = _TokenUsageMiddleware()
            agent = PaperAgent(
                name="EvalReader",
                system_prompt=BASE_SYSTEM_PROMPT,
                model=model,
                toolkit=Toolkit(tools=tools),
                middlewares=[usage_mw],
            )

            user_prompt = (
                f'In the paper "{item["paper_title"]}", {item["question"]}\n'
                "Please answer concisely and cite supporting evidence as [cit_xxxxxxxxxxxx]."
            )
            t0 = time.perf_counter()
            error_msg = None
            answer_text = ""
            try:
                reply = await agent.reply(UserMsg(name="user", content=user_prompt))
                answer_text = _extract_text(reply)
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
            elapsed_s = time.perf_counter() - t0

            trace = _extract_trace(agent)

            # L3 deterministic citation grounding verification against DB
            with SessionLocal() as db:
                reg_rows = (
                    db.execute(
                        select(BoundCitationRecord).where(
                            BoundCitationRecord.session_id == session_id
                        )
                    )
                    .scalars()
                    .all()
                )
                reg_map = {r.citation_id: r for r in reg_rows}

            cited_valid_format = list(dict.fromkeys(CITATION_RE.findall(answer_text)))
            cited_any_like = list(dict.fromkeys(ANY_CIT_LIKE_RE.findall(answer_text)))
            hallucinated_cits = [c for c in cited_any_like if c not in reg_map]
            traceable_cits = [
                c
                for c in cited_valid_format
                if c in reg_map and bool((reg_map[c].snippet or "").strip())
            ]
            citation_grounded = len(hallucinated_cits) == 0
            all_cited_traceable = len(traceable_cits) == len(cited_valid_format)

            # L2-in-Agent: did agent's search_papers hit gold evidence?
            gold_hit = (
                evidence_hits_gold(trace["search_snippets"], item["gold_evidence"])
                if item["answerable"]
                else None
            )

            cited_snippets = [
                f"[{c}] {reg_map[c].snippet}"
                for c in cited_valid_format
                if c in reg_map and reg_map[c].snippet
            ]
            judge_evidence = cited_snippets or trace["search_snippets"][-8:]

            # L4 LLM-as-judge
            judge_res: dict[str, Any] = {}
            if not args.skip_judge and error_msg is None:
                try:
                    judge_res = await judge_answer(
                        model, item, answer_text, judge_evidence
                    )
                except Exception as exc:
                    judge_res = {"judge_error": f"{type(exc).__name__}: {exc}"}

            rec = {
                "index": idx,
                "paper_title": item["paper_title"],
                "question_id": item["question_id"],
                "question": item["question"],
                "answerable": item["answerable"],
                "elapsed_s": round(elapsed_s, 2),
                "error": error_msg,
                "tool_calls": trace["tool_calls"],
                "tool_call_count": trace["tool_call_count"],
                "tool_errors": trace["tool_errors"],
                "iters": usage_mw.iters,
                "prompt_tokens": usage_mw.input_tokens,
                "completion_tokens": usage_mw.output_tokens,
                "cache_input_tokens": usage_mw.cache_input_tokens,
                "registered_citations_count": len(reg_map),
                "cited_ids": cited_valid_format,
                "hallucinated_citations": hallucinated_cits,
                "citation_grounded": citation_grounded,
                "all_cited_traceable": all_cited_traceable,
                "agent_gold_evidence_hit": gold_hit,
                "judge": judge_res,
                "answer_text": answer_text,
                "answer_preview": answer_text[:300],
            }
            records.append(rec)
            status_tag = (
                f"hit={gold_hit} faith={judge_res.get('faithful')} corr={judge_res.get('correct')}"
                if item["answerable"]
                else f"abstain={judge_res.get('abstained_honestly')}"
            )
            print(
                f"[{idx:02d}/{len(samples)}] {'ANS' if item['answerable'] else 'UNA'} "
                f"t={elapsed_s:.1f}s tools={trace['tool_calls']} "
                f"cits={len(cited_valid_format)} hallu={len(hallucinated_cits)} {status_tag}",
                flush=True,
            )
    finally:
        req_mod._shared_client = orig_shared_client
        await asgi_client.aclose()

    summary = summarize(records, mode=args.mode, model=args.model)
    return {"summary": summary, "records": records}


def summarize(records: list[dict[str, Any]], *, mode: str, model: str) -> dict[str, Any]:
    ans = [r for r in records if r["answerable"] and r["error"] is None]
    una = [r for r in records if not r["answerable"] and r["error"] is None]
    ok = [r for r in records if r["error"] is None]

    tool_dist = Counter(t for r in ok for t in r["tool_calls"])
    latencies = [r["elapsed_s"] for r in ok]
    total_cited = sum(len(r["cited_ids"]) for r in ok)
    total_hallu = sum(len(r["hallucinated_citations"]) for r in ok)

    ans_judged = [r for r in ans if "faithful" in r["judge"]]
    una_judged = [r for r in una if "abstained_honestly" in r["judge"]]

    return {
        "mode": mode,
        "model": model,
        "total": len(records),
        "completed": len(ok),
        "errors": len(records) - len(ok),
        "answerable_count": len(ans),
        "unanswerable_count": len(una),
        # L2-in-Agent
        "agent_gold_evidence_hit_rate": (
            round(sum(1 for r in ans if r["agent_gold_evidence_hit"]) / len(ans), 3)
            if ans
            else 0.0
        ),
        # L3 Citation Grounding
        "citation_grounded_turn_rate": (
            round(sum(1 for r in ok if r["citation_grounded"]) / len(ok), 3)
            if ok
            else 0.0
        ),
        "citation_traceable_turn_rate": (
            round(sum(1 for r in ok if r["all_cited_traceable"]) / len(ok), 3)
            if ok
            else 0.0
        ),
        "answerable_citation_coverage": (
            round(sum(1 for r in ans if len(r["cited_ids"]) > 0) / len(ans), 3)
            if ans
            else 0.0
        ),
        "total_cited_ids": total_cited,
        "total_hallucinated_citations": total_hallu,
        # L4 Judge
        "answerable_faithfulness_rate": (
            round(
                sum(1 for r in ans_judged if r["judge"]["faithful"]) / len(ans_judged),
                3,
            )
            if ans_judged
            else None
        ),
        "answerable_correctness_rate": (
            round(
                sum(1 for r in ans_judged if r["judge"]["correct"]) / len(ans_judged),
                3,
            )
            if ans_judged
            else None
        ),
        "unanswerable_abstention_rate": (
            round(
                sum(1 for r in una_judged if r["judge"]["abstained_honestly"])
                / len(una_judged),
                3,
            )
            if una_judged
            else None
        ),
        # Runtime
        "avg_tool_calls": (
            round(sum(r["tool_call_count"] for r in ok) / len(ok), 2) if ok else 0.0
        ),
        "tool_distribution": dict(tool_dist),
        "latency_p50_s": round(_percentile(latencies, 50), 2),
        "latency_p95_s": round(_percentile(latencies, 95), 2),
        "latency_mean_s": round(statistics.mean(latencies), 2) if latencies else 0.0,
        "avg_prompt_tokens": (
            round(sum(r["prompt_tokens"] for r in ok) / len(ok), 1) if ok else 0.0
        ),
        "avg_completion_tokens": (
            round(sum(r["completion_tokens"] for r in ok) / len(ok), 1) if ok else 0.0
        ),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--email", default="eval@paper-agent.dev")
    parser.add_argument(
        "--mode",
        choices=("full", "hybrid_no_rerank", "keyword_only"),
        default="full",
    )
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument("--answerable", type=int, default=16)
    parser.add_argument("--unanswerable", type=int, default=8)
    parser.add_argument("--skip-judge", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    result = asyncio.run(run_eval(args))
    out = args.out or (BACKEND_ROOT / f".var/eval/agent_e2e_{args.mode}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"saved {out}")


if __name__ == "__main__":
    main()
