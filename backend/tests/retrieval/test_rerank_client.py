"""The rerank adapter speaks a Cohere-compatible /rerank contract offline."""

import json

import httpx
import pytest

from app.literature_support.evidence.rerank import RerankUnavailable
from app.literature_support.rerank.client import CohereCompatibleRerankAdapter


def _adapter(
    handler,
    *,
    api_key: str | None = "sk-test",
    base_url: str = "https://rerank.test/v1",
) -> CohereCompatibleRerankAdapter:
    return CohereCompatibleRerankAdapter(
        base_url=base_url,
        api_key=api_key,
        model="BAAI/bge-reranker-v2-m3",
        http_client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(handler)
        ),
        timeout=5.0,
    )


def test_rerank_returns_scores_in_input_order_even_when_results_are_sorted() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.url.path.endswith("/rerank")
        assert request.headers["Authorization"] == "Bearer sk-test"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 2, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                    {"index": 1, "relevance_score": 0.5},
                ]
            },
        )

    scores = _adapter(handler).rerank("attention", ["a", "b", "c"])

    assert scores == [0.2, 0.5, 0.9]
    assert seen[0]["query"] == "attention"
    assert seen[0]["documents"] == ["a", "b", "c"]
    assert seen[0]["top_n"] == 3
    assert seen[0]["model"] == "BAAI/bge-reranker-v2-m3"


def test_rerank_rejects_an_out_of_range_index() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"results": [{"index": 5, "relevance_score": 0.9}]}
        )

    with pytest.raises(RerankUnavailable):
        _adapter(handler).rerank("q", ["only"])


def test_rerank_rejects_a_missing_candidate() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"results": [{"index": 0, "relevance_score": 0.9}]}
        )

    with pytest.raises(RerankUnavailable):
        _adapter(handler).rerank("q", ["a", "b"])


def test_rerank_maps_a_provider_error_to_unavailable() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"message": "rate limited"})

    with pytest.raises(RerankUnavailable):
        _adapter(handler).rerank("q", ["a"])


def test_unconfigured_rerank_is_unavailable_without_a_request() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("an unconfigured adapter must not call the provider")

    adapter = _adapter(handler, api_key=None)

    assert adapter.is_configured is False
    with pytest.raises(RerankUnavailable):
        adapter.rerank("q", ["a"])


def test_empty_documents_do_not_reach_the_provider() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no documents means no request")

    assert _adapter(handler).rerank("q", []) == []
