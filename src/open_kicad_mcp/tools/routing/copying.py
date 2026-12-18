# SPDX-License-Identifier: Apache-2.0
"""Copying the routing of one area to another (A-RTE-11)."""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Box, Facts, Point, facts_of, item_id
from open_kicad_mcp.kicad.board.contact import PlacedPad, pads_of, reference_of, refuse_contact
from open_kicad_mcp.kicad.board.items import kind_of, point_of
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import XY, BoardEditOutput, PositiveMm, xy
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext

from .common import TRACKS, Bounds, PlanInput, Row, bad, carry_out_plan, reason, refuse, within
from .tracks import SAME_MM

OPERATION = "copy_routing_pattern"
#: How much the displacements of the footprints of a group may differ.
SAME_OFFSET_MM = 0.001
_POINTS = ("start", "mid", "end", "position")
References = Annotated[list[str], Field(min_length=1)]


class CopyRoutingPatternInput(PlanInput):
    source_region: Annotated[
        Bounds | None, Field(description="Copy what is in this area. Needs destination.")
    ] = None
    destination: Annotated[
        XY | None, Field(description="Where the corner x1, y1 of source_region goes.")
    ] = None
    source_references: Annotated[
        References | None, Field(description="Or copy the routing between these footprints.")
    ] = None
    target_references: Annotated[
        References | None, Field(description="Their counterparts, in the same order.")
    ] = None
    margin: Annotated[
        float,
        Field(ge=0, allow_inf_nan=False, description="With references: mm around their pads."),
    ] = 0.5
    net_map: Annotated[
        dict[str, str] | None, Field(description="Source net to destination net.")
    ] = None
    include_vias: bool = True
    track_width: Annotated[
        PositiveMm | None, Field(description="mm. Default: as the source tracks.")
    ] = None


class CopyRoutingPatternOutput(BoardEditOutput):
    dry_run: bool
    mode: Literal["region", "groups"]
    offset: Row
    net_map_used: dict[str, str]
    planned: list[Row]
    created: list[Row]
    copied_tracks: int
    copied_vias: int
    partly_inside_not_copied: int
    skipped_duplicates: int
    skipped_net_filter: int
    plan_revision: str


@dataclass
class _Area:
    """Where to copy from, how far, and onto which nets."""

    box: Box
    offset: Point
    nets: dict[str, str]
    #: None copies every net.
    only: set[str] | None = None


@dataclass
class _Copy:
    area: _Area
    nets: dict[str, str] = field(default_factory=dict[str, str])
    made: list[Node] = field(default_factory=list[Node])
    partly: int = 0
    duplicates: int = 0
    other_nets: int = 0


def _check_mode(args: CopyRoutingPatternInput) -> None:
    region = (args.source_region, args.destination)
    groups = (args.source_references, args.target_references)
    given = [any(v is not None for v in pair) for pair in (region, groups)]
    if given[0] == given[1] or None in (region if given[0] else groups):
        raise bad(
            "source_region",
            "one_mode",
            "Give either source_region with destination, or source_references with "
            "target_references.",
        )
    if args.source_references is None or args.target_references is None:
        return
    if len(args.source_references) != len(args.target_references):
        raise bad("target_references", "length_mismatch", "Both lists must be equally long.")
    for name, refs in zip(("source_references", "target_references"), groups, strict=True):
        if len(set(refs or ())) != len(refs or ()):
            raise bad(name, "duplicate_reference", "A reference is given twice.")


def _footprints(board: BoardDoc, references: list[str]) -> list[Node]:
    known: dict[str, list[Node]] = {}
    for node in board.footprints():
        known.setdefault(reference_of(node), []).append(node)
    for ref in references:
        if len(known.get(ref, ())) != 1:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has {'no' if ref not in known else 'more than one'} footprint {ref}.",
                what="footprint",
                name=ref,
            )
    return [known[ref][0] for ref in references]


def _pose(node: Node) -> tuple[Point, float, str]:
    at = node.find("at")
    turn = (at.get_float(2) if at is not None else None) or 0.0
    return point_of(node, "at"), turn % 360, node.value_of("layer") or ""


def _by_groups(board: BoardDoc, args: CopyRoutingPatternInput) -> _Area:
    assert args.source_references is not None
    assert args.target_references is not None
    sources = _footprints(board, args.source_references)
    targets = _footprints(board, args.target_references)
    offsets: list[Point] = []
    wrong: list[Row] = []
    for source, target in zip(sources, targets, strict=True):
        (a, turn, side), (b, target_turn, target_side) = _pose(source), _pose(target)
        offset = (b[0] - a[0], b[1] - a[1])
        offsets.append(offset)
        turned = abs((target_turn - turn + 180) % 360 - 180) > 0.001
        why = (
            "is on the other side than"
            if side != target_side
            else "is rotated against"
            if turned
            else "is displaced differently from"
            if math.dist(offset, offsets[0]) > SAME_OFFSET_MM
            else None
        )
        if why:
            message = f"{reference_of(target)} {why} its source {reference_of(source)}."
            wrong.append(reason("inconsistent_target_offset", message, target))
    refuse(OPERATION, wrong, "The target footprints must be placed exactly like the sources.")

    copper = board.layers.copper
    nets: dict[str, str] = {}
    clashes: list[Row] = []
    pads: list[PlacedPad] = []
    for source, target in zip(sources, targets, strict=True):
        theirs = {p.number: board.net_of(p.node) for p in pads_of(target, copper) if p.number}
        mine = pads_of(source, copper)
        pads += mine
        for pad in mine:
            net, other = board.net_of(pad.node), theirs.get(pad.number)
            if not net or not other or net in (args.net_map or {}):
                continue
            if nets.setdefault(net, other) != other:
                message = f"{net} would become both {nets[net]} and {other}."
                clashes.append(reason("net_map_conflict", message, net=net))
    refuse(OPERATION, clashes, "Say with net_map which net to use.")
    box = Box.union(
        stroke.box for pad in pads for layer in pad.layers for stroke in pad.shape(layer)
    )
    if box is None:
        raise bad("source_references", "no_pads", "The source footprints have no copper pads.")
    only = {net for pad in pads if (net := board.net_of(pad.node))}
    return _Area(box.grown(args.margin), offsets[0], nets, only)


