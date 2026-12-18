"""The read-only, version 1 subset of json-render accepted for research results."""

import json
import re
from typing import Annotated, Literal

from agentscope.message import ToolResultBlock
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..compaction import _object


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Key = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")]
RESERVED = {
    "constructor",
    "toString",
    "toLocaleString",
    "valueOf",
    "isPrototypeOf",
    "hasOwnProperty",
    "propertyIsEnumerable",
}


class Column(StrictModel):
    key: Key
    label: str = Field(min_length=1, max_length=80)
    unit: str | None = Field(default=None, max_length=24)


class Row(StrictModel):
    values: dict[str, str | int | float | None]
    citations: dict[str, str] = Field(default_factory=dict)


class DisplayData(StrictModel):
    columns: list[Column] = Field(min_length=1, max_length=16)
    rows: list[Row] = Field(min_length=1, max_length=100)

    def check(self, context):
        keys = {c.key for c in self.columns}
        if (
            len(keys) != len(self.columns)
            or keys & RESERVED
            or any(not c.label.strip() for c in self.columns)
        ):
            raise ValueError("invalid_columns")
        if len(self.model_dump_json()) > 14000:
            raise ValueError("oversize")
        cited = set()
        for row in self.rows:
            if row.values.keys() != keys or not row.citations.keys() <= keys:
                raise ValueError("unknown_field")
            if all(v is None for v in row.values.values()):
                raise ValueError("empty_row")
            for k, value in row.values.items():
                if isinstance(value, str) and len(value) > 1000:
                    raise ValueError("oversize")
                if isinstance(value, (int, float)) and abs(value) > 2**53 - 1:
                    raise ValueError("unsafe_number")
                if k in row.citations and value is None:
                    raise ValueError("missing_value")
            cited.update(row.citations.values())
        if cited and not cited <= registered_ids(context):
            raise ValueError("unknown_citation")


def registered_ids(context):
    ids = set()
    for msg in context:
        for block in msg.content:
            if (
                not isinstance(block, ToolResultBlock)
                or block.name != "search_papers"
                or block.state != "success"
            ):
                continue
            items = _object(block.output).get("evidence", [])
            for item in items if isinstance(items, list) else []:
                cid = item.get("citation_id") if isinstance(item, dict) else None
                if isinstance(cid, str) and re.fullmatch(r"cit_[0-9a-f]{12}", cid):
                    ids.add(cid)
    return ids


class Layout(StrictModel):
    type: Literal["Stack", "Grid"]
    props: dict[str, str] = Field(max_length=0)
    children: list[Key] = Field(min_length=1, max_length=12)


class TableProps(StrictModel):
    columns: list[Key] = Field(min_length=1, max_length=16)


class Table(StrictModel):
    type: Literal["ComparisonTable"]
    props: TableProps


class AxisProps(StrictModel):
    x: Key
    y: Key


class Timeline(StrictModel):
    type: Literal["Timeline"]
    props: AxisProps


class ChartProps(StrictModel):
    aspect_ratio: Literal["1/1", "4/3", "16/9"] | None = Field(
        default=None, alias="aspectRatio"
    )


class SeriesProps(ChartProps):
    x: Key
    y: Key | Annotated[list[Key], Field(min_length=1, max_length=5)]


class Plot(StrictModel):
    type: Literal["BarChart", "LineChart"]
    props: SeriesProps


class ScatterProps(AxisProps, ChartProps):
    label: Key | None = None


class Scatter(StrictModel):
    type: Literal["ScatterChart"]
    props: ScatterProps


class HeatmapProps(AxisProps, ChartProps):
    value: Key


class Heatmap(StrictModel):
    type: Literal["Heatmap"]
    props: HeatmapProps


class View(StrictModel):
    root: Key
    elements: dict[
        Key,
        Annotated[
            Layout | Table | Plot | Timeline | Scatter | Heatmap,
            Field(discriminator="type"),
        ],
    ] = Field(min_length=1, max_length=12)

    @model_validator(mode="after")
    def check_tree(self):
        seen = set()

        def walk(key, depth):
            if key in seen or key not in self.elements or key in RESERVED or depth > 4:
                raise ValueError("invalid_tree")
            seen.add(key)
            node = self.elements[key]
            if isinstance(node, Layout):
                for child in node.children:
                    walk(child, depth + 1)

        walk(self.root, 1)
        if seen != self.elements.keys():
            raise ValueError("unreachable_element")
        return self


