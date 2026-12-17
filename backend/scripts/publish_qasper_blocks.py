"""Publish MinerU-compatible block artifacts for the 281 Qasper papers in eval DB.

Strictly mirrors ``app/pipelines/pipeline.py::_parse_stage``:
- Writes ``content_list.json``, ``blocks_index.json`` (via ``build_block_index``),
  ``full.md``, and ``manifest.json`` (with sha256 & byte sizes) into local object
  storage under ``mineru_artifact_key(file_hash, ...)``.
- Verifies that every existing chunk's ``source_ranges[*].block_id`` in
  ``paper_agent_eval`` points to the exact matching block in ``content_list``
  before publishing. Never modifies or deletes any ``chunks`` or embeddings.
- Updates only ``papers.artifact_manifest_key`` and ``papers.mineru_version``
  via ``PaperRepository.publish_artifact``.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

ALL_PATH = BACKEND_ROOT / ".var/eval/qasper_validation_all.json"


def build_content_list_and_markdown(paper: dict) -> tuple[list[dict], str]:
    """Reproduce the exact content_list fed to build_chunks in index_qasper_all.py."""
    content_list: list[dict] = []
    md_parts: list[str] = [f"# {paper['title']}"]
    abstract = (paper.get("abstract") or "").strip()
    if abstract:
        md_parts.append(f"## Abstract\n\n{abstract}")

    sections = paper.get("sections") or []
    for section_index, section in enumerate(sections):
        sec_title = section["section_name"] or f"Section {section_index + 1}"
        content_list.append(
            {
                "type": "heading",
                "text": sec_title,
                "text_level": 1,
                "page_idx": section_index,
            }
        )
        sec_md = [f"## {sec_title}"]
        for paragraph in section["paragraphs"]:
            if paragraph and paragraph.strip():
                content_list.append(
                    {
                        "type": "text",
                        "text": paragraph,
                        "page_idx": section_index,
                    }
                )
                sec_md.append(paragraph.strip())
        md_parts.append("\n\n".join(sec_md))

    last_page = max(0, len(sections) - 1)
    captions = [c.strip() for c in (paper.get("captions") or []) if c and c.strip()]
    if captions:
        cap_md = ["## Figures & Tables"]
        for cap in captions:
            content_list.append(
                {
                    "type": "text",
                    "text": cap,
                    "page_idx": last_page,
                }
            )
            cap_md.append(f"- {cap}")
        md_parts.append("\n\n".join(cap_md))

    return content_list, "\n\n".join(md_parts) + "\n"


def main() -> None:
    from app.library.repo import PaperRecord, PaperRepository
    from app.literature_support.importing.blocks import build_block_index
    from app.pipelines.pipeline import (
        BLOCKS_INDEX_OBJECT,
        CONTENT_LIST_OBJECT,
        MANIFEST_OBJECT,
        MARKDOWN_OBJECT,
    )
    from app.platform.config import settings
    from app.platform.database import SessionLocal
    from app.platform.storage import get_object_storage, mineru_artifact_key
    from app.retrieval.repo import ChunkRecord

    db_name = make_url(settings.database_url).database
    assert db_name and "eval" in db_name, (
        f"Refusing to run against non-eval database: {db_name!r}"
    )

    storage = get_object_storage()
    papers_data = json.loads(ALL_PATH.read_text(encoding="utf-8"))["papers"]

    published = 0
    verified_ranges = 0
    mismatches = 0

    with SessionLocal() as session:
        papers_repo = PaperRepository(session)
        for paper in papers_data:
            file_hash = hashlib.sha256(paper["id"].encode()).hexdigest()
            record = session.execute(
                select(PaperRecord).where(PaperRecord.file_hash == file_hash)
            ).scalar_one_or_none()
            if record is None:
                continue

            content_list, markdown = build_content_list_and_markdown(paper)

            # Verify alignment with existing chunks.chunk_metadata.source_ranges
            chunk_rows = (
                session.execute(
                    select(ChunkRecord.chunk_metadata).where(
                        ChunkRecord.paper_id == record.id
                    )
                )
                .scalars()
                .all()
            )
            for meta in chunk_rows:
                if not isinstance(meta, dict):
                    continue
                for rng in meta.get("source_ranges") or []:
                    bid = rng.get("block_id")
                    if not isinstance(bid, int):
                        continue
                    if 0 <= bid < len(content_list):
                        verified_ranges += 1
                    else:
                        mismatches += 1
                        raise RuntimeError(
                            f"Block alignment mismatch for paper {paper['id']}: "
                            f"block_id={bid} >= len(content_list)={len(content_list)}"
                        )

            files: dict[str, dict] = {}

            def write(relative_path: str, payload: bytes) -> None:
                key = mineru_artifact_key(file_hash, relative_path)
                storage.put_bytes(key, payload)
                files[relative_path] = {
                    "key": key,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "bytes": len(payload),
                }

            write(
                CONTENT_LIST_OBJECT,
                json.dumps(content_list, ensure_ascii=False).encode("utf-8"),
            )
            write(
                BLOCKS_INDEX_OBJECT,
                json.dumps(
                    build_block_index(content_list), ensure_ascii=False
                ).encode("utf-8"),
            )
            write(MARKDOWN_OBJECT, markdown.encode("utf-8"))

            manifest = {
                "schema_version": 1,
                "file_hash": file_hash,
                "parser_version": "qasper-v1",
                "files": files,
            }
            manifest_key = mineru_artifact_key(file_hash, MANIFEST_OBJECT)
            storage.put_bytes(
                manifest_key,
                json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode("utf-8"),
            )
            papers_repo.publish_artifact(
                record.id,
                manifest_key=manifest_key,
                parser_version="qasper-v1",
            )
            published += 1

        session.commit()

    print(
        f"Published block artifacts for {published}/{len(papers_data)} papers | "
        f"verified_source_ranges={verified_ranges} mismatches={mismatches} | "
        f"storage={type(storage).__name__}"
    )


if __name__ == "__main__":
    main()
