import asyncio
from uuid import uuid4

from agentscope.permission import PermissionBehavior

from agent_service.tools import build_agent_tools


def test_agent_tools_expose_project_capabilities_when_built() -> None:
    tools = asyncio.run(build_agent_tools(str(uuid4()), "agent", str(uuid4())))

    assert {tool.name for tool in tools} == {
        "list_papers",
        "search_papers",
        "get_paper_outline",
        "read_paper",
        "read_paper_image",
        "web_search",
        "web_fetch",
        "web_extract_excerpt",
        "discover_papers",
        "call_subagent",
        "render_ui",
        "import_selected_papers",
        "ask_user",
        "create_scheduled_task",
    }
    assert sum(not tool.is_read_only for tool in tools) == 3
    assert all("scope" not in str(tool.input_schema) for tool in tools)


def test_approved_import_tool_allows_execution_when_user_setting_permits_it() -> None:
    tools = asyncio.run(
        build_agent_tools(
            str(uuid4()),
            "agent",
            str(uuid4()),
            always_allow={"import_selected_papers": True},
        )
    )
    importer = next(tool for tool in tools if tool.name == "import_selected_papers")
    decision = asyncio.run(importer.check_permissions({}, None))
    assert decision.behavior is PermissionBehavior.ALLOW


def test_search_papers_tool_forwards_optional_paper_ids_when_provided(
    monkeypatch,
) -> None:
    captured: dict = {}

    async def fake_request(method: str, path: str, **kwargs) -> dict:
        captured["method"] = method
        captured["path"] = path
        captured["json"] = kwargs.get("json")
        return {"status": "ok", "evidence": []}

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)
    tools = asyncio.run(build_agent_tools(str(uuid4()), "agent", str(uuid4())))
    search_tool = next(tool for tool in tools if tool.name == "search_papers")

    paper_id = str(uuid4())
    asyncio.run(search_tool.call(query="attention", limit=6, paper_ids=[paper_id]))

    assert captured["method"] == "POST"
    assert captured["path"] == "search"
    assert captured["json"]["paper_ids"] == [paper_id]
    assert captured["json"]["limit"] == 6

    captured.clear()
    asyncio.run(search_tool.call(query="attention"))
    assert "paper_ids" not in captured["json"]

    captured.clear()
    asyncio.run(search_tool.call(query="attention", paper_ids=[]))
    assert "paper_ids" not in captured["json"]


def test_search_papers_strips_chunk_ids_and_caps_serialized_payload_when_evidence_is_large(
    monkeypatch,
) -> None:
    import json

    async def fake_request(method: str, path: str, **kwargs) -> dict:
        return {
            "scope": "library",
            "status": "ok",
            "channels": {"keyword": {"status": "ok", "result_count": 12}},
            "evidence": [
                {
                    "paper_id": str(uuid4()),
                    "paper_title": f"Paper {idx}",
                    "paper_year": 2025,
                    "chunk_ids": [str(uuid4()), str(uuid4())],
                    "title_path": f"Section {idx}",
                    "snippet": f"Evidence body {idx} " + ("x" * 2400),
                    "page_start": idx + 1,
                    "page_end": idx + 1,
                    "score": 0.9 - idx * 0.01,
                    "citation_id": f"cit_{idx:012x}",
                }
                for idx in range(12)
            ],
        }

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)
    tools = asyncio.run(build_agent_tools(str(uuid4()), "agent", str(uuid4())))
    search_tool = next(tool for tool in tools if tool.name == "search_papers")

    chunk = asyncio.run(search_tool.call(query="attention", limit=12))
    raw = chunk.content[0].text
    assert len(raw) <= 14_000
    parsed = json.loads(raw)
    assert parsed["evidence"]
    assert all("chunk_ids" not in item for item in parsed["evidence"])
    assert all(item["citation_id"].startswith("cit_") for item in parsed["evidence"])
    assert all(item.get("truncated") is True for item in parsed["evidence"])


def test_search_papers_defaults_limit_to_five_and_omits_truncated_flag_when_under_cap(
    monkeypatch,
) -> None:
    import json

    captured: dict = {}

    async def fake_request(method: str, path: str, **kwargs) -> dict:
        captured["json"] = kwargs.get("json")
        return {
            "scope": "library",
            "status": "ok",
            "channels": {"keyword": {"status": "ok", "result_count": 1}},
            "evidence": [
                {
                    "paper_id": str(uuid4()),
                    "paper_title": "Short Paper",
                    "chunk_ids": [str(uuid4())],
                    "snippet": "Concise evidence paragraph.",
                    "page_start": 1,
                    "page_end": 1,
                    "score": 0.8,
                    "citation_id": "cit_000000000001",
                }
            ],
        }

    monkeypatch.setattr("agent_service.tools.library.business_request", fake_request)
    tools = asyncio.run(build_agent_tools(str(uuid4()), "agent", str(uuid4())))
    search_tool = next(tool for tool in tools if tool.name == "search_papers")

    chunk = asyncio.run(search_tool.call(query="attention"))
    assert captured["json"]["limit"] == 5
    parsed = json.loads(chunk.content[0].text)
    assert "truncated" not in parsed["evidence"][0]
