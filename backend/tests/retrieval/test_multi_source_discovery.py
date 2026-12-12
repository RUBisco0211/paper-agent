import httpx

from app.platform import discovery
from app.platform.discovery import DiscoveryAggregator


class Source:
    def __init__(self, name, papers=None, error=None):
        self.name, self.papers, self.error = name, papers or [], error

    def search(self, query, limit):
        if self.error:
            raise self.error
        return self.papers


def test_discovery_merges_identifier_matches_and_keeps_pdf_when_sources_overlap():
    aggregator = DiscoveryAggregator(
        [
            Source(
                "openalex",
                [
                    {
                        "source_id": "https://openalex.org/W1",
                        "title": "Paper",
                        "doi": "10.1234/x",
                        "pdf_url": None,
                    }
                ],
            ),
            Source(
                "semantic_scholar",
                [
                    {
                        "source_id": "https://www.semanticscholar.org/paper/abc",
                        "title": "Paper",
                        "doi": "10.1234/x",
                        "pdf_url": "https://example.org/x.pdf",
                    }
                ],
            ),
        ]
    )
    result = aggregator.search("Paper", 8)
    assert len(result.papers) == 1
    assert result.papers[0]["pdf_url"] == "https://example.org/x.pdf"
    assert result.papers[0]["sources"] == ["openalex", "semantic_scholar"]


def test_discovery_keeps_same_title_without_identifiers_as_separate_candidates():
    result = DiscoveryAggregator(
        [
            Source(
                "openalex", [{"source_id": "https://openalex.org/W1", "title": "Same"}]
            ),
            Source(
                "crossref",
                [{"source_id": "https://doi.org/10.1234/y", "title": "Same"}],
            ),
        ]
    ).search("Same", 8)
    assert len(result.papers) == 2


def test_discovery_includes_other_sources_when_first_source_fills_limit():
    result = DiscoveryAggregator(
        [
            Source(
                "openalex",
                [
                    {
                        "source_id": f"https://openalex.org/W{i}",
                        "title": f"OpenAlex {i}",
                    }
                    for i in range(3)
                ],
            ),
            Source(
                "semantic_scholar",
                [
                    {
                        "source_id": "https://www.semanticscholar.org/paper/unique",
                        "title": "Unique",
                    }
                ],
            ),
        ]
    ).search("query", 3)
    assert any(paper["title"] == "Unique" for paper in result.papers)


def test_discovery_reports_one_failed_source_without_dropping_other_results():
    result = DiscoveryAggregator(
        [
            Source("openalex", error=RuntimeError("rate limited")),
            Source(
                "crossref",
                [{"source_id": "https://doi.org/10.1234/y", "title": "Other"}],
            ),
        ]
    ).search("Other", 8)
    assert len(result.papers) == 1
    assert result.failed_sources == ["openalex"]


def test_semantic_scholar_exposes_open_access_pdf_and_doi(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "data": [
                    {
                        "paperId": "abc",
                        "title": "Paper",
                        "year": 2026,
                        "externalIds": {"DOI": "10.1234/paper"},
                        "authors": [],
                        "openAccessPdf": {"url": "https://example.org/paper.pdf"},
                    }
                ]
            },
        )
    )
    original = httpx.Client
    monkeypatch.setattr(
        discovery.httpx,
        "Client",
        lambda **kwargs: original(transport=transport, **kwargs),
    )
    paper = discovery.SemanticScholarAdapter().search("Paper", 1)[0]
    assert paper["doi"] == "10.1234/paper"
    assert paper["pdf_url"] == "https://example.org/paper.pdf"


def test_crossref_exposes_doi_without_claiming_pdf_availability(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={
                "message": {
                    "items": [
                        {
                            "DOI": "10.1234/paper",
                            "title": ["Paper"],
                            "published": {"date-parts": [[2026]]},
                            "author": [],
                        }
                    ]
                }
            },
        )
    )
    original = httpx.Client
    monkeypatch.setattr(
        discovery.httpx,
        "Client",
        lambda **kwargs: original(transport=transport, **kwargs),
    )
    paper = discovery.CrossrefAdapter().search("Paper", 1)[0]
    assert paper["doi"] == "10.1234/paper"
    assert paper["pdf_url"] is None


def test_discovery_merges_preprint_and_published_records_when_arxiv_ids_match():
    result = DiscoveryAggregator(
        [
            Source(
                "openalex",
                [
                    {
                        "source_id": "W1",
                        "openalex_id": "W1",
                        "title": "A",
                        "doi": "https://doi.org/10.48550/arXiv.2401.01234",
                        "cited_by_count": 0,
                    }
                ],
            ),
            Source(
                "semantic_scholar",
                [
                    {
                        "source_id": "S1",
                        "title": "A",
                        "arxiv_id": "2401.01234v2",
                        "doi": "doi:10.1234/published",
                        "abstract": "Summary",
                        "cited_by_count": 5,
                    }
                ],
            ),
        ]
    ).search("A", 5)
    assert [
        (p["doi"], p["openalex_id"], p["abstract"], p["cited_by_count"])
        for p in result.papers
    ] == [("10.1234/published", "W1", "Summary", 0)]


