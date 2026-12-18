# SPDX-License-Identifier: Apache-2.0
"""Adding, changing, deleting and listing vias."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterator
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Facts,
    Point,
    facts_of,
    is_locked,
    item_id,
    read_board,
)
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import refuse_contact, via_span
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
from open_kicad_mcp.toolsets import Record

from .common import (
    TRACKS,
    Bounds,
    Limit,
    Offset,
    Row,
    Uuids,
    bad,
    by_uuid,
    carry_out,
    only,
    page,
    reason,
    refuse,
    via_row,
    within,
)
from .tracks import SAME_MM, NetName
from .via_options import Rings, ViaOptions, ViaType, option_facts, span

_OPTIONS = {"padstack", "protection", "backdrill", "post_machining", "teardrop"}


def _check_drill(facts: Facts) -> None:
    sizes = facts["padstack"]["diameters"].values() if facts.get("padstack") else ()
    if facts["drill"] >= min([facts["diameter"], *sizes]):
        raise bad("drill", "drill_too_large", "The drill must be smaller than the via's diameter.")


# add_via ----------------------------------------------------------------------------------------


class AddViaInput(ViaOptions, BoardEditInput):
    net: NetName
    position: XY
    diameter: Annotated[
        PositiveMm | None, Field(description="mm. Default: from the net class.")
    ] = None
    drill: Annotated[PositiveMm | None, Field(description="mm. Default: from the net class.")] = (
        None
    )
    via_type: ViaType = "through"
    free: Annotated[
        bool, Field(description="Keep the net even where the via is in another net's zone.")
    ] = True
    locked: bool = False
    unconnected_layer_removal: Annotated[
        Rings, Field(description="Which unconnected copper rings to leave out.")
    ] = "keep_all"


class AddViaOutput(BoardEditOutput):
    via: Row
    size_source: str


async def add_via(args: AddViaInput, ctx: ToolContext) -> AddViaOutput:
    classes = NetClasses.of_board(board_path(ctx, args.board))

    def plan(edit: BoardEdit) -> tuple[Node, str]:
        board = edit.board
        net = resolve_net(board, args.net, ctx.warn)
        prefix = "microvia" if args.via_type == "micro" else "via"
        diameter = pick_size(classes, net, f"{prefix}_diameter", args.diameter)
        drill = pick_size(classes, net, f"{prefix}_drill", args.drill)
        start, end = span(board, args.via_type, args.layer_pair)
        facts: Facts = {
            "position": args.position.point,
            "diameter": diameter.value,
            "drill": drill.value,
            "start_layer": start,
            "end_layer": end,
            "via_type": args.via_type,
            "net": net,
            "free": args.free,
            "locked": args.locked,
            "unconnected_layer_removal": args.unconnected_layer_removal,
        }
        given = {name for name in _OPTIONS if getattr(args, name) is not None}
        facts |= option_facts(board, args, given, facts)
        _check_drill(facts)
        node = create(edit, "via", facts, ctx.warn)
        refuse_contact(board, [node], "add_via")
        return node, size_source([diameter, drill])

    done = await carry_out(ctx, args, plan, "add_via")
    node, source = done.value
    return AddViaOutput(via=done.row(node), size_source=source, **done.fields)


# query_vias and summarize_vias ------------------------------------------------------------------


class _ViaFilter(BoardReadInput):
    net: NetName | None = None
    bbox: Annotated[Bounds | None, Field(description="Vias with their centre inside.")] = None
    drill_min: PositiveMm | None = None
    drill_max: PositiveMm | None = None


class QueryViasInput(_ViaFilter):
    locked: Annotated[bool | None, Field(description="Only locked, or only unlocked vias.")] = None
    limit: Limit = 1000
    offset: Offset = 0


class QueryViasOutput(BoardReadOutput):
    count: int
    returned: int
    truncated: bool
    vias: list[Row]


def _select(board: BoardDoc, args: _ViaFilter, ctx: ToolContext) -> list[Node]:
    low, high = args.drill_min or 0, args.drill_max or math.inf
    if low > high:
        raise bad("drill_min", "empty_range", "drill_min is larger than drill_max.")
    net = None if args.net is None else resolve_net(board, args.net, ctx.warn)

    def wanted(facts: Facts) -> bool:
        return (
            (net is None or facts["net"] == net)
            and low <= facts["drill"] <= high
            and (args.bbox is None or within(facts["position"], args.bbox.box))
        )

    return [n for n in board.items() if n.head == "via" and wanted(facts_of(n))]


async def query_vias(args: QueryViasInput, ctx: ToolContext) -> QueryViasOutput:
    read = await read_board(ctx, args.board, args.board_source)
    rows = [
        via_row(read.board.layers, n)
        for n in _select(read.board, args, ctx)
        if args.locked is None or is_locked(n) == args.locked
    ]
    rows.sort(key=lambda r: (r["net"] or "", r["uuid"]))
    vias, counts = page(rows, args.offset, args.limit)
    return QueryViasOutput(vias=vias, **counts, **read.fields())


class SummarizeViasInput(_ViaFilter):
    start_layer: str | None = None
    end_layer: str | None = None


class DrillCount(Record):
    drill: float
    count: int


class SpanCount(Record):
    start_layer: str
    end_layer: str
    count: int
    through_all_copper: bool


class SummarizeViasOutput(BoardReadOutput):
    via_count: int
    through_all_copper_count: int
    drill_histogram: list[DrillCount]
    layer_spans: list[SpanCount]


async def summarize_vias(args: SummarizeViasInput, ctx: ToolContext) -> SummarizeViasOutput:
    read = await read_board(ctx, args.board, args.board_source)
    ends = {
        name: copper_layer(read.board, raw, field=name)
        for name, raw in (("start_layer", args.start_layer), ("end_layer", args.end_layer))
        if raw is not None
    }
    found = map(facts_of, _select(read.board, args, ctx))
    vias = [f for f in found if all(f[name] == layer for name, layer in ends.items())]
    drills = Counter(round(f["drill"], 4) for f in vias)
    spans = Counter((f["start_layer"], f["end_layer"]) for f in vias)
    outer = ("F.Cu", "B.Cu")
    return SummarizeViasOutput(
        via_count=len(vias),
        through_all_copper_count=spans[outer],
        drill_histogram=[DrillCount(drill=d, count=n) for d, n in sorted(drills.items())],
        layer_spans=[
            SpanCount(start_layer=a, end_layer=b, count=n, through_all_copper=(a, b) == outer)
            for (a, b), n in sorted(spans.items(), key=lambda row: (-row[1], row[0]))
        ],
        **read.fields(),
    )


# modify_vias ------------------------------------------------------------------------------------


class ViaChange(ViaOptions):
    """null clears padstack, protection, backdrill, post_machining or teardrop."""

    uuid: str
    position: XY | None = None
    diameter: PositiveMm | None = None
    drill: PositiveMm | None = None
    via_type: ViaType | None = None
    unconnected_layer_removal: Rings | None = None


class ModifyViasInput(BoardEditInput):
    items: Annotated[list[ViaChange], Field(min_length=1)]
    drag_tracks: Annotated[
        bool, Field(description="Move the straight track ends on the via along with it.")
    ] = True
    dry_run: bool = False


class ModifyViasOutput(BoardEditOutput):
    dry_run: bool
    modified: list[Row]
    notes: list[str]


async def modify_vias(args: ModifyViasInput, ctx: ToolContext) -> ModifyViasOutput:
    def plan(edit: BoardEdit) -> list[tuple[Node, Row]]:
        board = edit.board
        vias = by_uuid(board, [item.uuid for item in args.items])
        only(vias, ["via"], "not_a_via", "Use modify_trace for tracks.")
        blocked = [
            reason("locked_item", "This via is locked.", via) for via in vias if is_locked(via)
        ]
        changes: list[tuple[Node, Facts]] = []
        rows: list[tuple[Node, Row]] = []
        drag = _Drag(board)
        for via, item in zip(vias, args.items, strict=True):
            facts = _change(board, via, item)
            before = facts_of(via)
            if args.drag_tracks and "position" in facts:
                drag.move(via, before["position"], facts["position"])
            if {"start_layer", "end_layer"} & facts.keys():
                after = (facts["start_layer"], facts["end_layer"])
                blocked += _orphans(board, via, after)
            changes.append((via, facts))
            rows.append((via, via_row(board.layers, via)))
        refuse("modify_vias", [*blocked, *drag.blocked, *drag.collapsed()])
        for via, facts in changes:
            update(edit, via, facts, ctx.warn)
        for track, ends in drag.moves.values():
            update(edit, track, ends)
        if edit.updated:
            refuse_contact(board, [n for n, _ in edit.updated], "modify_vias")
        return [(via, {"before": row, "ends": drag.dragged(via)}) for via, row in rows]

    done = await carry_out(ctx, args, plan, "modify_vias", dry_run=args.dry_run)
    modified = [
        {
            "uuid": row["before"]["uuid"],
            "net": row["before"]["net"],
            "before": row["before"],
            "after": done.row(via),
            "dragged_track_ends": row["ends"],
        }
        for via, row in done.value
    ]
    moved = any(row["before"]["position"] != row["after"]["position"] for row in modified)
    left = "Tracks that end on a moved via were left where they are."
    notes = [left] if moved and not args.drag_tracks else []
    return ModifyViasOutput(dry_run=args.dry_run, modified=modified, notes=notes, **done.fields)


def _change(board: BoardDoc, via: Node, item: ViaChange) -> Facts:
    """The facts that one item changes, checked against the via as it will be."""
    now = facts_of(via)
    facts: Facts = {
        name: getattr(item, name)
        for name in ("diameter", "drill", "unconnected_layer_removal")
        if getattr(item, name) is not None
    }
    if item.position is not None:
        facts["position"] = item.position.point
    if item.via_type is not None or item.layer_pair is not None:
        kind = item.via_type or now["via_type"]
        if item.layer_pair is None and kind == now["via_type"]:
            start, end = now["start_layer"], now["end_layer"]
        else:
            start, end = span(board, kind, item.layer_pair)
        facts |= {"via_type": kind, "start_layer": start, "end_layer": end}
    given = item.model_fields_set & _OPTIONS
    if not facts and not given:
        raise bad("items", "nothing_to_change", f"No change is given for via {item.uuid}.")
    stack = now["padstack"]
    if item.diameter is not None and stack and "padstack" not in given:
        if len(set(stack["diameters"].values())) > 1:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"Via {item.uuid} has a different diameter on each layer.",
                hint="Give padstack as well.",
                capability="resize_custom_padstack",
            )
        sizes = dict.fromkeys(stack["diameters"], item.diameter)
        facts["padstack"] = {**stack, "diameters": sizes}
    after = {**now, **facts}
    facts |= option_facts(board, item, given, after)
    if facts.get("teardrop") and now["teardrop"]:
        facts["teardrop"] = now["teardrop"] | facts["teardrop"]
    if after["diameter"] != now["diameter"]:
        facts["diameter"] = after["diameter"]
    _check_drill({**after, **facts})
    return facts


def _ends(board: BoardDoc, via: Node) -> Iterator[tuple[Node, str, float]]:
    """Track and arc ends of the via's net inside its copper, with their distance to the centre."""
    facts, net = facts_of(via), board.net_of(via)
    layers = via_span(via, board.layers.copper)
    for node in board.items():
        if node.head not in TRACKS or board.net_of(node) != net:
            continue
        track = facts_of(node)
        if track["layer"] not in layers:
            continue
        for end in ("start", "end"):
            distance = math.dist(track[end], facts["position"])
            if distance < facts["diameter"] / 2:
                yield node, end, distance


