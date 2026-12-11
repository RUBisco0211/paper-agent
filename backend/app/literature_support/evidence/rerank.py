"""Reorder fused evidence by a cross-encoder's relevance scores.

Reranking never adds or edits candidates: it only sorts the ones recall already
produced and makes the relevance score the evidence score, so the later budget
and adjacent-merge steps keep the reranked order instead of restoring RRF order.
"""

from dataclasses import replace

from app.retrieval.domain import Evidence


class RerankUnavailable(Exception):
    """The reranker could not produce a usable ranking for this query."""


def apply_relevance(
    evidence: list[Evidence],
    scores: list[float],
) -> list[Evidence]:
    """Sort candidates by relevance, recording each relevance score on the item.

    ``scores`` is aligned with ``evidence`` (one value per candidate, same
    order). Each returned item carries its relevance score, and the list is
    ordered by that score descending.
    """
    if len(scores) != len(evidence):
        raise ValueError("relevance score count must match candidate count")
    scored = [
        replace(item, score=float(score))
        for item, score in zip(evidence, scores, strict=True)
    ]
    return sorted(scored, key=lambda item: (-item.score, str(item.chunk_ids[0])))


def combine_reranked(
    reranked: list[Evidence],
    tail: list[Evidence],
) -> list[Evidence]:
    """Keep unreranked tail items strictly below reranked scores for later sorting."""
    if not reranked or not tail:
        return [*reranked, *tail]
    floor = min(item.score for item in reranked)
    return [
        *reranked,
        *(
            replace(item, score=floor - (rank * 1e-6))
            for rank, item in enumerate(tail, start=1)
        ),
    ]
