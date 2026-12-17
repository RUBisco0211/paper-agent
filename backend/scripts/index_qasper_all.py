"""Build a standalone 281-paper Qasper eval database with a real loginable account.

- Uses a dedicated PostgreSQL database (default: ``paper_agent_eval``), never
  touching the production business database.
- Registers a real verified user account (default: ``eval@paper-agent.local``)
  with a standard password hash so you can log in from the frontend directly.
- Chunks all 281 Qasper validation papers using the production ``build_chunks``
  pipeline (``target_tokens=512, max_chars=4000``).
- Resumable & rate-limit safe: commits after every paper, skips already-indexed
  papers/chunks, paces requests, and backs off exponentially on 429/5xx errors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

RAW_PATH = BACKEND_ROOT / ".var/eval/qasper_validation_raw.json"
ALL_PATH = BACKEND_ROOT / ".var/eval/qasper_validation_all.json"


def _gold(question: dict) -> tuple[bool, list[str]]:
    evidence: list[str] = []
    answerable = False
    for annotation in question["answers"]:
        answer = annotation["answer"]
        if answer.get("unanswerable"):
            continue
        spans = answer.get("evidence") or []
        if spans:
            answerable = True
            evidence.extend(s for s in spans if s)
    return answerable, list(dict.fromkeys(evidence))


def build_all_dataset(raw_path: Path, out_path: Path) -> list[dict]:
    raw_papers = json.loads(raw_path.read_text(encoding="utf-8"))
    papers: list[dict] = []
    for paper in raw_papers:
        questions = []
        for q in paper.get("qas") or []:
            answerable, evidence = _gold(q)
            extractive: list[str] = []
            yes_no = None
            free_form = ""
            for annotation in q["answers"]:
                ans = annotation["answer"]
                extractive.extend(ans.get("extractive_spans") or [])
                if ans.get("yes_no") is not None:
                    yes_no = ans["yes_no"]
                if ans.get("free_form_answer"):
                    free_form = ans["free_form_answer"]
            questions.append(
                {
                    "id": q["question_id"],
                    "question": q["question"],
                    "search_query": q.get("search_query") or q["question"],
                    "answerable": answerable,
                    "gold_evidence": evidence,
                    "extractive_spans": list(dict.fromkeys(extractive)),
                    "yes_no": yes_no,
                    "free_form": free_form,
                }
            )
        captions = (paper.get("figures_and_tables") or {}).get("caption", [])
        papers.append(
            {
                "id": paper["id"],
                "title": paper["title"],
                "abstract": paper.get("abstract") or "",
                "sections": paper["full_text"],
                "captions": [c for c in captions if c and c.strip()],
                "questions": questions,
            }
        )
    papers.sort(key=lambda item: item["id"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"papers": papers}, ensure_ascii=False), encoding="utf-8"
    )
    return papers


def ensure_database(url: str) -> None:
    parsed = make_url(url)
    database = parsed.database
    assert database and "eval" in database, (
        f"Refusing to run against non-eval database: {database!r}"
    )
    admin = create_engine(parsed.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            exists = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": database},
            ).scalar()
            if not exists:
                conn.execute(text(f'CREATE DATABASE "{database}"'))
    finally:
        admin.dispose()


def migrate(url: str) -> None:
    from alembic import command
    from alembic.config import Config

    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    engine.dispose()
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")


def read_main_embedding_key(eval_url: str, master_key: str) -> str | None:
    from app.service_credentials.crypto import CredentialCipher
    from app.service_credentials.repo import (
        ServiceCredentialRecord,
        ServiceCredentialRepository,
    )
    from app.service_credentials.service import ServiceCredentialService

    main_url = (
        make_url(eval_url).set(database="paper_agent").render_as_string(hide_password=False)
    )
    main_engine = create_engine(main_url)
    MainSession = sessionmaker(bind=main_engine)
    try:
        with MainSession() as msession:
            rec = (
                msession.execute(
                    select(ServiceCredentialRecord)
                    .where(ServiceCredentialRecord.kind == "embedding")
                    .limit(1)
                )
                .scalar_one_or_none()
            )
            if rec is None:
                return None
            return ServiceCredentialService(
                ServiceCredentialRepository(msession),
                CredentialCipher(master_key),
            ).secret(rec.user_id, "embedding", "api_key")
    finally:
        main_engine.dispose()


def build_paper_drafts(paper: dict) -> list:
    from app.literature_support.importing.chunks import build_chunks
    from app.retrieval.domain import ChunkDraft

    content_list: list[dict] = []
    for section_index, section in enumerate(paper["sections"]):
        content_list.append(
            {
                "type": "heading",
                "text": section["section_name"] or f"Section {section_index + 1}",
                "text_level": 1,
                "page_idx": section_index,
            }
        )
        for paragraph in section["paragraphs"]:
            if paragraph and paragraph.strip():
                content_list.append(
                    {
                        "type": "text",
                        "text": paragraph,
                        "page_idx": section_index,
                    }
                )
    drafts = build_chunks(content_list, target_tokens=512, max_chars=4000)
    position = len(drafts)
    for caption in paper.get("captions") or []:
        content = (caption or "").strip()
        if not content:
            continue
        drafts.append(
            ChunkDraft(
                chunk_index=position,
                content=content,
                title_path="Figure/Table",
                block_ids=[position],
            )
        )
        position += 1
    return drafts


def embed_with_backoff(adapter, texts: list[str], *, max_retries: int = 6) -> list[list[float]]:
    for attempt in range(max_retries):
        try:
            return adapter.embed_documents(texts)
        except Exception as exc:
            if attempt == max_retries - 1:
                raise
            wait_s = min(60.0, 2.0 * (2**attempt))
            print(
                f"  [retry {attempt + 1}/{max_retries}] embed error ({type(exc).__name__}: {exc}), "
                f"sleeping {wait_s:.0f}s...",
                flush=True,
            )
            time.sleep(wait_s)
    raise RuntimeError("unreachable")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--email", default="eval@paper-agent.dev")
    parser.add_argument("--password", default="EvalPass123!")
    parser.add_argument("--display-name", default="Qasper Eval")
    parser.add_argument("--delay", type=float, default=0.35, help="Seconds to sleep between papers")
    parser.add_argument("--reset", action="store_true", help="Truncate eval DB before indexing")
    args = parser.parse_args()

    from app.platform.config import settings

    eval_url = settings.database_url
    ensure_database(eval_url)
    migrate(eval_url)

    papers = build_all_dataset(RAW_PATH, ALL_PATH)
    total_q = sum(len(p["questions"]) for p in papers)
    ans_q = sum(1 for p in papers for q in p["questions"] if q["answerable"])
    print(
        f"Prepared {ALL_PATH.name}: papers={len(papers)} questions={total_q} "
        f"(answerable={ans_q}, unanswerable={total_q - ans_q})",
        flush=True,
    )

    from app.auth.repo import UserRecord
    from app.platform.security import hash_password
    from app.library.repo import PaperRepository, UserPaperRecord
    from app.literature_support.embedding import build_embedding_adapter
    from app.platform.database import SessionLocal, engine
    from app.retrieval.repo import ChunkRepository
    from app.service_credentials.crypto import CredentialCipher
    from app.service_credentials.repo import (
        ServiceCredentialRecord,
        ServiceCredentialRepository,
    )
    from app.service_credentials.service import ServiceCredentialService

    if args.reset:
        from scripts.eval_qasper import truncate_all

        truncate_all(engine)
        print("Truncated eval database.", flush=True)

    master_key = (
        settings.credential_master_key.get_secret_value()
        if hasattr(settings.credential_master_key, "get_secret_value")
        else str(settings.credential_master_key)
    )
    api_key = os.environ.get("EMBEDDING_API_KEY") or read_main_embedding_key(
        eval_url, master_key
    )
    assert api_key, "No embedding API key available"

    adapter = build_embedding_adapter(api_key=api_key)

    with SessionLocal() as session:
        # 1. Create or reuse real loginable verified account
        user = session.execute(
            select(UserRecord).where(UserRecord.email == args.email)
        ).scalar_one_or_none()
        if user is None:
            user = UserRecord(
                email=args.email,
                password_hash=hash_password(args.password),
                display_name=args.display_name,
                email_verified_at=datetime.now(UTC),
            )
            session.add(user)
            session.flush()
            print(f"Created verified eval account: {args.email} (id={user.id})", flush=True)
        else:
            if user.email_verified_at is None:
                user.email_verified_at = datetime.now(UTC)
            print(f"Reusing eval account: {args.email} (id={user.id})", flush=True)

        # Save user's embedding credential on eval account so UI/agent searches work immediately
        existing_cred = session.execute(
            select(ServiceCredentialRecord).where(
                ServiceCredentialRecord.user_id == user.id,
                ServiceCredentialRecord.kind == "embedding",
            )
        ).scalar_one_or_none()
        if existing_cred is None:
            ServiceCredentialService(
                ServiceCredentialRepository(session), CredentialCipher(master_key)
            ).save(
                user_id=user.id,
                kind="embedding",
                label="SiliconFlow Embedding",
                fields={"api_key": api_key},
            )
        session.commit()
        user_id: UUID = user.id

    # 2. Seed & embed all 281 papers with per-paper commit (resumable)
    started = time.perf_counter()
    embedded_chunks_total = 0
    skipped_papers = 0
    total_chunks = 0

    with SessionLocal() as session:
        papers_repo = PaperRepository(session)
        chunks_repo = ChunkRepository(session)

        for idx, paper in enumerate(papers, start=1):
            file_hash = hashlib.sha256(paper["id"].encode()).hexdigest()
            record = papers_repo.get_or_add_paper(
                file_hash=file_hash,
                byte_size=sum(
                    len(p.encode("utf-8"))
                    for s in paper["sections"]
                    for p in s["paragraphs"]
                    if p
                ),
                page_count=max(1, len(paper["sections"])),
            )
            papers_repo.set_paper_metadata(
                record.id,
                bibliographic={
                    "title": paper["title"],
                    "abstract": paper.get("abstract") or None,
                    "authors": [],
                    "year": None,
                    "venue": "ACL Anthology (Qasper)",
                },
                metadata_sources=["qasper"],
            )
            # Ensure bound to eval user
            existing_up = session.execute(
                select(UserPaperRecord).where(
                    UserPaperRecord.user_id == user_id,
                    UserPaperRecord.paper_id == record.id,
                )
            ).scalar_one_or_none()
            if existing_up is None:
                papers_repo.add_user_paper(user_id=user_id, paper_id=record.id)

            existing_chunk_count = chunks_repo.count_chunks(record.id)
            if existing_chunk_count == 0:
                drafts = build_paper_drafts(paper)
                chunks_repo.replace_chunks(paper_id=record.id, drafts=drafts)
                session.flush()
                existing_chunk_count = len(drafts)
            total_chunks += existing_chunk_count

            pending = chunks_repo.pending_embedding_chunks(record.id)
            if not pending:
                skipped_papers += 1
                session.commit()
                continue

            # Embed in bounded sub-batches of 16 to respect provider RPM/TPM limits
            for start in range(0, len(pending), 16):
                batch = pending[start : start + 16]
                vectors = embed_with_backoff(adapter, [c.content for c in batch])
                for chunk, vec in zip(batch, vectors, strict=True):
                    chunks_repo.set_embedding(
                        chunk_id=chunk.id, embedding=vec, model=adapter.model
                    )
            session.commit()
            embedded_chunks_total += len(pending)

            if idx % 20 == 0 or idx == len(papers):
                elapsed = time.perf_counter() - started
                print(
                    f"[{idx:03d}/{len(papers)}] total_chunks={total_chunks} "
                    f"newly_embedded={embedded_chunks_total} skipped={skipped_papers} "
                    f"elapsed={elapsed:.1f}s",
                    flush=True,
                )
            if args.delay > 0:
                time.sleep(args.delay)

    elapsed = time.perf_counter() - started
    print(
        f"\nDONE: papers={len(papers)} total_chunks={total_chunks} "
        f"newly_embedded={embedded_chunks_total} skipped_already_done={skipped_papers} "
        f"elapsed={elapsed:.1f}s\n"
        f"DB: {make_url(eval_url).database} | Account: {args.email}",
        flush=True,
    )


if __name__ == "__main__":
    main()
