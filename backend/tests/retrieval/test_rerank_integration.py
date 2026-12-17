"""Reranking reorders fused evidence and degrades without breaking search."""

from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.library.repo import PaperRepository
from app.literature_support.evidence.rerank import RerankUnavailable
from app.retrieval.domain import ChunkDraft
from app.retrieval.repo import ChunkRepository
from tests.conftest import auth_headers

KEY = "sk-user-rerank-key"


@pytest.fixture(autouse=True)
def master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.platform.config import settings

    monkeypatch.setattr(settings, "credential_master_key", SecretStr("b" * 64))


def _upload(
    client: TestClient, api_prefix: str, token: str, pdf: bytes, name: str = "paper.pdf"
) -> str:
    before = {
        item["id"]
        for item in client.get(
            f"{api_prefix}/papers", headers=auth_headers(token)
        ).json()["items"]
    }
    response = client.post(
        f"{api_prefix}/papers",
        headers=auth_headers(token),
        files={"file": (name, pdf, "application/pdf")},
    )
    assert response.status_code == 202, response.text
    items = client.get(f"{api_prefix}/papers", headers=auth_headers(token)).json()
    added = [item["id"] for item in items["items"] if item["id"] not in before]
    assert len(added) == 1
    return added[0]


def _index_chunks_at(
    db_session: Session,
    *,
    user_paper_id: str,
    entries: list[tuple[int, str]],
) -> None:
    user_paper = PaperRepository(db_session).get_user_paper(UUID(user_paper_id))
    assert user_paper is not None and user_paper.paper_id is not None
    ChunkRepository(db_session).replace_chunks(
        paper_id=user_paper.paper_id,
        drafts=[
            ChunkDraft(
                chunk_index=index,
                content=content,
                title_path="Section",
                page_start=1,
                page_end=1,
                block_ids=[f"block-{index}"],
            )
            for index, content in entries
        ],
    )
    db_session.commit()


class StubEmbedding:
    name = "stub"
    model = "test-embedding"
    dimensions = 1024
    is_configured = True

    def embed_query(self, text: str) -> list[float]:
        return [0.1] * self.dimensions

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        raise AssertionError("search must not embed documents")


class StubRerank:
    is_configured = True

    def __init__(self, scores: dict[str, float]) -> None:
        self._scores = scores
        self.calls: list[tuple[str, list[str]]] = []

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        self.calls.append((query, list(documents)))
        return [self._scores[document] for document in documents]


class RaisingRerank:
    is_configured = True

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        raise RerankUnavailable("provider down")


def _wire(client: TestClient, monkeypatch, rerank) -> None:
    from app.platform.config import settings
    from app.retrieval import depends as retrieval_depends

    monkeypatch.setattr(settings, "rerank_enabled", True)
    monkeypatch.setattr(
        retrieval_depends, "_build_adapter", lambda api_key: StubEmbedding()
    )
    monkeypatch.setattr(
        retrieval_depends, "_build_rerank_adapter", lambda api_key: rerank
    )


def _save_key(client: TestClient, api_prefix: str, token: str) -> None:
    response = client.put(
        f"{api_prefix}/service-credentials/embedding",
        headers=auth_headers(token),
        json={"kind": "embedding", "fields": {"api_key": KEY}},
    )
    assert response.status_code == 200, response.text


