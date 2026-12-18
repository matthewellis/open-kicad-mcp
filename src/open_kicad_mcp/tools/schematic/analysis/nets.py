# SPDX-License-Identifier: Apache-2.0
"""Design-wide questions about nets. Every tool here answers from ``load_nets``."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.schematic.checks import flagged
from open_kicad_mcp.kicad.schematic.connectivity import NetName, Pin, SheetGraph
from open_kicad_mcp.kicad.schematic.design import full_name
from open_kicad_mcp.kicad.schematic.hierarchy import SheetInstance, node_property
from open_kicad_mcp.kicad.schematic.nets import DesignNets, NetPin, NetView, is_tag
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, mm, stacked_numbers
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import (
    Connectivity,
    InstancePath,
    LabelItem,
    SchematicPath,
    Scope,
    SourceChoice,
    SourceKind,
    choose_pins,
    find_component,
    load_nets,
    load_sheet,
    sheet_files,
    source_kind,
    tag_item,
    xy,
)

NetNameInput = Annotated[
    str,
    Field(
        min_length=1,
        description="KiCad's full net name, such as /SDA or /Power/EN, or the text of a label "
        "or power symbol.",
    ),
]


class NetsOutput(ToolOutput):
    connectivity_source: Connectivity
    revisions: dict[str, str] = Field(description="Every schematic file read and its revision.")


def _inside(pins: Iterable[NetPin], path: Path, scope: Scope) -> list[NetPin]:
    return [p for p in pins if scope == "hierarchy" or (p.sheet and p.sheet.path == path)]


def _place(sheet: SheetInstance | None) -> str | None:
    return sheet.uuid_path if sheet else None


# list_schematic_nets --------------------------------------------------------------------------


class ListNetsInput(ToolInput):
    schematic: SchematicPath
    scope: Scope = Field("file", description="hierarchy lists the names on every sheet.")
    include_pins: bool = Field(False, description="Add the pins of each net, design-wide.")
    connectivity_source: SourceChoice = "auto"


class MemberPin(Record):
    reference: str
    pin: str
    sheet_instance_path: str | None


class NamedNet(Record):
    name: str
    net: str | None = Field(description="KiCad's full name. Only with include_pins.")
    sources: list[SourceKind]
    label_count: int
    pins: list[MemberPin] | None = None
    pin_count: int | None = None


class ListNetsOutput(ToolOutput):
    count: int
    nets: list[NamedNet]
    connectivity_source: Connectivity | None = None
    revision: str | None = None
    revisions: dict[str, str] | None = None


def _sources(names: Iterable[NetName]) -> list[SourceKind]:
    return sorted({source_kind(n.source) for n in names})


async def list_schematic_nets(args: ListNetsInput, ctx: ToolContext) -> ListNetsOutput:
    if args.scope == "file" and not args.include_pins:
        sheet = load_sheet(args.schematic, ctx)
        texts: dict[str, list[NetName]] = {}
        for group in sheet.graph.groups:
            for name in filter(is_tag, group.names):
                texts.setdefault(name.text, []).append(name)
        found = [
            NamedNet(name=text, net=None, sources=_sources(names), label_count=len(names))
            for text, names in sorted(texts.items())
        ]
        return ListNetsOutput(count=len(found), nets=found, revision=sheet.file.revision)

    source = args.connectivity_source if args.include_pins else "file_trace"
    path, nets = await load_nets(args.schematic, source, ctx)
    uses = nets.trace.hierarchy.instances
    if args.scope == "file":
        uses = nets.trace.hierarchy.uses(path)
    wanted = {u.uuid_path for u in uses}
    entries: dict[tuple[str, str], tuple[NetView, dict[int, NetName]]] = {}
    for view in nets.nets:
        for sheet, name in view.tags:
            if sheet.uuid_path in wanted:
                key = (name.text, view.name if args.include_pins else "")
                entry = entries.setdefault(key, (view, {}))
                entry[1][id(name)] = name  # a sheet used twice still has each label once
    listed = [
        NamedNet(
            name=text,
            net=view.name if args.include_pins else None,
            sources=_sources(names.values()),
            label_count=len(names),
            pins=[_member(p) for p in view.pins] if args.include_pins else None,
            pin_count=len(view.pins) if args.include_pins else None,
        )
        for (text, _), (view, names) in sorted(entries.items(), key=lambda e: e[0])
    ]
    return ListNetsOutput(
        count=len(listed),
        nets=listed,
        connectivity_source=nets.source if args.include_pins else None,
        revisions=nets.trace.hierarchy.revisions,
    )


def _member(pin: NetPin) -> MemberPin:
    return MemberPin(reference=pin.reference, pin=pin.number, sheet_instance_path=_place(pin.sheet))


# get_net_connections, get_net_components ------------------------------------------------------


class NetConnectionsInput(ToolInput):
    schematic: SchematicPath
    net: NetNameInput
    scope: Scope = Field("hierarchy", description="file keeps what is on this sheet only.")
    include_labels: bool = True
    connectivity_source: SourceChoice = "auto"


class NetPinItem(Record):
    reference: str
    pin: str
    pin_name: str
    pin_type: str
    unit: int | None
    sheet_file: str | None
    sheet_instance_path: str | None
    x: float | None
    y: float | None


class PlacedLabel(LabelItem):
    sheet_file: str


class NetConnectionsOutput(NetsOutput):
    net: str
    net_names: list[str]
    pin_count: int
    pins: list[NetPinItem]
    label_count: int | None = None
    labels: list[PlacedLabel] | None = None


def _pin_item(pin: NetPin) -> NetPinItem:
    at = pin.pin.at if pin.pin else None
    return NetPinItem(
        reference=pin.reference,
        pin=pin.number,
        pin_name=pin.name,
        pin_type=pin.type,
        unit=pin.unit,
        sheet_file=str(pin.sheet.path) if pin.sheet else None,
        sheet_instance_path=_place(pin.sheet),
        x=mm(at[0]) if at else None,
        y=mm(at[1]) if at else None,
    )


async def get_net_connections(args: NetConnectionsInput, ctx: ToolContext) -> NetConnectionsOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    net = nets.resolve(args.net)
    pins = _inside(net.pins, path, args.scope)
    labels = None
    if args.include_labels:
        # A label on a sheet that is used twice is one label.
        unique = {id(name): (sheet, name) for sheet, name in net.tags}
        labels = [
            PlacedLabel(**tag_item(name).model_dump(), sheet_file=str(sheet.path))
            for sheet, name in unique.values()
            if args.scope == "hierarchy" or sheet.path == path
        ]
    return NetConnectionsOutput(
        net=net.name,
        net_names=net.texts,
        pin_count=len(pins),
        pins=[_pin_item(p) for p in pins],
        label_count=None if labels is None else len(labels),
        labels=labels,
        **sheet_files(nets),
    )


class NetComponentsInput(ToolInput):
    schematic: SchematicPath
    net: NetNameInput
    scope: Scope = Field("hierarchy", description="file keeps what is on this sheet only.")
    connectivity_source: SourceChoice = "auto"


class ComponentPin(Record):
    pin: str
    name: str
    pin_type: str


class NetComponent(Record):
    reference: str
    value: str
    lib_id: str
    sheet_file: str | None
    sheet_instance_path: str | None
    pins: list[ComponentPin]


class NetComponentsOutput(NetsOutput):
    net: str
    net_names: list[str]
    component_count: int
    components: list[NetComponent]


async def get_net_components(args: NetComponentsInput, ctx: ToolContext) -> NetComponentsOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    net = nets.resolve(args.net)
    grouped: dict[str, list[NetPin]] = {}
    for pin in _inside(net.pins, path, args.scope):
        grouped.setdefault(pin.reference, []).append(pin)
    parts = {p.reference: p for p in design_parts(nets)}
    return NetComponentsOutput(
        net=net.name,
        net_names=net.texts,
        component_count=len(grouped),
        components=[
            NetComponent(
                reference=reference,
                value=parts[reference].value if reference in parts else "",
                lib_id=parts[reference].lib_id if reference in parts else "",
                sheet_file=str(pins[0].sheet.path) if pins[0].sheet else None,
                sheet_instance_path=_place(pins[0].sheet),
                pins=[ComponentPin(pin=p.number, name=p.name, pin_type=p.type) for p in pins],
            )
            for reference, pins in grouped.items()
        ],
        **sheet_files(nets),
    )


# get_pin_connections, get_component_nets ------------------------------------------------------


class PinConnectionsInput(ToolInput):
    schematic: Annotated[str, Field(description="The .kicad_sch file that holds the symbol.")]
    reference: str
    pin: Annotated[str, Field(description="Pin number, or a pin name that only one pin has.")]
    sheet_instance_path: InstancePath = None
    include_connected: bool = Field(True, description="List the other pins on the net.")
    connectivity_source: SourceChoice = "auto"


class ConnectedPin(Record):
    reference: str
    pin: str
    pin_name: str
    sheet_instance_path: str | None


class PinConnectionsOutput(NetsOutput):
    reference: str
    pin: str
    pin_name: str
    pin_type: str
    unit: int
    x: float
    y: float
    net: str | None = Field(description="KiCad's full name, or null for a pin on no net.")
    net_names: list[str]
    net_named: bool
    no_connect: bool
    hidden_power: bool
    connected: list[ConnectedPin] | None = None


@dataclass(frozen=True)
class _PinNet:
    number: str
    sheet: SheetInstance
    pin: Pin
    graph: SheetGraph
    net: NetView | None

    @property
    def no_connect(self) -> bool:
        return self.pin.pin.type == "no_connect" or flagged(self.graph, self.pin)

    @property
    def facts(self) -> dict[str, object]:
        net = self.net if self.net and self.net.connected else None
        return {
            "net": net.name if net else None,
            "net_names": net.texts if net else [],
            "net_named": bool(net and net.named),
            "no_connect": self.no_connect,
        }


def _component_pins(
    nets: DesignNets, reference: str, units: Iterable[tuple[SheetInstance, PlacedSymbol]]
) -> list[_PinNet]:
    """Each drawn pin of a component once per number and net, in natural order."""
    found: dict[tuple[str, int], _PinNet] = {}
    for sheet, symbol in units:
        graph = nets.trace.graphs[sheet.path]
        for pin in graph.pins:
            if pin.symbol is not symbol:
                continue
            drawn = nets.of_group(sheet, graph.group_of(pin))
            for number in stacked_numbers(pin.pin.number):
                options = nets.of_pin(reference, number) or nets.of_pin(reference, pin.pin.number)
                net = drawn if drawn in options else next(iter(options), None)
                found.setdefault((number, id(net)), _PinNet(number, sheet, pin, graph, net))
    return sorted(found.values(), key=lambda p: natural_key(p.number))


async def get_pin_connections(args: PinConnectionsInput, ctx: ToolContext) -> PinConnectionsOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    component = find_component(nets, path, args.reference, args.sheet_instance_path)
    pins = _component_pins(nets, args.reference, component.units)
    if not pins and component.first.definition is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The file has no definition of {args.reference}, so its pins are unknown.",
            reason="symbol_geometry_unresolved",
            references=[args.reference],
        )
    chosen = choose_pins([p.pin for p in pins], args.pin, args.reference)
    matches = [p for p in pins if p.pin in chosen and args.pin in (p.number, p.pin.pin.number)]
    matches = matches or [p for p in pins if p.pin in chosen]
    on_nets = {id(p.net): p.net.name for p in matches if p.net and p.net.connected}
    if len(on_nets) > 1:
        ctx.warn(
            "pin_on_several_nets",
            f"Pin {matches[0].number} is drawn more than once, on different nets: "
            + ", ".join(sorted(on_nets.values())),
        )
    pin = next((p for p in matches if id(p.net) in on_nets), matches[0])
    others = None
    if args.include_connected:
        listed = pin.net.pins if pin.net and pin.net.connected else []
        others = [
            ConnectedPin(
                reference=p.reference,
                pin=p.number,
                pin_name=p.name,
                sheet_instance_path=_place(p.sheet),
            )
            for p in listed
            if (p.reference, p.number) != (args.reference, pin.number)
        ]
    placed = pin.pin.pin
    return PinConnectionsOutput.model_validate(
        {
            "reference": args.reference,
            "pin": pin.number,
            "pin_name": placed.name,
            "pin_type": placed.type,
            "unit": pin.pin.symbol.unit,
            **xy(placed.at),
            **pin.facts,
            "hidden_power": placed.hidden and placed.type == "power_in",
            "connected": others,
            **sheet_files(nets),
        }
    )


class ComponentNetsInput(ToolInput):
    schematic: Annotated[str, Field(description="The .kicad_sch file that holds the symbol.")]
    reference: str
    sheet_instance_path: InstancePath = None
    connectivity_source: SourceChoice = "auto"


class ComponentNetPin(Record):
    pin: str
    name: str
    pin_type: str
    unit: int
    placed: bool = Field(description="False for a pin of a unit that is not on any sheet.")
    net: str | None = None
    net_names: list[str] = []
    net_named: bool = False
    no_connect: bool = False
    x: float | None = None
    y: float | None = None


class ComponentNetsOutput(NetsOutput):
    reference: str
    value: str
    lib_id: str
    units: list[int]
    pins: list[ComponentNetPin]


async def get_component_nets(args: ComponentNetsInput, ctx: ToolContext) -> ComponentNetsOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    component = find_component(nets, path, args.reference, args.sheet_instance_path)
    units = [symbol.unit for _, symbol in component.units]
    pins = [
        ComponentNetPin.model_validate(
            {
                "pin": p.number,
                "name": p.pin.pin.name,
                "pin_type": p.pin.pin.type,
                "unit": p.pin.symbol.unit,
                "placed": True,
                **p.facts,
                **xy(p.pin.at),
            }
        )
        for p in _component_pins(nets, args.reference, component.units)
    ]
    missing = {
        number: ComponentNetPin(
            pin=number, name=pin.name, pin_type=pin.type, unit=pin.unit, placed=False
        )
        for pin in (component.first.definition.pins if component.first.definition else ())
        if pin.unit not in (0, *units) and pin.style in (0, component.first.style)
        for number in stacked_numbers(pin.number)
    }
    return ComponentNetsOutput(
        reference=args.reference,
        value=component.first.stored_value,
        lib_id=component.first.lib_id,
        units=units,
        pins=sorted([*pins, *missing.values()], key=lambda p: natural_key(p.pin)),
        **sheet_files(nets),
    )


# find_single_pin_nets -------------------------------------------------------------------------


class SinglePinInput(ToolInput):
    schematic: SchematicPath
    schematic_scope: Scope = Field("file", description="hierarchy reports the whole design.")
    include_unnamed: bool = Field(False, description="Also pins with nothing but a wire stub.")
    connectivity_source: SourceChoice = "auto"


class SinglePin(Record):
    reference: str
    pin: str
    pin_name: str
    pin_type: str
    sheet_instance_path: str | None


class Location(Record):
    sheet_file: str
    x: float
    y: float


class SinglePinNet(Record):
    net: str
    net_names: list[str]
    pin_count: int
    pins: list[SinglePin]
    label_count: int
    label_types: list[SourceKind]
    location: Location | None
    cross_sheet_unverified: bool


class SinglePinOutput(NetsOutput):
    single_pin_net_count: int
    nets: list[SinglePinNet]


def _single(
    name: str,
    pins: list[NetPin],
    tags: list[tuple[SheetInstance, NetName]],
    *,
    count: int,
    unverified: bool,
) -> SinglePinNet:
    places = [(p.sheet, p.pin.at) for p in pins if p.sheet and p.pin]
    places += [(sheet, n.item.at) for sheet, n in tags]
    return SinglePinNet(
        net=name,
        net_names=sorted({n.text for _, n in tags}),
        pin_count=count,
        pins=[
            SinglePin(
                reference=p.reference,
                pin=p.number,
                pin_name=p.name,
                pin_type=p.type,
                sheet_instance_path=_place(p.sheet),
            )
            for p in pins
        ],
        label_count=len({id(n) for _, n in tags}),
        label_types=_sources(n for _, n in tags),
        location=Location(sheet_file=str(places[0][0].path), **xy(places[0][1]))
        if places
        else None,
        cross_sheet_unverified=unverified,
    )


async def find_single_pin_nets(args: SinglePinInput, ctx: ToolContext) -> SinglePinOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    one_sheet = args.schematic_scope == "file"
    if one_sheet and nets.source == "file_trace":
        found = _single_on_sheet(nets, path, include_unnamed=args.include_unnamed)
    else:
        hierarchy = nets.trace.hierarchy
        partial = nets.source == "file_trace" and (
            bool(hierarchy.problems) or nets.trace.untraced_buses
        )
        found: list[SinglePinNet] = []
        for net in nets.nets:
            if len(net.pins) > 1:
                continue
            if not net.named and not (args.include_unnamed and _has_wire(net)):
                continue
            sheets = [p.sheet for p in net.pins] or [sheet for sheet, _ in net.tags]
            if one_sheet and not any(s and s.path == path for s in sheets):
                continue
            unverified = partial and any(p.group.leaves_sheet for p in net.parts)
            found.append(
                _single(net.name, net.pins, net.tags, count=len(net.pins), unverified=unverified)
            )
    return SinglePinOutput(single_pin_net_count=len(found), nets=found, **sheet_files(nets))


def _has_wire(net: NetView) -> bool:
    return any(part.group.wires for part in net.parts)


def _single_on_sheet(nets: DesignNets, path: Path, *, include_unnamed: bool) -> list[SinglePinNet]:
    """Other sheets are not looked at: a pin of a sheet box counts as a pin (A-SCH-56)."""
    sheet = nets.trace.hierarchy.uses(path)[0]
    found: list[SinglePinNet] = []
    for group in nets.trace.graphs[path].groups:
        pins = {
            (nets.trace.reference(sheet, p), number): NetPin(
                nets.trace.reference(sheet, p), number, p.pin.name, p.pin.type, sheet, p
            )
            for p in group.component_pins
            for number in stacked_numbers(p.pin.number)
        }
        count = len(pins) + len(group.sheet_pins)
        if count > 1 or not (group.names or (include_unnamed and count and group.wires)):
            continue
        view = nets.of_group(sheet, group)
        best = group.best_name
        name = full_name(sheet, best) if best else view.name if view else ""
        tags = [(sheet, n) for n in group.names if is_tag(n)]
        found.append(
            _single(name, list(pins.values()), tags, count=count, unverified=group.leaves_sheet)
        )
    return sorted(found, key=lambda n: n.net)


# get_netlist_summary --------------------------------------------------------------------------


class NetlistSummaryInput(ToolInput):
    schematic: SchematicPath
    scope: Scope = Field("hierarchy", description="file keeps what is on this sheet only.")
    include_pin_positions: bool = False
    connectivity_source: SourceChoice = "auto"


class SummaryPin(Record):
    number: str
    name: str
    pin_type: str
    net: str | None
    x: float | None = None
    y: float | None = None


class SummaryComponent(Record):
    reference: str
    value: str
    lib_id: str
    footprint: str
    dnp: bool
    sheet_instance_path: str | None
    pin_count: int
    pins: list[SummaryPin]


class PinOfNet(Record):
    reference: str
    pin: str


class SummaryNet(Record):
    name: str
    named: bool
    pin_count: int
    pins: list[PinOfNet]


class NetlistSummaryOutput(NetsOutput):
    component_count: int
    components: list[SummaryComponent]
    net_count: int
    nets: list[SummaryNet]
    unconnected_pin_count: int


@dataclass(frozen=True)
class _Part:
    reference: str
    value: str
    lib_id: str
    footprint: str
    dnp: bool
    sheet_instance_path: str | None


def design_parts(nets: DesignNets) -> list[_Part]:
    """The components of the design in natural order, from the same source as the nets."""
    hierarchy = nets.trace.hierarchy
    if nets.netlist is not None:
        root = hierarchy.instances[0].uuid_path
        return [
            _Part(c.reference, c.value, c.lib_id, c.footprint, c.dnp, root + c.sheet_uuid_path)
            for c in nets.netlist.components
        ]
    found: dict[str, _Part] = {}
    for sheet in hierarchy.instances:
        for symbol in nets.trace.graphs[sheet.path].symbols:
            reference = symbol.reference(hierarchy.project_name, sheet.uuid_path)
            if symbol.is_power or reference.startswith("#"):
                continue
            part = _Part(
                reference,
                symbol.stored_value,
                symbol.lib_id,
                node_property(symbol.node, "Footprint"),
                symbol.node.value_of("dnp") == "yes",
                sheet.uuid_path,
            )
            found.setdefault(reference, part)
    return sorted(found.values(), key=lambda p: natural_key(p.reference))


async def get_netlist_summary(args: NetlistSummaryInput, ctx: ToolContext) -> NetlistSummaryOutput:
    path, nets = await load_nets(args.schematic, args.connectivity_source, ctx)
    pins_of: dict[str, list[SummaryPin]] = {}
    listed: list[SummaryNet] = []
    unconnected = 0
    for net in nets.nets:
        pins = _inside(net.pins, path, args.scope)
        if net.connected and pins:
            listed.append(
                SummaryNet(
                    name=net.name,
                    named=net.named,
                    pin_count=len(pins),
                    pins=[PinOfNet(reference=p.reference, pin=p.number) for p in pins],
                )
            )
        unconnected += 0 if net.connected else len(pins)
        for p in pins:
            at = p.pin.at if p.pin and args.include_pin_positions else None
            pins_of.setdefault(p.reference, []).append(
                SummaryPin(
                    number=p.number,
                    name=p.name,
                    pin_type=p.type,
                    net=net.name if net.connected else None,
                    x=mm(at[0]) if at else None,
                    y=mm(at[1]) if at else None,
                )
            )
    here = {u.uuid_path for u in nets.trace.hierarchy.uses(path)}
    components = [
        SummaryComponent(
            reference=part.reference,
            value=part.value,
            lib_id=part.lib_id,
            footprint=part.footprint,
            dnp=part.dnp,
            sheet_instance_path=part.sheet_instance_path,
            pin_count=len(pins),
            pins=sorted(pins, key=lambda p: natural_key(p.number)),
        )
        for part in design_parts(nets)
        for pins in [pins_of.get(part.reference, [])]
        if args.scope == "hierarchy" or pins or part.sheet_instance_path in here
    ]
    return NetlistSummaryOutput(
        component_count=len(components),
        components=components,
        net_count=len(listed),
        nets=listed,
        unconnected_pin_count=unconnected,
        **sheet_files(nets),
    )
