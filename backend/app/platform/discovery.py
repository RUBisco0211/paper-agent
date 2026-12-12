"""Bounded multi-source scholarly candidate discovery."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from math import ceil
from time import monotonic, time

import httpx
from redis.exceptions import RedisError

from .config import settings
from .errors import AppError, ProviderUnavailableError
from .openalex import OpenAlexAdapter
from .rate_limit import TokenBucket
from .redis import get_redis
from .scholar_fields import CandidatePool, crossref_year
from .scholar_fields import normalize_doi as _doi


def _https(value: object) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


class SemanticScholarAdapter:
    name = "semantic_scholar"

    def search(
        self,
        query: str,
        limit: int,
        *,
        year_from=None,
        year_to=None,
        min_citations=None,
        sort="relevance",
    ) -> list[dict]:
        params = {
            "query": query,
            "limit": limit,
            "fields": (
                "title,year,authors,externalIds,url,openAccessPdf,"
                "abstract,venue,citationCount"
            ),
        }
        if year_from or year_to:
            params["year"] = f"{year_from or ''}-{year_to or ''}"
        if min_citations:
            params["minCitationCount"] = min_citations
        key = settings.semantic_scholar_api_key.get_secret_value()
        with httpx.Client(timeout=settings.discovery_timeout_seconds) as client:
            response = client.get(
                "https://api.semanticscholar.org/graph/v1/paper/search",
                headers={"x-api-key": key} if key else {},
                params=params,
            )
            response.raise_for_status()
            data = response.json()
        papers = []
        for item in data.get("data", [])[:limit]:
            ids = item.get("externalIds") or {}
            paper_id = item.get("paperId")
            if not paper_id:
                continue
            pdf = item.get("openAccessPdf") or {}
            papers.append(
                {
                    "source_id": f"https://www.semanticscholar.org/paper/{paper_id}",
                    "title": (item.get("title") or "")[:500],
                    "doi": _doi(ids.get("DOI")),
                    "arxiv_id": ids.get("ArXiv"),
                    "year": item.get("year"),
                    "abstract": (item.get("abstract") or "")[:4000] or None,
                    "venue": item.get("venue"),
                    "cited_by_count": item.get("citationCount"),
                    "authors": [
                        a["name"][:120]
                        for a in (item.get("authors") or [])[:8]
                        if isinstance(a.get("name"), str)
                    ],
                    "url": _https(item.get("url")),
                    "pdf_url": _https(pdf.get("url")),
                }
            )
        return papers


class CrossrefAdapter:
    name = "crossref"

    def search(
        self,
        query: str,
        limit: int,
        *,
        year_from=None,
        year_to=None,
        min_citations=None,
        sort="relevance",
    ) -> list[dict]:
        params = {"query.bibliographic": query, "rows": limit}
        filters = []
        if year_from:
            filters.append(f"from-pub-date:{year_from}-01-01")
        if year_to:
            filters.append(f"until-pub-date:{year_to}-12-31")
        if filters:
            params["filter"] = ",".join(filters)
        if sort != "relevance":
            params.update(
                sort="published" if sort == "year" else "is-referenced-by-count",
                order="desc",
            )
        with httpx.Client(timeout=settings.discovery_timeout_seconds) as client:
            response = client.get(
                settings.crossref_api_url.rstrip("/") + "/works",
                params=params,
                headers={"User-Agent": "PaperAgent/1.0 (scholarly discovery)"},
            )
            response.raise_for_status()
            data = response.json()
        papers = []
        for item in data.get("message", {}).get("items", [])[:limit]:
            doi = _doi(item.get("DOI"))
            if not doi:
                continue
            authors = item.get("author") or []
            papers.append(
                {
                    "source_id": f"https://doi.org/{doi}",
                    "title": ((item.get("title") or [""])[0] or "")[:500],
                    "doi": doi,
                    "year": crossref_year(item),
                    "venue": (item.get("container-title") or [None])[0],
                    "cited_by_count": item.get("is-referenced-by-count"),
                    "authors": [
                        " ".join(filter(None, (a.get("given"), a.get("family"))))[:120]
                        for a in authors[:8]
                    ],
                    "url": f"https://doi.org/{doi}",
                    "pdf_url": None,
                }
            )
        return papers


@dataclass
class DiscoveryResult:
    papers: list[dict]
    failed_sources: list[str]
    source_errors: dict[str, str] = field(default_factory=dict)


_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="discovery")


def _retry_after(value: str | None) -> int:
    if value:
        try:
            delay = (
                int(value)
                if value.isdecimal()
                else ceil(parsedate_to_datetime(value).timestamp() - time())
            )
            return max(1, min(delay, 86400))
        except (TypeError, ValueError, OverflowError):
            return 60
    return 60


class DiscoveryAggregator:
    def __init__(
        self, sources: list | None = None, *, meter_name: str = "discovery"
    ) -> None:
        self.sources = (
            sources
            if sources is not None
            else [OpenAlexAdapter(), SemanticScholarAdapter(), CrossrefAdapter()]
        )
        self.meter_name = meter_name if sources is None else None

    def _lookup(self, adapter, query, limit, deadline, options):
        bucket = None
        try:
            if monotonic() >= deadline:
                return [], "timeout"
            if self.meter_name:
                rpm = getattr(settings, f"discovery_{adapter.name}_rpm")
                bucket = TokenBucket(
                    client=get_redis(),
                    name=f"{self.meter_name}:{adapter.name}",
                    requests_per_minute=rpm,
                )
                if not bucket.try_request(burst=max(1, rpm // 60)):
                    return [], "rate_limited"
            if monotonic() >= deadline:
                return [], "timeout"
            try:
                return adapter.search(query, limit, **options), None
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429:
                    if bucket:
                        bucket.cool_down(
                            _retry_after(exc.response.headers.get("Retry-After"))
                        )
                    return [], "rate_limited"
                return [], "unavailable"
        except httpx.TimeoutException:
            return [], "timeout"
        except (
            AppError,
            httpx.HTTPError,
            RedisError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
            AttributeError,
            IndexError,
        ):
            return [], "unavailable"

    def search(
        self,
        query: str,
        limit: int,
        *,
        year_from=None,
        year_to=None,
        min_citations=None,
        sort="relevance",
        source=None,
    ) -> DiscoveryResult:
        deadline = monotonic() + settings.discovery_deadline_seconds
        hits, errors = {}, {}
        options = (
            {
                "year_from": year_from,
                "year_to": year_to,
                "min_citations": min_citations,
                "sort": sort,
            }
            if self.meter_name
            else {}
        )

        def collect(adapters, cutoff):
            jobs = {
                _EXECUTOR.submit(
                    self._lookup, a, query, min(50, limit * 2), cutoff, options
                ): a.name
                for a in adapters
            }
            done, pending = wait(jobs, timeout=max(0, cutoff - monotonic()))
            for task in pending:
                task.cancel()
                errors[jobs[task]] = "timeout"
            for task in done:
                papers, error = task.result()
                if error:
                    errors[jobs[task]] = error
                else:
                    hits[jobs[task]] = papers

        # A slow primary must not use up Crossref's entire time budget.
        fallback = [a for a in self.sources if not source and a.name == "crossref"]
        first = [
            a
            for a in self.sources
            if (a.name == source if source else a.name != "crossref")
        ]
        reserve = settings.discovery_deadline_seconds / 3 if fallback else 0
        collect(first, deadline - reserve)
        papers = _rank(hits, year_from, year_to, min_citations, sort)
        if fallback and len(papers) < limit:
            collect(fallback, deadline)
            papers = _rank(hits, year_from, year_to, min_citations, sort)
        if not hits:
            raise ProviderUnavailableError(
                "文献发现服务暂时不可用，请稍后重试", details={"source_errors": errors}
            )
        return DiscoveryResult(papers[:limit], sorted(errors), errors)


def _rank(hits, year_from, year_to, min_citations, sort):
    pool = CandidatePool()
    for name in ("openalex", "semantic_scholar", "crossref"):
        for item in hits.get(name, []):
            if item.get("source_id"):
                pool.add({**item, "sources": [name]})
    papers = []
    for paper in pool.papers.values():
        year, count = paper.get("year"), paper.get("cited_by_count")
        if year_from is not None and (not isinstance(year, int) or year < year_from):
            continue
        if year_to is not None and (not isinstance(year, int) or year > year_to):
            continue
        if min_citations is not None and (
            not isinstance(count, int) or count < min_citations
        ):
            continue
        papers.append(paper)
    if sort != "relevance":
        key = "year" if sort == "year" else "cited_by_count"
        return sorted(
            papers,
            key=lambda p: p[key] if isinstance(p.get(key), int) else -1,
            reverse=True,
        )
    # Keep OpenAlex order, with one independent S2 result after each pair.
    primary = [p for p in papers if "openalex" in p["sources"]]
    extra = [p for p in papers if p["sources"][0] == "semantic_scholar"]
    for i, paper in enumerate(extra):
        primary.insert(3 * i + 2, paper)
    return primary + [p for p in papers if p["sources"][0] == "crossref"]
