# SPDX-License-Identifier: Apache-2.0
"""``add_schematic_wire``, ``delete_schematic_wire`` and ``split_schematic_wire``, and the
drawing of polylines that wires and buses share."""

from __future__ import annotations

import itertools
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.schematic.checks import refuse
from open_kicad_mcp.kicad.schematic.connectivity import (
    BusEntry,
    Junction,
    NoConnect,
    Pin,
    SheetGraph,
    SheetPin,
    Wire,
    distance,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.placement import snap_point
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.kicad.schematic.wiring import (
    Obstacles,
    junction_node,
    split_wire,
    wire_node,
    wires_along,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, SheetEditInput, SheetOutput
from .args import (
    AllowNetMerge,
    MatchTolerance,
    Mm,
    PinRef,
    PointInput,
    bad_argument,
    describe_mm,
    one_form,
)

Diagonal = Annotated[
    Literal["refuse", "route_hv", "route_vh", "allow"],
    Field(
        description="For two points that are not on one axis: refuse, insert a corner going "
        "horizontal or vertical first, or draw the diagonal."
    ),
]


class Segment(Record):
    uuid: str
    x1: float
    y1: float
    x2: float
    y2: float

    @classmethod
    def of(cls, wire: Wire) -> Segment:
        (x1, y1), (x2, y2) = wire.ends
        return cls(uuid=wire.uuid, x1=mm(x1), y1=mm(y1), x2=mm(x2), y2=mm(y2))


# Polylines ------------------------------------------------------------------------------------


class LineInput(ToolInput):
    """A polyline by its points, or one segment by its ends."""

    points: Annotated[
        list[PointInput] | None, Field(min_length=2, description="The corners of a polyline.")
    ] = None
    x1: Mm | None = None
    y1: Mm | None = None
    x2: Mm | None = None
    y2: Mm | None = None

    def corners(self, at: str = "") -> list[tuple[float, float]]:
        if one_form(self, ("points",), ("x1", "y1", "x2", "y2"), at=at) == ("points",):
            return [(p.x, p.y) for p in self.points or ()]
        assert None not in (self.x1, self.y1, self.x2, self.y2)
        return [(self.x1 or 0, self.y1 or 0), (self.x2 or 0, self.y2 or 0)]


def lines(
    args: LineInput, items: list[LineInput] | None, name: str
) -> list[list[tuple[float, float]]]:
    """The corners of every requested line, given as one line or as a list ``name``."""
    if items is None:
        return [args.corners()]
    if any(v is not None for v in (args.points, args.x1, args.y1, args.x2, args.y2)):
        bad_argument(f"Give either {name} or one line.", name, "one_form_required")
    return [item.corners(f"{name}[{i}].") for i, item in enumerate(items)]


def square_up(ctx: ToolContext, corners: list[Point], diagonal: Diagonal, at: str) -> list[Point]:
    """Apply the diagonal policy and drop segments without length."""
    path = corners[:1]
    for i, end in enumerate(corners[1:]):
        start = path[-1]
        if start == end:
            ctx.warn("zero_length_segment", f"{at}Segment {i} has no length and was left out.")
            continue
        if start[0] != end[0] and start[1] != end[1]:
            if diagonal == "refuse":
                bad_argument(
                    f"{at}Segment {i} from {describe_mm(start)} to {describe_mm(end)} is diagonal.",
                    "diagonal",
                    "diagonal_segment",
                    segment=i,
                    hint="Use diagonal route_hv or route_vh to add a corner, or allow.",
                )
            if diagonal != "allow":
                hv = diagonal == "route_hv"
                path.append((end[0], start[1]) if hv else (start[0], end[1]))
        path.append(end)
    return path


def draw(edit: SheetEdit, path: list[Point], head: Literal["wire", "bus"] = "wire") -> None:
    for start, end in itertools.pairwise(path):
        edit.add(wire_node(start, end, head=head))


def drawn(wires: list[Wire], path: list[Point]) -> list[Segment]:
    """What lies along a path in the finished sheet, where wires may have been broken."""
    found = {
        wire.uuid: wire
        for start, end in itertools.pairwise(path)
        for wire in wires_along(wires, start, end)
    }
    return [Segment.of(wire) for wire in found.values()]


# add_schematic_wire ---------------------------------------------------------------------------


class AddWireInput(SheetEditInput, LineInput):
    wires: Annotated[
        list[LineInput] | None, Field(min_length=1, description="Several polylines in one write.")
    ] = None
    diagonal: Diagonal = "refuse"
    snap_to_pins: Annotated[
        bool, Field(description="Move the ends of a polyline onto a pin that is close.")
    ] = True
    pin_snap_tolerance: Annotated[float, Field(ge=0, le=1.27, description="mm")] = 0.635
    allow_net_merge: AllowNetMerge = False


class WireEndInfo(XY):
    snapped_to: PinRef | None


class DrawnWire(Record):
    segments: list[Segment]
    start: WireEndInfo
    end: WireEndInfo


class AddWireOutput(SheetOutput):
    wires: list[DrawnWire]
    segment_count: int
    junctions_added: list[XY]
    wires_split: int


async def add_schematic_wire(args: AddWireInput, ctx: ToolContext) -> AddWireOutput:
    requested = lines(args, args.wires, "wires")
    reach = to_units(args.pin_snap_tolerance) if args.snap_to_pins else -1

    def end_point(graph: SheetGraph, at: tuple[float, float]) -> tuple[Point, Pin | None]:
        pin = snap_pin(ctx, graph, (to_units(at[0]), to_units(at[1])), reach)
        return (pin.at, pin) if pin else (snap_point(*at), None)

    def plan(edit: SheetEdit) -> dict[str, Any]:
        paths: list[tuple[list[Point], Pin | None, Pin | None]] = []
        for i, corners in enumerate(requested):
            start, first = end_point(edit.before, corners[0])
            end, last = end_point(edit.before, corners[-1])
            inner = [snap_point(*c) for c in corners[1:-1]]
            at = f"wires[{i}]: " if args.wires else ""
            path = square_up(ctx, [start, *inner, end], args.diagonal, at)
            draw(edit, path)
            paths.append((path, first, last))
        settled = edit.settle()
        wires: list[DrawnWire] = []
        for path, first, last in paths:
            for at in {path[0], path[-1]}:
                touching = [i for i in settled.graph.at(at) if not isinstance(i, NoConnect)]
                if len(path) > 1 and len(touching) < 2:
                    ctx.warn("floating_end", f"The wire end at {describe_mm(at)} touches nothing.")
            wires.append(
                DrawnWire(
                    segments=drawn(settled.graph.wires, path),
                    start=_end(path[0], first),
                    end=_end(path[-1], last),
                )
            )
        return {
            "wires": wires,
            "segment_count": sum(len(w.segments) for w in wires),
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
            "wires_split": settled.wires_split,
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    return AddWireOutput(**result.value, **result.fields())


def _end(at: Point, pin: Pin | None) -> WireEndInfo:
    return WireEndInfo(x=mm(at[0]), y=mm(at[1]), snapped_to=PinRef.of(pin) if pin else None)


def snap_pin(ctx: ToolContext, graph: SheetGraph, point: Point, reach: int) -> Pin | None:
    """The closest pin within ``reach``; of several, the first by reference and number."""
    near = sorted(
        ((distance(p.at, point), p) for p in graph.pins if distance(p.at, point) <= reach),
        key=lambda n: (
            n[0],
            natural_key(n[1].symbol.stored_reference),
            natural_key(n[1].pin.number),
        ),
    )
    if not near:
        return None
    if any(away == near[0][0] and pin.at != near[0][1].at for away, pin in near):
        ctx.warn("ambiguous_pin_snap", f"Several pins are equally close to {describe_mm(point)}.")
    return near[0][1]


# delete_schematic_wire ------------------------------------------------------------------------


class DeleteWireInput(SheetEditInput):
    uuid: str | None = None
    uuids: Annotated[list[str] | None, Field(min_length=1)] = None
    x1: Annotated[Mm | None, Field(description="Ends of a stored segment, in either order.")] = None
    y1: Mm | None = None
    x2: Mm | None = None
    y2: Mm | None = None
    match_tolerance: MatchTolerance = 0.01
    atomic: Annotated[
        bool, Field(description="false: report unknown UUIDs and delete the others.")
    ] = True


class DeleteWireOutput(SheetOutput):
    deleted: list[Segment]
    deleted_count: int
    not_found: list[str]
    junctions_removed: list[XY]
    junctions_added: list[XY]


async def delete_schematic_wire(args: DeleteWireInput, ctx: ToolContext) -> DeleteWireOutput:
    form = one_form(args, ("uuid",), ("uuids",), ("x1", "y1", "x2", "y2"))

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.graph()
        missing: list[str] = []
        if form[0] == "x1":
            found = _by_ends(args, graph)
        else:
            known = {w.uuid: w for w in (*graph.wires, *graph.buses)}
            wanted = list(dict.fromkeys(args.uuids or [args.uuid or ""]))
            missing = [u for u in wanted if u not in known]
            found = [known[u] for u in wanted if u in known]
            if missing and (args.atomic or not found):
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"There is no wire {missing[0]} on this sheet. Nothing was deleted.",
                    what="wire",
                    name=missing[0],
                    not_found=missing,
                )
        for wire in found:
            edit.remove(wire.node)
        settled = edit.settle()
        return {
            "deleted": [Segment.of(w) for w in found],
            "deleted_count": len(found),
            "not_found": missing,
            "junctions_removed": [XY.of(p) for p in settled.junctions_removed],
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return DeleteWireOutput(**result.value, **result.fields())


def _by_ends(args: DeleteWireInput, graph: SheetGraph) -> list[Wire]:
    start = to_units(args.x1 or 0), to_units(args.y1 or 0)
    end = to_units(args.x2 or 0), to_units(args.y2 or 0)
    reach = to_units(args.match_tolerance)
    near: list[tuple[float, Wire]] = []
    for wire in (*graph.wires, *graph.buses):
        a, b = wire.ends
        off = min(
            max(distance(a, start), distance(b, end)), max(distance(a, end), distance(b, start))
        )
        if off <= reach:
            near.append((off, wire))
    if near:
        best = min(near, key=lambda n: n[0])[1]
        # Wires drawn twice go together.
        return [w for _, w in near if set(w.ends) == set(best.ends)]

    def touching(point: Point) -> list[dict[str, Any]]:
        return [
            {**Segment.of(wire).model_dump(), "at": where}
            for wire in (*graph.wires, *graph.buses)
            if (where := _where(wire, point, reach)) is not None
        ]

    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"No wire runs from {describe_mm(start)} to {describe_mm(end)}.",
        what="wire",
        name=f"{describe_mm(start)}-{describe_mm(end)}",
        hint="A run may be stored in pieces. Delete the listed pieces by uuid.",
        wires_at_start=touching(start),
        wires_at_end=touching(end),
    )


def _where(wire: Wire, point: Point, reach: int) -> Literal["start", "end", "middle"] | None:
    if distance(wire.ends[0], point) <= reach:
        return "start"
    if distance(wire.ends[1], point) <= reach:
        return "end"
    (ax, ay), (bx, by) = wire.ends
    along = ((point[0] - ax) * (bx - ax) + (point[1] - ay) * (by - ay)) / (
        (bx - ax) ** 2 + (by - ay) ** 2 or 1
    )
    foot = round(ax + along * (bx - ax)), round(ay + along * (by - ay))
    return "middle" if 0 < along < 1 and distance(foot, point) <= reach else None


# split_schematic_wire -------------------------------------------------------------------------


class SplitWireInput(SheetEditInput):
    x: Mm
    y: Mm


class JunctionInfo(XY):
    uuid: str


class SplitWireOutput(SheetOutput):
    split_at: XY
    wire_a: Segment
    wire_b: Segment
    junction: JunctionInfo


async def split_schematic_wire(args: SplitWireInput, ctx: ToolContext) -> SplitWireOutput:
    point = to_units(args.x), to_units(args.y)

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.graph()
        through = graph.wires_through(point)
        if not through:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"No wire passes through {describe_mm(point)} between its ends.",
                what="wire",
                name=describe_mm(point),
            )
        if len(through) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(through)} wires cross at {describe_mm(point)}.",
                target=describe_mm(point),
                candidates=[Segment.of(w).model_dump() for w in through],
            )
        dots = [i for i in graph.at(point) if isinstance(i, Junction)]
        if not dots:
            # Nothing that ends here is connected yet, and the junction would connect it.
            refuse(
                Obstacles(graph).reasons(
                    c
                    for c in Obstacles(graph).contacts([point])
                    if isinstance(c.item, (Wire, Pin, SheetPin, BusEntry))
                    and c.item is not through[0]
                )
            )
        split_wire(edit.root, through[0], {point})
        dot = dots[0].node if dots else edit.add(junction_node(point))
        halves = [w for w in edit.graph().wires if point in w.ends]
        first = next(w for w in halves if w.uuid == through[0].uuid)
        second = next(w for w in halves if w.ends == (point, through[0].ends[1]))
        where = XY.of(point)
        return {
            "split_at": where,
            "wire_a": Segment.of(first),
            "wire_b": Segment.of(second),
            "junction": JunctionInfo(uuid=dot.value_of("uuid") or "", x=where.x, y=where.y),
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return SplitWireOutput(**result.value, **result.fields())