class _Drag:
    """Track ends that follow moved vias (A-RTE-06)."""

    def __init__(self, board: BoardDoc) -> None:
        self.board = board
        self.blocked: list[Row] = []
        #: Each track with its new ends.
        self.moves: dict[int, tuple[Node, Facts]] = {}
        self._dragged: dict[int, list[Row]] = {}

    def move(self, via: Node, old: Point, new: Point) -> None:
        if math.dist(old, new) <= SAME_MM:
            return
        for track, end, distance in _ends(self.board, via):
            refusal = None
            if distance > SAME_MM:
                refusal = (
                    "off_centre_attachment",
                    "A track ends inside the via but not at its centre.",
                )
            elif track.head == "arc":
                refusal = ("arc_attached", "An arc ends on the via.")
            elif is_locked(track):
                refusal = ("locked_item", "A track that ends on the via is locked.")
            if refusal:
                self.blocked.append(reason(*refusal, track))
                continue
            _, ends = self.moves.setdefault(id(track), (track, {}))
            ends[end] = new
            self._dragged.setdefault(id(via), []).append(
                {"track_uuid": item_id(track), "end": end, "from": xy(old), "to": xy(new)}
            )

    def collapsed(self) -> Iterator[Row]:
        for track, ends in self.moves.values():
            after = {**facts_of(track), **ends}
            if math.dist(after["start"], after["end"]) <= SAME_MM:
                yield reason("zero_length_after_drag", "A track would have no length left.", track)

    def dragged(self, via: Node) -> list[Row]:
        return self._dragged.get(id(via), [])


