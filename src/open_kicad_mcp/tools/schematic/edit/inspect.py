# SPDX-License-Identifier: Apache-2.0
"""Reading placed symbols: one component, all of them, and where their pins are."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.schematic import read_symbols
from open_kicad_mcp.kicad.schematic.edit import read_schematic
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, mm
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput

from ..arguments import Reference, References, one_or_many
from ..common import SheetInput
from ..readback import (
    Component,
    PinPoint,
    describe,
    fields_of,
    listed_pins,
    mirror_of,
    pin_points,
    placed_units,
)

IncludePins = Annotated[bool, Field(description="Add the position of every pin.")]


class GetComponentInput(SheetInput):
    reference: Reference
    include_pins: IncludePins = False


class GetComponentOutput(Component, ToolOutput):
    revision: str


async def get_schematic_component(args: GetComponentInput, ctx: ToolContext) -> GetComponentOutput:
    sheet = await read_schematic(ctx, args.schematic)
    component = describe(sheet.root, args.reference, pins=args.include_pins)
    return GetComponentOutput(**dict(component), revision=sheet.revision)


class ListComponentsInput(SheetInput):
    lib_id_contains: Annotated[
        str | None, Field(description="Only symbols whose library id contains this text.")
    ] = None
    reference_prefix: Annotated[
        str | None, Field(description="Only designators that start with this text.")
    ] = None
    include_power: Annotated[bool, Field(description="Include power symbols and power flags.")] = (
        True
    )
    include_properties: Annotated[bool, Field(description="Add every field.")] = False
    include_pins: IncludePins = False


class Listed(Record):
    reference: str
    lib_id: str
    value: str
    footprint: str
    uuid: str
    unit: int
    x: float
    y: float
    rotation: int
    mirror: Literal["none", "x", "y"]
    is_power: bool
    properties: dict[str, str] | None = None
    pins: list[PinPoint] | None = None


class ListComponentsOutput(ToolOutput):
    count: int
    components: list[Listed]
    revision: str


async def list_schematic_components(
    args: ListComponentsInput, ctx: ToolContext
) -> ListComponentsOutput:
    sheet = await read_schematic(ctx, args.schematic)
    found = [
        _listed(symbol, args)
        for symbol in read_symbols(sheet.root)
        if (args.include_power or not symbol.is_power)
        and (args.lib_id_contains or "") in symbol.lib_id
        and symbol.stored_reference.startswith(args.reference_prefix or "")
    ]
    return ListComponentsOutput(count=len(found), components=found, revision=sheet.revision)


def _listed(symbol: PlacedSymbol, args: ListComponentsInput) -> Listed:
    fields = fields_of(symbol.node)
    return Listed(
        reference=symbol.stored_reference,
        lib_id=symbol.lib_id,
        value=symbol.stored_value,
        footprint=fields.get("Footprint", ""),
        uuid=symbol.uuid,
        unit=symbol.unit,
        x=mm(symbol.at[0]),
        y=mm(symbol.at[1]),
        rotation=symbol.rotation,
        mirror=mirror_of(symbol),
        is_power=symbol.is_power,
        properties=fields if args.include_properties else None,
        pins=pin_points(symbol) if args.include_pins else None,
    )


class PinLocationsInput(SheetInput):
    reference: Reference | None = None
    references: References | None = None


class UnitPose(Record):
    unit: int
    x: float
    y: float
    rotation: int
    mirror: Literal["none", "x", "y"]


class PinLocation(PinPoint):
    electrical_type: str
    length_mm: float
    hidden: bool


class ItemError(Record):
    kind: str
    message: str


class PinnedComponent(Record):
    reference: str
    unit_count: int | None = None
    units: list[UnitPose] | None = None
    pins: list[PinLocation] | None = None
    error: ItemError | None = None


class PinLocationsOutput(ToolOutput):
    """One component directly, or one entry for each when several were asked for."""

    revision: str
    reference: str | None = None
    unit_count: int | None = None
    units: list[UnitPose] | None = None
    pins: list[PinLocation] | None = None
    components: list[PinnedComponent] | None = None


async def get_schematic_pin_locations(
    args: PinLocationsInput, ctx: ToolContext
) -> PinLocationsOutput:
    wanted = one_or_many(args.reference, args.references)
    sheet = await read_schematic(ctx, args.schematic)
    if args.reference is not None:
        found = _pinned(sheet.root, args.reference)
        return PinLocationsOutput(
            revision=sheet.revision,
            reference=found.reference,
            unit_count=found.unit_count,
            units=found.units,
            pins=found.pins,
        )
    components: list[PinnedComponent] = []
    for reference in wanted:
        try:
            components.append(_pinned(sheet.root, reference))
        except OkmError as exc:
            error = ItemError(kind=exc.kind.value, message=exc.message)
            components.append(PinnedComponent(reference=reference, error=error))
    return PinLocationsOutput(revision=sheet.revision, components=components)


def _pinned(sheet: Node, reference: str) -> PinnedComponent:
    units = placed_units(sheet, reference)
    return PinnedComponent(
        reference=reference,
        unit_count=len(units),
        units=[
            UnitPose(
                unit=u.unit,
                x=mm(u.at[0]),
                y=mm(u.at[1]),
                rotation=u.rotation,
                mirror=mirror_of(u),
            )
            for u in units
        ],
        pins=[
            PinLocation(
                **dict(point),
                electrical_type=pin.type,
                length_mm=mm(pin.length),
                hidden=pin.hidden,
            )
            for unit in units
            for pin, point in zip(listed_pins(unit), pin_points(unit), strict=True)
        ],
    )
