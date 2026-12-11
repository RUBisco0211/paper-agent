"""Behavioral coverage for paper context compression."""

import asyncio
import json
import re
from copy import deepcopy
from types import SimpleNamespace

import pytest
from agentscope.agent import ContextConfig
from agentscope.message import (
    AssistantMsg,
    DataBlock,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    UserMsg,
)
from structlog.testing import capture_logs

from agent_service.compaction import (
    PAPER_COMPRESSION_PROMPT,
    PaperCompactionMiddleware,
    PaperSummarySchema,
    _parse_paper_index,
    build_paper_context_config,
)
from agent_service.paper_agent import PaperAgent


@pytest.mark.parametrize(
    "size,trigger,reserve",
    [
        (128000, 0.75, 0.20),
        (200000, 0.75, 0.15),
        (1000000, 0.16, 0.03),
        (None, 0.75, 0.20),
        (True, 0.75, 0.20),
        (-1, 0.75, 0.20),
        ("bad", 0.75, 0.20),
        (10000000, 0.05, 0.01),
    ],
)
def test_context_uses_bounded_thresholds_when_model_sizes_vary(size, trigger, reserve):
    config = build_paper_context_config(SimpleNamespace(context_size=size))
    assert config.trigger_ratio == pytest.approx(trigger)
    assert config.reserve_ratio == pytest.approx(reserve)
    assert config.context_buffer_ratio < config.trigger_ratio
    assert config.tool_result_limit == 16000
    assert config.max_image_num == 20


def test_context_preserves_overrides_when_caller_sets_low_trigger():
    config = build_paper_context_config(
        None, ContextConfig(trigger_ratio=0.02, tool_result_limit=50)
    )
    assert config.trigger_ratio == 0.02
    assert config.tool_result_limit == 50
    assert config.reserve_ratio < 0.02
    assert config.context_buffer_ratio < 0.02


def pair(name, data, args=None, key=None):
    key = key or name
    return [
        ToolCallBlock(id=key, name=name, input=json.dumps(args or {})),
        ToolResultBlock(id=key, name=name, output=json.dumps(data), state="success"),
    ]


def paper_index(summary):
    text = (
        summary
        if isinstance(summary, str)
        else "\n".join(b.text for b in summary if isinstance(b, TextBlock))
    )
    body = re.search(r"<paper-index>(.*?)</paper-index>", text, re.S)[1]
    papers, citations = {}, {}
    _parse_paper_index(body, papers, citations)
    return {"papers": papers, "citations": citations}


def test_memory_keeps_objects_when_compression_is_skipped():
    async def run():
        context = [UserMsg("user", "hello")]
        summary = [TextBlock(text="previous")]
        agent = SimpleNamespace(state=SimpleNamespace(context=context, summary=summary))

        async def skip():
            return "unchanged"

        result = await PaperCompactionMiddleware().on_compress_context(agent, {}, skip)
        assert result == "unchanged"
        assert agent.state.context is context
        assert agent.state.summary is summary

    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
def test_paper_index_preserves_only_registered_evidence_when_history_is_removed(
    partial,
):
    async def run():
        blocks = pair("list_papers", {"papers": [{"id": "p1", "title": "Known title"}]})
        blocks += pair(
            "read_paper",
            {"page": 3, "markdown": "text", "citation_id": "cit_forbidden"},
            {"paper_id": "p1"},
        )
        blocks += pair(
            "read_paper_image", {"page": 4}, {"paper_id": "p1", "block_id": 8}
        )
        blocks += pair(
            "search_papers",
            {
                "evidence": [
                    {
                        "citation_id": "cit_valid",
                        "paper_id": "p1",
                        "title_path": "Results",
                        "page_start": 3,
                        "page_end": 4,
                        "snippet": "We achieve 28.4 BLEU on WMT14.",
                    },
                    {"citation_id": "unregistered"},
                ]
            },
        )
        blocks += pair(
            "discover_papers", {"evidence": [{"citation_id": "cit_external"}]}
        )
        blocks += [TextBlock(text="retained")]
        msg = AssistantMsg("Reader", blocks)
        agent = SimpleNamespace(
            name="Reader",
            session_id="session",
            state=SimpleNamespace(context=[msg], summary=""),
        )

        async def compress():
            if partial:
                boundary = deepcopy(msg)
                boundary.content = boundary.content[-1:]
                agent.state.context = [boundary]
            else:
                agent.state.context = []
            agent.state.summary = "academic summary"

        with capture_logs() as logs:
            await PaperCompactionMiddleware().on_compress_context(agent, {}, compress)
        data = paper_index(agent.state.summary)
        assert data["papers"]["p1"] == {
            "title": "Known title",
            "pages": [3],
            "images": [{"block_id": 8, "page": 4}],
        }
        assert data["citations"] == {
            "cit_valid": {
                "paper_id": "p1",
                "title_path": "Results",
                "page_start": 3,
                "page_end": 4,
                "snippet": "We achieve 28.4 BLEU on WMT14.",
            }
        }
        assert "### Known title (`p1`)" in agent.state.summary
        assert (
            '`[cit_valid]` (pages=3-4, Results): "We achieve 28.4 BLEU on WMT14."'
            in agent.state.summary
        )
        event = logs[-1]
        assert event["event"] == "paper_context_compressed"
        assert set(event) == {
            "event",
            "log_level",
            "agent_name",
            "session_id",
            "messages_before",
            "messages_after",
            "indexed_papers",
            "indexed_citations",
            "duration_ms",
        }
        assert "academic summary" not in str(event)
        assert "Known title" not in str(event)

    asyncio.run(run())


