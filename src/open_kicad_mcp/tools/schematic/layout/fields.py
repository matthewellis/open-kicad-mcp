# SPDX-License-Identifier: Apache-2.0
"""Tools that place the fields of symbols."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import is_hidden
from open_kicad_mcp.kicad.schematic.autoplace import (
    FreePlaces,
    TextSize,
    field_boxes,
    library_spot,
    placement,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit
from open_kicad_mcp.kicad.schematic.embedding import find_property
from open_kicad_mcp.kicad.schematic.fields import (
    FieldPlacement,
    justify_of,
    parse_justify,
    place_field,
    require_units,
    units_of,
)
from open_kicad_mcp.kicad.schematic.legibility import Drawing
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, mm, node_point
from open_kicad_mcp.kicad.schematic.texts import (
    drawn_layout,
    field_angle,
    size_of,
    stored_angle,
    stored_justify,
    width_of,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import Millimetres, Reference, UnitNumber
from ..common import (
    FailedItem,
    Outcome,
    SheetEditInput,
    SheetOutput,
    failed_item,
    refuse_batch,
)
from .common import bad_argument, tidy_sheet

# autoplace_schematic_fields ---------------------------------------------------------------------


class AutoplaceInput(SheetEditInput):
    mode: Literal["auto", "library"] = Field(
        "auto",
        description="auto finds free room beside the body; library restores the positions that "
        "the symbol defines.",
    )
    references: list[str] | None = Field(
        None, min_length=1, description="Parts whose fields move. Default: all but power symbols."
    )
    fields: list[str] = Field(default=["Reference", "Value"], min_length=1)
    clearance: float = Field(
        1.27, ge=0, le=100, allow_inf_nan=False, description="mm from the body, for auto."
    )
    keep_visibility: bool = Field(
        True, description="False shows hidden fields. With true, auto leaves those alone."
    )
    dry_run: bool = False


class FieldAt(Record):
    x: float
    y: float
    angle: int = Field(description="As stored, relative to the symbol.")


class FieldName(Record):
    reference: str
    unit: int
    field: str


class MovedField(FieldName):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    old: FieldAt = Field(serialization_alias="from")
    to: FieldAt


class PlaceFailure(Record):
    reference: str
    reason: str


class AutoplaceOutput(SheetOutput):
    moved: list[MovedField]
    moved_count: int
    unchanged: list[FieldName]
    no_library_anchor: list[FieldName]
    no_property: list[FieldName]
    not_found: list[str]
    failed: list[PlaceFailure]
    dry_run: bool


class _Autoplace:
    """One run on one sheet."""

    def __init__(self, args: AutoplaceInput, edit: SheetEdit) -> None:
        self.args, self.edit = args, edit
        self.graph = edit.graph()
        self.moved: list[MovedField] = []
        self.unchanged: list[FieldName] = []
        self.no_anchor: list[FieldName] = []
        self.no_property: list[FieldName] = []
        self.failed: list[PlaceFailure] = []
        self.not_found: list[str] = []

    def run(self) -> _Autoplace:
        symbols = [s for s in self.graph.symbols if self._wanted(s)]
        for reference in dict.fromkeys(self.args.references or ()):
            if not units_of(self.edit.root, reference):
                self.not_found.append(reference)
        if self.args.mode == "library":
            for symbol in symbols:
                self._restore(symbol)
        else:
            self._arrange(symbols)
        return self

    def _wanted(self, symbol: PlacedSymbol) -> bool:
        if self.args.references is not None:
            return symbol.stored_reference in self.args.references
        return not symbol.is_power

    def _present(self, symbol: PlacedSymbol) -> list[tuple[str, Node]]:
        found: list[tuple[str, Node]] = []
        for name in dict.fromkeys(self.args.fields):
            node = find_property(symbol.node, name)
            if node is None:
                self.no_property.append(_field_name(symbol, name))
            else:
                found.append((name, node))
        return found

    def _restore(self, symbol: PlacedSymbol) -> None:
        for name, node in self._present(symbol):
            spot = library_spot(self.edit.root, symbol, name)
            if spot is None:
                self.no_anchor.append(_field_name(symbol, name))
            else:
                self._put(symbol, name, node, spot)

    def _arrange(self, symbols: list[PlacedSymbol]) -> None:
        todo: list[tuple[PlacedSymbol, list[tuple[str, Node]]]] = []
        for symbol in symbols:
            if symbol.is_power:
                continue
            fields: list[tuple[str, Node]] = []
            for name, node in self._present(symbol):
                seen = not is_hidden(node) or not self.args.keep_visibility
                if seen and (node.get(1) or "").strip():
                    fields.append((name, node))
                else:
                    self.unchanged.append(_field_name(symbol, name))
            if fields:
                todo.append((symbol, fields))
        drawing = Drawing(self.edit.root, self.graph, lambda s: s.stored_reference)
        moving = {id(node) for _, fields in todo for _, node in fields}
        places = FreePlaces(drawing, self.args.clearance, list(field_boxes(drawing, moving)))
        texts = {id(text.node): text.text for text in drawing.fields}
        for symbol, fields in todo:
            wanted = [
                TextSize(width_of(texts.get(id(node), node.get(1) or ""), size), size)
                for _, node in fields
                for size in (size_of(node),)
            ]
            spots, free = places.place(symbol, wanted)
            if not free:
                self.failed.append(
                    PlaceFailure(reference=symbol.stored_reference, reason="no_free_side")
                )
            for (name, node), spot in zip(fields, spots, strict=True):
                self._put(symbol, name, node, placement(symbol, spot))

    def _put(self, symbol: PlacedSymbol, name: str, node: Node, spot: FieldPlacement) -> None:
        old = _field_at(node)
        hide = None if self.args.keep_visibility else False
        spot = FieldPlacement(spot.x, spot.y, spot.rotation, hide, spot.justify)
        if place_field(symbol.node, name, spot, self.edit.info):
            self.moved.append(
                MovedField(**_field_name(symbol, name).model_dump(), old=old, to=_field_at(node))
            )
        else:
            self.unchanged.append(_field_name(symbol, name))


def _field_name(symbol: PlacedSymbol, name: str) -> FieldName:
    return FieldName(reference=symbol.stored_reference, unit=symbol.unit, field=name)


def _field_at(node: Node) -> FieldAt:
    x, y = node_point(node.find("at"))
    return FieldAt(x=mm(x), y=mm(y), angle=field_angle(node))


async def autoplace_schematic_fields(args: AutoplaceInput, ctx: ToolContext) -> AutoplaceOutput:
    run, fields = await tidy_sheet(
        ctx,
        args.schematic,
        lambda edit: _Autoplace(args, edit).run(),
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    return AutoplaceOutput(
        **fields,
        moved=run.moved,
        moved_count=len(run.moved),
        unchanged=run.unchanged,
        no_library_anchor=run.no_anchor,
        no_property=run.no_property,
        not_found=run.not_found,
        failed=run.failed,
        dry_run=args.dry_run,
    )


# set_schematic_field_position -------------------------------------------------------------------


class FieldItem(ToolInput):
    reference: Reference
    unit: UnitNumber | None = Field(
        None, description="Needed when several units of the part are on this sheet."
    )
    field: str = Field(description="Reference, Value, Footprint or another field it has.")
    x: Millimetres = Field(description="mm on the sheet.")
    y: Millimetres
    angle: float | None = Field(
        None, allow_inf_nan=False, description="As read on the sheet: 0, or 90 for upwards."
    )
    visible: bool | None = None
    justify: str | None = Field(
        None, description="As seen on the sheet, such as 'left' or 'right top', or 'center'."
    )


def _listed(value: Any) -> Any:
    return [value] if isinstance(value, dict) else value


class FieldPositionInput(SheetEditInput):
    items: Annotated[list[FieldItem], BeforeValidator(_listed)] = Field(min_length=1)


class DrawnJustify(Record):
    horizontal: Literal["left", "center", "right"]
    vertical: Literal["top", "center", "bottom"]


class AppliedField(Record):
    index: int
    reference: str
    unit: int
    field: str
    x: float
    y: float
    stored_angle: int
    drawn_angle: int
    visible: bool
    stored_justify: str
    effective_justify: DrawnJustify
    symbol_rotation: int
    symbol_mirror: Literal["none", "x", "y"]


class FieldPositionOutput(SheetOutput):
    applied: list[AppliedField]
    outcome: Outcome


async def set_schematic_field_position(
    args: FieldPositionInput, ctx: ToolContext
) -> FieldPositionOutput:
    failed: list[FailedItem] = []

    def plan(edit: SheetEdit) -> list[AppliedField]:
        symbols = {id(s.node): s for s in edit.graph().symbols}
        done: list[tuple[int, PlacedSymbol, str]] = []
        first: OkmError | None = None
        for index, item in enumerate(args.items):
            try:
                units = require_units(edit.root, item.reference, item.unit)
                if len(units) > 1:
                    raise _several_units(item.reference, [symbols[id(n)].unit for n in units])
                symbol = symbols[id(units[0])]
                place_field(symbol.node, item.field, _spot(symbol, item), edit.info)
            except OkmError as exc:
                first = first or exc
                failed.append(failed_item(index, exc))
            else:
                done.append((index, symbol, item.field))
        if first is not None and not done:
            raise refuse_batch(len(args.items), failed, first)
        return [_applied(*entry) for entry in done]

    applied, fields = await tidy_sheet(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return FieldPositionOutput(
        **fields, applied=applied, outcome=Outcome.of(len(args.items), failed)
    )


def _several_units(reference: str, units: list[int]) -> OkmError:
    return OkmError(
        ErrorKind.AMBIGUOUS_TARGET,
        f"{reference} has several placed units. Give the unit.",
        what="unit",
        target=reference,
        candidates=[str(u) for u in units],
    )


def _spot(symbol: PlacedSymbol, item: FieldItem) -> FieldPlacement:
    """What to write for a position as it is seen on the sheet."""
    node = find_property(symbol.node, item.field)
    angle = None
    if item.angle is not None:
        if item.angle % 90:
            raise bad_argument(
                "angle", "bad_angle", f"{item.angle:g} is not a multiple of 90 degrees."
            )
        angle = stored_angle(symbol, round(item.angle))
    justify = item.justify
    if justify is not None and node is not None:
        parse_justify(justify)
        justify = stored_justify(symbol, field_angle(node) if angle is None else angle, justify)
    hide = None if item.visible is None else not item.visible
    return FieldPlacement(item.x, item.y, angle, hide, justify)


def _applied(index: int, symbol: PlacedSymbol, field: str) -> AppliedField:
    node = find_property(symbol.node, field)
    assert node is not None  # it was just placed
    at, justify = _field_at(node), justify_of(node)
    layout = drawn_layout(symbol, at.angle, justify)
    return AppliedField(
        index=index,
        reference=symbol.stored_reference,
        unit=symbol.unit,
        field=field,
        x=at.x,
        y=at.y,
        stored_angle=at.angle,
        drawn_angle=layout.angle,
        visible=not is_hidden(node),
        stored_justify=justify,
        effective_justify=DrawnJustify(horizontal=layout.side, vertical=layout.level),
        symbol_rotation=symbol.rotation,
        symbol_mirror=symbol.mirror or "none",
    )