def _area(board: BoardDoc, args: CopyRoutingPatternInput) -> _Area:
    if args.source_region is None or args.destination is None:
        return _by_groups(board, args)
    corner, to = args.source_region, args.destination
    return _Area(corner.box, (to.x - corner.x1, to.y - corner.y1), {})


def _crosses(facts: Facts, box: Box) -> bool:
    """Whether a track that is not wholly inside is partly inside."""
    (ax, ay), (bx, by) = facts["start"], facts["end"]
    if any(name in facts and within(facts[name], box) for name in _POINTS):
        return True
    low, high = 0.0, 1.0  # the part of the line that is left after clipping to the box
    for a, d, least, most in (
        (ax, bx - ax, box.x_min, box.x_max),
        (ay, by - ay, box.y_min, box.y_max),
    ):
        if d == 0:
            if not least <= a <= most:
                return False
            continue
        ends = sorted(((least - a) / d, (most - a) / d))
        low, high = max(low, ends[0]), min(high, ends[1])
    return low <= high


def _same(a: Facts, b: Facts) -> bool:
    """The same copper on the same net, whichever way round a track is drawn."""

    def close(names: tuple[str, ...], others: tuple[str, ...]) -> bool:
        return all(
            math.dist(a[n], b[m]) <= SAME_MM
            for n, m in zip(names, others, strict=True)
            if n in a and m in b
        )

    plain = ("type", "net", "layer", "width", "diameter", "drill", "start_layer", "end_layer")
    if any(a.get(n) != b.get(n) for n in plain):
        return False
    turned = ("end", "mid", "start", "position")
    return close(_POINTS, _POINTS) or close(_POINTS, turned)


def _copy_item(edit: BoardEdit, source: Node, facts: Facts) -> Node:
    """Add a copy of an item with some facts changed and a UUID that a new plan finds again."""
    board = edit.board
    copy = source.copy()
    name = f"{board.revision}/{item_id(source)}/{sorted(facts.items())}"
    copy.set_child("uuid", str(uuid.uuid5(uuid.NAMESPACE_OID, name)))
    board.add(copy)  # a net can only be written on a board
    kind_of(copy).write(copy, facts)
    board.root.remove(copy)
    return edit.add(copy)


def _plan(edit: BoardEdit, args: CopyRoutingPatternInput, ctx: ToolContext) -> _Copy:
    board = edit.board
    area = _area(board, args)
    for source, target in (args.net_map or {}).items():
        name = resolve_net(board, source, ctx.warn, field="net_map")
        area.nets[name] = resolve_net(board, target, ctx.warn, field="net_map")
    result = _Copy(area)
    dx, dy = area.offset
    existing = [n for n in board.items() if n.head in (*TRACKS, "via")]
    old = [facts_of(n) for n in existing]
    for node, facts in zip(existing, old, strict=True):
        via = node.head == "via"
        if via and not args.include_vias:
            continue
        points = {name: facts[name] for name in _POINTS if name in facts}
        if not all(within(p, area.box) for p in points.values()):
            result.partly += not via and _crosses(facts, area.box)
            continue
        net = facts["net"]
        if area.only is not None and net not in area.only:
            result.other_nets += 1
            continue
        target = area.nets.get(net, net)
        change: Facts = {
            **{name: (round(x + dx, 6), round(y + dy, 6)) for name, (x, y) in points.items()},
            "net": target,
            "locked": False,
        }
        if not via and args.track_width is not None:
            change["width"] = args.track_width
        if any(_same({**facts, **change}, other) for other in old):
            result.duplicates += 1
            continue
        if net:
            result.nets[net] = target or ""
        result.made.append(_copy_item(edit, node, change))
    if not result.made and not args.dry_run:
        message = "The source area has no tracks or vias to copy."
        refuse(OPERATION, [reason("nothing_to_copy", message)])
    refuse_contact(board, result.made, OPERATION)
    return result


async def copy_routing_pattern(
    args: CopyRoutingPatternInput, ctx: ToolContext
) -> CopyRoutingPatternOutput:
    _check_mode(args)
    done = await carry_out_plan(ctx, args, lambda edit: _plan(edit, args, ctx), OPERATION)
    result = done.value
    rows = [done.row(node) for node in result.made]
    vias = sum(node.head == "via" for node in result.made)
    return CopyRoutingPatternOutput(
        dry_run=args.dry_run,
        mode="groups" if args.source_region is None else "region",
        offset=xy(result.area.offset),
        net_map_used=result.nets,
        planned=rows if args.dry_run else [],
        created=[] if args.dry_run else rows,
        copied_tracks=len(rows) - vias,
        copied_vias=vias,
        partly_inside_not_copied=result.partly,
        skipped_duplicates=result.duplicates,
        skipped_net_filter=result.other_nets,
        **done.fields,
    )
