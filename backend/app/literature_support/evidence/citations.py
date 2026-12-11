"""Stable identifiers for evidence-backed citations.

A citation id is derived from the chunks it points at, so the same evidence
resolves to the same id without a global counter, and the model can only refer
to ids that the backend actually stored.
"""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

_CITATION_MARKER = re.compile(r"\[(cit_[0-9a-f]{12})\]")
_CODE_SPAN = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)")


@dataclass(frozen=True, slots=True)
class CitationReference:
    """Human-readable metadata for a registered session citation."""

    title: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    title_path: str | None = None


def build_citation_id(chunk_ids: list[UUID]) -> str:
    """Deterministic id for one piece of evidence."""
    if not chunk_ids:
        raise ValueError("引用必须至少包含一个 chunk")
    payload = ":".join(sorted(str(chunk_id) for chunk_id in chunk_ids))
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]
    return f"cit_{digest}"


def render_readable_citations(
    markdown: str,
    citations: Mapping[str, CitationReference],
) -> str:
    """Replace registered citation ids with numbered footnotes and drop fake ids.

    Code blocks and inline code spans are left untouched so literal markers in
    code examples are never altered.
    """
    if not markdown or "cit_" not in markdown:
        return markdown

    order: dict[str, int] = {}

    def _replace(match: re.Match[str]) -> str:
        cid = match.group(1)
        if cid not in citations:
            return ""
        number = order.get(cid)
        if number is None:
            number = len(order) + 1
            order[cid] = number
        return f"[{number}]"

    parts = _CODE_SPAN.split(markdown)
    rewritten = "".join(
        part if index % 2 == 1 else _CITATION_MARKER.sub(_replace, part)
        for index, part in enumerate(parts)
    )
    if not order:
        return rewritten

    lines = ["", "## 参考来源"]
    for cid, number in order.items():
        ref = citations[cid]
        title = (ref.title or "").strip() or "未命名文献"
        pages = _format_page_label(ref.page_start, ref.page_end)
        section = (ref.title_path or "").strip()
        entry = f"- [{number}] 《{title}》"
        if pages:
            entry += pages
        if section:
            entry += f"（{section}）"
        lines.append(entry)
    return rewritten.rstrip() + "\n" + "\n".join(lines)


def _format_page_label(page_start: int | None, page_end: int | None) -> str:
    if isinstance(page_start, int) and page_start > 0:
        if isinstance(page_end, int) and page_end > page_start:
            return f"第 {page_start}-{page_end} 页"
        return f"第 {page_start} 页"
    if isinstance(page_end, int) and page_end > 0:
        return f"第 {page_end} 页"
    return ""
