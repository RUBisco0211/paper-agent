import base64
from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

import structlog
from sqlalchemy.exc import SQLAlchemyError

from app.literature_support.evidence.citations import build_citation_id
from app.literature_support.evidence.ranking import (
    apply_budgets,
    reciprocal_rank_fusion,
)
from app.literature_support.evidence.rerank import (
    RerankUnavailable,
    apply_relevance,
    combine_reranked,
)

from ..library.domain import Paper
from ..library.repo import PaperRepository
from ..library.service import LibraryEntry, PaperLibraryService
from ..platform.config import settings
from ..platform.errors import ErrorCode, NotFoundError
from ..projects.repo import ProjectRepository
from ..retrieval.ports import EmbeddingAdapter, RerankAdapter
from ..sessions.service import SessionBindingService
from .domain import (
    ChannelReport,
    ChannelStatus,
    Evidence,
    SearchOutcome,
    SearchScope,
    SearchStatus,
)
from .repo import ChunkRepository

#: Builds one user's query adapter, or ``None`` when they saved no key.
SearchEmbeddingFactory = Callable[[UUID], EmbeddingAdapter | None]

#: Builds one user's reranker, or ``None`` when they saved no key.
SearchRerankFactory = Callable[[UUID], RerankAdapter | None]

#: Image media types a browser quote preview or an agent read may return.
IMAGE_MEDIA_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "image/gif"}
)

logger = structlog.get_logger(__name__)


#: Markdown syntax the reader never sees, dropped before comparing a selection.
_MARKDOWN_NOISE = str.maketrans("", "", "*_`#>[]()")


def _comparable(text: str) -> str:
    """Text reduced to the characters a reader can actually select."""
    return "".join(text.split()).translate(_MARKDOWN_NOISE)


def _contains_passage(full_text: str, selected_text: str) -> bool:
    """Whether a markdown selection is really part of the parsed full text.

    The reader shows rendered text: line breaks, spacing and inline emphasis
    markers differ from the stored markdown, so both sides lose whitespace and
    markdown punctuation before the containment check.
    """
    passage = _comparable(selected_text)
    if not passage:
        return False
    return passage in _comparable(full_text)


class BoundSearchService:
    """Resolve immutable session scope before executing business retrieval."""

    def __init__(
        self, bindings: SessionBindingService, search: "SearchService"
    ) -> None:
        self._bindings = bindings
        self._search = search

    def search(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        query: str,
        limit: int,
        paper_ids: list[UUID] | None = None,
    ) -> tuple[SearchOutcome, SearchScope]:
        binding = self._bindings.require(session_id=session_id, user_id=user_id)
        scope = (
            SearchScope.PROJECT
            if binding.project_id is not None
            else SearchScope.LIBRARY
        )
        outcome = self._search.search(
            user_id=user_id,
            query=query,
            scope=scope,
            project_id=binding.project_id,
            paper_ids=paper_ids,
            limit=limit,
        )
        for evidence in outcome.evidence:
            self._bindings.record_citation(
                session_id=session_id,
                citation_id=build_citation_id(evidence.chunk_ids),
                user_paper_id=evidence.paper_id,
                chunk_ids=evidence.chunk_ids,
                title_path=evidence.title_path,
                snippet=evidence.snippet,
                page_start=evidence.page_start,
                page_end=evidence.page_end,
                source_locations=flatten_source_locations(
                    self._search.source_locations(evidence.chunk_ids)
                ),
            )
        return outcome, scope


def flatten_source_locations(locations: list[dict]) -> list[dict]:
    """Collapse chunk grouping into one ordered block list for locating the evidence."""
    merged: dict[int, dict] = {}
    for location in locations:
        for source in location.get("source_ranges") or []:
            block_id = source.get("block_id")
            if not isinstance(block_id, int):
                continue
            start = source.get("char_start")
            end = source.get("char_end")
            existing = merged.get(block_id)
            if existing is None:
                merged[block_id] = {
                    "block_id": block_id,
                    "page": source.get("page"),
                    "bbox": source.get("bbox"),
                    "char_start": start,
                    "char_end": end,
                }
                continue
            if isinstance(start, int):
                existing["char_start"] = (
                    start
                    if existing["char_start"] is None
                    else min(existing["char_start"], start)
                )
            if isinstance(end, int):
                existing["char_end"] = (
                    end if existing["char_end"] is None else max(existing["char_end"], end)
                )
    return [merged[block_id] for block_id in sorted(merged)]


