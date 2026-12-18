# SPDX-License-Identifier: Apache-2.0
"""Repeating an item at a fixed pitch, and counting its text on."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import require_units, unit_number
from open_kicad_mcp.kicad.schematic.items import (
    LABEL_KINDS,
    anchor_of,
    item_uuid,
    items_of,
    kind_of,
)
from open_kicad_mcp.kicad.schematic.labels import attachment
from open_kicad_mcp.kicad.schematic.placement import GRID
from open_kicad_mcp.kicad.schematic.repeating import SymbolCopier, copy_item, count_on, twin
from open_kicad_mcp.kicad.schematic.sheet_boxes import (
    Box,
    BoxPin,
    add_item,
    boxes,
    check_free,
    pin_side,
)
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, node_point, to_units
from open_kicad_mcp.kicad.schematic.wiring import Settled
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..arguments import Millimetres, Reference
from ..common import XY, SheetEditInput, SheetOutput
from ..readback import WiringChange
from .styles import invalid

_NUMBERED = LABEL_KINDS - {"directive_label"} | {"text", "textbox"}
#: Wires and symbols go on the grid. Labels, flags and texts go exactly where asked.
_ON_GRID = frozenset({"symbol", "wire", "bus", "bus_entry"})
_COPIED = (
    LABEL_KINDS
    | _ON_GRID
    | {"text", "textbox", "junction", "no_connect", "rectangle", "shape", "image"}
)


class RepeatInput(SheetEditInput):
    uuid: Annotated[
        str | None,
        Field(description="A label, text, wire, flag, junction, shape or sheet pin."),
    ] = None
    reference: Annotated[
        Reference | None, Field(description="A symbol; its copies get no number, such as R?.")
    ] = None
    count: Annotated[int, Field(ge=1, le=256, description="How many copies.")] = 1
    dx: Annotated[Millimetres, Field(description="From one copy to the next, in mm.")] = 0
    dy: Millimetres = 2.54
    increment: Annotated[
        int,
        Field(ge=-1_000_000, le=1_000_000, description="Added to the last number in the text."),
    ] = 1
    in_place: Annotated[
        bool, Field(description="Count the item's own text on instead of copying it.")
    ] = False
    allow_net_merge: Annotated[
        bool, Field(description="Allow joining nets with different names.")
    ] = False


class RepeatedItem(Record):
    uuid: str
    kind: str
    text: str | None = None
    x: float
    y: float


class RepeatOutput(SheetOutput):
    created: list[RepeatedItem]
    updated: RepeatedItem | None
    junctions_added: list[XY]
    wires_split: int


@dataclass
class _Done:
    nodes: list[Node] = field(default_factory=list[Node])
    settled: Settled | None = None


async def repeat_schematic_item(args: RepeatInput, ctx: ToolContext) -> RepeatOutput:
    if (args.uuid is None) == (args.reference is None):
        raise invalid("uuid", "Give either uuid or reference.", "exactly_one_of")
    copying = args.model_fields_set & {"count", "dx", "dy"}
    if args.in_place and (copying or args.reference is not None):
        raise invalid("in_place", "in_place goes with uuid and increment.", "conflicting_arguments")
    if not args.in_place and args.dx == args.dy == 0:
        raise invalid("dy", "Copies need a distance from each other.", "out_of_range")

    def plan(edit: SheetEdit) -> _Done:
        done = _Done()
        if args.reference is not None:
            units = sorted(require_units(edit.root, args.reference), key=unit_number)
            copier = SymbolCopier(edit)
            for k in range(1, args.count + 1):
                done.nodes += copier.copy(units, _offset(args, k, on_grid=True))
        else:
            _repeat(edit, args, done, ctx)
        done.settled = edit.settle()
        graph = edit.graph()
        for label in graph.labels:
            new = any(label.node is n for n in done.nodes) and any(v % GRID for v in label.at)
            if new and attachment(graph, label.at)[0] == "none":
                ctx.warn("off_grid", f"{label.text} is off the 1.27 mm grid.")
        return done

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    found = [_describe(n) for n in result.value.nodes]
    wiring = WiringChange.of(result.value.settled)
    return RepeatOutput(
        **result.fields(),
        created=[] if args.in_place else found,
        updated=found[0] if args.in_place else None,
        junctions_added=wiring.junctions_added,
        wires_split=wiring.wires_split,
    )


def _offset(args: RepeatInput, k: int, *, on_grid: bool) -> Point:
    by = (to_units(args.dx * k), to_units(args.dy * k))
    if on_grid:
        by = (round(by[0] / GRID) * GRID, round(by[1] / GRID) * GRID)
        if by == (0, 0):
            raise invalid("dy", "Wires and symbols move in steps of 1.27 mm.", "out_of_range")
    return by


def _repeat(edit: SheetEdit, args: RepeatInput, done: _Done, ctx: ToolContext) -> None:
    uuid = args.uuid or ""
    node = items_of(edit.root).get(uuid)
    if node is None:
        _repeat_sheet_pin(edit, args, done, ctx)
        return
    kind = kind_of(node)
    if kind not in _COPIED or (kind == "symbol" and args.in_place):
        raise invalid("uuid", f"This tool does not repeat a {kind}.", "unsupported_item")
    if args.in_place:
        if kind not in _NUMBERED:
            raise invalid("uuid", f"A {kind} has no text.", "unsupported_item")
        node.set(0, _next_text(node, args.increment, ctx))
        done.nodes.append(node)
        return
    copier = SymbolCopier(edit) if kind == "symbol" else None
    for k in range(1, args.count + 1):
        by = _offset(args, k, on_grid=kind in _ON_GRID)
        if copier is not None:
            done.nodes += copier.copy([node], by)
            continue
        copy = copy_item(edit, node, by)
        if kind in _NUMBERED:
            copy.set(0, _next_text(node, args.increment * k, ctx, warn=k == 1))
        done.nodes.append(copy)


def _repeat_sheet_pin(edit: SheetEdit, args: RepeatInput, done: _Done, ctx: ToolContext) -> None:
    box, node = _find_sheet_pin(edit.root, args.uuid or "")
    names = {p.node.get(0) for p in box.pins}
    for k in range(1, 1 if args.in_place else args.count + 1):
        by = _offset(args, k, on_grid=False)
        text = _next_text(node, args.increment * k, ctx, warn=k == 1)
        x, y = node_point(node.find("at"))
        point = (x + by[0], y + by[1])
        pin_side(box, point, BoxPin(node).side)
        check_free(box, point)
        copy = twin(node, by)
        copy.set(0, _unused(text, names))
        add_item(box, copy)
        done.nodes.append(copy)
    if args.in_place:
        text = _next_text(node, args.increment, ctx)
        if text != node.get(0):
            node.set(0, _unused(text, names))
        done.nodes.append(node)


def _unused(name: str, names: set[str | None]) -> str:
    if name in names:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"The sheet already has a pin {name}.",
            reason="duplicate_name",
            name=name,
        )
    names.add(name)
    return name


def _find_sheet_pin(sheet: Node, uuid: str) -> tuple[Box, Node]:
    for box in boxes(sheet):
        for pin in box.pins:
            if pin.node.value_of("uuid") == uuid:
                return box, pin.node
    raise OkmError(ErrorKind.NOT_FOUND, f"The sheet has no item {uuid}.", what="item", name=uuid)


def _next_text(node: Node, step: int, ctx: ToolContext, *, warn: bool = True) -> str:
    text = node.get(0) or ""
    new = count_on(text, step) if step else text
    if new is None and warn:
        ctx.warn("no_number_to_increment", f"{text} has no number, so it stays as it is.")
    return text if new is None else new


def _describe(node: Node) -> RepeatedItem:
    kind = "sheet_pin" if node.head == "pin" else kind_of(node) or node.head
    x, y = anchor_of(node)
    return RepeatedItem(
        uuid=item_uuid(node),
        kind=kind,
        text=node.get(0) if kind in _NUMBERED or kind == "sheet_pin" else None,
        x=mm(x),
        y=mm(y),
    )
