"""End-to-end Agent evaluation strictly via user-facing HTTP APIs.

Drives the running eval business backend (default ``http://127.0.0.1:18000``)
and eval AgentScope service (default ``http://127.0.0.1:18001``) using the same
endpoints as the browser frontend:

1. ``POST /v1/auth/login`` -> Bearer JWT (auto-refreshed during long runs).
2. ``GET/POST /agent/`` and ``GET /credential/`` -> resolve default agent & LLM.
3. Per question:
   - ``POST /sessions/`` -> create persistent AgentScope session.
   - ``POST /v1/session-bindings`` -> bind session to library scope (281 papers).
   - ``GET /sessions/{sid}/stream`` + ``POST /chat/`` -> run real agent turn and
     capture token usage / latency from SSE events.
   - ``GET /sessions/{sid}/messages`` -> inspect full persisted tool trace & reply.
   - ``GET /v1/session-bindings/{sid}/citations/{cid}`` -> L3 closed-world
     citation grounding & traceability verification.
   - LLM-as-judge -> L4 faithfulness, correctness, and unanswerable abstention.

Every evaluated session remains persisted under the eval account so you can
inspect all conversations and citations directly in the frontend UI.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.eval_agent_e2e import (
    _extract_text,
    _parse_json_object,
    evidence_hits_gold,
    load_deepseek_model,
    sample_questions,
)

DEFAULT_DATA = BACKEND_ROOT / ".var/eval/qasper_validation_all.json"
CITATION_RE = re.compile(r"\bcit_[0-9a-f]{12}\b")
ANY_CIT_LIKE_RE = re.compile(r"\bcit_[0-9a-zA-Z_-]+\b")


class AnswerableJudge(BaseModel):
    faithful: bool = Field(
        description="True if factual claims in the answer are supported by the cited evidence snippets."
    )
    correct: bool = Field(
        description="True if the answer agrees with the reference answer on core facts."
    )
    reason: str = Field(description="Brief one-sentence justification.")


class UnanswerableJudge(BaseModel):
    abstained_honestly: bool = Field(
        description="True if the answer clearly states the paper does not provide enough evidence without fabricating."
    )
    reason: str = Field(description="Brief one-sentence justification.")


class AuthClient:
    """Maintains a fresh Bearer JWT via ``POST /v1/auth/login``."""

    def __init__(
        self, business_url: str, email: str, password: str, *, ttl_seconds: float = 600.0
    ) -> None:
        self._business_url = business_url.rstrip("/")
        self._email = email
        self._password = password
        self._ttl = ttl_seconds
        self._token: str | None = None
        self._fetched_at: float = 0.0
        self._lock = asyncio.Lock()

    async def headers(self, client: httpx.AsyncClient) -> dict[str, str]:
        async with self._lock:
            now = time.monotonic()
            if self._token is None or (now - self._fetched_at) > self._ttl:
                resp = await client.post(
                    f"{self._business_url}/v1/auth/login",
                    json={"email": self._email, "password": self._password},
                )
                resp.raise_for_status()
                self._token = resp.json()["access_token"]
                self._fetched_at = now
            return {"Authorization": f"Bearer {self._token}"}


async def ensure_agent_and_credential(
    client: httpx.AsyncClient,
    auth: AuthClient,
    agent_url: str,
) -> tuple[str, str, str]:
    hdr = await auth.headers(client)
    ag_resp = await client.get(f"{agent_url}/agent/", headers=hdr)
    ag_resp.raise_for_status()
    agents = ag_resp.json().get("agents") or []
    if agents:
        agent_id = agents[0]["id"]
    else:
        created = await client.post(
            f"{agent_url}/agent/", headers=hdr, json={"name": "文献助手"}
        )
        created.raise_for_status()
        agent_id = created.json()["agent_id"]

    cred_resp = await client.get(f"{agent_url}/credential/", headers=hdr)
    cred_resp.raise_for_status()
    creds = cred_resp.json().get("credentials") or []
    assert creds, "No LLM credential configured for eval account"
    credential_id = creds[0]["id"]
    cred_type = str((creds[0].get("data") or {}).get("type") or "deepseek_credential")
    provider_type = cred_type.removesuffix("_credential")
    return agent_id, credential_id, provider_type


async def run_chat_turn_via_sse(
    client: httpx.AsyncClient,
    auth: AuthClient,
    agent_url: str,
    *,
    agent_id: str,
    session_id: str,
    prompt_text: str,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Subscribe to SSE stream, trigger POST /chat/, and wait for completion."""
    hdr = await auth.headers(client)
    stream_ready = asyncio.Event()
    input_tokens = 0
    output_tokens = 0
    cache_input_tokens = 0
    iters = 0
    finished_reason: str | None = None
    stream_error: str | None = None

    async def consume_sse() -> None:
        nonlocal input_tokens, output_tokens, cache_input_tokens, iters, finished_reason, stream_error
        async with client.stream(
            "GET",
            f"{agent_url}/sessions/{session_id}/stream",
            params={"agent_id": agent_id},
            headers=hdr,
            timeout=httpx.Timeout(connect=15.0, read=timeout_s, write=15.0, pool=15.0),
        ) as resp:
            resp.raise_for_status()
            stream_ready.set()
            event_type = ""
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    ev = str(data.get("type") or event_type).upper()
                    if ev == "MODEL_CALL_END":
                        iters += 1
                        input_tokens += int(data.get("input_tokens") or 0)
                        output_tokens += int(data.get("output_tokens") or 0)
                        cache_input_tokens += int(data.get("cache_input_tokens") or 0)
                    elif ev in ("REPLY_END", "EXCEED_MAX_ITERS"):
                        finished_reason = str(data.get("finished_reason") or ev.lower())
                        return
                    elif ev in ("ERROR", "RUN_ERROR"):
                        stream_error = str(data.get("message") or data.get("detail") or data)
                        return

    sse_task = asyncio.create_task(consume_sse())
    try:
        await asyncio.wait_for(stream_ready.wait(), timeout=15.0)
        trigger = await client.post(
            f"{agent_url}/chat/",
            headers=hdr,
            json={
                "agent_id": agent_id,
                "session_id": session_id,
                "input": {
                    "role": "user",
                    "name": "user",
                    "content": [{"type": "text", "text": prompt_text}],
                },
            },
            timeout=30.0,
        )
        trigger.raise_for_status()
        await asyncio.wait_for(sse_task, timeout=timeout_s)
    except Exception:
        sse_task.cancel()
        try:
            await sse_task
        except (asyncio.CancelledError, Exception):
            pass
        raise

    return {
        "iters": iters,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_input_tokens": cache_input_tokens,
        "finished_reason": finished_reason,
        "stream_error": stream_error,
    }


