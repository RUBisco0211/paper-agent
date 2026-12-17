"""Retrieval evaluation on a Qasper subset against fixed channel configs.

Builds a throwaway library from Qasper ``full_text`` (one chunk per paragraph),
then measures whether ``search_papers``-grade retrieval returns the annotated
evidence. This isolates retrieval and reranking from PDF parsing.

Usage (dedicated eval database; it is truncated):
    DATABASE_URL=postgresql+psycopg://user:pw@127.0.0.1:5432/paper_agent_eval \
    EMBEDDING_API_URL=https://api.siliconflow.cn/v1 EMBEDDING_API_KEY=sk-... \
      uv run python scripts/eval_qasper.py --data .var/eval/qasper_validation_40.json

Metrics: Hit@5, EvidenceRecall@5, EvidenceRecall@20, MRR@10, nDCG@10, P50/P95
latency, plus evidence-alignment coverage. Without an embedding key only the
keyword channel runs; dense/hybrid rows are skipped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
DEFAULT_DATA = BACKEND_ROOT / ".var/eval/qasper_validation_40.json"
RRF_K = 60
CANDIDATES = 20


def normalize(value: str) -> str:
    # Qasper marks table/figure evidence with a "FLOAT SELECTED:" prefix that
    # the indexed caption does not carry; drop it before comparing.
    value = re.sub(r"^float selected:\s*", "", value.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value.lower()).strip()


def is_relevant(unit: str, gold: list[str]) -> bool:
    text = normalize(unit)
    return any(normalize(g) in text for g in gold)


# --- database bootstrap ---------------------------------------------------
def ensure_database(url: str) -> None:
    parsed = make_url(url)
    database = parsed.database
    if not database:
        raise SystemExit("DATABASE_URL has no database name")
    if "eval" not in database and "--force" not in sys.argv:
        raise SystemExit(
            "refusing to truncate non-eval database "
            f"{database!r}; pass --force to override"
        )
    admin = create_engine(parsed.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": database},
            ).scalar()
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()


def migrate(url: str) -> None:
    from alembic.config import Config

    from alembic import command

    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine.dispose()
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")


def truncate_all(engine) -> None:
    tables = [
        name
        for name in inspect(engine).get_table_names(schema="public")
        if name != "alembic_version"
    ]
    if not tables:
        return
    quoted = ", ".join(f'"{name}"' for name in tables)
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE {quoted} RESTART IDENTITY CASCADE"))


# --- seeding --------------------------------------------------------------
def seed(
    session, papers: list[dict], chunking: str = "paragraph"
) -> tuple[UUID, list[UUID], int, dict[UUID, list[str]]]:
    from app.auth.repo import UserRecord
    from app.library.repo import PaperRepository
    from app.retrieval.domain import ChunkDraft
    from app.retrieval.repo import ChunkRepository

    user = UserRecord(email="eval@qasper.local", password_hash="x", display_name="Eval")
    session.add(user)
    session.flush()

    papers_repo = PaperRepository(session)
    chunks_repo = ChunkRepository(session)
    paper_ids: list[UUID] = []
    chunk_texts: dict[UUID, list[str]] = {}
    chunk_count = 0
    for paper in papers:
        record = papers_repo.get_or_add_paper(
            file_hash=hashlib.sha256(paper["id"].encode()).hexdigest(),
            byte_size=0,
            page_count=max(1, len(paper["sections"])),
        )
        papers_repo.set_paper_metadata(
            record.id,
            bibliographic={
                "title": paper["title"],
                "authors": [],
                "year": None,
                "venue": None,
            },
            metadata_sources=["qasper"],
        )
        papers_repo.add_user_paper(user_id=user.id, paper_id=record.id)

        drafts: list[ChunkDraft] = []
        if chunking == "merged":
            from app.literature_support.importing.chunks import build_chunks

            content_list: list[dict] = []
            for section_index, section in enumerate(paper["sections"]):
                content_list.append(
                    {
                        "type": "heading",
                        "text": section["section_name"],
                        "text_level": 1,
                        "page_idx": section_index,
                    }
                )
                for paragraph in section["paragraphs"]:
                    if paragraph and paragraph.strip():
                        content_list.append(
                            {
                                "type": "text",
                                "text": paragraph,
                                "page_idx": section_index,
                            }
                        )
            drafts = build_chunks(content_list, target_tokens=512, max_chars=4000)
            position = len(drafts)
        else:
            position = 0
            for section_index, section in enumerate(paper["sections"]):
                for paragraph in section["paragraphs"]:
                    content = (paragraph or "").strip()
                    if not content:
                        continue
                    drafts.append(
                        ChunkDraft(
                            chunk_index=position,
                            content=content,
                            title_path=section["section_name"],
                            page_start=section_index + 1,
                            page_end=section_index + 1,
                            block_ids=[position],
                        )
                    )
                    position += 1
        for caption in paper.get("captions") or []:
            content = (caption or "").strip()
            if not content:
                continue
            drafts.append(
                ChunkDraft(
                    chunk_index=position,
                    content=content,
                    title_path="Figure/Table",
                    block_ids=[position],
                )
            )
            position += 1
        chunks_repo.replace_chunks(paper_id=record.id, drafts=drafts)
        chunk_count += len(drafts)
        chunk_texts[record.id] = [draft.content for draft in drafts]
        paper_ids.append(record.id)
    session.commit()
    return user.id, paper_ids, chunk_count, chunk_texts


def embed_chunks(session, paper_ids: list[UUID], api_key: str) -> str:
    from app.literature_support.embedding import build_embedding_adapter
    from app.retrieval.repo import ChunkRepository

    adapter = build_embedding_adapter(api_key=api_key)
    repository = ChunkRepository(session)
    for paper_id in paper_ids:
        pending = repository.pending_embedding_chunks(paper_id)
        if not pending:
            continue
        vectors = adapter.embed_documents([chunk.content for chunk in pending])
        for chunk, vector in zip(pending, vectors, strict=True):
            repository.set_embedding(
                chunk_id=chunk.id, embedding=vector, model=adapter.model
            )
        session.commit()
    return adapter.model


# --- channel runners ------------------------------------------------------
def _units(*items) -> list[str]:
    from app.retrieval.domain import ChunkMatch, Evidence

    result = []
    for item in items:
        if isinstance(item, ChunkMatch):
            result.append(item.chunk.content)
        elif isinstance(item, Evidence):
            result.append(item.snippet)
    return result


def run_keyword(chunks, paper_ids, query: str) -> list[str]:
    return _units(
        *chunks.search_keyword(paper_ids=paper_ids, query=query, limit=CANDIDATES)
    )


def run_vector(chunks, paper_ids, query: str, adapter) -> list[str]:
    vector = adapter.embed_query(query)
    return _units(
        *chunks.search_vector(
            paper_ids=paper_ids,
            embedding=vector,
            model=adapter.model,
            limit=CANDIDATES,
        )
    )


def _rerank_with_retry(rerank, query: str, docs: list[str]) -> list[float] | None:
    from app.literature_support.evidence.rerank import RerankUnavailable

    for attempt in range(3):
        try:
            return rerank.rerank(query, docs)
        except RerankUnavailable as exc:
            if attempt == 2:
                print(f"warning: rerank failed after 3 attempts ({exc}); falling back")
                return None
            time.sleep(1.0 * (2**attempt))
    return None


def run_hybrid(chunks, paper_ids, query: str, adapter=None, rerank=None) -> list[str]:
    from app.literature_support.evidence.ranking import (
        apply_budgets,
        reciprocal_rank_fusion,
    )
    from app.literature_support.evidence.rerank import apply_relevance

    keyword = chunks.search_keyword(paper_ids=paper_ids, query=query, limit=CANDIDATES)
    vector = []
    if adapter is not None:
        vector = chunks.search_vector(
            paper_ids=paper_ids,
            embedding=adapter.embed_query(query),
            model=adapter.model,
            limit=CANDIDATES,
        )
    fused = reciprocal_rank_fusion(keyword, vector, k=RRF_K)
    if rerank is not None and fused:
        head = fused[:CANDIDATES]
        scores = _rerank_with_retry(rerank, query, [item.snippet for item in head])
        if scores is not None:
            fused = apply_relevance(head, scores) + fused[CANDIDATES:]
    evidence = apply_budgets(
        fused,
        max_evidence=CANDIDATES,
        max_per_paper=10_000,
        merge_adjacent=False,
    )
    return _units(*evidence)


# --- metrics --------------------------------------------------------------
def _evidence_recall(units: list[str], gold: list[str], k: int) -> float:
    if not gold:
        return 0.0
    found = sum(
        1
        for paragraph in gold
        if any(normalize(paragraph) in normalize(u) for u in units[:k])
    )
    return found / len(gold)


def score(units: list[str], gold: list[str]) -> dict:
    top = units[:10]
    relevance = [is_relevant(unit, gold) for unit in top]
    first = next((index for index, hit in enumerate(relevance) if hit), None)
    dcg = sum(1.0 / math.log2(i + 2) for i, hit in enumerate(relevance) if hit)
    ideal = sum(1.0 / math.log2(i + 2) for i in range(min(len(gold), 10)))
    return {
        "hit@5": 1.0 if any(relevance[:5]) else 0.0,
        "evidence_recall@5": _evidence_recall(units, gold, 5),
        "evidence_recall@20": _evidence_recall(units, gold, 20),
        "mrr@10": 0.0 if first is None else 1.0 / (first + 1),
        "ndcg@10": dcg / ideal if ideal else 0.0,
    }


def _percentile(values: list[float], p: int) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(p / 100 * len(ordered)) - 1))
    return ordered[index]


def aggregate(records: list[dict], latencies: list[float]) -> dict:
    count = len(records)
    return {
        "questions": count,
        "hit@5": sum(r["hit@5"] for r in records) / count,
        "evidence_recall@5": sum(r["evidence_recall@5"] for r in records) / count,
        "evidence_recall@20": sum(r["evidence_recall@20"] for r in records) / count,
        "mrr@10": sum(r["mrr@10"] for r in records) / count,
        "ndcg@10": sum(r["ndcg@10"] for r in records) / count,
        "p50_ms": _percentile(latencies, 50),
        "p95_ms": _percentile(latencies, 95),
    }


def alignment_coverage(
    papers: list[dict],
    paper_ids: list[UUID],
    chunk_texts: dict[UUID, list[str]],
) -> dict:
    """How much of the annotated evidence exists in the indexed corpus at all."""
    id_by_paper = {paper["id"]: paper_ids[index] for index, paper in enumerate(papers)}
    total = aligned = questions = fully = 0
    for paper in papers:
        texts = [normalize(t) for t in chunk_texts[id_by_paper[paper["id"]]]]
        for question in paper["questions"]:
            if not question["answerable"] or not question["gold_evidence"]:
                continue
            questions += 1
            hits = [
                any(normalize(paragraph) in text for text in texts)
                for paragraph in question["gold_evidence"]
            ]
            total += len(hits)
            aligned += sum(hits)
            if all(hits):
                fully += 1
    return {
        "questions": questions,
        "gold_paragraphs": total,
        "aligned_paragraphs": aligned,
        "coverage": aligned / total if total else 0.0,
        "all_gold_aligned_rate": fully / questions if questions else 0.0,
    }


class _CachingEmbedder:
    """Cache query vectors across ablation arms so each unique query embeds once."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.model = inner.model
        self._cache: dict[str, list[float]] = {}

    def embed_query(self, query: str) -> list[float]:
        if query in self._cache:
            return self._cache[query]
        for attempt in range(3):
            try:
                vec = self._inner.embed_query(query)
                self._cache[query] = vec
                return vec
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(1.0 * (2**attempt))
        raise RuntimeError("unreachable")