def test_reranking_reorders_below_the_recall_limit(
    client: TestClient,
    api_prefix: str,
    register_user,
    make_pdf,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    completed_imports,
) -> None:
    stub = StubRerank(
        {"alpha attention": 0.1, "beta attention": 0.9, "gamma attention": 0.5}
    )
    _wire(client, monkeypatch, stub)

    token = register_user(email="rerank@example.com")["access_token"]
    _save_key(client, api_prefix, token)
    paper_a = _upload(client, api_prefix, token, make_pdf(1), "a.pdf")
    paper_b = _upload(client, api_prefix, token, make_pdf(2), "b.pdf")
    # Non-adjacent indices keep the chunks from being merged into one.
    _index_chunks_at(
        db_session,
        user_paper_id=paper_a,
        entries=[(0, "alpha attention"), (2, "beta attention")],
    )
    _index_chunks_at(
        db_session,
        user_paper_id=paper_b,
        entries=[(0, "gamma attention")],
    )

    response = client.post(
        f"{api_prefix}/search",
        headers=auth_headers(token),
        json={"query": "attention", "scope": "library"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["channels"]["rerank"]["status"] == "ok"
    assert [item["snippet"] for item in body["evidence"]] == [
        "beta attention",
        "gamma attention",
        "alpha attention",
    ]
    assert [item["score"] for item in body["evidence"]] == [0.9, 0.5, 0.1]
    assert stub.calls and stub.calls[0][0] == "attention"


def test_a_failing_reranker_keeps_fused_order_and_degrades(
    client: TestClient,
    api_prefix: str,
    register_user,
    make_pdf,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    completed_imports,
) -> None:
    _wire(client, monkeypatch, RaisingRerank())

    token = register_user(email="rerank-down@example.com")["access_token"]
    _save_key(client, api_prefix, token)
    paper_a = _upload(client, api_prefix, token, make_pdf(1), "a.pdf")
    paper_b = _upload(client, api_prefix, token, make_pdf(2), "b.pdf")
    _index_chunks_at(
        db_session,
        user_paper_id=paper_a,
        entries=[(0, "alpha attention")],
    )
    _index_chunks_at(
        db_session,
        user_paper_id=paper_b,
        entries=[(0, "beta attention")],
    )

    response = client.post(
        f"{api_prefix}/search",
        headers=auth_headers(token),
        json={"query": "attention", "scope": "library"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "degraded"
    assert body["channels"]["keyword"]["status"] == "ok"
    assert body["channels"]["rerank"]["status"] == "unavailable"
    assert body["evidence"]


def test_disabled_rerank_adds_no_channel(
    client: TestClient,
    api_prefix: str,
    register_user,
    make_pdf,
    db_session: Session,
    completed_imports,
) -> None:
    token = register_user(email="rerank-off@example.com")["access_token"]
    paper_id = _upload(client, api_prefix, token, make_pdf())
    _index_chunks_at(
        db_session, user_paper_id=paper_id, entries=[(0, "alpha attention")]
    )

    response = client.post(
        f"{api_prefix}/search",
        headers=auth_headers(token),
        json={"query": "attention", "scope": "library"},
    )

    assert response.status_code == 200, response.text
    assert "rerank" not in response.json()["channels"]


def test_reranker_is_skipped_when_recall_returns_no_candidates(
    client: TestClient,
    api_prefix: str,
    register_user,
    make_pdf,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    completed_imports,
) -> None:
    stub = StubRerank({})
    _wire(client, monkeypatch, stub)

    token = register_user(email="rerank-empty@example.com")["access_token"]
    _save_key(client, api_prefix, token)
    paper_id = _upload(client, api_prefix, token, make_pdf())
    _index_chunks_at(
        db_session,
        user_paper_id=paper_id,
        entries=[(0, "alpha attention")],
    )

    response = client.post(
        f"{api_prefix}/search",
        headers=auth_headers(token),
        json={"query": "completelyunmatchedterm", "scope": "library"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["evidence"] == []
    assert stub.calls == []


def test_reranker_is_skipped_when_scope_contains_a_single_paper(
    client: TestClient,
    api_prefix: str,
    register_user,
    make_pdf,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    completed_imports,
) -> None:
    stub = StubRerank({"alpha attention": 0.1, "beta attention": 0.9})
    _wire(client, monkeypatch, stub)

    token = register_user(email="rerank-single@example.com")["access_token"]
    _save_key(client, api_prefix, token)
    paper_id = _upload(client, api_prefix, token, make_pdf(1))
    _index_chunks_at(
        db_session,
        user_paper_id=paper_id,
        entries=[(0, "alpha attention"), (2, "beta attention")],
    )

    response = client.post(
        f"{api_prefix}/search",
        headers=auth_headers(token),
        json={"query": "attention", "scope": "library"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert "rerank" not in body["channels"]
    assert len(body["evidence"]) == 2
    assert stub.calls == []