class BoundPaperService:
    def __init__(
        self,
        bindings: SessionBindingService,
        library: PaperLibraryService,
        projects: ProjectRepository,
    ) -> None:
        self._bindings = bindings
        self._library = library
        self._projects = projects

    def _require_scoped_entry(
        self, *, user_id: UUID, session_id: UUID, user_paper_id: UUID
    ) -> LibraryEntry:
        """Reject a paper the bound session may not read."""
        binding = self._bindings.require(session_id=session_id, user_id=user_id)
        entry = self._library.get_entry(user_id=user_id, user_paper_id=user_paper_id)
        if entry is None or (
            binding.project_id is not None
            and user_paper_id not in self._projects.paper_ids_of(binding.project_id)
        ):
            raise NotFoundError("文献不在当前会话范围", code=ErrorCode.PAPER_NOT_FOUND)
        return entry

    def read_page(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        user_paper_id: UUID,
        page: int,
        start_block_id: int | None = None,
    ) -> dict:
        """Read one PDF page; the page text is not registered as a citation."""
        self._require_scoped_entry(
            user_id=user_id, session_id=session_id, user_paper_id=user_paper_id
        )
        return self._library.read_page(
            user_id=user_id,
            user_paper_id=user_paper_id,
            page=page,
            start_block_id=start_block_id,
        )

    def read_outline(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        user_paper_id: UUID,
    ) -> dict:
        """Read a paper's metadata, section headings, figures, and tables."""
        self._require_scoped_entry(
            user_id=user_id, session_id=session_id, user_paper_id=user_paper_id
        )
        return self._library.read_outline(
            user_id=user_id, user_paper_id=user_paper_id
        )

    def read_image(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        user_paper_id: UUID,
        block_id: int,
    ) -> dict:
        """Read one image block, already listed by a page read."""
        entry = self._require_scoped_entry(
            user_id=user_id, session_id=session_id, user_paper_id=user_paper_id
        )
        image = self._library.read_image(
            user_id=user_id, user_paper_id=user_paper_id, block_id=block_id
        )
        return {
            "title": entry.paper.title if entry.paper else None,
            "page": image["page"],
            "caption": image["caption"],
            "image_base64": base64.b64encode(image["payload"]).decode("ascii"),
            "image_media_type": image["media_type"],
        }

    def resolve_quote(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        user_paper_id: UUID,
        kind: str,
        version: str | None = None,
        page: int | None = None,
        block_id: int | None,
        start: int | None,
        end: int | None,
        selected_text: str,
        include_image: bool = False,
    ) -> dict:
        entry = self._require_scoped_entry(
            user_id=user_id, session_id=session_id, user_paper_id=user_paper_id
        )
        if kind == "paper":
            # An @-mentioned entry only needs its scope check and readable name;
            # it locates nothing inside the paper.
            return {
                "title": entry.paper.title if entry.paper else None,
                "has_fulltext": bool(entry.capabilities.has_parsed),
            }
        if kind == "parsed_block":
            if version != self._library.artifact_cache_version(
                user_id=user_id, user_paper_id=user_paper_id
            ):
                raise ValueError("artifact_version_changed")
            if block_id is None or start is None or end is None:
                raise ValueError("selection_mismatch")
            block = self._library.get_block(
                user_id=user_id, user_paper_id=user_paper_id, block_id=block_id
            )
            text = self._library.get_block_full_text(
                user_id=user_id, user_paper_id=user_paper_id, block_id=block_id
            )
            source_text = text or block.get("formula") or ""
            if (
                block["page"] != page
                or source_text[start:end] != selected_text
                or (not include_image and end <= start)
            ):
                raise ValueError("selection_mismatch")
            if include_image:
                if block["type"] not in {"image", "chart"} or not block["has_image"]:
                    raise ValueError("image_unavailable")
                payload, media_type = self._library.get_block_image(
                    user_id=user_id, user_paper_id=user_paper_id, block_id=block_id
                )
                if (
                    len(payload) > settings.paper_image_max_bytes
                    or media_type not in IMAGE_MEDIA_TYPES
                ):
                    raise ValueError("image_unsupported")
                return {
                    "title": entry.paper.title if entry.paper else None,
                    "page": page,
                    "image_base64": base64.b64encode(payload).decode("ascii"),
                    "image_media_type": media_type,
                }
        elif kind == "markdown_selection":
            # The full text carries no page or rectangle, so the evidence is the
            # selected passage itself; it must exist in this artifact version.
            if include_image:
                raise ValueError("image_unavailable")
            if version != self._library.artifact_cache_version(
                user_id=user_id, user_paper_id=user_paper_id
            ):
                raise ValueError("artifact_version_changed")
            full_text = self._library.read_markdown(
                user_id=user_id, user_paper_id=user_paper_id
            )
            if not _contains_passage(full_text, selected_text):
                raise ValueError("selection_mismatch")
        elif kind == "pdf_selection":
            if include_image:
                raise ValueError("image_unavailable")
            if version != self._library.pdf_cache_version(
                user_id=user_id, user_paper_id=user_paper_id
            ):
                raise ValueError("pdf_version_changed")
            if entry.paper is None or page > entry.paper.page_count:
                raise ValueError("page_out_of_range")
        else:
            raise ValueError("unsupported_quote_kind")
        return {"title": entry.paper.title if entry.paper else None, "page": page}

    def list_papers(
        self,
        *,
        user_id: UUID,
        session_id: UUID,
        limit: int,
        offset: int,
    ) -> tuple[str, int, list[dict]]:
        binding = self._bindings.require(session_id=session_id, user_id=user_id)
        if binding.project_id is None:
            entries, total = self._library.list_entries(
                user_id=user_id,
                limit=limit,
                offset=offset,
            )
            scope = "library"
        else:
            member_ids = list(self._projects.paper_ids_of(binding.project_id))
            all_entries = self._library.entries_for(
                user_id=user_id,
                user_paper_ids=member_ids,
            )
            total = len(all_entries)
            entries = all_entries[offset : offset + limit]
            scope = "project"
        return (
            scope,
            total,
            [
                {
                    "paper_id": str(entry.user_paper.id),
                    "title": entry.paper.title if entry.paper else None,
                    "authors": entry.paper.authors[:5] if entry.paper else [],
                    "year": entry.paper.year if entry.paper else None,
                    "venue": entry.paper.venue if entry.paper else None,
                    "page_count": entry.paper.page_count if entry.paper else None,
                    "has_parsed": entry.capabilities.has_parsed,
                    "has_index": entry.capabilities.has_index,
                    "has_embedding": entry.capabilities.has_embedding,
                }
                for entry in entries
            ],
        )


