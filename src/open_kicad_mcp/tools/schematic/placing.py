# SPDX-License-Identifier: Apache-2.0
"""Placing a list of symbols, for every tool that does so."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.libraries import Box
from open_kicad_mcp.kicad.schematic.bodies import arrange_fields, body_box
from open_kicad_mcp.kicad.schematic.edit import SheetEdit
from open_kicad_mcp.kicad.schematic.embedding import cache, embedded
from open_kicad_mcp.kicad.schematic.fields import unit_number, units_of
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import is_annotated
from open_kicad_mcp.kicad.schematic.placement import NewSymbol, Placer, snap_point
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, mm
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.toolsets import Record, ToolInput

from .arguments import Millimetres, UnitNumber
from .common import XY, FailedItem, Rotation, failed_item, refuse_batch
from .readback import Instance, PinPoint, by_uuid, field_spots, instances_of, mirror_of, pin_points

Mirror = Literal["none", "x", "y"]


class SymbolInput(ToolInput):
    lib_id: Annotated[str, Field(description="Library:Symbol, such as Device:R.")]
    x: Annotated[Millimetres, Field(description="Origin in mm, snapped to the 1.27 mm grid.")]
    y: Annotated[Millimetres, Field(description="Origin in mm, downwards.")]
    reference: Annotated[
        str | None,
        Field(
            description="The designator. Without one it is the library's prefix and '?'; power "
            "symbols get the next free number of the project."
        ),
    ] = None
    value: str | None = None
    footprint: Annotated[str | None, Field(description="Library:Footprint.")] = None
    fields: Annotated[
        dict[str, str] | None, Field(description="More fields, which are hidden.")
    ] = None
    rotation: Rotation = 0
    mirror: Annotated[
        Mirror, Field(description="x flips top and bottom, y flips left and right.")
    ] = "none"
    unit: UnitNumber = 1
    body_style: Annotated[
        int, Field(ge=1, description="Alternate body of the symbol, such as 2 for De Morgan.")
    ] = 1
    include_pins: Annotated[bool, Field(description="Add the position of every pin.")] = False

    def symbol(self, origin: tuple[float, float] = (0, 0)) -> NewSymbol:
        return NewSymbol(
            self.lib_id,
            snap_point(self.x + origin[0], self.y + origin[1]),
            self.reference or None,
            self.value,
            self.footprint,
            self.fields or {},
            self.rotation,
            self.mirror,
            self.unit,
            self.body_style,
        )


class Bounds(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @classmethod
    def of(cls, box: Box) -> Bounds:
        return cls(x_min=box.x_min, y_min=box.y_min, x_max=box.x_max, y_max=box.y_max)


class PlacedItem(Record):
    index: int
    reference: str
    lib_id: str
    unit: int
    body_style: int
    uuid: str
    x: float
    y: float
    rotation: int
    mirror: Mirror
    reference_position: XY
    value_position: XY
    body_bbox: Bounds
    instances: list[Instance]
    pins: list[PinPoint] | None = None


@dataclass
class PlacedBatch:
    """What ``place_items`` did: the UUID of each placed symbol by the index of its item."""

    items: Sequence[SymbolInput]
    uuids: dict[int, str] = field(default_factory=dict[int, str])
    failed: list[FailedItem] = field(default_factory=list[FailedItem])

    def records(self, sheet: Node) -> list[PlacedItem]:
        """The symbols as ``sheet`` has them: the edited tree, or the file read back."""
        symbols = by_uuid(sheet)
        return [
            _record(sheet, i, symbols[uuid], pins=self.items[i].include_pins)
            for i, uuid in self.uuids.items()
        ]


def place_items(
    edit: SheetEdit,
    items: Sequence[SymbolInput],
    *,
    origin: tuple[float, float] = (0, 0),
    auto_position_fields: bool = False,
    atomic: bool = True,
) -> PlacedBatch:
    """Place symbols as part of a plan. Call ``edit.settle()`` after it, when all is drawn.

    Raises if an item fails. With ``atomic`` off the others are placed, unless all fail.
    """
    batch = PlacedBatch(items)
    placer = Placer(edit)
    first: OkmError | None = None
    for index, item in enumerate(items):
        new = item.symbol(origin)
        known = embedded(edit.root, new.lib_id) is not None
        try:
            node = placer.place(new)
        except OkmError as exc:
            first = first or exc
            batch.failed.append(failed_item(index, exc))
            copied = embedded(edit.root, new.lib_id)
            if not known and copied is not None:
                cache(edit.root).remove(copied)
            continue
        batch.uuids[index] = node.value_of("uuid") or ""
        warn_if_taken(edit, node)
        _check_footprint(edit, index, node)
    if first is not None and (atomic or not batch.uuids):
        raise refuse_batch(len(items), batch.failed, first)
    if auto_position_fields:
        symbols = by_uuid(edit.root)
        for uuid in batch.uuids.values():
            arrange_fields(symbols[uuid], edit.info)
    return batch


def warn_if_taken(edit: SheetEdit, node: Node) -> None:
    """Warn when another part on the sheet has the designator of a new one."""
    reference = node_property(node, "Reference")
    if not is_annotated(reference):
        return
    for other in units_of(edit.root, reference):
        same = other.value_of("lib_id") == node.value_of("lib_id") and unit_number(
            other
        ) != unit_number(node)
        if other is not node and not same:
            edit.ctx.warn(
                "duplicate_reference",
                f"{reference} is already on this sheet. annotate_schematic with "
                "resolve_duplicates gives the parts different numbers.",
            )
            return


def _check_footprint(edit: SheetEdit, index: int, node: Node) -> None:
    name = node_property(node, "Footprint")
    if not name:
        return
    try:
        edit.libraries.footprint_file(name)
    except OkmError:
        edit.ctx.warn("footprint_not_found", f"items[{index}]: no footprint library has {name}.")


def _record(sheet: Node, index: int, symbol: PlacedSymbol, *, pins: bool) -> PlacedItem:
    spots = field_spots(symbol.node)
    return PlacedItem(
        index=index,
        reference=symbol.stored_reference,
        lib_id=symbol.lib_id,
        unit=symbol.unit,
        body_style=symbol.style,
        uuid=symbol.uuid,
        x=mm(symbol.at[0]),
        y=mm(symbol.at[1]),
        rotation=symbol.rotation,
        mirror=mirror_of(symbol),
        reference_position=XY(x=spots["Reference"].x, y=spots["Reference"].y),
        value_position=XY(x=spots["Value"].x, y=spots["Value"].y),
        body_bbox=Bounds.of(body_box(sheet, symbol)),
        instances=instances_of(symbol.node),
        pins=pin_points(symbol) if pins else None,
    )
