# SPDX-License-Identifier: Apache-2.0
"""What the routing tools share: item shapes, selections and running a plan."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Generic, TypeVar

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Box,
    Facts,
    LayerTable,
    Point,
    edit_board,
    facts_of,
    item_id,
    read_board,
)
from open_kicad_mcp.kicad.board.access import open_live_board
from open_kicad_mcp.kicad.board.contact import Stroke, arc_path, arc_sweep, copper_of, gap
from open_kicad_mcp.kicad.board.geometry import arc_center
from open_kicad_mcp.kicad.board.routing import layer_label, update
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, Millimetres, xy
from open_kicad_mcp.kicad.board.zones import refill_live
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

T = TypeVar("T")
Row = dict[str, Any]
Uuids = Annotated[list[str] | str, Field(min_length=1, description="One UUID or a list.")]
Limit = Annotated[int, Field(ge=1, le=100_000)]
Offset = Annotated[int, Field(ge=0)]
TRACKS = ("segment", "arc")


def bad(field: str, reason: str, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


def reason(code: str, message: str, node: Node | None = None, **fields: Any) -> Row:
    """One entry of the ``reasons`` of a ``plan_blocked`` error."""
    about = {} if node is None else {"uuid": item_id(node), "kind": node.head}
    return {"code": code, "message": message, **about, **fields}


def refuse(operation: str, reasons: Sequence[Row], hint: str | None = None) -> None:
    """Raise ``plan_blocked`` when there are reasons."""
    if reasons:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{reasons[0]['message']} Nothing was changed.",
            reason=reasons[0]["code"],
            hint=hint,
            operation=operation,
            reasons=list(reasons),
        )


class Bounds(ToolInput):
    """A rectangle by two opposite corners, in any order."""

    x1: Millimetres
    y1: Millimetres
    x2: Millimetres
    y2: Millimetres

    @property
    def box(self) -> Box:
        return Box(
            min(self.x1, self.x2),
            min(self.y1, self.y2),
            max(self.x1, self.x2),
            max(self.y1, self.y2),
        )


def within(p: Point, box: Box) -> bool:
    return box.x_min <= p[0] <= box.x_max and box.y_min <= p[1] <= box.y_max


def box_shape(box: Box) -> tuple[Stroke]:
    return (Stroke(box.corners(), 0, True),)


# Running a plan ---------------------------------------------------------------------------------


@dataclass
class Done(Generic[T]):
    """The outcome of a plan that was applied or only tried."""

    board: BoardDoc
    value: T
    fields: Row

    def row(self, node: Node) -> Row:
        """The shape of a track or via as the board has it now."""
        return row_of(self.board, self.board.item(item_id(node) or "") or node)


async def carry_out(
    ctx: ToolContext,
    args: BoardEditInput,
    plan: Callable[[BoardEdit], T],
    operation: str,
    *,
    dry_run: bool = False,
) -> Done[T]:
    """Apply ``plan`` to the board, or with ``dry_run`` only to a copy in memory."""
    if not dry_run:
        opened = False

        def safely(edit: BoardEdit) -> T:
            nonlocal opened
            value = plan(edit)
            opened = _open_fills(edit, ctx)
            return value

        result = await edit_board(
            ctx, args.board, safely, operation=operation, expected_revision=args.expected_revision
        )
        fields = result.fields()
        board = (await refill(ctx, args.board, fields) if opened else None) or result.board
        return Done(board, result.value, fields)
    read = await read_board(ctx, args.board)
    revision = read.board.revision
    if args.expected_revision not in (None, revision):
        raise OkmError(
            ErrorKind.CONFLICT,
            "The board changed since it was read.",
            reason="revision_mismatch",
            expected_revision=args.expected_revision,
            current_revision=revision,
        )
    live = read.source == "live"
    version = await read.live.version() if read.live is not None else None
    value = plan(BoardEdit(read.board, live=live, version=version))
    source = "live" if live else "file"
    return Done(read.board, value, {"source": source, "revision": revision, "changed": False})


def _open_fills(edit: BoardEdit, ctx: ToolContext) -> bool:
    """Unfill the zones of other nets around changed vias, if KiCad has to; whether it did.

    KiCad 10 gives a via that lands in the fill of another net that net, and its API cannot set the
    free flag that stops this. Without the fill the via keeps its net, and the next fill avoids it.
    Everywhere else the old fill stays, with a warning, until the zones are refilled.
    """
    board = edit.board
    changed = {id(n): n for n in (*edit.created, *(n for n, _ in edit.updated))}
    wires = [n for n in changed.values() if n.head in (*TRACKS, "via")]
    copper = [c for n in wires for c in copper_of(board, n, board.layers.copper)]
    renets = edit.live and (board.info.major or 0) >= 10
    found = False
    for zone in list(board.root.find_all("zone")) if copper else ():
        facts = facts_of(zone)
        if not facts["filled"] or id(zone) in changed:
            continue
        area = (Stroke(tuple(facts["outline"]), 0, True),)
        kinds = {
            item.kind
            for item in copper
            if facts["net"] not in item.nets
            and any(
                gap(area, item.shapes[layer]) <= 0
                for layer in item.shapes.keys() & set(facts["layers"])
            )
        }
        if "via" in kinds and renets:
            update(edit, zone, {"filled": False})
            found = True
        elif kinds:
            ctx.warn(
                "zone_fill_outdated",
                f"The fill of the {facts['net'] or 'netless'} zone {item_id(zone)} covers the "
                "place of new copper. Run refill_zones before you check or manufacture the board.",
            )
    return found


async def refill(ctx: ToolContext, board: str, fields: Row) -> BoardDoc | None:
    """Let KiCad fill the zones after a live edit. The edit stands, so a failure is a warning."""
    try:
        after = await refill_live(await open_live_board(ctx, board), 120, "refill_zones")
    except OkmError as exc:
        ctx.warn("refill_failed", f"The edit was made, but the zones are not filled: {exc.message}")
        return None
    fields["revision"] = after.revision
    return after


class PlanInput(BoardEditInput):
    """An edit that is first only planned, and applied when the plan is still the same."""

    dry_run: Annotated[bool, Field(description="Only plan.")] = True
    expected_plan_revision: Annotated[
        str | None,
        Field(description="plan_revision of the dry run. Required with dry_run: false."),
    ] = None


async def carry_out_plan(
    ctx: ToolContext, args: PlanInput, plan: Callable[[BoardEdit], T], operation: str
) -> Done[T]:
    """Plan new tracks and vias, or add them if the plan is the one that the caller saw."""
    expected = args.expected_plan_revision
    if not args.dry_run and expected is None:
        raise bad(
            "expected_plan_revision",
            "missing",
            "Plan with dry_run: true first, then apply with the plan_revision of that answer.",
        )
    token = ""

    def checked(edit: BoardEdit) -> T:
        nonlocal token
        revision = edit.board.revision
        value = plan(edit)
        rows = [row_of(edit.board, node) for node in edit.created]
        token = plan_revision(
            operation,
            args.model_dump(
                mode="json", exclude={"dry_run", "expected_plan_revision", "expected_revision"}
            ),
            {"board": revision},
            [{k: v for k, v in row.items() if k != "uuid"} for row in rows],
        )
        if expected not in (None, token):
            raise OkmError(
                ErrorKind.STALE_TARGET,
                "The board or the request changed since the plan was made. Nothing was changed.",
                hint="Plan again with dry_run: true.",
                reason="plan_revision_mismatch",
                expected_plan_revision=expected,
                plan_revision=token,
            )
        return value

    done = await carry_out(ctx, args, checked, operation, dry_run=args.dry_run)
    done.fields["plan_revision"] = token
    return done


# Finding items ----------------------------------------------------------------------------------


def by_uuid(board: BoardDoc, uuids: Uuids) -> list[Node]:
    """The items with these UUIDs. All must exist and none may be named twice."""
    wanted = [uuids] if isinstance(uuids, str) else uuids
    if len(set(wanted)) != len(wanted):
        raise bad("uuids", "duplicate_uuid", "A UUID is given twice.")
    found = {item_id(n): n for n in board.root.nodes()}
    if missing := [u for u in wanted if u not in found]:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no item with the UUID {missing[0]}.",
            what="item",
            name=missing[0],
            missing=missing,
        )
    return [found[u] for u in wanted]


def only(nodes: Iterable[Node], heads: Sequence[str], reason: str, hint: str) -> None:
    """Refuse items of another kind than the tool is for."""
    for node in nodes:
        if node.head not in heads:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{item_id(node)} is a {node.head}. {hint}",
                field="uuid",
                reason=reason,
                value=item_id(node),
            )


def page(rows: Sequence[Row], offset: int, limit: int) -> tuple[list[Row], Row]:
    """One page of rows and the counts that go with it."""
    part = list(rows[offset : offset + limit])
    counts = {
        "count": len(rows),
        "returned": len(part),
        "truncated": offset + len(part) < len(rows),
    }
    return part, counts


# Shapes -----------------------------------------------------------------------------------------


def length_of(facts: Facts) -> float:
    """The true length of a track or arc."""
    start, end = facts["start"], facts["end"]
    center = arc_center(start, facts["mid"], end) if "mid" in facts else None
    if center is None:
        return math.dist(start, end)
    return math.dist(center, start) * abs(arc_sweep(start, facts["mid"], end))


def path(facts: Facts) -> list[Point]:
    """The centre line of a track or arc."""
    if "mid" in facts:
        return arc_path(facts["start"], facts["mid"], facts["end"])
    return [facts["start"], facts["end"]]


def named_layer(layers: LayerTable, field: str, name: str) -> Row:
    label = layer_label(layers, name)
    return {field: name, **({f"{field}_name": label} if label else {})}


def track_row(layers: LayerTable, node: Node) -> Row:
    facts = facts_of(node)
    return {
        "uuid": item_id(node),
        "kind": node.head,
        "net": facts["net"],
        **named_layer(layers, "layer", facts["layer"]),
        "width": facts["width"],
        "start": xy(facts["start"]),
        "end": xy(facts["end"]),
        "mid": xy(facts["mid"]) if "mid" in facts else None,
        "length": round(length_of(facts), 6),
        "locked": facts["locked"],
        "solder_mask_margin": facts["solder_mask_margin"],
    }


def via_row(layers: LayerTable, node: Node) -> Row:
    facts = facts_of(node)
    return {
        "uuid": item_id(node),
        **{k: v for k, v in facts.items() if k not in ("type", "start_layer", "end_layer")},
        "position": xy(facts["position"]),
        **named_layer(layers, "start_layer", facts["start_layer"]),
        **named_layer(layers, "end_layer", facts["end_layer"]),
    }


def row_of(board: BoardDoc, node: Node) -> Row:
    if node.head in ("via", *TRACKS):
        return (via_row if node.head == "via" else track_row)(board.layers, node)
    # Other items by their facts; group members are new UUIDs on every run.
    facts = {k: v for k, v in facts_of(node).items() if k != "members"}
    return {"uuid": item_id(node), **facts}
