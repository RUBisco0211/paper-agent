"""Cross-encoder relevance scores reorder fused evidence without changing it."""

from uuid import uuid4

import pytest

from app.literature_support.evidence.ranking import merge_adjacent_evidence
from app.literature_support.evidence.rerank import apply_relevance, combine_reranked
from app.retrieval.domain import Evidence


def _evidence(text: str, score: float = 0.5) -> Evidence:
    return Evidence(
        paper_id=uuid4(),
        chunk_ids=[uuid4()],
        title_path="Section",
        snippet=text,
        page_start=1,
        page_end=1,
        score=score,
    )


def test_relevance_scores_reorder_candidates_and_replace_their_scores() -> None:
    first = _evidence("first")
    second = _evidence("second")
    third = _evidence("third")

    reranked = apply_relevance([first, second, third], [0.1, 0.9, 0.4])

    assert [item.snippet for item in reranked] == ["second", "third", "first"]
    assert [item.score for item in reranked] == [0.9, 0.4, 0.1]


def test_relevance_score_count_must_match_candidate_count() -> None:
    with pytest.raises(ValueError):
        apply_relevance([_evidence("only")], [0.1, 0.2])


def test_empty_candidates_stay_empty() -> None:
    assert apply_relevance([], []) == []


def test_unreranked_tail_stays_below_reranked_candidates_after_merging() -> None:
    reranked = apply_relevance([_evidence("reranked-low", score=0.05)], [0.001])
    tail = [
        _evidence("tail-first", score=0.016),
        _evidence("tail-second", score=0.015),
    ]

    combined = combine_reranked(reranked, tail)
    merged = merge_adjacent_evidence(combined, max_chars=2500)

    assert [item.snippet for item in merged] == [
        "reranked-low",
        "tail-first",
        "tail-second",
    ]
