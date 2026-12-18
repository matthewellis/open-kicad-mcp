# SPDX-License-Identifier: Apache-2.0
"""Buses, bus entries and fanning pins out to a bus (A-SCH-22)."""

from __future__ import annotations

from typing import Annotated, Any, Literal, NoReturn

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.checks import point_dict, refuse
from open_kicad_mcp.kicad.schematic.connectivity import BusEntry, Label, Pin, Wire
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.hierarchy import unescape
from open_kicad_mcp.kicad.schematic.labels import label_node, stored_name
from open_kicad_mcp.kicad.schematic.placement import snap_point
from open_kicad_mcp.kicad.schematic.symbols import Point, to_units
from open_kicad_mcp.kicad.schematic.wiring import (
    Obstacles,
    bus_entry_node,
    find_pin,
    item_dict,
    step,
    wire_node,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, Outcome, SheetEditInput, SheetOutput
from .args import AllowNetMerge, Mm, describe_mm, one_form, run_items
from .wires import Diagonal, LineInput, Segment, draw, drawn, lines, square_up

ENTRY = to_units(2.54)
_SIGNS = {"down_right": (1, 1), "down_left": (-1, 1), "up_right": (1, -1), "up_left": (-1, -1)}


class AddBusInput(SheetEditInput, LineInput):
    buses: Annotated[
        list[LineInput] | None, Field(min_length=1, description="Several in one write.")
    ] = None
    diagonal: Diagonal = "refuse"
    allow_net_merge: AllowNetMerge = False


class DrawnBus(Record):
    segments: list[Segment]


class AddBusOutput(SheetOutput):
    buses: list[DrawnBus]
    segment_count: int
    junctions_added: list[XY]


async def add_schematic_bus(args: AddBusInput, ctx: ToolContext) -> AddBusOutput:
    requested = lines(args, args.buses, "buses")

    def plan(edit: SheetEdit) -> dict[str, Any]:
        paths: list[list[Point]] = []
        for i, corners in enumerate(requested):
            at = f"buses[{i}]: " if args.buses else ""
            path = square_up(ctx, [snap_point(*c) for c in corners], args.diagonal, at)
            draw(edit, path, "bus")
            paths.append(path)
        settled = edit.settle()
        buses = [DrawnBus(segments=drawn(settled.graph.buses, path)) for path in paths]
        return {
            "buses": buses,
            "segment_count": sum(len(b.segments) for b in buses),
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    return AddBusOutput(**result.value, **result.fields())


# add_bus_entry --------------------------------------------------------------------------------


class AddBusEntryInput(SheetEditInput):
    x: Annotated[Mm, Field(description="The end that a wire joins; not snapped.")]
    y: Mm
    direction: Annotated[
        Literal["down_right", "down_left", "up_right", "up_left"],
        Field(description="Where the bus side is, seen from the wire side. up is -Y."),
    ] = "down_right"


class AddBusEntryOutput(SheetOutput):
    uuid: str
    wire_side: XY
    bus_side: XY
    bus_attached: bool


async def add_bus_entry(args: AddBusEntryInput, ctx: ToolContext) -> AddBusEntryOutput:
    start = to_units(args.x), to_units(args.y)
    dx, dy = _SIGNS[args.direction]
    end = start[0] + dx * ENTRY, start[1] + dy * ENTRY

    def plan(edit: SheetEdit) -> dict[str, Any]:
        attached = edit.before.on_bus(end)
        if not attached:
            ctx.warn("no_bus_at_entry", f"No bus passes through {describe_mm(end)}.")
        node = edit.add(bus_entry_node(start, end))
        edit.settle()
        return {
            "uuid": node.value_of("uuid"),
            "wire_side": XY.of(start),
            "bus_side": XY.of(end),
            "bus_attached": attached,
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return AddBusEntryOutput(**result.value, **result.fields())


# connect_pins_to_bus --------------------------------------------------------------------------


class BusPin(ToolInput):
    reference: str
    pin: str
    member: Annotated[str, Field(min_length=1, description="Net of the bus, such as D0.")]


class ConnectPinsToBusInput(SheetEditInput):
    bus_y: Annotated[Mm | None, Field(description="A horizontal bus at this Y.")] = None
    bus_x: Annotated[Mm | None, Field(description="Or a vertical bus at this X.")] = None
    connections: Annotated[list[BusPin], Field(min_length=1)]
    atomic: Annotated[
        bool, Field(description="false: skip pins that cannot be found or do not face the bus.")
    ] = True


class BusConnection(Record):
    reference: str
    pin: str
    member: str
    pin_at: XY
    entry_at: XY
    label_uuid: str
    wire_uuid: str | None
    entry_uuid: str


class ConnectPinsToBusOutput(SheetOutput):
    connected: list[BusConnection]
    connected_count: int
    outcome: Outcome


def _away_from_bus(pin: Pin, at: Point) -> NoReturn:
    name = f"Pin {pin.pin.number} of {pin.symbol.stored_reference}"
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{name} does not point at the bus with 2.54 mm between for the bus entry.",
        field="connections",
        reason="pin_not_facing_bus",
        at=point_dict(at),
    )


async def connect_pins_to_bus(
    args: ConnectPinsToBusInput, ctx: ToolContext
) -> ConnectPinsToBusOutput:
    horizontal = one_form(args, ("bus_y",), ("bus_x",)) == ("bus_y",)
    bus = to_units((args.bus_y if horizontal else args.bus_x) or 0)

    def route(pin: Pin) -> tuple[Point, Point]:
        """Where the entry leaves the stub, and where it meets the bus."""
        x, y = pin.at
        gap = bus - (y if horizontal else x)
        toward = (270 if gap > 0 else 90) if horizontal else (0 if gap > 0 else 180)
        if pin.pin.outward != toward or abs(gap) < ENTRY:
            _away_from_bus(pin, pin.at)
        entry = step(pin.at, toward, abs(gap) - ENTRY)
        return entry, (entry[0] + ENTRY, bus) if horizontal else (bus, entry[1] + ENTRY)

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.before

        def prepare(index: int, item: BusPin) -> tuple[int, BusPin, Pin, tuple[Point, Point]]:
            pin = find_pin(graph, item.reference, item.pin)
            return index, item, pin, route(pin)

        found, failed = run_items(args.connections, prepare, atomic=args.atomic)
        obstacles = Obstacles(graph)
        reasons: list[dict[str, Any]] = []
        connected: list[BusConnection] = []
        off_bus: list[Point] = []
        for index, item, pin, (entry, meets) in found:
            net = unescape(item.member)
            path = [pin.at, entry] if entry != pin.at else [pin.at]
            contacts = [
                *obstacles.contacts(path, allowed=[pin.at]),
                *obstacles.contacts([entry, meets], allowed=[entry, meets]),
            ]
            extra = {"index": index, "target": item_dict(pin)}
            reasons += obstacles.reasons(contacts, **extra)
            group = graph.group_of(pin)
            if group is not None and group.texts - {net}:
                reasons.append(
                    {
                        "code": "net_merge",
                        "message": f"Pin {pin.pin.number} of {item.reference} is on "
                        f"{', '.join(sorted(group.texts))}.",
                        "nets": sorted({*group.texts, net}),
                        "at": point_dict(pin.at),
                        **extra,
                    }
                )
            if not graph.on_bus(meets):
                off_bus.append(meets)
            wire = edit.add(wire_node(pin.at, entry)) if entry != pin.at else None
            bridge = edit.add(bus_entry_node(entry, meets))
            rotation = pin.pin.outward
            label = edit.add(
                label_node("net_label", stored_name(item.member), pin.at, rotation, edit.info)
            )
            uuids = [(n.value_of("uuid") or "") if n else "" for n in (wire, bridge, label)]
            if wire is not None:
                obstacles.add(Wire(wire, uuids[0], (pin.at, entry)))
            obstacles.add(BusEntry(bridge, uuids[1], (entry, meets)))
            obstacles.add(Label(label, uuids[2], "local", net, pin.at, rotation, None, False))
            connected.append(
                BusConnection(
                    reference=item.reference,
                    pin=pin.pin.number,
                    member=net,
                    pin_at=XY.of(pin.at),
                    entry_at=XY.of(entry),
                    label_uuid=uuids[2],
                    wire_uuid=uuids[0] or None,
                    entry_uuid=uuids[1],
                )
            )
        refuse(reasons)
        if off_bus:
            places = ", ".join(map(describe_mm, off_bus))
            ctx.warn("no_bus_at_entry", f"No bus passes through {places}.")
        edit.settle()
        return {
            "connected": connected,
            "connected_count": len(connected),
            "outcome": Outcome.of(len(args.connections), failed),
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return ConnectPinsToBusOutput(**result.value, **result.fields())
