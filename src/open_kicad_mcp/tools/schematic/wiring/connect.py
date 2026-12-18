# SPDX-License-Identifier: Apache-2.0
"""The connection helpers: pins to nets, pins to pins, and connector to connector."""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Sequence
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.checks import flagged, point_dict, refuse
from open_kicad_mcp.kicad.schematic.connect import (
    Connection,
    ItemKind,
    NetItem,
    NetPlanner,
    Note,
    Request,
    check_after_clearing,
    clear_pins,
    unflagged_supplies,
)
from open_kicad_mcp.kicad.schematic.connectivity import Pin, SheetGraph, Wire
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.hierarchy import unescape
from open_kicad_mcp.kicad.schematic.labels import stored_name
from open_kicad_mcp.kicad.schematic.placement import GRID, snap_point
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.kicad.schematic.wiring import (
    Obstacles,
    RouteShape,
    find_pin,
    find_route,
    step,
    wire_node,
    wires_along,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, ProjectArg, SheetEditInput, SheetOutput
from .args import ALIASED, TargetInput, bad_argument, describe_mm, locate, one_form, run_items
from .labels import NetShape
from .wires import Segment, snap_pin

Direction: TypeAlias = Literal["auto", "right", "left", "up", "down"]
KindChoice: TypeAlias = Literal[
    "auto", "net_label", "global_label", "hierarchical_label", "power_symbol"
]
StubLength = Annotated[
    float,
    Field(ge=0, le=1000, description="mm, a multiple of 1.27. 0 puts the item on the pin."),
]
DirectionArg = Annotated[
    Direction, Field(description="Where the stub goes; auto is away from the pin. up is -Y.")
]
KindArg = Annotated[
    KindChoice,
    Field(description="auto: whatever the project already uses for this net, else a net label."),
]
ShapeArg = Annotated[
    NetShape | None, Field(description="For global and hierarchical labels; input by default.")
]
ReuseFacing = Annotated[
    bool,
    Field(description="Wire to a net label of the same name straight ahead within 14 mm."),
]

_ANGLES: dict[str, int] = {"right": 0, "up": 90, "left": 180, "down": 270}
_NAMES = {angle: name for name, angle in _ANGLES.items()}
_SNAP = to_units(0.635)


class NetItemInfo(Record):
    """The label or power symbol that names the net."""

    kind: ItemKind
    uuid: str
    x: float
    y: float
    rotation: int
    reference: str | None = None

    @classmethod
    def of(cls, item: NetItem) -> NetItemInfo:
        return cls(
            kind=item.kind,
            uuid=item.uuid,
            rotation=item.rotation,
            reference=item.reference,
            **point_dict(item.at),
        )


def make_request(
    net: str,
    at: Point,
    pin: Pin | None,
    *,
    direction: Direction,
    stub_length: float,
    label_type: KindChoice,
    shape: str | None,
    single: bool = False,
    reuse_facing: bool = False,
    place: str = "",
) -> Request:
    """Check the options of one connection."""
    stored_name(net)  # refuses names that cannot be written
    if shape is not None and label_type in ("net_label", "power_symbol"):
        bad_argument(f"A {label_type} has no shape.", f"{place}shape", "shape_not_allowed")
    length = to_units(stub_length)
    if length % GRID and at[0] % GRID == 0 and at[1] % GRID == 0:
        bad_argument(
            "From a point on the grid, stub_length must be a multiple of 1.27 mm.",
            f"{place}stub_length",
            "off_grid",
        )
    return Request(
        net=unescape(net),
        at=at,
        pin=pin,
        direction=None if direction == "auto" else _ANGLES[direction],
        length=length,
        kind=label_type,
        shape=shape,
        single=single,
        reuse_facing=reuse_facing,
    )


def warn_no_connect(ctx: ToolContext, graph: SheetGraph, pins: Sequence[Pin | None]) -> None:
    names = [f"{p.symbol.stored_reference}.{p.pin.number}" for p in pins if p and flagged(graph, p)]
    if names:
        ctx.warn(
            "no_connect_on_pin",
            f"These connected pins have a no-connect flag, which is now wrong: {', '.join(names)}.",
        )


# connect_to_net -------------------------------------------------------------------------------


class ConnectToNetInput(SheetEditInput, TargetInput):
    net: Annotated[str, Field(min_length=1)]
    direction: DirectionArg = "auto"
    stub_length: StubLength = 2.54
    label_type: KindArg = "auto"
    shape: ShapeArg = None
    allow_floating: Annotated[bool, Field(description="Allow a point where nothing is yet.")] = (
        False
    )
    project: ProjectArg = None


class StubPin(XY):
    reference: str
    pin: str


class ConnectToNetOutput(SheetOutput):
    net: str
    direction: Literal["right", "left", "up", "down"]
    wire: Segment | None
    item: NetItemInfo
    label_type: ItemKind
    pin: StubPin | None
    junctions_added: list[XY]
    wires_split: int


async def connect_to_net(args: ConnectToNetInput, ctx: ToolContext) -> ConnectToNetOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.before
        point, pin = locate(graph, args)
        request = make_request(
            args.net,
            point,
            pin,
            direction=args.direction,
            stub_length=args.stub_length,
            label_type=args.label_type,
            shape=args.shape,
            single=True,
        )
        if not args.allow_floating and not graph.at(point) and not graph.wires_through(point):
            refuse(
                [
                    {
                        "code": "floating_anchor",
                        "message": f"There is nothing at {describe_mm(point)} to connect.",
                        "at": point_dict(point),
                    }
                ],
                hint="Pass allow_floating to draw a stub there anyway.",
            )
        made = NetPlanner(edit).connect(request)
        settled = edit.settle()
        if made.wrote:
            warn_no_connect(ctx, graph, [pin])
        return {
            "net": request.net,
            "direction": _NAMES[made.direction],
            "wire": _segment(settled.graph, made),
            "item": NetItemInfo.of(made.item),
            "label_type": made.item.kind,
            "pin": _stub_pin(pin) if pin else None,
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
            "wires_split": settled.wires_split,
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    return ConnectToNetOutput(**result.value, **result.fields())


def _stub_pin(pin: Pin) -> StubPin:
    number = pin.pin.number
    return StubPin(reference=pin.symbol.stored_reference, pin=number, **point_dict(pin.at))


def _segment(graph: SheetGraph, made: Connection) -> Segment | None:
    uuid = made.wire.value_of("uuid") if made.wire is not None else None
    return next((Segment.of(w) for w in graph.wires if w.uuid == uuid), None)


# batch_connect_to_net -------------------------------------------------------------------------


class NetPinInput(ToolInput):
    reference: str
    pin: str
    direction: Direction | None = None
    stub_length: StubLength | None = None


class NetPinItem(NetPinInput):
    net: Annotated[str, Field(min_length=1)]
    label_type: KindChoice | None = None
    shape: NetShape | None = None


class BatchConnectToNetInput(SheetEditInput):
    items: Annotated[
        list[NetPinItem] | None, Field(min_length=1, description="Pins with their nets.")
    ] = None
    net: Annotated[str | None, Field(min_length=1, description="One net for all pins.")] = None
    pins: Annotated[list[NetPinInput] | None, Field(min_length=1)] = None
    direction: DirectionArg = "auto"
    stub_length: StubLength = 0
    label_type: KindArg = "auto"
    shape: ShapeArg = None
    replace: Annotated[
        bool, Field(description="First remove the labels on these pins and their stubs.")
    ] = False
    reuse_facing_labels: ReuseFacing = False
    project: ProjectArg = None


class ConnectedPin(Record):
    index: int
    reference: str
    pin: str
    net: str
    x: float
    y: float
    item: NetItemInfo
    wire: Segment | None = None
    note: Note | None = None


class NetCount(Record):
    net: str
    count: int
    label_type: ItemKind


class RemovedItem(Record):
    kind: str
    uuid: str


class BatchConnectToNetOutput(SheetOutput):
    connected: list[ConnectedPin]
    connected_count: int
    nets: list[NetCount]
    removed: list[RemovedItem]


def lone_pin(
    graph: SheetGraph, reference: str, pin: str, *, pins: Sequence[Pin] | None = None
) -> Pin:
    """``find_pin``, where a part with one pin answers to any pin name."""
    try:
        return find_pin(graph, reference, pin, pins=pins)
    except OkmError as exc:
        if pins is None:
            pins = [p for p in graph.pins if p.symbol.stored_reference == reference]
        if exc.kind is ErrorKind.NOT_FOUND and len(pins) == 1:
            return pins[0]
        raise


async def batch_connect_to_net(
    args: BatchConnectToNetInput, ctx: ToolContext
) -> BatchConnectToNetOutput:
    if one_form(args, ("items",), ("net", "pins")) == ("items",):
        items, place = args.items or [], "items"
    else:
        place = "pins"
        items = [NetPinItem(net=args.net or "", **p.model_dump()) for p in args.pins or ()]

    def plan(edit: SheetEdit) -> dict[str, Any]:
        def prepare(index: int, item: NetPinItem) -> Request:
            pin = lone_pin(edit.before, item.reference, item.pin)
            return make_request(
                item.net,
                pin.at,
                pin,
                direction=item.direction or args.direction,
                stub_length=args.stub_length if item.stub_length is None else item.stub_length,
                label_type=item.label_type or args.label_type,
                shape=item.shape or args.shape,
                reuse_facing=args.reuse_facing_labels,
                place=f"{place}[{index}].",
            )

        requests, _ = run_items(items, prepare)
        return connect_all(ctx, edit, requests, replace=args.replace)

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    return BatchConnectToNetOutput(**result.value, **result.fields())


def connect_all(
    ctx: ToolContext,
    edit: SheetEdit,
    requests: list[Request],
    *,
    replace: bool = False,
    indices: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Put pins on their nets, all or none; the output fields of ``batch_connect_to_net``."""
    removed: list[RemovedItem] = []
    if replace:
        targets = [(r.pin, r.net, _stub_end(r)) for r in requests if r.pin is not None]
        gone = clear_pins(edit, targets)
        removed = [RemovedItem(kind=n.head, uuid=n.value_of("uuid") or "") for n in gone]
        check_after_clearing(edit, edit.graph())
    planner = NetPlanner(edit)
    made, _ = run_items(requests, lambda _, request: planner.connect(request), indices=indices)
    graph = edit.settle().graph
    connected: list[ConnectedPin] = []
    for index, connection in enumerate(made):
        pin = connection.request.pin
        assert pin is not None
        connected.append(
            ConnectedPin(
                index=indices[index] if indices else index,
                **_stub_pin(pin).model_dump(),
                net=connection.request.net,
                item=NetItemInfo.of(connection.item),
                wire=_segment(graph, connection),
                note=connection.note,
            )
        )
    warn_no_connect(ctx, edit.before, [c.request.pin for c in made if c.wrote])
    if bare := unflagged_supplies(graph, [c.net for c in connected]):
        ctx.warn(
            "power_net_without_pwr_flag",
            f"No PWR_FLAG on this sheet is on {', '.join(bare)}. Add one only where the supply "
            "enters the design; a regulator output needs none.",
        )
    kinds: dict[str, ItemKind] = {c.net: c.item.kind for c in reversed(connected)}
    counts = Counter(c.net for c in connected)
    return {
        "connected": connected,
        "connected_count": len(connected),
        "nets": [NetCount(net=n, count=c, label_type=kinds[n]) for n, c in counts.items()],
        "removed": removed,
    }


def _stub_end(request: Request) -> Point:
    outward = request.pin.pin.outward if request.pin else 0
    direction = outward if request.direction is None else request.direction
    return step(request.at, direction, request.length)


# connect_passthrough --------------------------------------------------------------------------


class ConnectPassthroughInput(SheetEditInput):
    source_reference: str
    target_reference: str
    net_prefix: Annotated[
        str, Field(min_length=1, description="Nets are named <prefix>_<pin number + offset>.")
    ] = "PIN"
    pin_offset: int = 0
    pins: Annotated[
        list[str] | None, Field(min_length=1, description="Source pins; all by default.")
    ] = None
    stub_length: StubLength = 2.54
    direction: DirectionArg = "auto"
    label_type: KindArg = "auto"
    project: ProjectArg = None


class PassthroughEnd(XY):
    item: NetItemInfo


class PassthroughPair(Record):
    pin: str
    net: str
    source: PassthroughEnd
    target: PassthroughEnd


class ConnectPassthroughOutput(SheetOutput):
    connected: list[PassthroughPair]
    connected_count: int
    unmatched_pins: Annotated[
        list[str], Field(description="Source pins that the target does not have.")
    ]
    already_connected: Annotated[
        list[str], Field(description="Pins whose two ends were on the net before.")
    ]


async def connect_passthrough(
    args: ConnectPassthroughInput, ctx: ToolContext
) -> ConnectPassthroughOutput:
    if args.source_reference == args.target_reference:
        bad_argument("Source and target are the same part.", "target_reference", "same_part")

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.before
        source = _pins_by_number(graph, args.source_reference)
        target = _pins_by_number(graph, args.target_reference)
        numbers = list(source)
        if args.pins is not None:
            named = {find_pin(graph, args.source_reference, p).pin.number for p in args.pins}
            numbers = [n for n in numbers if n in named]
        ends: list[tuple[str, Pin]] = [
            (number, side[number])
            for number in numbers
            if number in target
            for side in (source, target)
        ]
        planner = NetPlanner(edit)

        def connect(_: int, end: tuple[str, Pin]) -> Connection:
            number, pin = end
            shown = str(int(number) + args.pin_offset) if _is_number(number) else number
            return planner.connect(
                make_request(
                    f"{args.net_prefix}_{shown}",
                    pin.at,
                    pin,
                    direction=args.direction,
                    stub_length=args.stub_length,
                    label_type=args.label_type,
                    shape=None,
                    single=True,
                )
            )

        made, _ = run_items(ends, connect)
        edit.settle()
        warn_no_connect(ctx, graph, [c.request.pin for c in made if c.wrote])
        pairs = list(zip(made[::2], made[1::2], strict=True))
        return {
            "connected": [
                PassthroughPair(
                    pin=a.request.pin.pin.number if a.request.pin else "",
                    net=a.request.net,
                    source=_passthrough_end(a),
                    target=_passthrough_end(b),
                )
                for a, b in pairs
            ],
            "connected_count": len(pairs),
            "unmatched_pins": [n for n in numbers if n not in target],
            "already_connected": [
                a.request.pin.pin.number
                for a, b in pairs
                if a.request.pin and a.note == b.note == "already_connected"
            ],
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    return ConnectPassthroughOutput(**result.value, **result.fields())


def _is_number(text: str) -> bool:
    return text.isascii() and text.isdigit()


def _pins_by_number(graph: SheetGraph, reference: str) -> dict[str, Pin]:
    """Pins in ascending numeric order, then the others as text."""
    pins = {p.pin.number: p for p in graph.pins if p.symbol.stored_reference == reference}
    if not pins:
        if any(s.stored_reference == reference for s in graph.symbols):
            bad_argument(f"{reference} has no pins.", "source_reference", "no_pins")
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {reference} on this sheet.",
            what="reference",
            name=reference,
        )
    order = sorted(pins, key=lambda n: (0, int(n), n) if _is_number(n) else (1, 0, n))
    return {number: pins[number] for number in order}


def _passthrough_end(made: Connection) -> PassthroughEnd:
    return PassthroughEnd(item=NetItemInfo.of(made.item), **point_dict(made.request.at))


# connect_pins and batch_connect_pins ----------------------------------------------------------


class PinPair(ToolInput):
    from_: Annotated[TargetInput, Field(alias="from", description="A pin or a point.")]
    to: Annotated[TargetInput, Field(description="A pin or a point.")]
    route: Annotated[
        Literal["auto", "hv", "vh"],
        Field(description="hv goes horizontal first. auto takes the first clean route."),
    ] = "auto"


class ConnectPinsInput(SheetEditInput, PinPair):
    pass


class PairEnd(XY):
    reference: str | None = None
    pin: str | None = None


class ConnectPinsOutput(SheetOutput):
    model_config = ALIASED

    from_: Annotated[PairEnd, Field(alias="from", serialization_alias="from")]
    to: PairEnd
    route: RouteShape
    wires: list[Segment]
    junctions_added: list[XY]
    wires_split: int


class BatchConnectPinsInput(SheetEditInput):
    connections: Annotated[list[PinPair], Field(min_length=1)]


class RoutedPair(Record):
    model_config = ALIASED

    index: int
    from_: Annotated[PairEnd, Field(alias="from", serialization_alias="from")]
    to: PairEnd
    route: RouteShape
    wires: list[Segment]


class BatchConnectPinsOutput(SheetOutput):
    connected: list[RoutedPair]
    connected_count: int
    junctions_added: list[XY]


class _Router:
    """Routes pairs one after the other; later routes avoid the earlier ones."""

    def __init__(self, ctx: ToolContext, edit: SheetEdit) -> None:
        self.ctx, self.edit, self.graph = ctx, edit, edit.before
        self.obstacles = Obstacles(self.graph)

    def connect(self, pair: PinPair, at: str) -> dict[str, Any]:
        start, first = self._end(pair.from_, f"{at}from.")
        end, last = self._end(pair.to, f"{at}to.")
        if start == end and not (first and last and first is not last):
            bad_argument("Both ends are the same point.", f"{at}to", "same_point")
        shape: RouteShape = "straight"
        path: list[Point] = []
        if start != end and not self._joined(start, end):
            self._check_names(start, end)
            found = find_route(self.obstacles, start, end, pair.route)
            if isinstance(found, list):
                ends = {"from": point_dict(start), "to": point_dict(end)}
                refuse([{**reason, "connection": ends} for reason in found])
                raise AssertionError
            shape, path = found.shape, found.path
            for a, b in itertools.pairwise(path):
                node = self.edit.add(wire_node(a, b))
                self.obstacles.add(Wire(node, node.value_of("uuid") or "", (a, b)))
            warn_no_connect(self.ctx, self.graph, [first, last])
        return {
            "from": _pair_end(start, first),
            "to": _pair_end(end, last),
            "route": shape,
            "path": path,
        }

    def _end(self, target: TargetInput, at: str) -> tuple[Point, Pin | None]:
        if one_form(target, ("x", "y"), ("reference", "pin"), at=at)[0] == "reference":
            return locate(self.graph, target, at=at)
        x, y = target.x or 0, target.y or 0
        pin = snap_pin(self.ctx, self.graph, (to_units(x), to_units(y)), _SNAP)
        return (pin.at, pin) if pin else (snap_point(x, y), None)

    def _joined(self, start: Point, end: Point) -> bool:
        """Whether drawn wires already connect the two points."""
        items = {id(i) for i in (*self.graph.at(end), *self.graph.wires_through(end))}
        near = {id(i) for i in (*self.graph.at(start), *self.graph.wires_through(start))}
        return any(
            near.intersection(map(id, members)) and items.intersection(map(id, members))
            for piece in self.graph.pieces
            for members in [(*piece.wires, *piece.pins, *piece.labels, *piece.sheet_pins)]
        )

    def _check_names(self, start: Point, end: Point) -> None:
        names = [self._names(p) for p in (start, end)]
        if names[0] and names[1] and names[0].isdisjoint(names[1]):
            both = sorted(names[0] | names[1])
            refuse(
                [
                    {
                        "code": "net_merge",
                        "message": f"This would join the nets {', '.join(both)}.",
                        "nets": both,
                        "at": point_dict(end),
                    }
                ]
            )

    def _names(self, point: Point) -> set[str]:
        items = (*self.graph.at(point), *self.graph.wires_through(point))
        return {text for i in items if (g := self.graph.group_of(i)) for text in g.texts}


def _pair_end(at: Point, pin: Pin | None) -> PairEnd:
    ref = (pin.symbol.stored_reference, pin.pin.number) if pin else (None, None)
    return PairEnd(x=mm(at[0]), y=mm(at[1]), reference=ref[0], pin=ref[1])


def _with_wires(graph: SheetGraph, routed: dict[str, Any]) -> dict[str, Any]:
    path: list[Point] = routed.pop("path")
    found = {
        w.uuid: Segment.of(w)
        for a, b in itertools.pairwise(path)
        for w in wires_along(graph.wires, a, b)
    }
    return {**routed, "wires": list(found.values())}


async def connect_pins(args: ConnectPinsInput, ctx: ToolContext) -> ConnectPinsOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        routed = _Router(ctx, edit).connect(args, "")
        settled = edit.settle()
        return {
            **_with_wires(settled.graph, routed),
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
            "wires_split": settled.wires_split,
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return ConnectPinsOutput(**result.value, **result.fields())


async def batch_connect_pins(
    args: BatchConnectPinsInput, ctx: ToolContext
) -> BatchConnectPinsOutput:
    def plan(edit: SheetEdit) -> dict[str, Any]:
        router = _Router(ctx, edit)
        routed, _ = run_items(
            args.connections, lambda i, pair: router.connect(pair, f"connections[{i}].")
        )
        settled = edit.settle()
        return {
            "connected": [
                RoutedPair(index=i, **_with_wires(settled.graph, r)) for i, r in enumerate(routed)
            ],
            "connected_count": len(routed),
            "junctions_added": [XY.of(p) for p in settled.junctions_added],
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return BatchConnectPinsOutput(**result.value, **result.fields())