def evaluate(
    session,
    papers: list[dict],
    paper_ids: list[UUID],
    chunk_texts: dict[UUID, list[str]],
    api_key: str | None,
    query_field: str,
) -> dict:
    from app.literature_support.embedding import build_embedding_adapter
    from app.literature_support.rerank import build_rerank_adapter
    from app.retrieval.repo import ChunkRepository

    chunks = ChunkRepository(session)
    adapter = (
        _CachingEmbedder(build_embedding_adapter(api_key=api_key)) if api_key else None
    )
    rerank = build_rerank_adapter(api_key=api_key) if api_key else None

    records: dict[str, dict[str, list[dict]]] = {"per-paper": {}, "library": {}}
    latencies: dict[str, dict[str, list[float]]] = {"per-paper": {}, "library": {}}
    raw: list[dict] = []

    def timed(name, scope, paper, question, gold, runner):
        started = time.perf_counter()
        units = runner()
        elapsed_ms = (time.perf_counter() - started) * 1000
        metrics = score(units, gold)
        records[scope].setdefault(name, []).append(metrics)
        latencies[scope].setdefault(name, []).append(elapsed_ms)
        raw.append(
            {
                "scope": scope,
                "config": name,
                "paper_id": paper["id"],
                "question_id": question["id"],
                **metrics,
                "latency_ms": elapsed_ms,
            }
        )

    id_by_paper = {paper["id"]: paper_ids[index] for index, paper in enumerate(papers)}
    for paper in papers:
        per_paper_ids = [id_by_paper[paper["id"]]]
        for question in paper["questions"]:
            if not question["answerable"] or not question["gold_evidence"]:
                continue
            gold = question["gold_evidence"]
            query = question[query_field]

            timed(
                "keyword",
                "per-paper",
                paper,
                question,
                gold,
                lambda q=query, ids=per_paper_ids: run_keyword(chunks, ids, q),
            )
            timed(
                "keyword",
                "library",
                paper,
                question,
                gold,
                lambda q=query: run_keyword(chunks, paper_ids, q),
            )
            if adapter is not None:
                timed(
                    "vector",
                    "per-paper",
                    paper,
                    question,
                    gold,
                    lambda q=query, ids=per_paper_ids: run_vector(
                        chunks, ids, q, adapter
                    ),
                )
                timed(
                    "hybrid",
                    "per-paper",
                    paper,
                    question,
                    gold,
                    lambda q=query, ids=per_paper_ids: run_hybrid(
                        chunks, ids, q, adapter
                    ),
                )
                timed(
                    "hybrid+rerank",
                    "per-paper",
                    paper,
                    question,
                    gold,
                    lambda q=query, ids=per_paper_ids: run_hybrid(
                        chunks, ids, q, adapter, rerank
                    ),
                )
                timed(
                    "vector",
                    "library",
                    paper,
                    question,
                    gold,
                    lambda q=query: run_vector(chunks, paper_ids, q, adapter),
                )
                timed(
                    "hybrid",
                    "library",
                    paper,
                    question,
                    gold,
                    lambda q=query: run_hybrid(chunks, paper_ids, q, adapter),
                )
                timed(
                    "hybrid+rerank",
                    "library",
                    paper,
                    question,
                    gold,
                    lambda q=query: run_hybrid(chunks, paper_ids, q, adapter, rerank),
                )

    aggregates = {
        scope: {
            name: aggregate(records[scope][name], latencies[scope][name])
            for name in records[scope]
        }
        for scope in records
    }
    return {
        "query_field": query_field,
        "alignment": alignment_coverage(papers, paper_ids, chunk_texts),
        "per-paper": aggregates["per-paper"],
        "library": aggregates["library"],
        "raw": raw,
    }