@pytest.mark.parametrize("structured", [False, True])
def test_paper_index_accumulates_without_duplicates_when_model_repeats_old_index(
    structured,
):
    async def run():
        agent = SimpleNamespace(
            name="Reader", state=SimpleNamespace(context=[], summary="")
        )
        middleware = PaperCompactionMiddleware()
        for page in [2, 1, 2]:
            agent.state.context = [
                AssistantMsg(
                    "Reader",
                    pair(
                        "read_paper",
                        {"page": page, "markdown": "text"},
                        {"paper_id": "p1"},
                    ),
                )
            ]

            async def compress():
                old = agent.state.summary
                text = old if isinstance(old, str) else "\n".join(b.text for b in old)
                agent.state.summary = (
                    [TextBlock(text=text + text)] if structured else text + text
                )
                agent.state.context = []

            await middleware.on_compress_context(agent, {}, compress)
        assert paper_index(agent.state.summary)["papers"]["p1"]["pages"] == [1, 2]
        assert str(agent.state.summary).count("<paper-index>") == 1

    asyncio.run(run())


def test_compression_skips_invalid_results_when_tools_return_bad_json():
    async def run():
        blocks = []
        for index, output in enumerate(["bad json", "[]", "null", '{"papers": 7}']):
            blocks += [
                ToolCallBlock(id=str(index), name="list_papers", input="{}"),
                ToolResultBlock(id=str(index), name="list_papers", output=output),
            ]
        agent = SimpleNamespace(
            name="Reader",
            state=SimpleNamespace(context=[AssistantMsg("Reader", blocks)], summary=""),
        )

        async def compress():
            agent.state.context = []
            agent.state.summary = "summary"

        await PaperCompactionMiddleware().on_compress_context(agent, {}, compress)
        assert agent.state.summary == "summary"

    asyncio.run(run())


class AcademicModel:
    context_size = 1000

    def __init__(self, fail=False):
        self.fail = fail
        self.request = None

    async def count_tokens(self, messages, tools=None):
        return len(str(messages))

    async def generate_structured_output(self, *, messages, structured_model):
        self.request = (messages, structured_model)
        if self.fail:
            raise RuntimeError("summary unavailable")
        return SimpleNamespace(
            finished_reason="stop",
            content=dict.fromkeys(structured_model["properties"], "summary"),
            usage=None,
        )


@pytest.mark.parametrize("dependency", ["reserve_ratio", "context_buffer_ratio"])
@pytest.mark.parametrize("fail", [False, True])
def test_agent_keeps_paper_index_when_framework_compresses_or_falls_back(
    fail, dependency
):
    async def run():
        model = AcademicModel(fail)
        from agentscope.tool import Toolkit

        from agent_service.tools import build_agent_tools

        tools = await build_agent_tools(
            "11111111-1111-1111-1111-111111111111",
            "agent",
            "22222222-2222-2222-2222-222222222222",
        )
        large_model = AcademicModel()
        large_model.context_size = 1_000_000
        PaperAgent(
            name="LargeReader",
            system_prompt="Read papers.",
            model=large_model,
            toolkit=Toolkit(tools=tools),
            context_config=ContextConfig(**{dependency: 0.18}),
        )
        agent = PaperAgent(
            name="Reader",
            model=model,
            system_prompt="Read papers.",
            toolkit=Toolkit(tools=tools),
        )
        agent.state.context = [
            AssistantMsg(
                "Reader",
                pair(
                    "read_paper",
                    {"page": 7, "markdown": "text", "title": "Title"},
                    {"paper_id": "p1"},
                ),
            ),
            UserMsg("user", "history " * 1000),
        ]
        await agent.compress_context()
        assert paper_index(agent.state.summary)["papers"]["p1"]["pages"] == [7]
        messages, schema = model.request
        assert schema == PaperSummarySchema.model_json_schema()
        assert set(schema["properties"]) == {
            "research_goal",
            "papers_covered",
            "verified_findings",
            "completed_actions",
            "open_questions",
        }
        assert any("Only search_papers" in str(message.content) for message in messages)
        assert "{current_time}" not in str(messages)
        assert "Current time:" in PAPER_COMPRESSION_PROMPT

    asyncio.run(run())


