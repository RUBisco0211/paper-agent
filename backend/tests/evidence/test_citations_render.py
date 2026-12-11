"""Readable citation rendering for email and non-UI text outputs."""

from app.literature_support.evidence.citations import (
    CitationReference,
    render_readable_citations,
)


def test_readable_citations_replaces_registered_ids_and_appends_references_when_present(
) -> None:
    markdown = (
        "Sparse attention lowers memory [cit_111111111111] and scales well "
        "[cit_222222222222], as confirmed again [cit_111111111111]. "
        "Hallucinated refs [cit_deadbeefcafe] must disappear."
    )
    rendered = render_readable_citations(
        markdown,
        {
            "cit_111111111111": CitationReference(
                title="Longformer",
                page_start=3,
                page_end=4,
                title_path="3 Method",
            ),
            "cit_222222222222": CitationReference(
                title="BigBird",
                page_start=None,
                page_end=None,
                title_path=None,
            ),
        },
    )

    assert "cit_111111111111" not in rendered
    assert "cit_222222222222" not in rendered
    assert "cit_deadbeefcafe" not in rendered
    assert "[1]" in rendered and "[2]" in rendered
    assert "## 参考来源" in rendered
    assert "[1] 《Longformer》第 3-4 页（3 Method）" in rendered
    assert "[2] 《BigBird》" in rendered
    assert "第 None 页" not in rendered


def test_readable_citations_preserves_code_blocks_and_inline_code_when_rendering(
) -> None:
    markdown = (
        "Prose [cit_111111111111] and inline `[cit_111111111111]`.\n\n"
        "```text\nliteral [cit_deadbeefcafe]\n```"
    )
    rendered = render_readable_citations(
        markdown,
        {
            "cit_111111111111": CitationReference(
                title="Attention",
                page_start=5,
                page_end=5,
                title_path=None,
            ),
        },
    )

    assert "Prose [1]" in rendered
    assert "`[cit_111111111111]`" in rendered
    assert "literal [cit_deadbeefcafe]" in rendered
