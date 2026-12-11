"""Diagnose why library-scope recall is low on the Qasper merged corpus.

Reads the already-seeded `paper_agent_eval` database and reports, per question:
paper-level hit, paragraph-level recall at several cutoffs, the rank of the
first correct chunk, candidate diversity, and which channel finds the gold.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from sqlalchemy import select

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.library.repo import PaperRepository  # noqa: E402
from app.literature_support.embedding import build_embedding_adapter  # noqa: E402
from app.literature_support.evidence.ranking import reciprocal_rank_fusion  # noqa: E402
from app.platform.config import settings  # noqa: E402
from app.platform.database import SessionLocal  # noqa: E402
from app.retrieval.repo import ChunkRecord, ChunkRepository  # noqa: E402

DATA = BACKEND_ROOT / ".var/eval/qasper_validation_40.json"
CUTOFFS = (5, 10, 20, 50, 100)


def normalize(value: str) -> str:
    value = re.sub(r"^float selected:\s*", "", value.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", value.lower()).strip()


def _text(match) -> str:
    content = getattr(match, "snippet", None)
    if content is None:
        content = match.chunk.content
    return content


def first_relevant_rank(matches, gold) -> int | None:
    for index, match in enumerate(matches, start=1):
        text = normalize(_text(match))
        if any(normalize(g) in text for g in gold):
            return index
    return None


def first_paper_rank(matches, paper_id, paper_of) -> int | None:
    for index, match in enumerate(matches, start=1):
        if paper_of(match) == paper_id:
            return index
    return None


def recall_at(matches, gold, k: int) -> float:
    found = set()
    for match in matches[:k]:
        text = normalize(_text(match))
        for index, paragraph in enumerate(gold):
            if normalize(paragraph) in text:
                found.add(index)
    return len(found) / len(gold) if gold else 0.0


def main() -> None:
    papers = json.loads(DATA.read_text(encoding="utf-8"))["papers"]
    with SessionLocal() as session:
        repository = PaperRepository(session)
        chunks = ChunkRepository(session)
        paper_ids = {}
        for paper in papers:
            record = repository.get_paper_by_hash(
                hashlib.sha256(paper["id"].encode()).hexdigest()
            )
            if record is not None:
                paper_ids[paper["id"]] = record.id
        scope = list(paper_ids.values())
        adapter = build_embedding_adapter(api_key=settings.embedding_api_key)
        chunk_paper = {
            record.id: record.paper_id
            for record in session.scalars(select(ChunkRecord))
        }

        def paper_of(match):
            if hasattr(match, "chunk"):
                return match.chunk.paper_id
            return chunk_paper[match.chunk_ids[0]]

        rows = []
        for paper in papers:
            correct = paper_ids[paper["id"]]
            for question in paper["questions"]:
                if not question["answerable"] or not question["gold_evidence"]:
                    continue
                gold = question["gold_evidence"]
                vector = adapter.embed_query(question["question"])
                vmatches = chunks.search_vector(
                    paper_ids=scope,
                    embedding=vector,
                    model=adapter.model,
                    limit=100,
                )
                kmatches = chunks.search_keyword(
                    paper_ids=scope, query=question["question"], limit=100
                )
                fused = reciprocal_rank_fusion(vmatches, kmatches, k=60)
                rows.append(
                    {
                        "paper_hit_v": first_paper_rank(vmatches, correct, paper_of)
                        is not None,
                        "paper_hit_h": any(paper_of(m) == correct for m in fused),
                        "v_recall": {k: recall_at(vmatches, gold, k) for k in CUTOFFS},
                        "h_recall": {k: recall_at(fused, gold, k) for k in CUTOFFS},
                        "v_first": first_relevant_rank(vmatches, gold),
                        "h_first": first_relevant_rank(fused, gold),
                        "v_distinct20": len({paper_of(m) for m in vmatches[:20]}),
                        "h_distinct20": len({paper_of(m) for m in fused[:20]}),
                        "keyword_hit": first_relevant_rank(kmatches, gold) is not None,
                        "vector_hit": first_relevant_rank(vmatches, gold) is not None,
                    }
                )

    count = len(rows)
    print(f"questions={count}")
    print(
        "paper-level hit: vector={:.3f} hybrid={:.3f}".format(
            sum(r["paper_hit_v"] for r in rows) / count,
            sum(r["paper_hit_h"] for r in rows) / count,
        )
    )
    for k in CUTOFFS:
        print(
            f"recall@{k}: vector={sum(r['v_recall'][k] for r in rows) / count:.3f} "
            f"hybrid={sum(r['h_recall'][k] for r in rows) / count:.3f}"
        )
    print(
        "first relevant rank (vector): "
        f"median={_median([r['v_first'] for r in rows])} "
        f"missing={sum(r['v_first'] is None for r in rows)}"
    )
    print(
        "first relevant rank (hybrid): "
        f"median={_median([r['h_first'] for r in rows])} "
        f"missing={sum(r['h_first'] is None for r in rows)}"
    )
    print(
        "distinct papers in top20: vector={:.2f} hybrid={:.2f}".format(
            sum(r["v_distinct20"] for r in rows) / count,
            sum(r["h_distinct20"] for r in rows) / count,
        )
    )
    print(
        "channel hit: vector={:.3f} keyword={:.3f} either={:.3f}".format(
            sum(r["vector_hit"] for r in rows) / count,
            sum(r["keyword_hit"] for r in rows) / count,
            sum(r["vector_hit"] or r["keyword_hit"] for r in rows) / count,
        )
    )


def _median(values: list[int | None]) -> float:
    present = sorted(v for v in values if v is not None)
    if not present:
        return 0.0
    middle = len(present) // 2
    if len(present) % 2:
        return float(present[middle])
    return (present[middle - 1] + present[middle]) / 2


if __name__ == "__main__":
    main()