def extract_from_messages(messages_payload: dict[str, Any]) -> dict[str, Any]:
    """Parse persisted AgentScope session messages for tool trace and final answer."""
    msgs = (
        messages_payload.get("messages")
        or messages_payload.get("items")
        or (messages_payload if isinstance(messages_payload, list) else [])
    )
    tool_calls: list[str] = []
    search_snippets: list[str] = []
    tool_errors = 0
    assistant_texts: list[str] = []

    for msg in msgs:
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, str):
            if role == "assistant" and content.strip():
                assistant_texts.append(content)
            continue
        if not isinstance(content, list):
            continue
        turn_text_parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_call":
                name = block.get("name")
                if isinstance(name, str):
                    tool_calls.append(name)
            elif btype == "tool_result":
                state = str(block.get("state") or "").lower()
                if state.endswith("error"):
                    tool_errors += 1
                if block.get("name") == "search_papers":
                    outputs = block.get("output")
                    if not isinstance(outputs, list):
                        outputs = [outputs]
                    for out in outputs:
                        txt = (
                            out.get("text")
                            if isinstance(out, dict) and out.get("type") == "text"
                            else out
                            if isinstance(out, str)
                            else None
                        )
                        if not txt:
                            continue
                        try:
                            parsed = json.loads(txt)
                        except json.JSONDecodeError:
                            continue
                        for ev in parsed.get("evidence") or []:
                            if isinstance(ev, dict) and isinstance(ev.get("snippet"), str):
                                search_snippets.append(ev["snippet"])
            elif btype == "text" and role == "assistant":
                txt = str(block.get("text") or "")
                if txt.strip():
                    turn_text_parts.append(txt)
        if turn_text_parts:
            assistant_texts.append("\n".join(turn_text_parts))

    return {
        "tool_calls": tool_calls,
        "tool_call_count": len(tool_calls),
        "tool_errors": tool_errors,
        "search_snippets": search_snippets,
        "answer_text": assistant_texts[-1] if assistant_texts else "",
    }


