# SPDX-License-Identifier: Apache-2.0
"""Adding, changing, deleting and listing tracks and arcs."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Facts,
    Point,
    facts_of,
    is_locked,
    read_board,
)
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import distance_to, gap, refuse_contact, track_shape
from open_kicad_mcp.kicad.board.geometry import arc_center, snap_point
from open_kicad_mcp.kicad.board.routing import copper_layer, create, resolve_net, update
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    BoardReadInput,
    BoardReadOutput,
    PositiveMm,
    xy,
)
from open_kicad_mcp.kicad.netclasses import NetClasses, pick_size, size_source
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext

from .common import (
    TRACKS,
    Bounds,
    Limit,
    Offset,
    Row,
    Uuids,
    bad,
    box_shape,
    by_uuid,
    carry_out,
    only,
    page,
    row_of,
    track_row,
    within,
)

SAME_MM = 1e-6
NetName = Annotated[str, Field(description="A net that the board has.")]
CopperLayer = Annotated[str, Field(description="An enabled copper layer, such as F.Cu.")]
Width = Annotated[PositiveMm | None, Field(description="mm. Default: the width of the net class.")]
MaskMargin = Annotated[
    float | None,
    Field(
        ge=0,
        allow_inf_nan=False,
        description="Open the solder mask over the track, this many mm wider on each side. "
        "null: no opening. Outer layers only.",
    ),
]


def check_path(facts: Facts) -> None:
    """Refuse geometry that is no track or arc."""
    points: dict[str, Point] = {
        name: snap_point(facts[name]) for name in ("start", "mid", "end") if name in facts
    }
    if "mid" not in points:
        # KiCad counts in whole nanometres, so 1 nm is a real length; only none is refused.
        if points["start"] == points["end"]:
            raise bad("end", "zero_length", "The start and end are the same point.")
        return
    (ax, ay), (mx, my), (bx, by) = points["start"], points["mid"], points["end"]
    sides = [
        math.hypot(bx - ax, by - ay),
        math.hypot(mx - ax, my - ay),
        math.hypot(mx - bx, my - by),
    ]
    twice_area = abs((bx - ax) * (my - ay) - (by - ay) * (mx - ax))
    if min(sides) <= SAME_MM or twice_area / max(sides) <= SAME_MM:
        raise bad("mid", "degenerate_arc", "The three points are on one line or not distinct.")


def check_mask(layer: str, margin: float | None) -> None:
    if margin is not None and layer not in ("F.Cu", "B.Cu"):
        raise bad(
            "solder_mask_margin",
            "mask_on_inner_layer",
            f"{layer} is an inner layer, which has no solder mask.",
        )


# route_trace and route_arc_trace ----------------------------------------------------------------


class RouteTraceInput(BoardEditInput):
    net: NetName
    layer: CopperLayer
    start: XY
    end: XY
    width: Width = None
    locked: bool = False
    solder_mask_margin: MaskMargin = None


class RouteTraceOutput(BoardEditOutput):
    track: Row
    size_source: str


async def route_trace(args: RouteTraceInput, ctx: ToolContext) -> RouteTraceOutput:
    shape = {"start": args.start.point, "end": args.end.point}
    track, fields = await _route(args, ctx, "track", shape, args.solder_mask_margin)
    return RouteTraceOutput(track=track, **fields)


class RouteArcTraceInput(BoardEditInput):
    net: NetName
    layer: CopperLayer
    start: XY
    mid: Annotated[XY, Field(description="Any point of the arc between start and end.")]
    end: XY
    width: Width = None
    locked: bool = False


class RouteArcTraceOutput(BoardEditOutput):
    track: Annotated[Row, Field(description="With the arc's center and radius.")]
    size_source: str


async def route_arc_trace(args: RouteArcTraceInput, ctx: ToolContext) -> RouteArcTraceOutput:
    points = {"start": args.start.point, "mid": args.mid.point, "end": args.end.point}
    track, fields = await _route(args, ctx, "arc_track", points, None)
    center = arc_center(points["start"], points["mid"], points["end"])
    assert center is not None
    track |= {"center": xy(center), "radius": round(math.dist(center, points["start"]), 6)}
    return RouteArcTraceOutput(track=track, **fields)


async def _route(
    args: RouteTraceInput | RouteArcTraceInput,
    ctx: ToolContext,
    kind: str,
    shape: Facts,
    margin: float | None,
) -> tuple[Row, Row]:
    check_path(shape)
    classes = NetClasses.of_board(board_path(ctx, args.board))

    def plan(edit: BoardEdit) -> tuple[Node, str]:
        net = resolve_net(edit.board, args.net, ctx.warn)
        layer = copper_layer(edit.board, args.layer)
        check_mask(layer, margin)
        width = pick_size(classes, net, "track_width", args.width)
        rest = {"net": net, "layer": layer, "width": width.value, "locked": args.locked}
        if margin is not None:
            rest["solder_mask_margin"] = margin
        node = create(edit, kind, {**shape, **rest}, ctx.warn)
        refuse_contact(edit.board, [node], "route")
        return node, width.source

    done = await carry_out(ctx, args, plan, "route_trace")
    node, source = done.value
    return done.row(node), {"size_source": source, **done.fields}


# route_differential_pair ------------------------------------------------------------------------


class RouteDifferentialPairInput(BoardEditInput):
    positive_net: NetName
    negative_net: NetName
    start: Annotated[XY, Field(description="Start of the centre line.")]
    end: Annotated[XY, Field(description="End of the centre line.")]
    layer: CopperLayer = "F.Cu"
    width: Annotated[
        PositiveMm | None, Field(description="mm. Default: from the positive net's class.")
    ] = None
    gap: Annotated[
        PositiveMm | None,
        Field(description="Edge to edge, mm. Default: from the positive net's class."),
    ] = None


class RouteDifferentialPairOutput(BoardEditOutput):
    positive: Row
    negative: Row
    width: float
    gap: float
    centreline_length: float
    size_source: str


async def route_differential_pair(
    args: RouteDifferentialPairInput, ctx: ToolContext
) -> RouteDifferentialPairOutput:
    start, end = args.start.point, args.end.point
    check_path({"start": start, "end": end})
    length = math.dist(start, end)
    classes = NetClasses.of_board(board_path(ctx, args.board))

    def plan(edit: BoardEdit) -> tuple[list[Node], Row]:
        nets = [
            resolve_net(edit.board, name, ctx.warn, field=field)
            for field, name in (
                ("positive_net", args.positive_net),
                ("negative_net", args.negative_net),
            )
        ]
        if nets[0] == nets[1]:
            raise bad("negative_net", "same_net", "The two nets of a pair must differ.")
        layer = copper_layer(edit.board, args.layer)
        names = [classes.effective_name(net) for net in nets]
        if names[0] != names[1]:
            ctx.warn(
                "netclass_mismatch",
                f"{nets[0]} is in net class {names[0]} and {nets[1]} in {names[1]}.",
            )
        width = pick_size(classes, nets[0], "diff_pair_width", args.width)
        space = pick_size(classes, nets[0], "diff_pair_gap", args.gap)
        offset = (space.value + width.value) / 2
        # To the right of the direction of travel, because y points down.
        ox, oy = -(end[1] - start[1]) / length * offset, (end[0] - start[0]) / length * offset
        tracks = [
            create(
                edit,
                "track",
                {
                    "start": (start[0] + side * ox, start[1] + side * oy),
                    "end": (end[0] + side * ox, end[1] + side * oy),
                    "width": width.value,
                    "layer": layer,
                    "net": net,
                },
            )
            for side, net in zip((1, -1), nets, strict=True)
        ]
        refuse_contact(edit.board, tracks, "route_differential_pair")
        used = {"width": width.value, "gap": space.value}
        return tracks, {**used, "size_source": size_source([width, space])}

    done = await carry_out(ctx, args, plan, "route_differential_pair")
    tracks, used = done.value
    return RouteDifferentialPairOutput(
        positive=done.row(tracks[0]),
        negative=done.row(tracks[1]),
        centreline_length=round(length, 6),
        **used,
        **done.fields,
    )


# modify_trace -----------------------------------------------------------------------------------

_NOT_A_TRACK = "Use modify_vias or delete_vias for vias."


class ModifyTraceInput(BoardEditInput):
    uuid: str
    start: XY | None = None
    end: XY | None = None
    mid: Annotated[XY | None, Field(description="Arcs only.")] = None
    layer: CopperLayer | None = None
    width: PositiveMm | None = None
    net: NetName | None = None
    solder_mask_margin: MaskMargin = None


class ModifyTraceOutput(BoardEditOutput):
    before: Row
    after: Row
    changed_fields: list[str]


async def modify_trace(args: ModifyTraceInput, ctx: ToolContext) -> ModifyTraceOutput:
    wanted: Facts = {}
    for name in ("start", "end", "mid", "layer", "width", "net"):
        value = getattr(args, name)
        if value is not None:
            wanted[name] = value.point if isinstance(value, XY) else value
    if "solder_mask_margin" in args.model_fields_set:
        wanted["solder_mask_margin"] = args.solder_mask_margin
    if not wanted:
        raise bad("width", "nothing_to_change", "Give at least one property to change.")

    def plan(edit: BoardEdit) -> tuple[Node, Row, Facts]:
        board = edit.board
        (node,) = by_uuid(board, args.uuid)
        only([node], TRACKS, "not_a_track", _NOT_A_TRACK)
        if "mid" in wanted and node.head != "arc":
            raise bad("mid", "not_an_arc", "Only an arc has a middle point.")
        facts = dict(wanted)
        if "layer" in facts:
            facts["layer"] = copper_layer(board, facts["layer"])
        if "net" in facts:
            facts["net"] = resolve_net(board, facts["net"], ctx.warn)
        before, row = facts_of(node), track_row(board.layers, node)
        after = {**before, **facts}
        check_path(after)
        check_mask(after["layer"], after["solder_mask_margin"])
        update(edit, node, facts, ctx.warn)
        if edit.updated:
            refuse_contact(board, [node], "modify_trace")
        return node, row, before

    done = await carry_out(ctx, args, plan, "modify_trace")
    node, row, before = done.value
    now = facts_of(done.board.item(args.uuid) or node)
    return ModifyTraceOutput(
        before=row,
        after=done.row(node),
        changed_fields=[name for name in wanted if now[name] != before[name]],
        **done.fields,
    )


# delete_trace -----------------------------------------------------------------------------------


class DeleteTraceInput(BoardEditInput):
    uuids: Uuids | None = None
    position: Annotated[XY | None, Field(description="Delete the track nearest this point.")] = None
    pick_radius: Annotated[
        PositiveMm, Field(description="With position: the furthest the copper may be, mm.")
    ] = 1.0
    net: Annotated[
        str | None, Field(description='Delete every track of this net; "*" for all nets.')
    ] = None
    layer: Annotated[CopperLayer | None, Field(description="With net: only this layer.")] = None
    include_vias: Annotated[bool, Field(description="With net: also its vias.")] = False
    include_locked: Annotated[bool, Field(description="With net: also locked items.")] = False
    confirm: Annotated[bool, Field(description="Required to delete by net.")] = False
    dry_run: bool = False


class DeleteTraceOutput(BoardEditOutput):
    dry_run: bool
    deleted_count: int
    deleted: list[Row]
    would_delete: list[Row]
    skipped_locked: list[Row]


async def delete_trace(args: DeleteTraceInput, ctx: ToolContext) -> DeleteTraceOutput:
    if sum(s is not None for s in (args.uuids, args.position, args.net)) != 1:
        raise bad("uuids", "one_selector", "Give exactly one of uuids, position and net.")
    if args.net is not None and not (args.confirm or args.dry_run):
        raise bad("confirm", "confirm_required", "Deleting by net needs confirm: true.")
    if args.net is None and (args.layer or args.include_vias or args.include_locked):
        raise bad("net", "needs_net", "layer, include_vias and include_locked go with net.")

    def plan(edit: BoardEdit) -> tuple[list[Row], list[Row]]:
        board = edit.board
        kept: list[Node] = []
        if args.uuids is not None:
            found = by_uuid(board, args.uuids)
            only(found, TRACKS, "not_a_track", _NOT_A_TRACK)
        elif args.position is not None:
            found = [_nearest(board, args.position.point, args.pick_radius)]
        else:
            found = _of_net(board, args)
            if not args.include_locked:
                kept = [n for n in found if is_locked(n)]
                found = [n for n in found if not is_locked(n)]
        rows = _rows(board, found), _rows(board, kept)
        if args.include_locked:
            for node in filter(is_locked, found):
                board.root.remove(node)
                edit.deleted.append(node)
            found = [n for n in found if not is_locked(n)]
        edit.delete(found)
        return rows

    done = await carry_out(ctx, args, plan, "delete_trace", dry_run=args.dry_run)
    rows, skipped = done.value
    return DeleteTraceOutput(
        dry_run=args.dry_run,
        deleted_count=0 if args.dry_run else len(rows),
        deleted=[] if args.dry_run else rows,
        would_delete=rows if args.dry_run else [],
        skipped_locked=skipped,
        **done.fields,
    )


def _rows(board: BoardDoc, nodes: list[Node]) -> list[Row]:
    return [row_of(board, n) for n in nodes]


def _of_net(board: BoardDoc, args: DeleteTraceInput) -> list[Node]:
    assert args.net is not None
    net = None if args.net == "*" else resolve_net(board, args.net)
    layer = None if args.layer is None else copper_layer(board, args.layer)
    heads = (*TRACKS, "via") if args.include_vias else TRACKS
    return [
        n
        for n in board.items()
        if n.head in heads
        and (net is None or board.net_of(n) == net)
        and (layer is None or n.head == "via" or facts_of(n)["layer"] == layer)
    ]


def _nearest(board: BoardDoc, at: Point, radius: float) -> Node:
    tracks = [n for n in board.items() if n.head in TRACKS]
    # Below 0 inside the copper, so the middle of one track beats the edge of another.
    found = sorted(((distance_to(track_shape(n), at), i) for i, n in enumerate(tracks)))
    if not found or found[0][0] > radius:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No track is within {radius:g} mm of ({at[0]:g}, {at[1]:g}).",
            what="track",
            name=f"{at[0]:g},{at[1]:g}",
            field="position",
        )
    near = [tracks[i] for distance, i in found if distance - found[0][0] <= SAME_MM]
    if len(near) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            "Several tracks are equally near this point.",
            hint="Use uuids.",
            candidates=_rows(board, near),
        )
    return near[0]


# query_traces -----------------------------------------------------------------------------------


class QueryTracesInput(BoardReadInput):
    net: NetName | None = None
    layer: CopperLayer | None = None
    bbox: Bounds | None = None
    bbox_match: Annotated[
        Literal["any_endpoint", "intersects"],
        Field(description="intersects also finds tracks that only cross the box."),
    ] = "any_endpoint"
    kind: Literal["segment", "arc", "all"] = "all"
    limit: Limit = 1000
    offset: Offset = 0


class QueryTracesOutput(BoardReadOutput):
    count: int
    returned: int
    truncated: bool
    tracks: list[Row]


async def query_traces(args: QueryTracesInput, ctx: ToolContext) -> QueryTracesOutput:
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    net = None if args.net is None else resolve_net(board, args.net, ctx.warn)
    layer = None if args.layer is None else copper_layer(board, args.layer)
    heads = TRACKS if args.kind == "all" else (args.kind,)

    def wanted(node: Node) -> bool:
        facts = facts_of(node)
        if (net is not None and facts["net"] != net) or (
            layer is not None and facts["layer"] != layer
        ):
            return False
        if args.bbox is None:
            return True
        box = args.bbox.box
        if any(within(facts[end], box) for end in ("start", "end")):
            return True
        return args.bbox_match == "intersects" and gap(track_shape(node), box_shape(box)) <= 0

    rows = [track_row(board.layers, n) for n in board.items() if n.head in heads and wanted(n)]
    rows.sort(key=lambda r: (r["net"] or "", r["layer"], r["uuid"]))
    tracks, counts = page(rows, args.offset, args.limit)
    return QueryTracesOutput(tracks=tracks, **counts, **read.fields())