class SearchService:
    """Authorized hybrid retrieval: keyword + vector recall, RRF fusion."""

    def __init__(
        self,
        chunks: ChunkRepository,
        papers: PaperRepository,
        projects: ProjectRepository,
        embeddings: SearchEmbeddingFactory,
        *,
        keyword_top_n: int,
        vector_top_n: int,
        rrf_k: int,
        max_evidence: int,
        max_evidence_per_paper: int,
        evidence_max_chars: int,
        rerank_factory: SearchRerankFactory | None = None,
        rerank_top_n: int = 20,
    ) -> None:
        self._chunks = chunks
        self._papers = papers
        self._projects = projects
        self._embeddings = embeddings
        self._keyword_top_n = keyword_top_n
        self._vector_top_n = vector_top_n
        self._rrf_k = rrf_k
        self._max_evidence = max_evidence
        self._max_evidence_per_paper = max_evidence_per_paper
        self._evidence_max_chars = evidence_max_chars
        self._rerank_factory = rerank_factory
        self._rerank_top_n = max(1, rerank_top_n)

    def source_locations(self, chunk_ids: list[UUID]) -> list[dict]:
        return self._chunks.source_locations(chunk_ids)

    def search(
        self,
        *,
        user_id: UUID,
        query: str,
        scope: SearchScope,
        limit: int,
        project_id: UUID | None = None,
        paper_ids: list[UUID] | None = None,
    ) -> SearchOutcome:
        authorized = self._authorized_scope(
            user_id=user_id,
            scope=scope,
            project_id=project_id,
            paper_ids=paper_ids,
        )
        shared_paper_ids = list(authorized)
        if not shared_paper_ids or not any(
            self._chunks.count_chunks(paper_id) for paper_id in shared_paper_ids
        ):
            return SearchOutcome(
                status=SearchStatus.UNAVAILABLE,
                evidence=[],
                channels={
                    "keyword": ChannelReport(
                        channel="keyword",
                        status=ChannelStatus.UNAVAILABLE,
                        result_count=0,
                        detail="no full text in scope",
                    ),
                    "vector": ChannelReport(
                        channel="vector",
                        status=ChannelStatus.UNAVAILABLE,
                        result_count=0,
                        detail="no full text in scope",
                    ),
                },
            )

        reports: dict[str, ChannelReport] = {}
        keyword_matches = self._keyword_channel(shared_paper_ids, query, reports)
        vector_matches = self._vector_channel(
            user_id, shared_paper_ids, query, reports
        )

        fused = reciprocal_rank_fusion(
            keyword_matches,
            vector_matches,
            k=self._rrf_k,
        )
        if len(shared_paper_ids) > 1:
            fused = self._rerank(user_id, query, fused, reports)
        effective_limit = min(limit, self._max_evidence)
        effective_max_per_paper = (
            max(self._max_evidence_per_paper, effective_limit)
            if len(shared_paper_ids) == 1
            else self._max_evidence_per_paper
        )
        evidence = apply_budgets(
            fused,
            max_evidence=effective_limit,
            max_per_paper=effective_max_per_paper,
            max_chars=self._evidence_max_chars,
        )
        papers_by_id = self._papers.papers_by_ids(
            list({item.paper_id for item in evidence})
        )
        logger.info(
            "service.retrieval.searched",
            user_id=str(user_id),
            scope=scope.value,
            keyword_count=len(keyword_matches),
            vector_count=len(vector_matches),
            evidence_count=len(evidence),
        )
        # Evidence leaves the module with user-visible entry ids only; the
        # shared paper id never reaches a client.
        return SearchOutcome(
            status=_overall_status(reports),
            evidence=[
                _user_facing(item, authorized, papers_by_id) for item in evidence
            ],
            channels=reports,
        )

    # Channels --------------------------------------------------------------
    def _keyword_channel(
        self,
        paper_ids: list[UUID],
        query: str,
        reports: dict[str, ChannelReport],
    ) -> list:
        try:
            matches = self._chunks.search_keyword(
                paper_ids=paper_ids,
                query=query,
                limit=self._keyword_top_n,
            )
        except SQLAlchemyError as exc:
            logger.error(
                "service.retrieval.keyword_failed",
                error_type=type(exc).__name__,
            )
            reports["keyword"] = ChannelReport(
                channel="keyword",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="keyword channel unavailable",
            )
            return []
        reports["keyword"] = ChannelReport(
            channel="keyword",
            status=ChannelStatus.OK,
            result_count=len(matches),
        )
        return matches

    def _vector_channel(
        self,
        user_id: UUID,
        paper_ids: list[UUID],
        query: str,
        reports: dict[str, ChannelReport],
    ) -> list:
        # Query vectors are billed to the person searching, not to whoever
        # ingested the paper; without their key only keyword recall runs.
        try:
            embeddings = self._embeddings(user_id)
        except Exception as exc:  # a broken credential must not fail the search
            logger.warning(
                "service.retrieval.embedding_credential_failed",
                error_type=type(exc).__name__,
            )
            embeddings = None
        if embeddings is None or not embeddings.is_configured:
            reports["vector"] = ChannelReport(
                channel="vector",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail=(
                    "no embedding api key"
                    if embeddings is None
                    else "embedding service not configured"
                ),
            )
            return []
        try:
            vector = embeddings.embed_query(query)
        except Exception as exc:  # provider errors carry stable codes already
            logger.warning(
                "service.retrieval.embedding_failed",
                error_type=type(exc).__name__,
            )
            reports["vector"] = ChannelReport(
                channel="vector",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="vector recall unavailable",
            )
            return []

        try:
            matches = self._chunks.search_vector(
                paper_ids=paper_ids,
                embedding=vector,
                model=embeddings.model,
                limit=self._vector_top_n,
            )
        except SQLAlchemyError as exc:
            logger.error(
                "service.retrieval.vector_failed",
                error_type=type(exc).__name__,
            )
            reports["vector"] = ChannelReport(
                channel="vector",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="vector search unavailable",
            )
            return []
        reports["vector"] = ChannelReport(
            channel="vector",
            status=ChannelStatus.OK,
            result_count=len(matches),
        )
        return matches

    # Rerank ----------------------------------------------------------------
    def _rerank(
        self,
        user_id: UUID,
        query: str,
        fused: list[Evidence],
        reports: dict[str, ChannelReport],
    ) -> list[Evidence]:
        """Reorder recall candidates with a cross-encoder when one is configured.

        Any failure keeps the fused order and records the rerank channel as
        unavailable, so a missing key or provider fault never breaks search.
        """
        if self._rerank_factory is None or not fused:
            return fused
        try:
            adapter = self._rerank_factory(user_id)
        except Exception as exc:  # a broken credential must not fail the search
            logger.warning(
                "service.retrieval.rerank_credential_failed",
                error_type=type(exc).__name__,
            )
            adapter = None
        if adapter is None or not adapter.is_configured:
            reports["rerank"] = ChannelReport(
                channel="rerank",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="rerank unavailable",
            )
            return fused

        head = fused[: self._rerank_top_n]
        try:
            scores = adapter.rerank(query, [item.snippet for item in head])
            reranked = apply_relevance(head, scores)
        except RerankUnavailable as exc:
            logger.warning(
                "service.retrieval.rerank_failed", error_type=type(exc).__name__
            )
            reports["rerank"] = ChannelReport(
                channel="rerank",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="rerank unavailable",
            )
            return fused
        except ValueError as exc:
            logger.error(
                "service.retrieval.rerank_contract_failed",
                error_type=type(exc).__name__,
            )
            reports["rerank"] = ChannelReport(
                channel="rerank",
                status=ChannelStatus.UNAVAILABLE,
                result_count=0,
                detail="rerank unavailable",
            )
            return fused

        reports["rerank"] = ChannelReport(
            channel="rerank",
            status=ChannelStatus.OK,
            result_count=len(reranked),
        )
        return combine_reranked(reranked, fused[self._rerank_top_n :])

    # Scope -----------------------------------------------------------------
    def _authorized_scope(
        self,
        *,
        user_id: UUID,
        scope: SearchScope,
        project_id: UUID | None,
        paper_ids: list[UUID] | None,
    ) -> dict[UUID, UUID]:
        """Return ``paper_id -> user_paper_id`` after authorization."""
        if scope is SearchScope.PROJECT:
            if project_id is None:
                raise NotFoundError(
                    "项目不存在",
                    code=ErrorCode.PROJECT_NOT_FOUND,
                )
            project = self._projects.get_project(project_id)
            if project is None or project.user_id != user_id:
                raise NotFoundError("项目不存在", code=ErrorCode.PROJECT_NOT_FOUND)
            member_ids = list(self._projects.paper_ids_of(project_id))
            scope_map = self._papers.paper_scope_of_entries(
                user_id=user_id,
                user_paper_ids=member_ids,
            )
            return _narrow_scope(scope_map, paper_ids)

        if scope is SearchScope.PAPER:
            requested = paper_ids or []
            if not requested:
                raise NotFoundError("论文不存在", code=ErrorCode.PAPER_NOT_FOUND)
            owned = self._papers.user_papers_by_ids(
                user_id=user_id,
                user_paper_ids=requested,
            )
            if len(owned) != len(set(requested)):
                raise NotFoundError("论文不存在", code=ErrorCode.PAPER_NOT_FOUND)
            return self._papers.paper_scope_of_entries(
                user_id=user_id,
                user_paper_ids=requested,
            )

        scope_map = self._papers.paper_scope_for_user(user_id)
        return _narrow_scope(scope_map, paper_ids)


def _narrow_scope(
    scope_map: dict[UUID, UUID],
    paper_ids: list[UUID] | None,
) -> dict[UUID, UUID]:
    """Intersect an already-authorized scope with caller-requested entry ids."""
    if not paper_ids:
        return scope_map
    allowed = set(paper_ids)
    return {
        shared_id: entry_id
        for shared_id, entry_id in scope_map.items()
        if entry_id in allowed
    }


def _overall_status(reports: dict[str, ChannelReport]) -> SearchStatus:
    statuses = {report.status for report in reports.values()}
    if statuses == {ChannelStatus.OK}:
        return SearchStatus.OK
    if ChannelStatus.OK in statuses:
        return SearchStatus.DEGRADED
    return SearchStatus.UNAVAILABLE


def _user_facing(
    evidence: Evidence,
    authorized: dict[UUID, UUID],
    papers_by_id: dict[UUID, Paper],
) -> Evidence:
    paper = papers_by_id.get(evidence.paper_id)
    return replace(
        evidence,
        paper_id=authorized.get(evidence.paper_id, evidence.paper_id),
        paper_title=paper.title if paper is not None else None,
        paper_year=paper.year if paper is not None else None,
    )