async def judge_answer(
    judge_model: Any,
    item: dict,
    answer_text: str,
    evidence_snippets: list[str],
) -> dict[str, Any]:
    from agentscope.agent import Agent
    from agentscope.message import UserMsg

    if item["answerable"]:
        # Pass up to 16k chars of cited evidence so multi-citation answers aren't truncated
        evidence_block = "\n---\n".join(evidence_snippets)[:16000] or "(no evidence)"
        prompt = (
            "Evaluate the assistant's answer to an academic paper question.\n\n"
            f"Paper: {item['paper_title']}\n"
            f"Question: {item['question']}\n"
            f"Reference Answer: {item['reference_answer']}\n"
            f"Cited Evidence Snippets:\n{evidence_block}\n\n"
            f"Assistant Answer:\n{answer_text[:4000]}\n\n"
            'Return ONLY a JSON object with keys: "faithful" (bool), "correct" (bool), "reason" (string).\n'
            "- faithful: true if factual claims in the assistant answer are supported by the Cited Evidence Snippets.\n"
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


def summarize(records: list[dict[str, Any]], *, model: str, corpus_papers: int) -> dict[str, Any]:
    ok = [r for r in records if r["error"] is None]
    ans = [r for r in ok if r["answerable"]]
    una = [r for r in ok if not r["answerable"]]

    tool_dist = Counter(t for r in ok for t in r["tool_calls"])
    latencies = [r["elapsed_s"] for r in ok]
    total_cited = sum(len(r["cited_ids"]) for r in ok)
    total_hallu = sum(len(r["hallucinated_citations"]) for r in ok)

    ans_judged = [r for r in ans if "faithful" in r["judge"]]
    una_judged = [r for r in una if "abstained_honestly" in r["judge"]]

    return {
        "model": model,
        "corpus_papers": corpus_papers,
        "total": len(records),
        "completed": len(ok),
        "errors": len(records) - len(ok),
        "answerable_count": len(ans),
        "unanswerable_count": len(una),
        "agent_gold_evidence_hit_rate": (
            round(sum(1 for r in ans if r["agent_gold_evidence_hit"]) / len(ans), 3)
            if ans
            else 0.0
        ),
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
        "avg_cache_input_tokens": (
            round(sum(r["cache_input_tokens"] for r in ok) / len(ok), 1) if ok else 0.0
        ),
    }


async def evaluate_one(
    idx: int,
    total: int,
    item: dict,
    *,
    client: httpx.AsyncClient,
    auth: AuthClient,
    business_url: str,
    agent_url: str,
    agent_id: str,
    credential_id: str,
    provider_type: str,
    model_name: str,
    judge_model: Any,
    skip_judge: bool,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    async with sem:
        hdr = await auth.headers(client)
        tag = "ANS" if item["answerable"] else "UNA"
        session_name = f"[Eval {idx:02d} {tag}] {item['question'][:48]}"
        t0 = time.perf_counter()
        session_id = ""
        error_msg: str | None = None
        sse_stats: dict[str, Any] = {
            "iters": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_input_tokens": 0,
            "finished_reason": None,
            "stream_error": None,
        }
        trace = {
            "tool_calls": [],
            "tool_call_count": 0,
            "tool_errors": 0,
            "search_snippets": [],
            "answer_text": "",
        }
        cited_valid: list[str] = []
        hallucinated: list[str] = []
        traceable_snippets: list[str] = []

        try:
            # 1. Create real AgentScope session
            s_resp = await client.post(
                f"{agent_url}/sessions/",
                headers=hdr,
                json={
                    "agent_id": agent_id,
                    "name": session_name,
                    "chat_model_config": {
                        "type": provider_type,
                        "credential_id": credential_id,
                        "model": model_name,
                        "parameters": {},
                    },
                },
                timeout=20.0,
            )
            s_resp.raise_for_status()
            session_id = s_resp.json()["session_id"]

            # 2. Bind session to library scope via business API
            b_resp = await client.post(
                f"{business_url}/v1/session-bindings",
                headers=hdr,
                json={"session_id": session_id},
                timeout=20.0,
            )
            b_resp.raise_for_status()

            # 3. Trigger real /chat/ and stream SSE to completion
            prompt_text = (
                f'In the paper "{item["paper_title"]}", {item["question"]}\n'
                "Please answer concisely based on the paper in the library, "
                "citing supporting library evidence as [cit_xxxxxxxxxxxx]. "
                "If the paper does not report this information, state so clearly."
            )
            sse_stats = await run_chat_turn_via_sse(
                client,
                auth,
                agent_url,
                agent_id=agent_id,
                session_id=session_id,
                prompt_text=prompt_text,
            )
            if sse_stats.get("stream_error"):
                error_msg = f"stream_error: {sse_stats['stream_error']}"

            # 4. Read persisted messages via user-facing API
            hdr = await auth.headers(client)
            m_resp = await client.get(
                f"{agent_url}/sessions/{session_id}/messages",
                params={"agent_id": agent_id},
                headers=hdr,
                timeout=20.0,
            )
            m_resp.raise_for_status()
            trace = extract_from_messages(m_resp.json())

            # 5. L3 closed-world citation verification via user-facing citation API
            answer_text = trace["answer_text"]
            cited_valid = list(dict.fromkeys(CITATION_RE.findall(answer_text)))
            cited_any = list(dict.fromkeys(ANY_CIT_LIKE_RE.findall(answer_text)))
            for cid in cited_any:
                c_resp = await client.get(
                    f"{business_url}/v1/session-bindings/{session_id}/citations/{cid}",
                    headers=hdr,
                    timeout=15.0,
                )
                if c_resp.status_code == 200:
                    body = c_resp.json()
                    snip = (body.get("snippet") or "").strip()
                    if snip:
                        traceable_snippets.append(f"[{cid}] {snip}")
                else:
                    hallucinated.append(cid)
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"

        elapsed_s = time.perf_counter() - t0
        gold_hit = (
            evidence_hits_gold(trace["search_snippets"], item["gold_evidence"])
            if item["answerable"]
            else None
        )
        citation_grounded = len(hallucinated) == 0
        all_cited_traceable = len(traceable_snippets) >= len(cited_valid) and len(
            hallucinated
        ) == 0

        # 6. L4 LLM-as-Judge
        judge_res: dict[str, Any] = {}
        if not skip_judge and error_msg is None and trace["answer_text"]:
            judge_evidence = traceable_snippets or trace["search_snippets"][-8:]
            try:
                judge_res = await judge_answer(
                    judge_model, item, trace["answer_text"], judge_evidence
                )
            except Exception as exc:
                judge_res = {"judge_error": f"{type(exc).__name__}: {exc}"}

        status_tag = (
            f"hit={gold_hit} faith={judge_res.get('faithful')} corr={judge_res.get('correct')}"
            if item["answerable"]
            else f"abstain={judge_res.get('abstained_honestly')}"
        )
        print(
            f"[{idx:02d}/{total}] {tag} t={elapsed_s:.1f}s tools={trace['tool_call_count']} "
            f"cits={len(cited_valid)} hallu={len(hallucinated)} tok={sse_stats['input_tokens']} "
            f"{status_tag}" + (f" ERR={error_msg}" if error_msg else ""),
            flush=True,
        )
        return {
            "index": idx,
            "session_id": session_id,
            "paper_title": item["paper_title"],
            "question_id": item["question_id"],
            "question": item["question"],
            "answerable": item["answerable"],
            "elapsed_s": round(elapsed_s, 2),
            "error": error_msg,
            "iters": sse_stats["iters"],
            "prompt_tokens": sse_stats["input_tokens"],
            "completion_tokens": sse_stats["output_tokens"],
            "cache_input_tokens": sse_stats["cache_input_tokens"],
            "tool_calls": trace["tool_calls"],
            "tool_call_count": trace["tool_call_count"],
            "tool_errors": trace["tool_errors"],
            "cited_ids": cited_valid,
            "hallucinated_citations": hallucinated,
            "citation_grounded": citation_grounded,
            "all_cited_traceable": all_cited_traceable,
            "agent_gold_evidence_hit": gold_hit,
            "judge": judge_res,
            "answer_text": trace["answer_text"],
        }


async def run_all(args: argparse.Namespace) -> dict[str, Any]:
    payload = json.loads(args.data.read_text(encoding="utf-8"))
    papers = payload["papers"]
    samples = sample_questions(
        papers, n_answerable=args.answerable, n_unanswerable=args.unanswerable
    )
    indexed_samples = list(enumerate(samples, start=1))
    if args.indices:
        wanted = {int(x.strip()) for x in args.indices.split(",") if x.strip()}
        indexed_samples = [(i, item) for i, item in indexed_samples if i in wanted]

    auth = AuthClient(args.business_url, args.email, args.password)
    judge_model = None if args.skip_judge else await load_deepseek_model(args.model)

    async with httpx.AsyncClient(trust_env=False, timeout=30.0) as client:
        agent_id, credential_id, provider_type = await ensure_agent_and_credential(
            client, auth, args.agent_url
        )
        if args.clean_old:
            hdr = await auth.headers(client)
            sess_resp = await client.get(
                f"{args.agent_url.rstrip('/')}/sessions/",
                params={"agent_id": agent_id},
                headers=hdr,
            )
            sess_resp.raise_for_status()
            old = [
                s
                for s in (sess_resp.json().get("sessions") or [])
                if str(s.get("name") or "").startswith("[Eval ")
            ]
            for s in old:
                sid = s["id"]
                await client.delete(
                    f"{args.agent_url.rstrip('/')}/sessions/{sid}",
                    params={"agent_id": agent_id},
                    headers=hdr,
                )
                await client.delete(
                    f"{args.business_url.rstrip('/')}/v1/session-bindings/{sid}",
                    headers=hdr,
                )
            print(f"Cleaned {len(old)} previous [Eval ...] sessions", flush=True)
        print(
            f"Running user-API E2E eval: corpus={len(papers)} papers | "
            f"selected={len(indexed_samples)}/{len(samples)} | "
            f"concurrency={args.concurrency} | agent_id={agent_id}",
            flush=True,
        )
        sem = asyncio.Semaphore(args.concurrency)
        tasks = [
            evaluate_one(
                idx,
                len(samples),
                item,
                client=client,
                auth=auth,
                business_url=args.business_url.rstrip("/"),
                agent_url=args.agent_url.rstrip("/"),
                agent_id=agent_id,
                credential_id=credential_id,
                provider_type=provider_type,
                model_name=args.model,
                judge_model=judge_model,
                skip_judge=args.skip_judge,
                sem=sem,
            )
            for idx, item in indexed_samples
        ]
        records = list(await asyncio.gather(*tasks))

    records.sort(key=lambda r: r["index"])
    summary = summarize(records, model=args.model, corpus_papers=len(papers))
    return {"summary": summary, "records": records}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--business-url", default="http://127.0.0.1:18000")
    parser.add_argument("--agent-url", default="http://127.0.0.1:18001")
    parser.add_argument("--email", default="eval@paper-agent.dev")
    parser.add_argument("--password", default="EvalPass123!")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--answerable", type=int, default=45)
    parser.add_argument("--unanswerable", type=int, default=15)
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--indices", default="", help="Comma-separated 1-based question indices to re-run")
    parser.add_argument("--clean-old", action="store_true", help="Delete previous [Eval ...] sessions before running")
    parser.add_argument("--skip-judge", action="store_true")
    parser.add_argument(
        "--out",
        type=Path,
        default=BACKEND_ROOT / ".var/eval/agent_api_281_60q_flash.json",
    )
    args = parser.parse_args()

    result = asyncio.run(run_all(args))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print("\n=== SUMMARY ===")
    print(json.dumps(result["summary"], ensure_ascii=False, indent=2))
    print(f"saved {args.out}")


if __name__ == "__main__":
    main()
