# SPDX-License-Identifier: Apache-2.0
"""Changing the line and text style of many items at once (A-INV-SCH-12)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.kicad.libraries import Box
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.embedding import is_private, property_name
from open_kicad_mcp.kicad.schematic.fields import effects_of, require_units, tokens_of
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.items import (
    LABEL_KINDS,
    find_item,
    item_box,
    item_uuid,
    items_of,
    kind_of,
    lies_in,
    symbols_by_uuid,
    text_room,
)
from open_kicad_mcp.kicad.schematic.styles import put, set_font, set_stroke
from open_kicad_mcp.kicad.schematic.symbols import read_symbols
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import Millimetres, References
from ..common import SheetEditInput, SheetOutput
from .styles import ColourIn, LineIn, given, invalid

StyledKind = Literal[
    "wire",
    "bus",
    "bus_entry",
    "shape",
    "rectangle",
    "text",
    "textbox",
    "label",
    "global_label",
    "hierarchical_label",
    "directive_label",
    "field",
    "junction",
    "sheet",
]
_LINES: frozenset[str] = frozenset(
    {"wire", "bus", "bus_entry", "shape", "rectangle", "textbox", "sheet", "rule_area"}
)
_TEXTS: frozenset[str] = LABEL_KINDS | {"text", "textbox"}
#: Where a missing stroke goes: after the geometry.
_ORDER = ("at", "start", "mid", "end", "pts", "center", "radius", "size", "margins", "stroke")


class Region(ToolInput):
    x1: Millimetres
    y1: Millimetres
    x2: Millimetres
    y2: Millimetres

    def box(self) -> Box:
        found = Box.around([(self.x1, self.y1), (self.x2, self.y2)])
        assert found is not None
        return found


class TextStyleIn(ToolInput):
    size: Annotated[float | None, Field(gt=0, le=1000, description="Letter size in mm.")] = None
    thickness: Annotated[float | None, Field(ge=0, le=1000, description="0 is automatic.")] = None
    bold: bool | None = None
    italic: bool | None = None
    font: Annotated[
        str | None, Field(min_length=1, description="TrueType family; null is KiCad's own font.")
    ] = None
    color: Annotated[ColourIn | None, Field(description="null is the theme's colour.")] = None


class RestyleInput(SheetEditInput):
    uuids: Annotated[list[str] | None, Field(min_length=1)] = None
    kinds: Annotated[
        list[StyledKind] | None, Field(min_length=1, description="Every item of these kinds.")
    ] = None
    region: Annotated[Region | None, Field(description="Only items that lie in this box.")] = None
    references: Annotated[
        References | None, Field(description="For the kind field: only these components.")
    ] = None
    fields: Annotated[
        list[str] | None,
        Field(min_length=1, description="For the kind field: only these, such as Value."),
    ] = None
    stroke: LineIn | None = None
    text: TextStyleIn | None = None
    junction_diameter: Annotated[
        float | None, Field(ge=0, le=100, description="In mm; 0 is the project's default.")
    ] = None
    dry_run: bool = False


class ChangedItem(Record):
    uuid: str
    kind: str
    reference: str | None = None
    field: str | None = None
    properties: list[str]


class SkippedItem(Record):
    uuid: str
    kind: str
    reason: Literal["not_applicable"] = "not_applicable"


class RestyleOutput(SheetOutput):
    changed_items: list[ChangedItem]
    skipped: list[SkippedItem]
    count: int
    dry_run: bool


@dataclass(frozen=True)
class _Target:
    node: Node
    uuid: str
    kind: str
    reference: str | None = None
    field: str | None = None


async def restyle_schematic_items(args: RestyleInput, ctx: ToolContext) -> RestyleOutput:
    if (args.uuids is None) == (args.kinds is None):
        raise invalid("uuids", "Give either uuids or kinds.", "exactly_one_of")
    if args.region is not None and args.kinds is None:
        raise invalid("region", "region goes with kinds.", "not_applicable")
    if "field" not in (args.kinds or ()) and (args.references or args.fields):
        raise invalid("references", "references and fields go with field.", "not_applicable")
    line = given(args.stroke, "width", "style", "color") if args.stroke else {}
    text = _text(args.text) if args.text else {}
    if not line and not text and args.junction_diameter is None:
        raise invalid("stroke", "Give a stroke, text or junction_diameter.", "missing_argument")

    def plan(edit: SheetEdit) -> tuple[list[ChangedItem], list[SkippedItem]]:
        changed: list[ChangedItem] = []
        skipped: list[SkippedItem] = []
        for target in list(_targets(edit.root, args)):
            steps = list(_steps(target, line, text, args.junction_diameter))
            if not steps:
                skipped.append(SkippedItem(uuid=target.uuid, kind=target.kind))
            names: list[str] = []
            for name, apply in steps:
                before = tokens_of(target.node)
                apply()
                if tokens_of(target.node) != before:
                    names.append(name)
            if names:
                changed.append(
                    ChangedItem(
                        uuid=target.uuid,
                        kind=target.kind,
                        reference=target.reference,
                        field=target.field,
                        properties=names,
                    )
                )
        return changed, skipped

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    changed, skipped = result.value
    return RestyleOutput(
        **result.fields(),
        changed_items=changed,
        skipped=skipped,
        count=len(changed),
        dry_run=args.dry_run,
    )


def _text(style: TextStyleIn) -> dict[str, Any]:
    found = {
        k: v
        for k, v in given(style, "size", "thickness", "bold", "italic", "color").items()
        if v is not None or k == "color"
    }
    return ({"face": style.font} if "font" in style.model_fields_set else {}) | found


def _targets(sheet: Node, args: RestyleInput) -> Iterator[_Target]:
    if args.uuids is not None:
        for uuid in dict.fromkeys(args.uuids):
            node = find_item(sheet, uuid)
            yield _Target(node, uuid, kind_of(node) or node.head)
        return
    region = args.region.box() if args.region is not None else None
    symbols = symbols_by_uuid(read_symbols(sheet)) if region is not None else {}
    for uuid, node in items_of(sheet).items():
        kind = kind_of(node)
        if kind is None or kind not in (args.kinds or ()):
            continue
        if region is None or lies_in(item_box(sheet, node, symbols), region):
            yield _Target(node, uuid, kind)
    if "field" in (args.kinds or ()):
        yield from _fields(sheet, args, region)


def _fields(sheet: Node, args: RestyleInput, region: Box | None) -> Iterator[_Target]:
    if args.references is None:
        symbols = list(sheet.find_all("symbol"))
    else:
        wanted = dict.fromkeys(args.references)
        symbols = [s for reference in wanted for s in require_units(sheet, reference)]
    for symbol in symbols:
        for node in symbol.find_all("property"):
            name = property_name(node)
            if is_private(node) or (args.fields is not None and name not in args.fields):
                continue
            if region is None or lies_in(text_room(node, node.get(1) or ""), region):
                reference = node_property(symbol, "Reference")
                yield _Target(node, item_uuid(symbol), "field", reference, name)


def _steps(
    target: _Target, line: dict[str, object], text: dict[str, Any], diameter: float | None
) -> Iterator[tuple[str, Callable[[], object]]]:
    """Each property that applies to the item, and what sets it."""
    node, kind = target.node, target.kind
    if kind in _LINES and line:
        drawn = (node.find("polyline") or node) if kind == "rule_area" else node
        for name, value in line.items():
            yield f"stroke.{name}", lambda n=name, v=value: set_stroke(_stroke(drawn), {n: v})
    if (kind in _TEXTS or kind == "field") and text:
        for name, value in text.items():
            shown = "font" if name == "face" else name
            yield f"text.{shown}", lambda n=name, v=value: set_font(effects_of(node), {n: v})
    if kind == "junction" and diameter is not None:
        yield (
            "junction_diameter",
            lambda: put(node, ("at", "diameter"), "diameter", build("diameter", diameter)),
        )


def _stroke(node: Node) -> Node:
    found = node.find("stroke")
    if found is None:
        found = build("stroke")
        put(node, _ORDER, "stroke", found)
    return found
