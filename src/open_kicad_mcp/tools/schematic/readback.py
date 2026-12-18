# SPDX-License-Identifier: Apache-2.0
"""Placed symbols as the tools report them."""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.kicad.libraries import is_hidden
from open_kicad_mcp.kicad.schematic.embedding import (
    body_styles,
    is_private,
    property_name,
    unit_count,
)
from open_kicad_mcp.kicad.schematic.fields import (
    alternates_of,
    attributes_of,
    definition_of,
    justify_of,
    require_units,
)
from open_kicad_mcp.kicad.schematic.symbols import (
    PlacedPin,
    PlacedSymbol,
    mm,
    node_point,
    read_symbols,
)
from open_kicad_mcp.kicad.schematic.wiring import Settled
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.toolsets import Record

from .common import XY


class Instance(Record):
    """The designator of a unit in one use of its sheet."""

    project: str
    path: str
    reference: str
    unit: int


class PinPoint(Record):
    number: str
    name: str
    unit: int
    x: float
    y: float
    #: Where a wire leaves the pin: 0 right, 90 up, 180 left, 270 down.
    orientation_degrees: int


class FieldSpot(Record):
    x: float
    y: float
    rotation: int
    hide: bool
    justify: str


class Unit(Record):
    unit: int
    uuid: str
    x: float
    y: float
    rotation: int
    mirror: Literal["none", "x", "y"]
    body_style: int
    body_style_name: str | None
    attributes: dict[str, bool]
    field_placements: dict[str, FieldSpot]
    instances: list[Instance]
    pin_alternates: dict[str, str]
    pins: list[PinPoint] | None = None


class Component(Record):
    reference: str
    lib_id: str
    value: str
    footprint: str
    datasheet: str
    description: str
    #: Placed units, and the units that the symbol has.
    unit_count: int
    symbol_unit_count: int | None
    fields: dict[str, str]
    attributes: dict[str, bool]
    units: list[Unit]


class FromTo(Record):
    """Base of what reports a change with the keys ``from`` and ``to``."""

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)


class WiringChange(Record):
    junctions_added: list[XY] = Field(default_factory=list[XY])
    junctions_removed: list[XY] = Field(default_factory=list[XY])
    wires_split: int = 0

    @classmethod
    def of(cls, settled: Settled | None) -> WiringChange:
        if settled is None:
            return cls()
        return cls(
            junctions_added=[XY.of(p) for p in settled.junctions_added],
            junctions_removed=[XY.of(p) for p in settled.junctions_removed],
            wires_split=settled.wires_split,
        )


def instances_of(symbol: Node) -> list[Instance]:
    found: list[Instance] = []
    instances = symbol.find("instances")
    for project in instances.find_all("project") if instances is not None else ():
        for path in project.find_all("path"):
            unit = path.value_of("unit") or ""
            found.append(
                Instance(
                    project=project.get(0) or "",
                    path=path.get(0) or "",
                    reference=path.value_of("reference") or "",
                    unit=int(unit) if unit.isdigit() else 1,
                )
            )
    return found


def listed_pins(symbol: PlacedSymbol) -> list[PlacedPin]:
    """The pins, without the zero-length twins that some symbols hide behind a drawn pin."""
    drawn = {p.number for p in symbol.pins if p.length > 0}
    return [p for p in symbol.pins if p.length > 0 or p.number not in drawn]


def pin_points(symbol: PlacedSymbol) -> list[PinPoint]:
    return [
        PinPoint(
            number=p.number,
            name=p.name,
            unit=symbol.unit,
            x=mm(p.at[0]),
            y=mm(p.at[1]),
            orientation_degrees=p.outward,
        )
        for p in listed_pins(symbol)
    ]


def mirror_of(symbol: PlacedSymbol) -> Literal["none", "x", "y"]:
    return symbol.mirror or "none"


def fields_of(symbol: Node) -> dict[str, str]:
    return {
        property_name(p): p.get(1) or "" for p in symbol.find_all("property") if not is_private(p)
    }


def field_spots(symbol: Node) -> dict[str, FieldSpot]:
    found: dict[str, FieldSpot] = {}
    for node in symbol.find_all("property"):
        at = node.find("at")
        x, y = node_point(at)
        found[property_name(node)] = FieldSpot(
            x=mm(x),
            y=mm(y),
            rotation=round(at.get_float(2, 0) or 0) if at is not None else 0,
            hide=is_hidden(node),
            justify=justify_of(node),
        )
    return found


def style_name(sheet: Node, symbol: PlacedSymbol) -> str | None:
    definition = definition_of(sheet, symbol.node)
    styles = body_styles(definition) if definition is not None else []
    return styles[symbol.style - 1] if symbol.style <= len(styles) else None


def describe_unit(sheet: Node, symbol: PlacedSymbol, *, pins: bool = False) -> Unit:
    return Unit(
        unit=symbol.unit,
        uuid=symbol.uuid,
        x=mm(symbol.at[0]),
        y=mm(symbol.at[1]),
        rotation=symbol.rotation,
        mirror=mirror_of(symbol),
        body_style=symbol.style,
        body_style_name=style_name(sheet, symbol),
        attributes=attributes_of(symbol.node),
        field_placements=field_spots(symbol.node),
        instances=instances_of(symbol.node),
        pin_alternates=alternates_of(symbol.node),
        pins=pin_points(symbol) if pins else None,
    )


def placed_units(sheet: Node, reference: str) -> list[PlacedSymbol]:
    """The placed units of a part, by unit number. An unknown designator is an error."""
    nodes = {id(n) for n in require_units(sheet, reference)}
    return sorted((s for s in read_symbols(sheet) if id(s.node) in nodes), key=lambda s: s.unit)


def describe(sheet: Node, reference: str, *, pins: bool = False) -> Component:
    units = placed_units(sheet, reference)
    first = units[0].node
    definition = definition_of(sheet, first)
    fields = fields_of(first)
    return Component(
        reference=reference,
        lib_id=units[0].lib_id,
        value=fields.get("Value", ""),
        footprint=fields.get("Footprint", ""),
        datasheet=fields.get("Datasheet", ""),
        description=fields.get("Description", ""),
        unit_count=len(units),
        symbol_unit_count=unit_count(definition) if definition is not None else None,
        fields=fields,
        attributes=attributes_of(first),
        units=[describe_unit(sheet, u, pins=pins) for u in units],
    )


def by_uuid(sheet: Node) -> dict[str, PlacedSymbol]:
    return {s.uuid: s for s in read_symbols(sheet)}
