"""Server-owned presets. A preset declares its capabilities, never its scope."""

from collections.abc import Callable
from dataclasses import dataclass

from agentscope.message import Msg
from agentscope.tool import ToolBase

from .deep_research import (
    RESEARCH_PROMPT,
    build_research_tools,
    has_reading_list,
    public_research_messages,
)


@dataclass(frozen=True)
class Preset:
    name: str
    description: str
    prompt: str
    tools: Callable[[str, str, list[Msg]], list[ToolBase]]
    complete: Callable[[list[Msg]], bool] | None = None
    project: Callable[[list[dict]], list[dict]] | None = None
    max_iters: int = 10
    timeout: int = 120


PRESETS = {
    "literature_research": Preset(
        "LiteratureResearcher",
        "Curate a reading list. Avoid duplicate discover_papers calls.",
        RESEARCH_PROMPT,
        build_research_tools,
        has_reading_list,
        public_research_messages,
    )
}
