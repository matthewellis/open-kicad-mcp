# SPDX-License-Identifier: Apache-2.0
"""The nets of a board and their copper."""

from __future__ import annotations

from collections import Counter, defaultdict
from fnmatch import fnmatchcase
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.kicad.board import Box, facts_of, read_board
from open_kicad_mcp.kicad.board.contact import track_shape, via_shape
from open_kicad_mcp.kicad.board.layers import LAYER_ORDER
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import TRACKS, length_of
from .tracks import NetName

_COPPER = (*TRACKS, "via", "zone")


class NetStats(Record):
    track_count: int = 0
    track_length: Annotated[float, Field(description="mm, arcs at their true length.")] = 0
    via_count: int = 0
    zone_count: int = 0


class NetRow(Record):
    name: str
    netcode: Annotated[
        int | None, Field(description="Null on KiCad 10 boards, which do not number nets.")
    ]
    netclass: str | None
    stats: NetStats | None


class ListNetsInput(BoardReadInput):
    include_stats: Annotated[bool, Field(description="Count the copper of each net.")] = False
    include_netclass: bool = True
    pattern: Annotated[
        str | None, Field(description="Only names that match, with * and ? as wildcards.")
    ] = None


class ListNetsOutput(BoardReadOutput):
    count: int
    nets: list[NetRow]


def _stats(nodes: list[Node]) -> NetStats:
    tracks = [n for n in nodes if n.head in TRACKS]
    return NetStats(
        track_count=len(tracks),
        track_length=round(sum(length_of(facts_of(n)) for n in tracks), 6),
        via_count=sum(n.head == "via" for n in nodes),
        zone_count=sum(n.head == "zone" for n in nodes),
    )


async def list_nets(args: ListNetsInput, ctx: ToolContext) -> ListNetsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    codes = {name: code for code, name in board.net_table.items()}
    classes = NetClasses.of_board(read.path) if args.include_netclass else None
    copper: dict[str | None, list[Node]] = defaultdict(list)
    for node in board.items() if args.include_stats else ():
        if node.head in _COPPER:
            copper[board.net_of(node)].append(node)
    pattern = args.pattern.replace("[", "[[]") if args.pattern else "*"
    nets = [
        NetRow(
            name=name,
            netcode=codes.get(name),
            netclass=classes.effective_name(name) if classes else None,
            stats=_stats(copper[name]) if args.include_stats else None,
        )
        for name in sorted(board.net_names())
        if fnmatchcase(name, pattern)
    ]
    fields: dict[str, Any] = read.fields()
    if classes is not None:
        fields["sources"] = {**fields["sources"], "netclass": "project_file"}
    return ListNetsOutput(count=len(nets), nets=nets, **fields)


class SummarizeNetCopperInput(BoardReadInput):
    net: NetName


class SummarizeNetCopperOutput(BoardReadOutput):
    net: str
    track_count: Annotated[int, Field(description="Segments and arcs.")]
    arc_count: int
    track_length: float
    via_count: int
    zone_count: int
    layers: list[str]
    bbox: dict[str, float] | None
    shape: Annotated[str, Field(description="empty, vias_only, tracks_only, zones_only or mixed.")]
    summary: str


async def summarize_net_copper(
    args: SummarizeNetCopperInput, ctx: ToolContext
) -> SummarizeNetCopperOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    net = resolve_net(board, args.net, ctx.warn)
    nodes = [n for n in board.items() if n.head in _COPPER and board.net_of(n) == net]
    stats = _stats(nodes)
    layers: set[str] = set()
    boxes: list[Box | None] = []
    for node in nodes:
        facts = facts_of(node)
        if node.head == "zone":
            layers.update(facts["layers"])
            boxes.append(Box.around(facts["outline"]))
        elif node.head == "via":
            layers |= {facts["start_layer"], facts["end_layer"]}
            boxes += [s.box for s in via_shape(node, facts["start_layer"])]
        else:
            layers.add(facts["layer"])
            boxes += [s.box for s in track_shape(node)]
    counts = Counter({"track": stats.track_count, "via": stats.via_count, "zone": stats.zone_count})
    present = [kind for kind, n in counts.items() if n]
    said = ", ".join(f"{counts[kind]} {kind}{'s' * (counts[kind] != 1)}" for kind in present)
    box = Box.union(boxes)
    return SummarizeNetCopperOutput(
        net=net,
        arc_count=sum(n.head == "arc" for n in nodes),
        layers=sorted(layers, key=lambda n: LAYER_ORDER[n]),
        bbox=corners_of(box),
        shape="empty" if not present else "mixed" if len(present) > 1 else f"{present[0]}s_only",
        summary=f"{net}: {said or 'no copper besides pads'}.",
        **stats.model_dump(),
        **read.fields(),
    )


def corners_of(box: Box | None) -> dict[str, float] | None:
    if box is None:
        return None
    sides = {"x1": box.x_min, "y1": box.y_min, "x2": box.x_max, "y2": box.y_max}
    return {name: round(value, 6) for name, value in sides.items()}