def render(results: dict) -> str:
    lines = []
    for scope in ("per-paper", "library"):
        lines.append(f"### {scope}")
        lines.append("")
        lines.append(
            "| config | q | Hit@5 | EvRec@5 | Recall@20 | MRR@10 | "
            "nDCG@10 | P50 | P95 |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for name, m in results[scope].items():
            lines.append(
                "| {name} | {q} | {hit:.3f} | {rec5:.3f} | {rec20:.3f} | "
                "{mrr:.3f} | {ndcg:.3f} | {p50:.0f}ms | {p95:.0f}ms |".format(
                    name=name,
                    q=m["questions"],
                    hit=m["hit@5"],
                    rec5=m["evidence_recall@5"],
                    rec20=m["evidence_recall@20"],
                    mrr=m["mrr@10"],
                    ndcg=m["ndcg@10"],
                    p50=m["p50_ms"],
                    p95=m["p95_ms"],
                )
            )
        lines.append("")
    a = results["alignment"]
    lines.append(
        "### evidence alignment: "
        f"{a['aligned_paragraphs']}/{a['gold_paragraphs']} paragraphs "
        f"({a['coverage']:.3f}); all-gold-aligned questions "
        f"{a['all_gold_aligned_rate']:.3f} ({a['questions']} questions)"
    )
    return "\n".join(lines)


def load_existing(
    session, papers: list[dict]
) -> tuple[list[UUID], int, dict[UUID, list[str]]]:
    from app.library.repo import PaperRecord
    from app.retrieval.repo import ChunkRecord

    hashes = {
        hashlib.sha256(paper["id"].encode()).hexdigest(): paper["id"]
        for paper in papers
    }
    rows = (
        session.query(PaperRecord)
        .filter(PaperRecord.file_hash.in_(list(hashes.keys())))
        .all()
    )
    by_hash = {row.file_hash: row.id for row in rows}
    paper_ids = [
        by_hash[hashlib.sha256(paper["id"].encode()).hexdigest()] for paper in papers
    ]
    chunk_texts: dict[UUID, list[str]] = {}
    chunk_count = 0
    for pid in paper_ids:
        crows = (
            session.query(ChunkRecord.content)
            .filter(ChunkRecord.paper_id == pid)
            .order_by(ChunkRecord.chunk_index)
            .all()
        )
        texts = [r[0] for r in crows]
        chunk_texts[pid] = texts
        chunk_count += len(texts)
    return paper_ids, chunk_count, chunk_texts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--query-field", choices=("question", "search_query"), default="search_query"
    )
    parser.add_argument(
        "--chunking", choices=("paragraph", "merged"), default="paragraph"
    )
    parser.add_argument("--reuse-db", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    from app.platform.config import settings

    url = settings.database_url
    ensure_database(url)
    migrate(url)

    from app.platform.database import SessionLocal, engine

    payload = json.loads(args.data.read_text(encoding="utf-8"))
    papers = payload["papers"]

    out = args.out or (
        BACKEND_ROOT / f".var/eval/results_{args.query_field}_{args.chunking}.json"
    )
    raw_out = out.with_name(out.stem + "_raw.json")

    with SessionLocal() as session:
        api_key = settings.embedding_api_key
        if args.reuse_db:
            paper_ids, chunk_count, chunk_texts = load_existing(session, papers)
        else:
            truncate_all(engine)
            _user_id, paper_ids, chunk_count, chunk_texts = seed(
                session, papers, args.chunking
            )
            if api_key:
                embed_chunks(session, paper_ids, api_key)
        print(
            f"seeded papers={len(papers)} chunks={chunk_count} "
            f"embedding={'on' if api_key else 'off'} "
            f"query={args.query_field} chunking={args.chunking}"
        )
        results = evaluate(
            session, papers, paper_ids, chunk_texts, api_key, args.query_field
        )

    raw = results.pop("raw")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    raw_out.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    print(render(results))
    print(f"saved {out} and {raw_out}")


if __name__ == "__main__":
    main()
