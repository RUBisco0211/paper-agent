"""Compare PaperAgent 0100 academic compaction vs default generic compaction.

Constructs a realistic multi-paper long reading session (6 papers, 12 registered
citations across 4 ``search_papers`` tool results + follow-up discussion turns),
triggers context compression under a bounded window, and measures:

1. Context compression ratio (chars before vs summary+context after).
2. Deterministic citation ID retention rate in compressed state (summary + context).
3. Post-compaction recall on 6 targeted follow-up probes (facts + exact cit_ IDs).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

from agentscope.agent import Agent, ContextConfig
from agentscope.message import (
    AssistantMsg,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    ToolResultState,
    UserMsg,
)
from agentscope.tool import Toolkit

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.eval_agent_e2e import _extract_text, load_deepseek_model

CITATION_RE = re.compile(r"\bcit_[0-9a-f]{12}\b")

SEED_CITATIONS = [
    {
        "citation_id": "cit_1111aaaa0001",
        "paper_id": "00000000-0000-0000-0000-000000000001",
        "paper_title": "Sparse Attention for Long Scientific Documents",
        "page_start": 4,
        "page_end": 4,
        "title_path": "3.2 Block-Sparse Pattern",
        "snippet": "Block-sparse attention achieves 87.4 F1 on Qasper with 3.2x lower KV-cache memory at 32k context length.",
    },
    {
        "citation_id": "cit_2222bbbb0002",
        "paper_id": "00000000-0000-0000-0000-000000000001",
        "paper_title": "Sparse Attention for Long Scientific Documents",
        "page_start": 7,
        "page_end": 7,
        "title_path": "5.1 Ablations",
        "snippet": "Removing global summary tokens drops multi-hop evidence recall from 81.2% to 68.5% in Table 3.",
    },
    {
        "citation_id": "cit_3333cccc0003",
        "paper_id": "00000000-0000-0000-0000-000000000002",
        "paper_title": "Hybrid Reranking in Biomedical Literature QA",
        "page_start": 5,
        "page_end": 6,
        "title_path": "4.2 Reranker Results",
        "snippet": "Adding BGE-Reranker-v2-M3 on top of RRF(k=60) lifts nDCG@10 from 0.614 to 0.728 at +145ms median latency.",
    },
    {
        "citation_id": "cit_4444dddd0004",
        "paper_id": "00000000-0000-0000-0000-000000000002",
        "paper_title": "Hybrid Reranking in Biomedical Literature QA",
        "page_start": 8,
        "page_end": 8,
        "title_path": "4.4 Failure Modes",
        "snippet": "Cross-encoder reranking degrades by 2.1 points when table captions are stripped from chunk metadata.",
    },
    {
        "citation_id": "cit_5555eeee0005",
        "paper_id": "00000000-0000-0000-0000-000000000003",
        "paper_title": "Faithful Citation Generation in Scientific Agents",
        "page_start": 9,
        "page_end": 9,
        "title_path": "6.1 Grounding Audit",
        "snippet": "Closed-world citation registration eliminates fabricated reference IDs (0.0% vs 11.8% unconstrained baseline).",
    },
    {
        "citation_id": "cit_6666ffff0006",
        "paper_id": "00000000-0000-0000-0000-000000000003",
        "paper_title": "Faithful Citation Generation in Scientific Agents",
        "page_start": 11,
        "page_end": 11,
        "title_path": "6.3 Abstention",
        "snippet": "Explicit unanswerable instructions raise honest abstention from 54.0% to 88.5% on Qasper unanswerable questions.",
    },
    {
        "citation_id": "cit_7777a1b20007",
        "paper_id": "00000000-0000-0000-0000-000000000004",
        "paper_title": "Layout-Aware PDF Chunking for Scholarly RAG",
        "page_start": 3,
        "page_end": 4,
        "title_path": "2.3 Merging Heuristic",
        "snippet": "Heading-aware 512-token merging improves evidence alignment coverage from 79.3% to 94.6% over fixed-window splitting.",
    },
    {
        "citation_id": "cit_8888c3d40008",
        "paper_id": "00000000-0000-0000-0000-000000000004",
        "paper_title": "Layout-Aware PDF Chunking for Scholarly RAG",
        "page_start": 6,
        "page_end": 6,
        "title_path": "4.1 Formula Preservation",
        "snippet": "Keeping inline LaTeX formulas intact reduces math-question error rate by 19.4%.",
    },
    {
        "citation_id": "cit_9999e5f60009",
        "paper_id": "00000000-0000-0000-0000-000000000005",
        "paper_title": "Query Rewriting for Multi-Hop Paper Search",
        "page_start": 2,
        "page_end": 3,
        "title_path": "3.1 Decomposition",
        "snippet": "Decomposing multi-constraint user questions into 2.3 focused sub-queries raises Recall@10 by +9.7 points.",
    },
    {
        "citation_id": "cit_aaaa12340010",
        "paper_id": "00000000-0000-0000-0000-000000000005",
        "paper_title": "Query Rewriting for Multi-Hop Paper Search",
        "page_start": 7,
        "page_end": 7,
        "title_path": "5.2 Latency Tradeoff",
        "snippet": "Iterative rewriting adds 1.8s median wall-clock time per turn on 7B-class models.",
    },
    {
        "citation_id": "cit_bbbb56780011",
        "paper_id": "00000000-0000-0000-0000-000000000006",
        "paper_title": "Multimodal Figure Understanding in Literature Agents",
        "page_start": 5,
        "page_end": 5,
        "title_path": "4.1 Chart Extraction",
        "snippet": "Passing cropped figure images improves numerical chart QA accuracy from 41.0% (caption-only) to 76.2%.",
    },
    {
        "citation_id": "cit_cccc90120012",
        "paper_id": "00000000-0000-0000-0000-000000000006",
        "paper_title": "Multimodal Figure Understanding in Literature Agents",
        "page_start": 9,
        "page_end": 9,
        "title_path": "5.3 Token Cost",
        "snippet": "Lazy figure loading (only on explicit block_id read) cuts vision token cost by 83.0% compared to eager page images.",
    },
]

PROBES = [
    {
        "id": "p1_sparse_cit",
        "question": "What is the exact citation ID for the block-sparse attention F1 / KV-cache result in 'Sparse Attention for Long Scientific Documents'?",
        "expected_facts": ["cit_1111aaaa0001"],
        "expected_cit": "cit_1111aaaa0001",
    },
    {
        "id": "p2_failure_mode_cit",
        "question": "In 'Hybrid Reranking in Biomedical Literature QA', what is the exact citation ID for the failure mode when table captions are stripped?",
        "expected_facts": ["cit_4444dddd0004"],
        "expected_cit": "cit_4444dddd0004",
    },
    {
        "id": "p3_abstention_cit",
        "question": "What is the exact citation ID for the honest abstention result in 'Faithful Citation Generation in Scientific Agents'?",
        "expected_facts": ["cit_6666ffff0006"],
        "expected_cit": "cit_6666ffff0006",
    },
    {
        "id": "p4_chunking_cit",
        "question": "In 'Layout-Aware PDF Chunking for Scholarly RAG', what is the exact citation ID for the heading-aware merging coverage result?",
        "expected_facts": ["cit_7777a1b20007"],
        "expected_cit": "cit_7777a1b20007",
    },
    {
        "id": "p5_multimodal_cit",
        "question": "What is the exact citation ID for the lazy figure loading vision token cost reduction in 'Multimodal Figure Understanding in Literature Agents'?",
        "expected_facts": ["cit_cccc90120012"],
        "expected_cit": "cit_cccc90120012",
    },
    {
        "id": "p6_constraint",
        "question": "Earlier I set a strict output constraint for our final survey table. What was that constraint, and which paper had NO parsed full text available?",
        "expected_facts": ["english", "3 columns", "legacy"],
        "expected_cit": None,
    },
]


def build_synthetic_history() -> list[Any]:
    filler = (
        "Background methodological discussion covering token budgets, chunk boundary "
        "alignment, evaluation protocol reproducibility, and cross-domain transferability "
        "across NLP and biomedical benchmarks. "
    ) * 14

    msgs: list[Any] = [
        UserMsg(
            name="user",
            content=(
                "I am writing a literature survey across 6 papers. Strict constraint for "
                "our final survey table: keep it in English with at most 3 columns. Also "
                "note that 'Legacy OCR Paper (2018)' has no parsed full text available."
            ),
        ),
    ]

    # 4 search_papers rounds returning 3 citations each (12 total), where assistant
    # summarizes high-level takeaways without repeating every single cit_ ID verbatim.
    for batch_idx in range(4):
        batch = SEED_CITATIONS[batch_idx * 3 : (batch_idx + 1) * 3]
        call_id = f"call_{batch_idx + 1}"
        msgs.append(
            AssistantMsg(
                name="EvalReader",
                content=[
                    ToolCallBlock(
                        id=call_id,
                        name="search_papers",
                        input=json.dumps({"query": f"survey batch {batch_idx + 1}"}),
                    )
                ],
            )
        )
        msgs.append(
            AssistantMsg(
                name="EvalReader",
                content=[
                    ToolResultBlock(
                        id=call_id,
                        name="search_papers",
                        state=ToolResultState.SUCCESS,
                        output=[
                            TextBlock(
                                text=json.dumps(
                                    {"status": "ok", "evidence": batch},
                                    ensure_ascii=False,
                                )
                            )
                        ],
                    )
                ],
            )
        )
        msgs.append(
            AssistantMsg(
                name="EvalReader",
                content=[
                    TextBlock(
                        text=(
                            f"Reviewed batch {batch_idx + 1} covering "
                            f"{', '.join(sorted({c['paper_title'] for c in batch}))}. "
                            f"Key findings noted. {filler[:500]}"
                        )
                    )
                ],
            )
        )

    for i in range(1, 5):
        msgs.append(
            UserMsg(
                name="user",
                content=f"Discussion turn {i}: compare deployment tradeoffs for single-node Docker Compose. {filler[:500]}",
            )
        )
        msgs.append(
            AssistantMsg(
                name="EvalReader",
                content=[
                    TextBlock(
                        text=f"Deployment note {i}: single-node PostgreSQL + pgvector is sufficient at thousand-paper scale. {filler}"
                    )
                ],
            )
        )
    return msgs


def _state_text(agent: Any) -> str:
    parts: list[str] = []
    summary = getattr(agent.state, "summary", None)
    if isinstance(summary, str) and summary:
        parts.append(summary)
    elif isinstance(summary, list):
        for b in summary:
            if isinstance(b, TextBlock):
                parts.append(b.text)
    for msg in getattr(agent.state, "context", []) or []:
        content = getattr(msg, "content", "")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, TextBlock):
                    parts.append(b.text)
                elif isinstance(b, ToolResultBlock):
                    out_items = b.output if isinstance(b.output, list) else [b.output]
                    for sub in out_items:
                        if isinstance(sub, TextBlock):
                            parts.append(sub.text)
                        elif isinstance(sub, str):
                            parts.append(sub)
    return "\n".join(parts)


async def run_variant(model: Any, variant: str) -> dict[str, Any]:
    from agent_service.compaction import (
        PaperCompactionMiddleware,
        build_paper_context_config,
    )

    orig_size = getattr(model, "context_size", 128_000)
    model.context_size = 5_000
    try:
        if variant == "paper_0100":
            cfg = build_paper_context_config(
                model,
                ContextConfig(
                    trigger_ratio=0.55,
                    reserve_ratio=0.15,
                    context_buffer_ratio=0.10,
                ),
            )
            agent = Agent(
                name="EvalReader",
                system_prompt="You are a rigorous academic literature assistant.",
                model=model,
                toolkit=Toolkit(),
                offloader=None,
                context_config=cfg,
                middlewares=[PaperCompactionMiddleware()],
            )
        else:
            cfg = ContextConfig(
                trigger_ratio=0.55,
                reserve_ratio=0.15,
                context_buffer_ratio=0.10,
            )
            agent = Agent(
                name="EvalReader",
                system_prompt="You are a rigorous academic literature assistant.",
                model=model,
                toolkit=Toolkit(),
                offloader=None,
                context_config=cfg,
            )

        history = build_synthetic_history()
        chars_before = sum(len(str(getattr(m, "content", ""))) for m in history)
        agent.state.context = list(history)

        await agent.reply(
            UserMsg(
                name="user",
                content="Acknowledge that you are ready for my verification questions.",
            )
        )
        compressed_text = _state_text(agent)
        chars_after = len(compressed_text)
        expected_cits = {c["citation_id"] for c in SEED_CITATIONS}
        retained_cits = sorted(expected_cits & set(CITATION_RE.findall(compressed_text)))

        snap_ctx = list(agent.state.context)
        snap_sum = agent.state.summary
        probe_results = []
        for probe in PROBES:
            agent.state.context = list(snap_ctx)
            agent.state.summary = snap_sum
            reply = await agent.reply(UserMsg(name="user", content=probe["question"]))
            ans = _extract_text(reply)
            ans_low = ans.lower()
            facts_hit = all(f.lower() in ans_low for f in probe["expected_facts"])
            cit_hit = (
                True
                if probe["expected_cit"] is None
                else probe["expected_cit"] in ans
            )
            probe_results.append(
                {
                    "id": probe["id"],
                    "facts_hit": facts_hit,
                    "cit_hit": cit_hit,
                    "passed": facts_hit and cit_hit,
                    "answer_preview": ans[:240],
                }
            )
    finally:
        model.context_size = orig_size

    cit_probes = [p for p, spec in zip(probe_results, PROBES) if spec["expected_cit"]]
    return {
        "variant": variant,
        "chars_before": chars_before,
        "chars_after": chars_after,
        "compression_ratio": round(chars_after / max(chars_before, 1), 3),
        "retained_cits_count": len(retained_cits),
        "total_seed_cits": len(SEED_CITATIONS),
        "context_cit_retention_rate": round(len(retained_cits) / len(SEED_CITATIONS), 3),
        "probe_fact_recall_rate": round(
            sum(1 for p in probe_results if p["facts_hit"]) / len(probe_results), 3
        ),
        "probe_cit_recall_rate": round(
            sum(1 for p in cit_probes if p["cit_hit"]) / len(cit_probes), 3
        ),
        "probe_full_pass_rate": round(
            sum(1 for p in probe_results if p["passed"]) / len(probe_results), 3
        ),
        "probes": probe_results,
    }


async def run_all(model_name: str) -> dict[str, Any]:
    model = await load_deepseek_model(model_name)
    default_res = await run_variant(model, "default_generic")
    paper_res = await run_variant(model, "paper_0100")
    return {"model": model_name, "default_generic": default_res, "paper_0100": paper_res}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default="deepseek-chat")
    parser.add_argument(
        "--out", type=Path, default=BACKEND_ROOT / ".var/eval/compaction_eval.json"
    )
    args = parser.parse_args()

    result = asyncio.run(run_all(args.model))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for k in ("default_generic", "paper_0100"):
        r = result[k]
        print(
            f"{k:16s} | ratio={r['compression_ratio']:.3f} "
            f"ctx_cit={r['retained_cits_count']}/{r['total_seed_cits']} ({r['context_cit_retention_rate']:.3f}) "
            f"fact_rec={r['probe_fact_recall_rate']:.3f} "
            f"cit_rec={r['probe_cit_recall_rate']:.3f} "
            f"full_pass={r['probe_full_pass_rate']:.3f}"
        )
    print(f"saved {args.out}")


if __name__ == "__main__":
    main()
