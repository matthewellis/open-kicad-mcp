# SPDX-License-Identifier: Apache-2.0
"""apply_template (A-SCH-23)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic import page_setup
from open_kicad_mcp.kicad.schematic.connect import Request
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.embedding import embed
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import references, split_reference
from open_kicad_mcp.kicad.schematic.placement import GRID, NewSymbol, Placer, snap
from open_kicad_mcp.kicad.schematic.symbols import mm, node_point, read_definitions, to_units
from open_kicad_mcp.kicad.schematic.wiring import find_pin
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..common import Outcome, ProjectArg, SheetEditInput, SheetOutput
from ..wiring.connect import connect_all, make_request
from .browse import TemplateId, find
from .library import Component, TemplateData

#: Space between the pins of two parts in the column.
_CLEARANCE = to_units(5.08)


class ApplyTemplateInput(SheetEditInput):
    template_id: TemplateId
    x: Annotated[float, Field(description="mm. The parts go in a column that starts here.")] = 101.6
    y: float = 101.6
    spacing: Annotated[
        float, Field(gt=0, le=1000, description="mm between parts; large parts get more.")
    ] = 15.24
    ref_start: Annotated[
        int | None,
        Field(ge=1, description="First number for every kind of part; else above those in use."),
    ] = None
    net_mappings: Annotated[
        dict[str, str] | None, Field(description="Net of the template to net of the design.")
    ] = None
    connect: Annotated[
        bool, Field(description="Also put the pins on their nets with labels and power symbols.")
    ] = False
    project: ProjectArg = None


class PlacedPart(Record):
    component_id: str
    reference: str
    lib_id: str
    value: str
    uuid: str
    x: float
    y: float
    notes: str


class ConnectionInfo(Record):
    """One line of the wiring checklist."""

    source: str = Field(alias="from")
    net: str
    #: The template's name of the net, if net_mappings changed it.
    mapped_from: str | None = None
    notes: str
    done: bool


class ApplyTemplateOutput(SheetOutput):
    template: str
    placed: list[PlacedPart]
    reference_map: dict[str, str]
    connections: list[ConnectionInfo]
    design_notes: list[str]
    next_steps: list[str]
    outcome: Outcome


async def apply_template(args: ApplyTemplateInput, ctx: ToolContext) -> ApplyTemplateOutput:
    template = find(args.template_id)
    nets = _nets(template, args.net_mappings or {})

    def plan(edit: SheetEdit) -> dict[str, str]:
        made = _place(edit, template.components, args)
        if args.connect:
            connect_all(ctx, edit, _requests(edit, template, nets, made))
        else:
            edit.settle()
        box = page_setup.content_box(edit.root)
        if box is not None and not page_setup.fits(page_setup.read_page(edit.root), box):
            ctx.warn(
                "content_outside_frame",
                "Parts reach past the page. Use set_schematic_page for a larger one.",
            )
        return made

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        project=args.project,
    )
    symbols = {s.value_of("uuid"): s for s in result.root.find_all("symbol")}
    placed = [
        _read(component, result.value[component.id], symbols) for component in template.components
    ]
    names = {part.component_id: part.reference for part in placed}
    connections: list[ConnectionInfo] = []
    for link in template.connections:
        component, _, pin = link.source.partition(".")
        net = nets[link.net]
        connections.append(
            ConnectionInfo.model_validate(
                {
                    "from": f"{names[component]}.{pin}",
                    "net": net,
                    "mapped_from": link.net if net != link.net else None,
                    "notes": link.notes,
                    "done": args.connect,
                }
            )
        )
    return ApplyTemplateOutput(
        template=template.id,
        placed=placed,
        reference_map=names,
        connections=connections,
        design_notes=template.design_notes,
        next_steps=_next_steps(args.connect),
        outcome=Outcome.of(len(placed)),
        **result.fields(),
    )


def _next_steps(connected: bool) -> list[str]:
    move = "Move the parts to where they belong."
    if connected:
        move = "Move the parts, together with their labels, to where they belong."
        wiring = "Join the nets to the rest of the design; net_mappings can rename them."
    else:
        wiring = "Connect the pins as listed in connections, for example with batch_connect_to_net."
    return [
        move,
        wiring,
        "Check the values against your own requirements, then run run_erc.",
    ]


def _requests(
    edit: SheetEdit, template: TemplateData, nets: dict[str, str], made: dict[str, str]
) -> list[Request]:
    """What to connect, for parts that were just placed."""
    graph = edit.graph()
    parts = {
        component: [pin for pin in graph.pins if pin.symbol.uuid == uuid]
        for component, uuid in made.items()
    }
    found: list[Request] = []
    for link in template.connections:
        component, _, name = link.source.partition(".")
        pins = parts[component]
        pin = find_pin(graph, pins[0].symbol.stored_reference, name, pins=pins)
        found.append(
            make_request(
                nets[link.net],
                pin.at,
                pin,
                direction="auto",
                stub_length=0,
                label_type="auto",
                shape=None,
            )
        )
    return found


def _nets(template: TemplateData, mappings: dict[str, str]) -> dict[str, str]:
    if unknown := [net for net in mappings if net not in template.nets]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The template has no net {', '.join(unknown)}.",
            field="net_mappings",
            reason="unknown_net",
            available=template.nets,
        )
    if empty := [net for net, new in mappings.items() if not new.strip()]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{empty[0]} is mapped to an empty name.",
            field="net_mappings",
            reason="bad_name",
        )
    return {net: mappings.get(net, net) for net in template.nets}


def _place(
    edit: SheetEdit, components: Sequence[Component], args: ApplyTemplateInput
) -> dict[str, str]:
    """Add all parts. Returns the UUID of each."""
    placer = Placer(edit)
    numbers = _Counters(edit, placer, args.ref_start)
    for component in components:  # refuse a missing symbol before anything is placed
        embed(edit, component.lib_id)
    definitions = read_definitions(edit.root)
    x, y, spacing = snap(args.x), snap(args.y), max(snap(args.spacing), GRID)
    made: dict[str, str] = {}
    below: int | None = None
    for component in components:
        # Library coordinates have +Y up.
        heights = [-pin.y for pin in definitions[component.lib_id].pins] or [0]
        if below is not None:
            y += spacing
            if (short := below + _CLEARANCE - (y + min(heights))) > 0:
                y += -(-short // GRID) * GRID
        below = y + max(heights)
        symbol = placer.place(
            NewSymbol(
                component.lib_id,
                (x, y),
                reference=numbers.next(component.id),
                value=component.value,
                footprint=component.footprint,
            )
        )
        made[component.id] = symbol.value_of("uuid") or ""
    return made


class _Counters:
    """One counter for each prefix, which skips numbers that are in use."""

    def __init__(self, edit: SheetEdit, placer: Placer, start: int | None) -> None:
        self._placer, self._start = placer, start
        self._highest: dict[str, int] = {}
        for reference in references(edit.hierarchy):
            prefix, digits = split_reference(reference)
            if digits:
                self._highest[prefix] = max(self._highest.get(prefix, 0), int(digits))

    def next(self, component: str) -> str:
        prefix = split_reference(component)[0]
        start = self._start or self._highest.get(prefix, 0) + 1
        return self._placer.numbers.next(prefix, start=start)


def _read(component: Component, uuid: str, symbols: dict[str | None, Node]) -> PlacedPart:
    """A part as it was read back."""
    symbol = symbols[uuid]
    x, y = node_point(symbol.find("at"))
    return PlacedPart(
        component_id=component.id,
        reference=node_property(symbol, "Reference"),
        lib_id=symbol.value_of("lib_id") or "",
        value=node_property(symbol, "Value"),
        uuid=uuid,
        x=mm(x),
        y=mm(y),
        notes=component.notes,
    )