@pytest.mark.parametrize("field,value", [("trigger_ratio", 0.8), ("max_image_num", 5)])
def test_context_preserves_explicit_defaults_when_caller_sets_them(field, value):
    config = build_paper_context_config(None, ContextConfig(**{field: value}))
    assert getattr(config, field) == value


def test_context_rejects_missing_fields_when_schema_does_not_match_template():
    with pytest.raises(ValueError, match="summary_template"):
        build_paper_context_config(
            None, ContextConfig(summary_schema={"type": "object", "properties": {}})
        )


async def compress_blocks(
    blocks=(), previous="", session="session", summary="summary", size=128000
):
    agent = SimpleNamespace(
        name="Reader",
        model=SimpleNamespace(context_size=size),
        state=SimpleNamespace(
            context=[AssistantMsg("Reader", list(blocks))],
            summary=previous,
            session_id=session,
        ),
    )

    async def compress():
        agent.state.context = []
        agent.state.summary = summary

    await PaperCompactionMiddleware().on_compress_context(agent, {}, compress)
    return agent.state.summary


@pytest.mark.parametrize("name", ["read_paper", "read_paper_image"])
@pytest.mark.parametrize("state", ["error", "denied", "interrupted"])
def test_paper_index_ignores_results_when_reading_does_not_succeed(name, state):
    blocks = pair(name, {"page": 1, "markdown": ""}, {"paper_id": "p", "block_id": 1})
    blocks[-1].state = state
    assert asyncio.run(compress_blocks(blocks)) == "summary"


@pytest.mark.parametrize(
    "name,data",
    [
        ("read_paper", {"page": 1}),
        ("read_paper", {"page": True, "markdown": ""}),
        ("read_paper_image", {}),
        ("read_paper_image", {"page": 1, "status": "error"}),
        ("search_papers", {"evidence": [], "status": "error"}),
        ("search_papers", {}),
        ("list_papers", {}),
        ("list_papers", {"papers": [{"id": "p"}], "status": "error"}),
    ],
)
def test_paper_index_ignores_results_when_response_contract_is_missing(name, data):
    assert (
        asyncio.run(compress_blocks(pair(name, data, {"paper_id": "p", "page": 1})))
        == "summary"
    )


def test_paper_index_preserves_media_when_image_and_summary_contain_data_blocks():
    media = DataBlock(
        source={
            "type": "url",
            "url": "https://example.com/image.png",
            "media_type": "image/png",
        }
    )
    blocks = pair("read_paper_image", {}, {"paper_id": "p", "block_id": 3})
    blocks[-1].output = [TextBlock(text='{"page":2}'), media]
    summary = asyncio.run(
        compress_blocks(blocks, summary=[media, TextBlock(text="summary")])
    )
    assert summary[0] is media
    assert paper_index(summary)["papers"]["p"] == {
        "title": None,
        "pages": [],
        "images": [{"block_id": 3, "page": 2}],
    }


def test_context_applies_academic_defaults_when_all_default_fields_are_deserialized():
    config = build_paper_context_config(
        None, ContextConfig.model_validate(ContextConfig().model_dump())
    )
    assert config.trigger_ratio == 0.75
    assert config.max_image_num == 20


@pytest.mark.parametrize("size,budget", [(1000, 1000), (128000, 6000)])
def test_paper_index_keeps_latest_records_when_accumulated_evidence_exceeds_budget(
    size, budget
):
    blocks = []
    for index in range(100):
        blocks += pair(
            "list_papers",
            {"papers": [{"id": f"p{index}", "title": "t" * 100}]},
            key=f"p{index}",
        )
        blocks += pair(
            "search_papers",
            {"evidence": [{"citation_id": f"cit_{index}", "title_path": "x" * 100}]},
            key=f"c{index}",
        )
    summary = asyncio.run(compress_blocks(blocks, size=size))
    tag = summary[summary.index("<paper-index>") :]
    assert len(tag) <= budget
    data = paper_index(summary)
    assert "p99" in data["papers"]
    assert "p0" not in data["papers"]
    assert not data["citations"]


