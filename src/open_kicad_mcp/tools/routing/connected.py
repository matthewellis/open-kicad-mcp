# SPDX-License-Identifier: Apache-2.0
"""get_board_connected_items: the copper joined to one item (A-INV-RTE-03)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import item_id, read_board
from open_kicad_mcp.kicad.board.connectivity import CopperGraph, Island, Part
from open_kicad_mcp.kicad.board.contact import Copper, Stroke, distance_to
from open_kicad_mcp.kicad.board.layers import LAYER_ORDER
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

from .common import Row, bad

Kind = Literal["track", "arc", "via", "pad", "zone"]
#: How near the point of a start given by position copper must be, in mm.
_NEAR_MM = 0.001


class Start(ToolInput):
    """Exactly one of: uuid; reference and pad; x, y and layer."""

    uuid: str | None = None
    reference: str | None = None
    pad: str | None = None
    x: float | None = None
    y: float | None = None
    layer: str | None = None


class GetBoardConnectedItemsInput(BoardReadInput):
    start: Start
    kinds: Annotated[list[Kind] | None, Field(description="Only list these. Default: all.")] = None
    through_zones: Annotated[
        bool, Field(description="Follow joins made by the zones' stored fills.")
    ] = True
    limit: Annotated[int, Field(ge=1)] = 5000


class GetBoardConnectedItemsOutput(BoardReadOutput):
    start: Row
    net: str | None
    items: list[Row]
    count: int
    truncated: bool
    other_nets_touched: Annotated[
        list[Row], Field(description="Copper of another net that is reached: a short.")
    ]
    fills_stale: Annotated[
        bool, Field(description="A zone of these nets has no stored fill, so it was not followed.")
    ]
    method: Literal["okm_graph"]


def _kind(part: Part) -> str:
    if isinstance(part, Island):
        return "zone"
    kinds = {"segment": "track", "arc": "arc", "via": "via", "pad": "pad"}
    return kinds.get(part.node.head, "graphic")


def _node(part: Part) -> Node:
    return part.zone if isinstance(part, Island) else part.node


def _layers(part: Part) -> list[str]:
    if isinstance(part, Island):
        return [part.layer]
    return sorted(part.shapes, key=lambda name: LAYER_ORDER.get(name, len(LAYER_ORDER)))


def _row(node: Node, parts: list[Part]) -> Row:
    """One item, whose copper may be several parts: a pad on each layer, a fill on each layer."""
    first = parts[0]
    layers = list(dict.fromkeys(layer for part in parts for layer in _layers(part)))
    row: Row = {"uuid": item_id(node), "kind": _kind(first), "net": first.net or ""}
    row |= {"layer": layers[0]} if len(layers) == 1 else {"layers": layers}
    if isinstance(first, Copper) and first.pad is not None:
        row |= {"reference": first.pad.reference, "pad": first.pad.number}
    return row


def _starts(graph: CopperGraph, start: Start) -> Sequence[Part]:
    forms = [
        start.uuid is not None,
        start.reference is not None or start.pad is not None,
        start.x is not None or start.y is not None or start.layer is not None,
    ]
    if sum(forms) != 1:
        raise bad("start", "one_start", "Give one of uuid, reference and pad, or x, y and layer.")
    found: Sequence[Part]
    if start.uuid is not None:
        parts: list[Part] = [*graph.map.items, *graph.islands]
        found = [p for p in parts if item_id(_node(p)) == start.uuid]
        what, name = "item", start.uuid
    elif forms[1]:
        if start.reference is None or start.pad is None:
            raise bad("start", "one_start", "Give both reference and pad.")
        wanted = (start.reference, start.pad)
        found = [p for p in graph.map.items if p.pad and (p.pad.reference, p.pad.number) == wanted]
        what, name = "pad", f"{start.reference}.{start.pad}"
    else:
        if start.x is None or start.y is None or start.layer is None:
            raise bad("start", "one_start", "Give x, y and layer together.")
        point, layer = (start.x, start.y), start.layer
        dot = (Stroke((point,), 0.0),)
        found = [
            p
            for p in graph.map.items
            if layer in p.shapes and distance_to(p.shapes[layer], point) <= _NEAR_MM
        ][:1] or [i for i in graph.islands if i.layer == layer and i.touches(dot)][:1]
        what, name = "copper", f"({start.x}, {start.y}) on {layer}"
    if not found:
        raise OkmError(ErrorKind.NOT_FOUND, f"There is no {what} {name}.", what=what, name=name)
    return found


async def get_board_connected_items(
    args: GetBoardConnectedItemsInput, ctx: ToolContext
) -> GetBoardConnectedItemsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    graph = CopperGraph(read.board, args.through_zones)
    starts = _starts(graph, args.start)
    net = starts[0].net
    by_item: dict[int, tuple[Node, list[Part]]] = {}
    for part in graph.walk(starts):
        by_item.setdefault(id(_node(part)), (_node(part), []))[1].append(part)
    found = [_row(node, parts) for node, parts in by_item.values()]
    nets = {r["net"] or None for r in found}
    wanted = set(args.kinds or ("track", "arc", "via", "pad", "zone"))
    listed = [r for r in found if r["kind"] in wanted]
    return GetBoardConnectedItemsOutput(
        start=found[0],
        net=net,
        items=listed[: args.limit],
        count=len(listed),
        truncated=len(listed) > args.limit,
        other_nets_touched=[r for r in found if (r["net"] or None) != net],
        fills_stale=any(read.board.net_of(zone) in nets for zone in graph.unfilled),
        method="okm_graph",
        **read.fields(),
    )
