# SPDX-License-Identifier: Apache-2.0
"""Connecting two pads (A-RTE-04)."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Point, is_locked
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import (
    CopperMap,
    PlacedPad,
    copper_of,
    gap,
    pads_of,
    reference_of,
    refuse_contact,
)
from open_kicad_mcp.kicad.board.items import item_id
from open_kicad_mcp.kicad.board.routing import copper_layer, create, resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput, PositiveMm, xy
from open_kicad_mcp.kicad.netclasses import NetClasses, pick_size, size_source
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

from .common import Row, bad, carry_out, reason, refuse
from .tracks import SAME_MM, CopperLayer, NetName, Width

PathStyle = Literal["l_horizontal_first", "l_vertical_first", "direct"]
OUTER = ("F.Cu", "B.Cu")
#: Ends this close on one axis are joined by a single segment.
_STRAIGHT_MM = 0.01


class PadName(ToolInput):
    reference: str
    pin: Annotated[str, Field(description="Pad number.")]


class ViaSize(ToolInput):
    diameter: PositiveMm | None = None
    drill: PositiveMm | None = None


class RoutePadToPadInput(BoardEditInput):
    model_config = ConfigDict(extra="forbid", strict=True, validate_by_name=False)

    start: Annotated[PadName, Field(alias="from")]
    end: Annotated[PadName, Field(alias="to")]
    net: Annotated[NetName | None, Field(description="Default: the net of the pads.")] = None
    layer: Annotated[
        CopperLayer | None, Field(description="Default: the outer layer that both pads are on.")
    ] = None
    width: Width = None
    path_style: PathStyle = "l_horizontal_first"
    via: Annotated[
        ViaSize | None, Field(description="Used only when the pads are on opposite sides.")
    ] = None


class RoutePadToPadOutput(BoardEditOutput):
    model_config = ConfigDict(serialize_by_alias=True)

    net: str
    tracks: list[Row]
    via: Row | None
    via_added: bool
    start: Annotated[Row, Field(alias="from")]
    end: Annotated[Row, Field(alias="to")]
    size_source: str


def find_footprint(board: BoardDoc, reference: str) -> Node:
    found = [n for n in board.footprints() if reference_of(n) == reference]
    if not found:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no footprint {reference}.",
            what="footprint",
            name=reference,
        )
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"Several footprints are called {reference}.",
            candidates=[{"uuid": item_id(n), "reference": reference} for n in found],
        )
    return found[0]


def _pads(board: BoardDoc, name: PadName) -> list[PlacedPad]:
    pads = pads_of(find_footprint(board, name.reference), board.layers.copper)
    found = [p for p in pads if p.number == name.pin]
    if not found:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{name.reference} has no pad {name.pin}.",
            what="pad",
            name=f"{name.reference}.{name.pin}",
            candidates=sorted({p.number for p in pads if p.number})[:20],
        )
    # Paste-only and mask-only pads share the number of the pad they belong to.
    return [p for p in found if p.layers] or found


def _between(a: PlacedPad, b: PlacedPad) -> float:
    one, two = (
        tuple(stroke for layer in pad.layers for stroke in pad.shape(layer)) for pad in (a, b)
    )
    return gap(one, two)


def _pair(board: BoardDoc, args: RoutePadToPadInput, ctx: ToolContext) -> list[PlacedPad]:
    """The two pads; of several pads with one number, those that are nearest."""
    many = [_pads(board, args.start), _pads(board, args.end)]
    pairs = sorted(
        ((_between(a, b), i, j) for i, a in enumerate(many[0]) for j, b in enumerate(many[1])),
    )
    if len(pairs) > 1:
        if pairs[1][0] - pairs[0][0] <= SAME_MM:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                "Several pads have this number and are equally near the other pad.",
                candidates=[
                    {"reference": p.reference, "pin": p.number, **xy(p.position)}
                    for pads in many
                    if len(pads) > 1
                    for p in pads
                ],
            )
        ctx.warn("several_pads", "Several pads have this number; the nearest one was used.")
    _, i, j = pairs[0]
    return [many[0][i], many[1][j]]


def _net(board: BoardDoc, pads: list[PlacedPad], given: str | None, ctx: ToolContext) -> str:
    nets = [board.net_of(p.node) for p in pads]
    net = given and resolve_net(board, given, ctx.warn)
    net = net or next((n for n in nets if n), None)
    if net is None:
        raise bad("net", "net_required", "Neither pad has a net, so give one.")
    refuse(
        "route_pad_to_pad",
        [
            reason(
                "pad_net_mismatch",
                f"Pad {p.number} of {p.reference} is on net {n}, not {net}.",
                reference=p.reference,
                pad=p.number,
                net=n,
            )
            for p, n in zip(pads, nets, strict=True)
            if n and n != net
        ],
    )
    if None in nets:
        ctx.warn("pad_without_net", "One of the pads has no net on the board.")
    return net


def _layers(board: BoardDoc, pads: list[PlacedPad], raw: str | None) -> tuple[str, str]:
    """The layer at each pad. They differ when a via is needed."""
    sides = [[layer for layer in OUTER if layer in p.layers] for p in pads]
    given = None if raw is None else copper_layer(board, raw)
    shared = [layer for layer in sides[0] if layer in sides[1]]
    if not shared and all(sides):
        return sides[0][0], sides[1][0]
    layer = given or (shared[0] if shared else "F.Cu")
    refuse(
        "route_pad_to_pad",
        [
            reason(
                "pad_no_copper_on_layer",
                f"Pad {p.number} of {p.reference} has no copper on {layer}.",
                reference=p.reference,
                pad=p.number,
                layer=layer,
            )
            for p in pads
            if layer not in p.layers
        ],
    )
    return layer, layer


def leg(start: Point, end: Point, style: PathStyle) -> list[tuple[Point, Point]]:
    """The segments from start to end."""
    if math.dist(start, end) <= SAME_MM:
        return []
    if style == "direct" or min(abs(start[0] - end[0]), abs(start[1] - end[1])) <= _STRAIGHT_MM:
        return [(start, end)]
    corner = (end[0], start[1]) if style == "l_horizontal_first" else (start[0], end[1])
    return [(start, corner), (corner, end)]


def _refuse_locked_under(board: BoardDoc, via: Node) -> None:
    """A via joins what it lands on, so it must not land on a locked track or via."""
    everything = CopperMap(board)
    (new,) = copper_of(board, via, everything.copper)
    found = [
        item.node
        for item in everything.near(new.box)
        if item.node is not via
        and item.kind in ("track", "arc", "via")
        and is_locked(item.node)
        and any(gap(new.shapes[n], s, 1) <= SAME_MM for n, s in item.shapes.items())
    ]
    refuse(
        "route_pad_to_pad",
        [reason("locked_item", f"The via would land on a locked {n.head}.", n) for n in found],
    )


async def route_pad_to_pad(args: RoutePadToPadInput, ctx: ToolContext) -> RoutePadToPadOutput:
    classes = NetClasses.of_board(board_path(ctx, args.board))

    def plan(edit: BoardEdit) -> tuple[list[Node], Node | None, Row]:
        board = edit.board
        pads = _pair(board, args, ctx)
        a, b = (p.position for p in pads)
        if math.dist(a, b) <= SAME_MM:
            raise bad("to", "pads_coincide", "The two pads are at the same place.")
        net = _net(board, pads, args.net, ctx)
        layers = _layers(board, pads, args.layer)
        width = pick_size(classes, net, "track_width", args.width)
        sizes, via = [width], None
        legs = [(layers[0], a, b)]
        if layers[0] != layers[1]:
            given = args.via or ViaSize()
            diameter = pick_size(classes, net, "via_diameter", given.diameter)
            drill = pick_size(classes, net, "via_drill", given.drill)
            if drill.value >= diameter.value:
                raise bad("via", "drill_too_large", "The drill must be smaller than the via.")
            sizes += [diameter, drill]
            middle = (a[0], (a[1] + b[1]) / 2)
            legs = [(layers[0], a, middle), (layers[1], middle, b)]
            facts = {
                "position": middle,
                "diameter": diameter.value,
                "drill": drill.value,
                "start_layer": "F.Cu",
                "end_layer": "B.Cu",
                "via_type": "through",
                "net": net,
            }
            via = create(edit, "via", facts, ctx.warn)
        tracks = [
            create(
                edit,
                "track",
                {"start": p, "end": q, "width": width.value, "layer": layer, "net": net},
            )
            for layer, start, end in legs
            for p, q in leg(start, end, args.path_style)
        ]
        new = [*tracks, via] if via else tracks
        refuse_contact(board, new, "route_pad_to_pad", [p.node for p in pads])
        if via:
            _refuse_locked_under(board, via)
        ends = [
            {
                "reference": p.reference,
                "pin": p.number,
                **xy(p.position),
                "side": "back" if p.back else "front",
            }
            for p in pads
        ]
        used = {"net": net, "size_source": size_source(sizes), "from": ends[0], "to": ends[1]}
        return tracks, via, used

    done = await carry_out(ctx, args, plan, "route_pad_to_pad")
    tracks, via, used = done.value
    return RoutePadToPadOutput(
        tracks=[done.row(t) for t in tracks],
        via=done.row(via) if via else None,
        via_added=via is not None,
        **used,
        **done.fields,
    )