def test_paper_index_keeps_latest_citations_when_search_evidence_exceeds_budget():
    evidence = [
        {"citation_id": f"cit_{i}", "title_path": "x" * 100} for i in range(100)
    ]
    summary = asyncio.run(
        compress_blocks(pair("search_papers", {"evidence": evidence}))
    )
    data = paper_index(summary)
    assert len(summary[summary.index("<paper-index>") :]) <= 6000
    assert "cit_99" in data["citations"]
    assert "cit_0" not in data["citations"]


def test_paper_index_keeps_recently_updated_papers_when_old_records_are_evicted():
    async def run():
        initial = await compress_blocks(
            pair(
                "list_papers",
                {"papers": [{"id": f"p{i}", "title": "t" * 50} for i in range(20)]},
            )
        )
        blocks = pair("read_paper", {"page": 1, "markdown": ""}, {"paper_id": "p0"})
        blocks += pair("list_papers", {"papers": [{"id": "new", "title": "n" * 100}]})
        return await compress_blocks(blocks, previous=initial, size=1000)

    data = paper_index(asyncio.run(run()))
    assert "p0" in data["papers"]
    assert "new" in data["papers"]
    assert "p1" not in data["papers"]


def test_paper_index_remains_bounded_when_one_record_exceeds_entire_budget():
    summary = asyncio.run(
        compress_blocks(
            pair("list_papers", {"papers": [{"id": "p", "title": "x" * 20000}]}),
            size=1000,
        )
    )
    assert len(summary[summary.index("<paper-index>") :]) <= 1000


def test_paper_index_truncates_and_carries_snippets_when_compressed_repeatedly():
    long_snippet = "A" * 120
    first = asyncio.run(
        compress_blocks(
            pair(
                "search_papers",
                {
                    "evidence": [
                        {
                            "citation_id": "cit_long",
                            "paper_id": "p1",
                            "title_path": "Method",
                            "page_start": 5,
                            "page_end": 5,
                            "snippet": long_snippet,
                        }
                    ]
                },
            )
        )
    )
    second = asyncio.run(compress_blocks(previous=first, summary="next summary"))
    cite = paper_index(second)["citations"]["cit_long"]
    assert cite["page_start"] == 5
    assert cite["page_end"] == 5
    assert cite["title_path"] == "Method"
    assert len(cite["snippet"]) == 80
    assert cite["snippet"].endswith("...")
    assert "### (`p1`)" in second
    assert "(pages=5, Method):" in second


def test_paper_index_roundtrips_edge_fields_when_recompressed():
    first = asyncio.run(
        compress_blocks(
            pair(
                "search_papers",
                {
                    "evidence": [
                        {
                            "citation_id": "cit_title_only",
                            "paper_id": "unread",
                            "title_path": "p.12",
                            "page_start": None,
                            "page_end": None,
                            "snippet": "Only section label.",
                        },
                        {
                            "citation_id": "cit_start_only",
                            "paper_id": "unread",
                            "title_path": "Methods (ablation), Setup: A",
                            "page_start": 7,
                            "page_end": None,
                        },
                        {
                            "citation_id": "cit_end_only",
                            "paper_id": "unread",
                            "title_path": None,
                            "page_start": None,
                            "page_end": 9,
                        },
                    ]
                },
            )
        )
    )
    second = asyncio.run(compress_blocks(previous=first, summary="next summary"))
    parsed = paper_index(second)
    assert "unread" not in parsed["papers"]
    assert parsed["citations"]["cit_title_only"] == {
        "paper_id": "unread",
        "title_path": "p.12",
        "page_start": None,
        "page_end": None,
        "snippet": "Only section label.",
    }
    assert parsed["citations"]["cit_start_only"] == {
        "paper_id": "unread",
        "title_path": "Methods (ablation), Setup: A",
        "page_start": 7,
        "page_end": None,
        "snippet": None,
    }
    assert parsed["citations"]["cit_end_only"] == {
        "paper_id": "unread",
        "title_path": None,
        "page_start": None,
        "page_end": 9,
        "snippet": None,
    }


