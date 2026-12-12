"""Small, bounded OpenAlex Works client for candidate discovery."""

import httpx

from .config import settings
from .errors import ProviderUnavailableError


def _abstract(index: object) -> str | None:
    if not isinstance(index, dict):
        return None
    words = sorted(
        (pos, word)
        for word, positions in index.items()
        if isinstance(positions, list)
        for pos in positions
        if isinstance(pos, int) and 0 <= pos < 4000
    )
    return " ".join(word for _, word in words)[:4000] or None


class OpenAlexAdapter:
    name = "openalex"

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
        headers = {"Accept": "application/json"}
        key = settings.openalex_api_key.get_secret_value()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        params = {"search": query, "per_page": limit}
        filters = []
        if year_from:
            filters.append(f"from_publication_date:{year_from}-01-01")
        if year_to:
            filters.append(f"to_publication_date:{year_to}-12-31")
        if min_citations:
            filters.append(f"cited_by_count:>{min_citations - 1}")
        if filters:
            params["filter"] = ",".join(filters)
        if sort != "relevance":
            params["sort"] = (
                "publication_year:desc" if sort == "year" else "cited_by_count:desc"
            )
        with httpx.Client(timeout=settings.discovery_timeout_seconds) as client:
            response = client.get(
                "https://api.openalex.org/works",
                params=params,
                headers=headers,
            )
            response.raise_for_status()
            body = response.json()
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list):
            raise ProviderUnavailableError("文献发现服务返回无效结果")
        papers = []
        for item in results[:limit]:
            if not isinstance(item, dict):
                continue
            location = item.get("primary_location") or {}
            if not isinstance(location, dict):
                location = {}
            authorships = item.get("authorships") or []
            if not isinstance(authorships, list):
                authorships = []
            doi = item.get("doi")
            if isinstance(doi, str) and doi.startswith("https://doi.org/"):
                doi = doi.removeprefix("https://doi.org/")
            pdf_url = (item.get("best_oa_location") or {}).get(
                "pdf_url"
            ) or location.get("pdf_url")
            papers.append(
                {
                    "source_id": item.get("id"),
                    "openalex_id": item.get("id"),
                    "title": (item.get("display_name") or "")[:500],
                    "doi": doi,
                    "year": item.get("publication_year"),
                    "abstract": _abstract(item.get("abstract_inverted_index")),
                    "venue": (location.get("source") or {}).get("display_name"),
                    "cited_by_count": item.get("cited_by_count"),
                    "authors": [
                        author["author"]["display_name"][:120]
                        for author in authorships[:8]
                        if isinstance(author, dict)
                        and isinstance(author.get("author"), dict)
                        and isinstance(author["author"].get("display_name"), str)
                    ],
                    "url": location.get("landing_page_url")
                    or item.get("doi")
                    or item.get("id"),
                    "pdf_url": pdf_url
                    if isinstance(pdf_url, str) and pdf_url.startswith("https://")
                    else None,
                }
            )
        return papers