def parse_view(text: str, data: DisplayData):
    if len(text) > 8192:
        raise ValueError("oversize")
    view = View.model_validate_json(text)
    keys = {c.key for c in data.columns}
    for node in view.elements.values():
        if isinstance(node, Layout):
            continue
        if isinstance(node, Table):
            columns = node.props.columns
            if not set(columns) <= keys or len(set(columns)) != len(columns):
                raise ValueError("invalid_columns")
            continue
        x, y = node.props.x, node.props.y
        series = y if isinstance(y, list) else [y]
        fields = [x, *series]
        if isinstance(node, Scatter) and node.props.label is not None:
            fields.append(node.props.label)
        if isinstance(node, Heatmap):
            fields.append(node.props.value)
            series = [node.props.value]
        if not set(fields) <= keys or len(set(fields)) != len(fields):
            raise ValueError("invalid_axes")
        if any(r.values[x] is None for r in data.rows):
            raise ValueError("invalid_axes")
        if isinstance(node, Plot):
            units = {(c.unit or "").strip() for c in data.columns if c.key in series}
            if len(units) != 1:
                raise ValueError("mixed_units")
        if isinstance(node, Scatter) and not all(
            isinstance(r.values[x], (int, float)) for r in data.rows
        ):
            raise ValueError("numeric_x")
        if isinstance(node, Heatmap):
            for axis in (x, y):
                coords = [r.values[axis] for r in data.rows]
                if (
                    any(v is None for v in coords)
                    or len({isinstance(v, str) for v in coords}) > 1
                ):
                    raise ValueError("invalid_axes")
            if len({(r.values[x], r.values[y]) for r in data.rows}) != len(data.rows):
                raise ValueError("duplicate_cell")
        for key in series:
            values = [r.values[key] for r in data.rows if r.values[key] is not None]
            if not values or (
                not isinstance(node, Timeline)
                and not all(isinstance(v, (int, float)) for v in values)
            ):
                raise ValueError("invalid_series")
    return view.model_dump(exclude_none=True, by_alias=True)


def fallback_table(data):
    return {
        "root": "table",
        "elements": {
            "table": {
                "type": "ComparisonTable",
                "props": {"columns": [c.key for c in data.columns]},
            }
        },
    }


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate_key")
    return obj


def _decode_rows(raw: str):
    # Only close a row at an actual parser error before the next row or
    # the end of the array. Never replace delimiters inside cell strings.
    for missing in range(101):
        try:
            return json.loads(raw, object_pairs_hook=_unique_object), missing
        except json.JSONDecodeError as error:
            pos = error.pos
            if re.match(r'\{\s*"values"\s*:', raw[pos:]):
                pos = len(raw[:pos].rstrip()) - 1
                if pos < 0 or raw[pos] != ",":
                    raise
            elif raw[pos : pos + 1] != "]":
                raise
            if not re.search(r"}\s*}\s*$", raw[:pos]):
                raise
            raw = raw[:pos] + "}" + raw[pos:]
    raise ValueError("too_many_rows")


def normalize_chart_input(raw: str) -> str:
    """Lift misplaced citations only when the original mapping is unambiguous."""
    if '"citations"' not in raw or len(raw) > 100_000:
        return raw
    try:
        args, missing = _decode_rows(raw)
        data = args["input"]
        if any(col["key"] == "citations" for col in data["columns"]):
            return raw
        moved = 0
        for row in data["rows"]:
            values = row["values"]
            if "citations" not in values:
                continue
            if "citations" in row or not isinstance(values["citations"], dict):
                return raw
            row["citations"] = values.pop("citations")
            moved += 1
        if not moved or missing > moved:
            return raw
        # Existing shape and evidence checks still run before delegation.
        DisplayData.model_validate(data)
        return json.dumps(args, ensure_ascii=False, allow_nan=False)
    except (ValueError, KeyError, TypeError, RecursionError):
        return raw