def _orphans(board: BoardDoc, via: Node, after: tuple[str, str]) -> list[Row]:
    copper = board.layers.copper
    first, last = sorted(copper.index(layer) for layer in after)
    return [
        reason(
            "orphaned_track_end",
            f"A track on {layer} ends on the via, which would no longer reach that layer.",
            track,
        )
        for track, _, _ in _ends(board, via)
        if not first <= copper.index(layer := facts_of(track)["layer"]) <= last
    ]


# delete_vias ------------------------------------------------------------------------------------


class DeleteViasInput(BoardEditInput):
    uuids: Uuids
    dry_run: bool = False


class DeleteViasOutput(BoardEditOutput):
    dry_run: bool
    deleted_count: int
    deleted: list[Row]
    would_delete: list[Row]
    left_attached: Annotated[
        list[dict[str, Any]], Field(description="Tracks that end on a deleted via. They stay.")
    ]


async def delete_vias(args: DeleteViasInput, ctx: ToolContext) -> DeleteViasOutput:
    def plan(edit: BoardEdit) -> tuple[list[Row], list[Row]]:
        board = edit.board
        vias = by_uuid(board, args.uuids)
        only(vias, ["via"], "not_a_via", "Use delete_trace for tracks.")
        rows = [via_row(board.layers, v) for v in vias]
        left = [
            {"via_uuid": item_id(via), "track_uuids": list(dict.fromkeys(ends))}
            for via in vias
            if (ends := [item_id(t) for t, _, d in _ends(board, via) if d <= SAME_MM])
        ]
        edit.delete(vias)
        return rows, left

    done = await carry_out(ctx, args, plan, "delete_vias", dry_run=args.dry_run)
    rows, left = done.value
    return DeleteViasOutput(
        dry_run=args.dry_run,
        deleted_count=0 if args.dry_run else len(rows),
        deleted=[] if args.dry_run else rows,
        would_delete=rows if args.dry_run else [],
        left_attached=left,
        **done.fields,
    )
