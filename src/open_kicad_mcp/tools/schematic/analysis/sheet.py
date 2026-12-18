# SPDX-License-Identifier: Apache-2.0
"""Questions about what is drawn on one sheet, answered by our own trace."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import nearest
from open_kicad_mcp.kicad.schematic import checks
from open_kicad_mcp.kicad.schematic.checks import Target, WireEnd
from open_kicad_mcp.kicad.schematic.connectivity import (
    Group,
    Item,
    Junction,
    Label,
    NoConnect,
    Pin,
    SheetPin,
    Wire,
    distance,
    points_of,
    segments,
)
from open_kicad_mcp.kicad.schematic.geometry import crosses
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import (
    Connectivity,
    LabelItem,
    LabelKind,
    PinItem,
    PointItem,
    Position,
    Region,
    SchematicPath,
    Scope,
    Sheet,
    SheetPath,
    SheetPinItem,
    SourceKind,
    WireItem,
    choose_pins,
    label_items,
    load_nets,
    load_sheet,
    missing_definitions,
    point_item,
    sheet_pin_item,
    source_kind,
    tag_item,
    wire_item,
    xy,
)


class SheetInput(ToolInput):
    schematic: SheetPath


class SheetOutput(ToolOutput):
    revision: str = Field(description="Revision of the sheet file that was read.")


# list_schematic_wires -------------------------------------------------------------------------


class ListWiresInput(SheetInput):
    include_buses: bool = False
    region: Region | None = Field(None, description="Only wires that touch this rectangle (mm).")


class ListedWire(WireItem):
    kind: Literal["wire", "bus"]
    points: list[tuple[float, float]] | None = Field(
        None, description="Every point, for a line with more than two."
    )


class ListWiresOutput(SheetOutput):
    count: int
    wires: list[ListedWire]


async def list_schematic_wires(args: ListWiresInput, ctx: ToolContext) -> ListWiresOutput:
    sheet = load_sheet(args.schematic, ctx)
    found = [("wire", w) for w in sheet.graph.wires]
    if args.include_buses:
        found += [("bus", b) for b in sheet.graph.buses]
    if args.region is not None:
        box = args.region.box
        found = [(k, w) for k, w in found if any(crosses(s, box, closed=True) for s in segments(w))]
    wires = [
        ListedWire.model_validate(
            {
                **wire_item(wire).model_dump(),
                "kind": kind,
                "points": [(mm(x), mm(y)) for x, y in wire.points]
                if len(wire.points) > 2
                else None,
            }
        )
        for kind, wire in found
    ]
    return ListWiresOutput(revision=sheet.file.revision, count=len(wires), wires=wires)


# list_schematic_labels ------------------------------------------------------------------------


class ListLabelsInput(SheetInput):
    net: str | None = Field(None, description="Only labels with exactly this text.")
    types: list[LabelKind] = Field(
        default=["local", "global", "hierarchical", "power"],
        description="power_flag adds PWR_FLAG symbols, which name no net.",
    )
    group_by_net: bool = False


class ListedLabel(Record):
    uuid: str
    type: LabelKind
    net: str
    x: float
    y: float
    rotation: int
    shape: str | None = Field(None, description="Global and hierarchical labels only.")
    reference: str | None = Field(None, description="Power symbols only.")


class LabelGroup(Record):
    net: str
    type: LabelKind
    at: list[tuple[float, float, int]]


class ListLabelsOutput(SheetOutput):
    count: int
    labels: list[ListedLabel]
    groups: list[LabelGroup] | None = None


async def list_schematic_labels(args: ListLabelsInput, ctx: ToolContext) -> ListLabelsOutput:
    sheet = load_sheet(args.schematic, ctx)
    found: list[ListedLabel] = []
    for item in (*sheet.graph.labels, *sheet.graph.pins):
        for label in label_items(sheet.graph, [item]):
            if label.type not in args.types or args.net not in (None, label.text):
                continue
            power = isinstance(item, Pin)
            found.append(
                ListedLabel(
                    uuid=label.uuid,
                    type=label.type,
                    net=label.text,
                    x=label.x,
                    y=label.y,
                    rotation=item.symbol.rotation if power else item.rotation,
                    shape=None if power else item.shape,
                    reference=sheet.reference(item.symbol) if power else None,
                )
            )
    groups: dict[tuple[str, LabelKind], LabelGroup] = {}
    for label in found:
        key = (label.net, label.type)
        group = groups.setdefault(key, LabelGroup(net=label.net, type=label.type, at=[]))
        group.at.append((label.x, label.y, label.rotation))
    return ListLabelsOutput(
        revision=sheet.file.revision,
        count=len(found),
        labels=found,
        groups=[groups[k] for k in sorted(groups)] if args.group_by_net else None,
    )


# get_net_connectivity -------------------------------------------------------------------------


class NetConnectivityInput(SheetInput):
    net: str = Field(description="Text of a label or power symbol on this sheet.", min_length=1)


class TPoint(Record):
    x: float
    y: float
    wire_uuid: str = Field(description="The wire whose span is touched.")
    has_junction: bool = Field(description="Without a junction KiCad does not join the wires.")


class NetConnectivityOutput(SheetOutput):
    net: str
    groups: int = Field(description="Separately drawn parts that carry the name.")
    wires: list[WireItem]
    labels: list[LabelItem]
    junctions: list[PointItem]
    t_points: list[TPoint]
    pins: list[PinItem]
    sheet_pins: list[SheetPinItem]


async def get_net_connectivity(
    args: NetConnectivityInput, ctx: ToolContext
) -> NetConnectivityOutput:
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph
    text = args.net
    group = graph.named(text)
    if group is None:  # the full name of a net on this sheet
        text = args.net.removeprefix(sheet.use.sheet_path)
        group = graph.named(text)
    if group is None:
        known = sorted({t for g in graph.groups for t in g.texts})
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"Nothing on {sheet.file.path.name} is called {args.net!r}.",
            what="net",
            candidates=nearest(args.net, known),
        )
    touching = {
        (t.end.at, t.span): t.has_junction
        for t in checks.t_contacts(graph)
        if graph.group_of(t.span) is group or graph.group_of(t.end.wire) is group
    }
    return NetConnectivityOutput(
        revision=sheet.file.revision,
        net=text,
        groups=sum(text in piece.texts for piece in group.pieces),
        wires=[wire_item(w) for w in group.wires],
        labels=label_items(graph, (*group.labels, *group.pins)),
        junctions=[point_item(j) for j in group.junctions],
        t_points=[
            TPoint(**xy(at), wire_uuid=span.uuid, has_junction=joined)
            for (at, span), joined in touching.items()
        ],
        pins=[sheet.pin_item(p) for p in group.component_pins],
        sheet_pins=[sheet_pin_item(p) for p in group.sheet_pins],
    )


# trace_from_point -----------------------------------------------------------------------------

Hit: TypeAlias = Literal[
    "pin",
    "label",
    "sheet_pin",
    "wire_end",
    "junction",
    "wire_interior",
    "bus_entry",
    "no_connect",
    "nothing",
]


class TraceInput(SheetInput):
    x: float | None = Field(None, description="Sheet position in mm. Give x and y, or a pin.")
    y: float | None = None
    reference: str | None = Field(None, description="With pin: start at this pin instead.")
    pin: str | None = None
    unit: int | None = Field(None, description="Which unit, when several have the pin.")
    tolerance: Annotated[float, Field(ge=0, le=1.27)] = Field(
        0.05, description="Search radius in mm. Joining is always exact."
    )
    resolve_hierarchical_net: bool = Field(
        False, description="Also find KiCad's full net name in the whole design."
    )


class Here(Record):
    wires: list[WireItem]
    labels: list[LabelItem]
    pins: list[PinItem]
    junctions: list[PointItem]
    sheet_pins: list[SheetPinItem]
    no_connects: list[PointItem]


class TraceOutput(SheetOutput):
    query_point: Position
    hit: Hit
    here: Here
    net: str | None
    net_source: SourceKind | None
    group: Here
    leaves_sheet: bool = Field(description="More may be connected on other sheets.")
    kicad_net: str | None = Field(None, description="Only with resolve_hierarchical_net.")
    connectivity_source: Connectivity | None = None


async def trace_from_point(args: TraceInput, ctx: ToolContext) -> TraceOutput:
    given = [v is not None for v in (args.x, args.y, args.reference, args.pin)]
    if given not in ([True, True, False, False], [False, False, True, True]):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give either x and y, or reference and pin.",
            reason="one_of",
            field="x",
        )
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph
    radius = to_units(args.tolerance)
    start: Item | None
    if args.reference is not None:
        start = _start_pin(sheet, args.reference, args.pin or "", args.unit)
        point, hit = start.at, "pin"
        found = _hits(sheet, point, radius)
    else:
        point = (to_units(args.x or 0), to_units(args.y or 0))
        found = _hits(sheet, point, radius)
        hit, start = (_ORDER[found[0][0]], found[0][2]) if found else ("nothing", None)
    group = graph.group_of(start) if start else None
    kicad_net = source = None
    if args.resolve_hierarchical_net and start is not None:
        kicad_net, source = await _kicad_net(args.schematic, start, ctx)
    name = group.best_name if group else None
    flags = [
        flag
        for flag in graph.no_connects
        if group and any(graph.group_of(item) is group for item in graph.at(flag.at))
    ]
    return TraceOutput(
        revision=sheet.file.revision,
        query_point=Position(**xy(point)),
        hit=hit,
        here=_here(sheet, [item for _, _, item in found]),
        net=name.text if name else None,
        net_source=source_kind(name.source) if name else None,
        group=_here(
            sheet,
            [
                *group.wires,
                *group.labels,
                *group.pins,
                *group.junctions,
                *group.sheet_pins,
                *flags,
            ]
            if group
            else [],
        ),
        leaves_sheet=bool(group and group.leaves_sheet),
        kicad_net=kicad_net,
        connectivity_source=source,
    )


async def _kicad_net(
    schematic: str, start: Item, ctx: ToolContext
) -> tuple[str | None, Connectivity]:
    path, nets = await load_nets(schematic, "auto", ctx)
    # The files were read again, so find the same item in the new graph.
    graph = nets.trace.graphs[path]
    same = next((i for i in graph.at(points_of(start)[0]) if type(i) is type(start)), None)
    net = nets.of_group(nets.trace.hierarchy.uses(path)[0], graph.group_of(same) if same else None)
    return net.name if net and net.connected else None, nets.source


def _start_pin(sheet: Sheet, reference: str, wanted: str, unit: int | None) -> Pin:
    symbols = sheet.symbols(reference)
    pins = [p for p in sheet.graph.pins if p.symbol in symbols]
    if unit is not None:
        pins = [p for p in pins if p.symbol.unit == unit]
    found = choose_pins(pins, wanted, reference)
    units = sorted({p.symbol.unit for p in found})
    if len({p.symbol.uuid for p in found}) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"Pin {wanted} of {reference} is on the sheet more than once. Give unit, or x and y.",
            what="unit",
            candidates=units,
        )
    return found[0]


_ORDER: tuple[Hit, ...] = (
    "pin",
    "label",
    "sheet_pin",
    "wire_end",
    "junction",
    "wire_interior",
    "bus_entry",
    "no_connect",
)


def _hits(sheet: Sheet, point: Point, radius: int) -> list[tuple[int, float, Item]]:
    """What lies within the radius, the strongest and then the nearest first."""
    graph = sheet.graph
    kinds: list[tuple[Hit, Iterable[Item]]] = [
        ("pin", graph.pins),
        ("label", [label for label in graph.labels if label.type != "directive"]),
        ("sheet_pin", graph.sheet_pins),
        ("wire_end", graph.wires),
        ("junction", graph.junctions),
        ("bus_entry", graph.entries),
        ("no_connect", graph.no_connects),
    ]
    found: list[tuple[int, float, Item]] = []
    for kind, items in kinds:
        for item in items:
            away = min(distance(point, p) for p in points_of(item))
            if away <= radius:
                found.append((_ORDER.index(kind), away, item))
            elif isinstance(item, Wire):
                away = min(_off_segment(point, *s) for s in segments(item))
                if away <= radius:
                    found.append((_ORDER.index("wire_interior"), away, item))
    return sorted(found, key=lambda f: f[:2])


def _off_segment(point: Point, start: Point, end: Point) -> float:
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = dx * dx + dy * dy
    if not length:
        return distance(point, start)
    along = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length
    along = min(1.0, max(0.0, along))
    return distance(point, (start[0] + along * dx, start[1] + along * dy))  # pyright: ignore


def _here(sheet: Sheet, items: Iterable[Item]) -> Here:
    listed = list(items)
    return Here(
        wires=[wire_item(i) for i in listed if isinstance(i, Wire)],
        labels=label_items(sheet.graph, [i for i in listed if isinstance(i, (Label, Pin))]),
        pins=[sheet.pin_item(i) for i in listed if isinstance(i, Pin) and i.is_component],
        junctions=[point_item(i) for i in listed if isinstance(i, Junction)],
        sheet_pins=[sheet_pin_item(i) for i in listed if isinstance(i, SheetPin)],
        no_connects=[point_item(i) for i in listed if isinstance(i, NoConnect)],
    )


# get_connected_items --------------------------------------------------------------------------


class ConnectedItemsInput(SheetInput):
    reference: str


class OtherPin(Record):
    reference: str
    pin: str
    name: str


class OwnPin(Record):
    pin: str
    name: str
    unit: int
    net: str | None
    connected_pins: list[OtherPin]


class NamedPin(Record):
    pin: str
    name: str


class ConnectedComponent(Record):
    reference: str
    value: str
    connected_pins: list[NamedPin]
    via_pins: list[str]


class ConnectedItemsOutput(SheetOutput):
    reference: str
    pins: list[OwnPin]
    connected_components: list[ConnectedComponent]
    connected_wires: int
    wires: list[WireItem]
    labels: list[LabelItem]
    nets: list[str]
    leaves_sheet: bool


async def get_connected_items(args: ConnectedItemsInput, ctx: ToolContext) -> ConnectedItemsOutput:
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph
    symbols = sheet.symbols(args.reference)
    pins: list[OwnPin] = []
    groups: dict[int, Group] = {}
    others: dict[str, ConnectedComponent] = {}
    for pin in graph.pins:
        group = graph.group_of(pin)
        if pin.symbol not in symbols or group is None:
            continue
        groups[id(group)] = group
        connected: list[OtherPin] = []
        for other in group.component_pins:
            if other is pin:
                continue
            reference, number, name = (
                sheet.reference(other.symbol),
                other.pin.number,
                other.pin.name,
            )
            connected.append(OtherPin(reference=reference, pin=number, name=name))
            if other.symbol in symbols:
                continue
            component = others.setdefault(
                reference,
                ConnectedComponent(
                    reference=reference,
                    value=other.symbol.stored_value,
                    connected_pins=[],
                    via_pins=[],
                ),
            )
            entry = NamedPin(pin=number, name=name)
            if entry not in component.connected_pins:
                component.connected_pins.append(entry)
            if pin.pin.number not in component.via_pins:
                component.via_pins.append(pin.pin.number)
        pins.append(
            OwnPin(
                pin=pin.pin.number,
                name=pin.pin.name,
                unit=pin.symbol.unit,
                net=group.name,
                connected_pins=connected,
            )
        )
    reached = list(groups.values())
    wires = [wire_item(w) for g in reached for w in g.wires]
    return ConnectedItemsOutput(
        revision=sheet.file.revision,
        reference=args.reference,
        pins=pins,
        connected_components=list(others.values()),
        connected_wires=len(wires),
        wires=wires,
        labels=[i for g in reached for i in label_items(graph, (*g.labels, *g.pins))],
        nets=sorted({g.name for g in reached if g.name is not None}),
        leaves_sheet=any(g.leaves_sheet for g in reached),
    )


# find_orphan_items ----------------------------------------------------------------------------

OrphanKind: TypeAlias = Literal[
    "dangling_wire_end",
    "floating_label",
    "label_without_pins",
    "unconnected_pin",
    "t_without_junction",
]
ORPHAN_KINDS: list[OrphanKind] = [
    "dangling_wire_end",
    "floating_label",
    "label_without_pins",
    "unconnected_pin",
    "t_without_junction",
]


class OrphansInput(SheetInput):
    kinds: list[OrphanKind] = Field(default=ORPHAN_KINDS, min_length=1)
    near_miss_radius: Annotated[float, Field(ge=0, le=0.635)] = Field(
        0.05, description="Report what a loose end may have been meant to touch, within this (mm)."
    )
    max_items: Annotated[int, Field(ge=1, le=10_000)] = Field(
        500, description="Most items to list. The counts are always complete."
    )


class NearTarget(Record):
    kind: Literal["pin", "label", "wire_end", "sheet_pin"]
    x: float
    y: float
    distance: float
    reference: str | None = None
    pin: str | None = None
    uuid: str
    text: str | None = None


class Orphan(Record):
    kind: OrphanKind
    x: float
    y: float
    wire_uuid: str | None = None
    end: Literal["start", "end"] | None = None
    span_wire_uuid: str | None = None
    uuid: str | None = None
    type: LabelKind | None = None
    text: str | None = None
    reference: str | None = None
    unit: int | None = None
    pin: str | None = None
    pin_name: str | None = None
    pin_type: str | None = None
    power_symbol: bool | None = None
    near_target: NearTarget | None = None


class OrphansOutput(SheetOutput):
    orphan_count: int
    counts: dict[str, int]
    truncated: bool
    orphans: list[Orphan]


def near_target(sheet: Sheet, target: Target) -> NearTarget:
    item = target.item
    found = NearTarget(
        kind="wire_end", **xy(target.at), distance=round(mm(target.distance), 6), uuid=""
    )
    match item:
        case WireEnd():
            found.uuid = item.wire.uuid
        case Pin():
            found.kind, found.uuid = "pin", item.symbol.uuid
            found.reference, found.pin = sheet.reference(item.symbol), item.pin.number
        case Label():
            found.kind, found.uuid, found.text = "label", item.uuid, item.text
        case SheetPin():
            found.kind, found.uuid, found.text = "sheet_pin", item.uuid, item.name
    return found


def _nearest(sheet: Sheet, loose: WireEnd | Pin, radius: float) -> NearTarget | None:
    found = checks.near_targets(sheet.graph, loose, to_units(radius))
    return near_target(sheet, found[0]) if found else None


async def find_orphan_items(args: OrphansInput, ctx: ToolContext) -> OrphansOutput:
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph
    found: list[Orphan] = []
    if "dangling_wire_end" in args.kinds:
        found += [
            Orphan(
                kind="dangling_wire_end",
                **xy(end.at),
                wire_uuid=end.wire.uuid,
                end=end.end,
                near_target=_nearest(sheet, end, args.near_miss_radius),
            )
            for end in checks.dangling_ends(graph)
        ]
    if "floating_label" in args.kinds:
        found += [
            Orphan(
                kind="floating_label",
                **xy(label.at),
                uuid=label.uuid,
                type=label_items(graph, [label])[0].type,
                text=label.text,
            )
            for label in checks.floating_labels(graph)
        ]
    if "label_without_pins" in args.kinds:
        found += [
            Orphan(
                kind="label_without_pins",
                **xy(label.at),
                uuid=label.uuid,
                type="local",
                text=label.text,
            )
            for label in checks.labels_without_pins(graph)
        ]
    if "unconnected_pin" in args.kinds:
        found += [
            Orphan(
                kind="unconnected_pin",
                **xy(pin.at),
                reference=sheet.reference(pin.symbol),
                unit=pin.symbol.unit,
                pin=pin.pin.number,
                pin_name=pin.pin.name,
                pin_type=pin.pin.type,
                power_symbol=pin.symbol.is_power,
                near_target=_nearest(sheet, pin, args.near_miss_radius),
            )
            for pin in checks.unconnected_pins(graph)
        ]
    if "t_without_junction" in args.kinds:
        found += [
            Orphan(
                kind="t_without_junction",
                **xy(t.end.at),
                wire_uuid=t.end.wire.uuid,
                span_wire_uuid=t.span.uuid,
            )
            for t in checks.t_contacts(graph)
            if not t.has_junction
        ]
    return OrphansOutput(
        revision=sheet.file.revision,
        orphan_count=len(found),
        counts={k: sum(o.kind == k for o in found) for k in ORPHAN_KINDS if k in args.kinds},
        truncated=len(found) > args.max_items,
        orphans=found[: args.max_items],
    )


# find_shorted_nets ----------------------------------------------------------------------------


class ShortsInput(ToolInput):
    schematic: SchematicPath
    scope: Scope = Field("file", description="hierarchy checks every sheet of the design.")


class NamingItem(LabelItem):
    sheet_file: str


class ShortItem(Record):
    names: list[str]
    items: list[NamingItem]
    joined_by: Literal["wire", "name", "both"]


class ShortsOutput(ToolOutput):
    short_count: int
    shorts: list[ShortItem]
    scope: Scope
    revision: str | None = None
    revisions: dict[str, str] | None = None


async def find_shorted_nets(args: ShortsInput, ctx: ToolContext) -> ShortsOutput:
    revision = revisions = None
    if args.scope == "file":
        sheet = load_sheet(args.schematic, ctx)
        found = checks.sheet_shorts(sheet.graph, sheet.use)
        revision = sheet.file.revision
    else:
        _, nets = await load_nets(args.schematic, "file_trace", ctx)
        found = checks.design_shorts(nets.trace)
        revisions = nets.trace.hierarchy.revisions
    shorts: list[ShortItem] = []
    for short in found:
        # A sheet that is used twice has each of its labels once.
        items = {
            id(name): NamingItem(**tag_item(name).model_dump(), sheet_file=str(part.sheet.path))
            for part in short.parts
            for name in part.group.names
            if name.text in short.texts
        }
        item = ShortItem(
            names=list(short.texts), items=list(items.values()), joined_by=short.joined_by
        )
        if item not in shorts:
            shorts.append(item)
    return ShortsOutput(
        short_count=len(shorts),
        shorts=shorts,
        scope=args.scope,
        revision=revision,
        revisions=revisions,
    )


# Validators -----------------------------------------------------------------------------------


class FloatingEnd(Record):
    wire_uuid: str
    end: Literal["start", "end"]
    x: float
    y: float
    near_target: NearTarget | None


class ValidateWiresOutput(SheetOutput):
    valid: bool
    floating_count: int
    floating_endpoints: list[FloatingEnd]
    t_without_junction_count: int


async def validate_wire_connections(args: SheetInput, ctx: ToolContext) -> ValidateWiresOutput:
    sheet = load_sheet(args.schematic, ctx)
    ends = [
        FloatingEnd(
            wire_uuid=end.wire.uuid,
            end=end.end,
            **xy(end.at),
            near_target=_nearest(sheet, end, 0.05),
        )
        for end in checks.dangling_ends(sheet.graph)
    ]
    return ValidateWiresOutput(
        revision=sheet.file.revision,
        valid=not ends,
        floating_count=len(ends),
        floating_endpoints=ends,
        t_without_junction_count=sum(not t.has_junction for t in checks.t_contacts(sheet.graph)),
    )


class ValidateComponentsInput(SheetInput):
    references: list[str] | None = Field(None, description="Check only these components.")
    ignore_power_pins: bool = Field(False, description="Skip power_in and power_out pins.")


class UnconnectedPin(PinItem):
    value: str
    unit: int


class ValidateComponentsOutput(SheetOutput):
    valid: bool
    checked_pin_count: int
    unconnected_count: int
    unconnected_pins: list[UnconnectedPin]


async def validate_component_connections(
    args: ValidateComponentsInput, ctx: ToolContext
) -> ValidateComponentsOutput:
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph
    chosen = [s for s in graph.symbols if not s.stored_reference.startswith("#")]
    if args.references is not None:
        known = {sheet.reference(s) for s in chosen}
        if unknown := [r for r in args.references if r not in known]:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"Not on {sheet.file.path.name}: {', '.join(unknown)}.",
                what="reference",
                references=unknown,
            )
        chosen = [s for s in chosen if sheet.reference(s) in args.references]
    if unknown := sorted({sheet.reference(s) for s in missing_definitions(chosen)}):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The file has no definition of {', '.join(unknown)}, so their pins are unknown.",
            reason="symbol_geometry_unresolved",
            references=unknown,
        )
    uuids = {s.uuid for s in chosen}
    pins = [
        p
        for p in graph.pins
        if p.is_component
        and p.symbol.uuid in uuids
        and checks.needs_connection(graph, p)
        and not (args.ignore_power_pins and p.pin.type in ("power_in", "power_out"))
    ]
    loose = [
        UnconnectedPin(
            **sheet.pin_item(p).model_dump(), value=p.symbol.stored_value, unit=p.symbol.unit
        )
        for p in pins
        if not checks.touched(graph, p)
    ]
    return ValidateComponentsOutput(
        revision=sheet.file.revision,
        valid=not loose,
        checked_pin_count=len(pins),
        unconnected_count=len(loose),
        unconnected_pins=loose,
    )
