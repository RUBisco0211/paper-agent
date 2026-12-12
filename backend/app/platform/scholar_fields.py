"""Shared identifier formats for discovery and import."""

import re

ARXIV_MODERN = re.compile(r"^(?P<id>\d{4}\.\d{4,5})(?P<version>v\d+)?$")
ARXIV_LEGACY = re.compile(
    r"^(?P<id>[a-z-]+(?:\.[A-Z]{2})?/\d{7})(?P<version>v\d+)?$",
)
DOI_PATTERN = re.compile(r"^10\.\d{4,9}/\S+$")
ARXIV_DOI = re.compile(
    r"^10\.48550/arxiv\.(?P<id>\d{4}\.\d{4,5})(?:v\d+)?$", re.IGNORECASE
)
TRAILING_PUNCTUATION = ".,;)\"'"


def normalize_doi(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    doi = re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", value.strip(), flags=re.I
    )
    doi = doi.strip().rstrip(TRAILING_PUNCTUATION)
    return doi if DOI_PATTERN.fullmatch(doi) else None


def identifiers(paper: dict) -> list[str]:
    keys = []
    doi = normalize_doi(paper.get("doi"))
    if doi:
        keys.append("doi:" + doi.lower())
        if match := ARXIV_DOI.fullmatch(doi):
            keys.append("arxiv:" + match["id"])
    arxiv = str(paper.get("arxiv_id") or "").strip()
    if match := ARXIV_MODERN.fullmatch(arxiv) or ARXIV_LEGACY.fullmatch(arxiv):
        keys.append("arxiv:" + match["id"].lower())
    return keys or ["source:" + paper["source_id"]]


_CITATION_PRIORITY = {"openalex": 0, "semantic_scholar": 1, "crossref": 2}


class CandidatePool:
    """One search only. Stable handles survive later DOI/arXiv bridge matches."""

    def __init__(self):
        self.papers: dict[str, dict] = {}
        self._by_key: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._serial = 0

    def resolve(self, ref: str) -> str:
        while ref in self._aliases:
            ref = self._aliases[ref]
        return ref

    def add(self, item: dict) -> str:
        keys = identifiers(item)
        matches = sorted(
            {self.resolve(self._by_key[k]) for k in keys if k in self._by_key},
            key=lambda r: int(r[1:]),
        )
        if matches:
            ref = matches[0]
        else:
            self._serial += 1
            ref = f"P{self._serial}"
            self.papers[ref] = {"sources": []}
        paper = self.papers[ref]
        for other in matches[1:]:
            self._merge(paper, self.papers.pop(other))
            self._aliases[other] = ref
        self._merge(paper, item)
        for key in keys:
            self._by_key[key] = ref
        return ref

    @staticmethod
    def _merge(paper: dict, item: dict) -> None:
        for name in item["sources"]:
            if name not in paper["sources"]:
                paper["sources"].append(name)
        doi = normalize_doi(item.get("doi"))
        # Keep the token and source bound to the selected DOI together.
        if not paper.get("source_id") or (
            doi
            and (
                not paper.get("doi")
                or (ARXIV_DOI.fullmatch(paper["doi"]) and not ARXIV_DOI.fullmatch(doi))
            )
        ):
            paper.update(source_id=item["source_id"], doi=doi)
            paper.pop("candidate_token", None)
            if item.get("candidate_token"):
                paper["candidate_token"] = item["candidate_token"]
        for field in (
            "title",
            "arxiv_id",
            "openalex_id",
            "pdf_url",
            "url",
            "year",
            "authors",
            "venue",
            "abstract",
        ):
            if paper.get(field) in (None, "", []) and field in item:
                paper[field] = item[field]
        # Counts come from different citation indexes. Never add or maximize them.
        source = item.get("citation_source") or item["sources"][0]
        previous = paper.get("citation_source")
        count = item.get("cited_by_count")
        if (
            isinstance(count, int)
            and count >= 0
            and (
                previous is None
                or _CITATION_PRIORITY.get(source, 3)
                < _CITATION_PRIORITY.get(previous, 3)
            )
        ):
            paper.update(cited_by_count=count, citation_source=source)


def crossref_year(message: dict) -> int | None:
    for key in (
        "published-print",
        "published-online",
        "issued",
        "created",
        "published",
    ):
        parts = (message.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            return parts[0][0]
    return None