def test_paper_index_keeps_figure_when_framework_replaces_image_with_reminder():
    blocks = pair("read_paper_image", {}, {"paper_id": "p1", "block_id": 5})
    blocks[-1].output = [
        TextBlock(text='{"page": 4, "title": "Vision Paper"}'),
        TextBlock(
            text="<system-reminder>The image is removed to free up context space."
            "</system-reminder>"
        ),
    ]
    summary = asyncio.run(compress_blocks(blocks))
    assert paper_index(summary)["papers"]["p1"] == {
        "title": "Vision Paper",
        "pages": [],
        "images": [{"block_id": 5, "page": 4}],
    }


def test_paper_index_does_not_truncate_when_snippet_contains_closing_tag():
    first = asyncio.run(
        compress_blocks(
            pair(
                "search_papers",
                {
                    "evidence": [
                        {
                            "citation_id": "cit_first",
                            "paper_id": "p1",
                            "snippet": "Literal </paper-index> inside text.",
                        },
                        {
                            "citation_id": "cit_second",
                            "paper_id": "p1",
                            "snippet": "Must survive roundtrip.",
                        },
                    ]
                },
            )
        )
    )
    second = asyncio.run(compress_blocks(previous=first, summary="next summary"))
    citations = paper_index(second)["citations"]
    assert set(citations) == {"cit_first", "cit_second"}
    assert citations["cit_second"]["snippet"] == "Must survive roundtrip."


def test_paper_index_records_paper_title_from_search_results_when_unlisted():
    summary = asyncio.run(
        compress_blocks(
            pair(
                "search_papers",
                {
                    "evidence": [
                        {
                            "citation_id": "cit_111111111111",
                            "paper_id": "p_only_searched",
                            "paper_title": "Attention Is All You Need",
                            "page_start": 2,
                            "page_end": 2,
                            "snippet": "Scaled dot-product attention.",
                        }
                    ]
                },
            )
        )
    )
    parsed = paper_index(summary)
    assert parsed["papers"]["p_only_searched"]["title"] == "Attention Is All You Need"
    assert "cit_111111111111" in parsed["citations"]


def test_attach_cited_ids_records_structured_metadata_for_terminal_assistant_messages():
    from agentscope.types import ReplyFinishedReason

    from agent_service.compaction import attach_cited_ids

    unfinished = AssistantMsg("assistant", [TextBlock(text="Draft [cit_111111111111]")])
    assert attach_cited_ids(unfinished) is unfinished
    assert not (unfinished.metadata or {}).get("paper_agent")

    terminal = AssistantMsg(
        "assistant",
        [
            TextBlock(
                text=(
                    "Claim [cit_aaaaaaaaaaaa] and repeat [cit_aaaaaaaaaaaa], "
                    "plus [cit_bbbbbbbbbbbb]. Ignore `[cit_cccccccccccc]` "
                    "and ```\n[cit_dddddddddddd]\n```."
                )
            )
        ],
        finished_reason=ReplyFinishedReason.COMPLETED,
    )
    updated = attach_cited_ids(terminal)
    assert updated.metadata["paper_agent"]["cited_ids"] == [
        "cit_aaaaaaaaaaaa",
        "cit_bbbbbbbbbbbb",
    ]


def test_paper_index_evicts_uncited_noise_before_cited_evidence_when_over_budget():
    async def run():
        evidence = [
            {
                "citation_id": f"cit_{idx:012x}",
                "paper_id": "p1",
                "paper_title": "Budget Paper",
                "page_start": idx + 1,
                "page_end": idx + 1,
                "snippet": f"Snippet {idx} " + ("x" * 70),
            }
            for idx in range(25)
        ]
        blocks = pair("search_papers", {"evidence": evidence})
        assistant_msg = AssistantMsg(
            "assistant",
            [*blocks, TextBlock(text="Core finding [cit_000000000000].")],
            metadata={"paper_agent": {"cited_ids": ["cit_000000000000"]}},
        )
        agent = SimpleNamespace(
            name="Reader",
            model=SimpleNamespace(context_size=12_000),
            state=SimpleNamespace(
                session_id="s1",
                context=[UserMsg("user", "q"), assistant_msg],
                summary=None,
            ),
        )

        async def compress():
            agent.state.context = [UserMsg("user", "next")]
            agent.state.summary = "compressed"
            return "ok"

        await PaperCompactionMiddleware().on_compress_context(agent, {}, compress)
        parsed = paper_index(agent.state.summary)
        # Early cited evidence must survive while later uncited noise is evicted.
        assert "cit_000000000000" in parsed["citations"]
        assert "cit_000000000001" not in parsed["citations"]

    asyncio.run(run())
