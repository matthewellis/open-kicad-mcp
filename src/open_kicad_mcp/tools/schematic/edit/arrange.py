# SPDX-License-Identifier: Apache-2.0
"""Aligning and distributing items (A-INV-SCH-07)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.arranging import (
    AlignMode,
    Movable,
    Spread,
    arrange,
    exact,
    on_grid,
    shift_items,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import require_units, unit_number
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.items import (
    anchor_of,
    find_item,
    item_box,
    item_uuid,
    kind_of,
    symbols_by_uuid,
)
from open_kicad_mcp.kicad.schematic.moving import Moved
from open_kicad_mcp.kicad.schematic.symbols import Point, read_symbols
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext

from ..common import XY, SheetEditInput, SheetOutput
from ..readback import FromTo, WiringChange
from .move import LeftBehind
from .styles import invalid

#: What this tool moves besides symbols. Wires follow what they are attached to.
MOVABLE = frozenset(
    {"label", "global_label", "hierarchical_label", "directive_label", "text", "textbox"}
    | {"sheet", "image", "shape", "rectangle", "junction", "no_connect", "symbol"}
)
#: Origins of these stay on the connection grid.
_GRIDDED = frozenset({"symbol", "sheet", "label", "global_label", "hierarchical_label"})


class AlignInput(SheetEditInput):
    references: Annotated[
        list[str] | None,
        Field(min_length=1, description="Components, with all units, or one unit as U1:2."),
    ] = None
    uuids: Annotated[
        list[str] | None,
        Field(min_length=1, description="Labels, texts, sheets, images, shapes and symbols."),
    ] = None
    mode: Annotated[
        AlignMode, Field(description="Edge or centre line to line up; none only distributes.")
    ]
    distribute: Annotated[
        Spread, Field(description="Along the other axis; the first and last items stay.")
    ] = "none"
    anchor: Annotated[
        Literal["first", "extreme"],
        Field(description="Line up on the first item, or on the outermost edge."),
    ] = "extreme"
    snap: Annotated[bool, Field(description="Keep origins on the 1.27 mm grid.")] = True
    wire_mode: Annotated[
        Literal["drag", "detach"],
        Field(description="drag: wiring follows. detach: it stays where it is."),
    ] = "drag"
    dry_run: bool = False


class ItemMove(FromTo):
    id: str
    from_: XY = Field(alias="from")
    to: XY


class AlignOutput(SheetOutput):
    moves: list[ItemMove]
    detached: list[LeftBehind]
    junctions_added: list[XY]
    junctions_removed: list[XY]


async def align_schematic_items(args: AlignInput, ctx: ToolContext) -> AlignOutput:
    if args.mode == "none" and args.distribute == "none":
        raise invalid("distribute", "mode none needs distribute.", "nothing_to_do")

    def plan(edit: SheetEdit) -> tuple[list[tuple[str, str, Point]], Moved]:
        items = selection(edit.root, args.references or [], args.uuids or [])
        if len(items) < 2:
            raise invalid("uuids", "Align needs at least two items.", "too_few_items")
        steps = arrange(items, args.mode, args.distribute, first=args.anchor == "first")
        offsets: dict[str, Point] = {}
        for item in items:
            dx, dy = steps[item.id]
            rounding = on_grid if args.snap and item.kind in _GRIDDED else exact
            offsets[item_uuid(item.node)] = (rounding(dx), rounding(dy))
        before = [(i.id, item_uuid(i.node), anchor_of(i.node)) for i in items]
        return before, shift_items(edit, offsets, drag=args.wire_mode == "drag")

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    before, moved = result.value
    wiring = WiringChange.of(moved.settled)
    moves: list[ItemMove] = []
    for name, uuid, old in before:
        new = anchor_of(find_item(result.root, uuid))
        if new != old:
            moves.append(ItemMove(id=name, **{"from": XY.of(old), "to": XY.of(new)}))
    return AlignOutput(
        **result.fields(),
        moves=moves,
        detached=[LeftBehind(item=i, uuid=u, at=XY.of(p)) for i, u, p in moved.detached],
        junctions_added=wiring.junctions_added,
        junctions_removed=wiring.junctions_removed,
    )


def selection(sheet: Node, references: list[str], uuids: list[str]) -> list[Movable]:
    """Items in the order given: each placed unit of a component is one."""
    symbols = symbols_by_uuid(read_symbols(sheet))
    nodes: list[tuple[str, Node]] = []
    for text in dict.fromkeys(references):
        reference, _, unit = text.partition(":")
        if unit and not unit.isdigit():
            raise invalid("references", f"{text} is not R1 or U1:2.", "bad_reference")
        units = sorted(
            require_units(sheet, reference, int(unit) if unit else None), key=unit_number
        )
        several = len(units) > 1 or bool(unit)
        nodes += [(f"{reference}:{unit_number(u)}" if several else reference, u) for u in units]
    for uuid in dict.fromkeys(uuids):
        node = find_item(sheet, uuid)
        if kind_of(node) not in MOVABLE:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{uuid} is a {node.head}, which moves with what it is attached to.",
                field="uuids",
                reason="not_movable",
            )
        name = node_property(node, "Reference") if node.head == "symbol" else uuid
        nodes.append((name, node))
    seen: set[str] = set()
    found: list[Movable] = []
    for name, node in nodes:
        uuid = item_uuid(node)
        if uuid not in seen:
            seen.add(uuid)
            found.append(Movable(name, node, kind_of(node) or "", item_box(sheet, node, symbols)))
    return found
