# SPDX-License-Identifier: Apache-2.0
"""Placing library symbols, one or many."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import units_of
from open_kicad_mcp.kicad.schematic.placement import Placer
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.schematic.wiring import Settled
from open_kicad_mcp.server import ToolContext

from ..arguments import Millimetres
from ..common import (
    XY,
    Outcome,
    ProjectArg,
    SheetEditInput,
    SheetOutput,
)
from ..placing import (
    Bounds,
    Mirror,
    PlacedBatch,
    PlacedItem,
    SymbolInput,
    place_items,
    warn_if_taken,
)
from ..readback import (
    FieldSpot,
    Instance,
    PinPoint,
    WiringChange,
    by_uuid,
    field_spots,
    fields_of,
    instances_of,
    mirror_of,
    pin_points,
    style_name,
)


class AddComponentInput(SheetEditInput, SymbolInput):
    verbose: Annotated[bool, Field(description="Add every field and its placement.")] = False
    project: ProjectArg = None


class FieldState(FieldSpot):
    value: str


class AddComponentOutput(SheetOutput):
    reference: str
    lib_id: str
    value: str
    footprint: str
    uuid: str
    x: float
    y: float
    rotation: int
    mirror: Mirror
    unit: int
    #: How many units of this designator the sheet now has.
    unit_count: int
    body_style: int
    body_style_name: str | None
    instances: list[Instance]
    junctions_added: list[XY]
    wires_split: int
    pins: list[PinPoint] | None = None
    fields: dict[str, FieldState] | None = None
    datasheet: str | None = None
    description: str | None = None
    outcome: Outcome


async def add_schematic_component(args: AddComponentInput, ctx: ToolContext) -> AddComponentOutput:
    def plan(edit: SheetEdit) -> tuple[str, Settled]:
        new = args.symbol()
        node = Placer(edit).place(new)
        warn_if_taken(edit, node)
        return node.value_of("uuid") or "", edit.settle()

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    uuid, settled = result.value
    placed = by_uuid(result.root)[uuid]
    fields = fields_of(placed.node)
    wiring = WiringChange.of(settled)
    spots = field_spots(placed.node)
    return AddComponentOutput(
        **result.fields(),
        reference=placed.stored_reference,
        lib_id=placed.lib_id,
        value=placed.stored_value,
        footprint=fields.get("Footprint", ""),
        uuid=uuid,
        x=mm(placed.at[0]),
        y=mm(placed.at[1]),
        rotation=placed.rotation,
        mirror=mirror_of(placed),
        unit=placed.unit,
        unit_count=len(units_of(result.root, placed.stored_reference)),
        body_style=placed.style,
        body_style_name=style_name(result.root, placed),
        instances=instances_of(placed.node),
        junctions_added=wiring.junctions_added,
        wires_split=wiring.wires_split,
        pins=pin_points(placed) if args.include_pins else None,
        fields={n: FieldState(**dict(spots[n]), value=v) for n, v in fields.items()}
        if args.verbose
        else None,
        datasheet=fields.get("Datasheet") if args.verbose else None,
        description=fields.get("Description") if args.verbose else None,
        outcome=Outcome.of(1),
    )


# Many -------------------------------------------------------------------------------------------


class BatchAddInput(SheetEditInput):
    items: Annotated[list[SymbolInput], Field(min_length=1, max_length=500)]
    origin_x: Annotated[Millimetres, Field(description="Added to every x before snapping.")] = 0
    origin_y: Annotated[Millimetres, Field(description="Added to every y before snapping.")] = 0
    auto_position_fields: Annotated[
        bool,
        Field(
            description="Put Reference and Value outside the body instead of where "
            "the library has them."
        ),
    ] = False
    atomic: Annotated[
        bool, Field(description="Place nothing if any item fails. Otherwise place the rest.")
    ] = True
    project: ProjectArg = None


class BatchAddOutput(SheetOutput):
    placed: list[PlacedItem]
    placed_count: int
    placement_bbox: Bounds | None
    junctions_added: list[XY]
    wires_split: int
    outcome: Outcome


async def batch_add_schematic_components(args: BatchAddInput, ctx: ToolContext) -> BatchAddOutput:
    def plan(edit: SheetEdit) -> tuple[PlacedBatch, Settled]:
        batch = place_items(
            edit,
            args.items,
            origin=(args.origin_x, args.origin_y),
            auto_position_fields=args.auto_position_fields,
            atomic=args.atomic,
        )
        return batch, edit.settle()

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    batch, settled = result.value
    wiring, placed = WiringChange.of(settled), batch.records(result.root)
    return BatchAddOutput(
        **result.fields(),
        placed=placed,
        placed_count=len(placed),
        placement_bbox=_union([p.body_bbox for p in placed]),
        junctions_added=wiring.junctions_added,
        wires_split=wiring.wires_split,
        outcome=Outcome.of(len(args.items), batch.failed),
    )


def _union(boxes: Sequence[Bounds]) -> Bounds | None:
    if not boxes:
        return None
    return Bounds(
        x_min=min(b.x_min for b in boxes),
        y_min=min(b.y_min for b in boxes),
        x_max=max(b.x_max for b in boxes),
        y_max=max(b.y_max for b in boxes),
    )