def test_discovery_filters_before_limiting_when_sorting_by_citations():
    source = Source(
        "openalex",
        [
            {"source_id": str(i), "year": year, "cited_by_count": count}
            for i, (year, count) in enumerate(
                [(2020, 90), (2025, None), (2025, 12), (2024, 45), (2023, 1)]
            )
        ],
    )
    result = DiscoveryAggregator([source]).search(
        "query", 2, year_from=2022, year_to=2025, min_citations=10, sort="citations"
    )
    assert [p["source_id"] for p in result.papers] == ["3", "2"]


def test_discovery_skips_cooling_source_when_provider_returns_retry_after(
    shared_redis, monkeypatch
):
    from uuid import uuid4

    calls = []

    def respond(req):
        calls.append(req.url.host)
        if req.url.host == "api.semanticscholar.org":
            return httpx.Response(429, headers={"retry-after": "20"})
        return httpx.Response(
            200, json={"results": [{"id": "W1", "display_name": "A"}]}
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    aggregator = DiscoveryAggregator(meter_name=str(uuid4()))
    aggregator.search("A", 1)
    second = aggregator.search("B", 1)
    assert calls.count("api.semanticscholar.org") == 1
    assert second.source_errors == {"semantic_scholar": "rate_limited"}
    assert "api.crossref.org" not in calls


def test_lookup_returns_filtered_metadata_when_bound_to_openalex(
    monkeypatch,
):
    from uuid import uuid4

    def respond(request):
        assert request.url.params["sort"] == "cited_by_count:desc"
        assert "from_publication_date:2023-01-01" in request.url.params["filter"]
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "W1",
                        "publication_year": 2024,
                        "display_name": "Test",
                        "cited_by_count": 14,
                        "primary_location": {"source": {"display_name": "Journal"}},
                        "abstract_inverted_index": {"second": [1], "first": [0]},
                    }
                ]
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    papers = (
        DiscoveryAggregator(meter_name=str(uuid4()))
        .search(
            "Test",
            5,
            source="openalex",
            sort="citations",
            min_citations=10,
            year_from=2023,
        )
        .papers
    )
    assert [(p["venue"], p["abstract"]) for p in papers] == [
        ("Journal", "first second")
    ]


def test_discovery_enriches_results_when_crossref_fills_the_remaining_slot(monkeypatch):
    from uuid import uuid4

    from pydantic import SecretStr

    from app.platform.config import settings

    monkeypatch.setattr(settings, "semantic_scholar_api_key", SecretStr("test"))

    def respond(request):
        if request.url.host == "api.openalex.org":
            return httpx.Response(200, json={"results": []})
        if request.url.host == "api.semanticscholar.org":
            assert request.headers["x-api-key"] == "test"
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "paperId": "S",
                            "title": "A",
                            "year": 2026,
                            "citationCount": 2,
                            "venue": "Conference",
                            "abstract": "summary",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "message": {
                    "items": [
                        {
                            "DOI": "10.1234/x",
                            "title": ["B"],
                            "published-online": {"date-parts": [[2025]]},
                            "container-title": ["Journal"],
                            "is-referenced-by-count": 0,
                        }
                    ]
                }
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    papers = (
        DiscoveryAggregator(meter_name=str(uuid4()))
        .search("Test", 2, sort="year")
        .papers
    )
    assert [(p["venue"], p["year"], p["cited_by_count"]) for p in papers] == [
        ("Conference", 2026, 2),
        ("Journal", 2025, 0),
    ]


def test_discovery_reports_safe_failure_details_when_all_sources_time_out():
    import pytest

    from app.platform.errors import ProviderUnavailableError

    with pytest.raises(ProviderUnavailableError) as error:
        DiscoveryAggregator(
            [Source("openalex", error=httpx.ReadTimeout("private upstream data"))]
        ).search("A", 1)
    assert error.value.details == {"source_errors": {"openalex": "timeout"}}


def test_discovery_reserves_time_for_fallback_when_both_primary_sources_stall(
    monkeypatch,
):
    from threading import Event

    from app.platform.config import settings

    release = Event()

    class Stalled(Source):
        def search(self, query, limit):
            release.wait(timeout=3)
            return []

    monkeypatch.setattr(settings, "discovery_deadline_seconds", 0.6)
    aggregator = DiscoveryAggregator(
        [
            Stalled("openalex"),
            Stalled("semantic_scholar"),
            Source(
                "crossref",
                [{"source_id": "https://doi.org/10.1234/abc", "title": "Fallback"}],
            ),
        ]
    )
    try:
        result = aggregator.search("Fallback", 1)
        assert [p["title"] for p in result.papers] == ["Fallback"]
        assert result.source_errors == {
            "openalex": "timeout",
            "semantic_scholar": "timeout",
        }
    finally:
        release.set()
