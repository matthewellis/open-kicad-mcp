# SPDX-License-Identifier: Apache-2.0
"""edit_track_geometry: fillet, chamfer, break and merge tracks in place (A-INV-RTE-02)."""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Facts, facts_of, item_id
from open_kicad_mcp.kicad.board.contact import arc_sweep, refuse_contact
from open_kicad_mcp.kicad.board.geometry import Point, arc_center, same_point
from open_kicad_mcp.kicad.board.routing import create, update
from open_kicad_mcp.kicad.board.schemas import XY, BoardEditInput, BoardEditOutput
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext

from .common import Row, bad, by_uuid, carry_out, only, track_row

#: How far apart two points may be and still count as one, in mm.
_SAME_MM = 1e-6
#: How short what is left of a segment may be.
_MARGIN_MM = 1e-3
_PARALLEL_RAD = 1e-6


class EditTrackGeometryInput(BoardEditInput):
    operation: Literal["fillet", "chamfer", "break", "merge"]
    uuids: Annotated[list[str], Field(min_length=1)]
    corners: Annotated[
        Literal["given_pairs", "all_in_selection"],
        Field(description="Fillet or chamfer the given pairs, or every corner of the segments."),
    ] = "given_pairs"
    radius: Annotated[float | None, Field(gt=0, description="Fillet radius, mm.")] = None
    distance: Annotated[
        float | None, Field(gt=0, description="Chamfer setback along each segment, mm.")
    ] = None
    point: Annotated[XY | None, Field(description="Where to break the track.")] = None


class EditTrackGeometryOutput(BoardEditOutput):
    created: list[Row]
    modified: list[Row]
    deleted: list[Row]
    skipped: list[Row]


def _unit(a: Point, b: Point) -> Point:
    length = math.dist(a, b)
    return ((b[0] - a[0]) / length, (b[1] - a[1]) / length)


def _shared(a: Facts, b: Facts) -> tuple[str, str] | None:
    """The ends of ``a`` and ``b`` that meet, as end names."""
    for x in ("start", "end"):
        for y in ("start", "end"):
            if math.dist(a[x], b[y]) <= _SAME_MM:
                return x, y
    return None


def _other(end: str) -> str:
    return "end" if end == "start" else "start"


def _corner(
    edit: BoardEdit, first: Node, second: Node, args: EditTrackGeometryInput
) -> list[Node] | str:
    """Round or cut one corner; the new item, or why the corner was skipped."""
    a, b = facts_of(first), facts_of(second)
    ends = _shared(a, b) if first.head == second.head == "segment" else None
    if ends is None:
        return "not_adjacent"
    if not math.isclose(a["width"], b["width"], abs_tol=1e-9):
        return "different_width"
    if a["layer"] != b["layer"]:
        return "different_layer"
    p = a[ends[0]]
    u, v = _unit(p, a[_other(ends[0])]), _unit(p, b[_other(ends[1])])
    theta = math.acos(max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1])))
    if not math.radians(1) <= theta <= math.radians(179):
        return "angle_too_small"
    if args.operation == "fillet":
        assert args.radius is not None
        d = args.radius / math.tan(theta / 2)
    else:
        assert args.distance is not None
        d = args.distance
    if any(d > math.dist(p, f[_other(e)]) - _MARGIN_MM for f, e in ((a, ends[0]), (b, ends[1]))):
        return "segment_too_short"
    t1 = (p[0] + d * u[0], p[1] + d * u[1])
    t2 = (p[0] + d * v[0], p[1] + d * v[1])
    update(edit, first, {ends[0]: t1})
    update(edit, second, {ends[1]: t2})
    rest = {"net": a["net"], "layer": a["layer"], "width": a["width"], "locked": False}
    if args.operation == "chamfer":
        return [create(edit, "track", {"start": t1, "end": t2, **rest})]
    assert args.radius is not None
    bisector = _unit((0, 0), (u[0] + v[0], u[1] + v[1]))
    out = args.radius / math.sin(theta / 2) - args.radius
    mid = (p[0] + out * bisector[0], p[1] + out * bisector[1])
    return [create(edit, "arc_track", {"start": t1, "mid": mid, "end": t2, **rest})]


def _pairs(nodes: list[Node], mode: str) -> list[tuple[Node, Node]]:
    if mode == "all_in_selection":
        return [
            (a, b)
            for i, a in enumerate(nodes)
            for b in nodes[i + 1 :]
            if _shared(facts_of(a), facts_of(b)) is not None
        ]
    if len(nodes) % 2:
        raise bad("uuids", "odd_pairs", "Give the segments in pairs that meet at a corner.")
    return [(nodes[i], nodes[i + 1]) for i in range(0, len(nodes), 2)]


def _break(edit: BoardEdit, node: Node, point: Point) -> list[Node]:
    facts = facts_of(node)
    start, end = facts["start"], facts["end"]
    rest = {k: facts[k] for k in ("net", "layer", "width")} | {"locked": False}
    if node.head == "segment":
        dx, dy = end[0] - start[0], end[1] - start[1]
        t = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / (dx * dx + dy * dy)
        at = (start[0] + t * dx, start[1] + t * dy)
        if not 0 <= t <= 1 or math.dist(at, point) > 0.001:
            raise bad("point", "point_off_track", "The point is not on the track.")
        if min(math.dist(at, start), math.dist(at, end)) < _MARGIN_MM:
            raise bad("point", "point_at_end", "The point is at an end of the track.")
        update(edit, node, {"end": at})
        return [create(edit, "track", {"start": at, "end": end, **rest})]
    mid = facts["mid"]
    center = arc_center(start, mid, end)
    assert center is not None
    radius = math.dist(center, start)
    sweep = arc_sweep(start, mid, end)
    first = math.atan2(start[1] - center[1], start[0] - center[0])
    turn = math.atan2(point[1] - center[1], point[0] - center[0]) - first
    turn = (turn + 2 * math.pi) % (2 * math.pi) if sweep > 0 else -((-turn) % (2 * math.pi))
    at = (center[0] + radius * math.cos(first + turn), center[1] + radius * math.sin(first + turn))
    if abs(turn) > abs(sweep) or math.dist(at, point) > 0.001:
        raise bad("point", "point_off_track", "The point is not on the track.")
    if min(math.dist(at, start), math.dist(at, end)) < _MARGIN_MM:
        raise bad("point", "point_at_end", "The point is at an end of the track.")

    def on(angle: float) -> Point:
        return (center[0] + radius * math.cos(angle), center[1] + radius * math.sin(angle))

    update(edit, node, {"mid": on(first + turn / 2), "end": at})
    later = on(first + (turn + sweep) / 2)
    return [create(edit, "arc_track", {"start": at, "mid": later, "end": end, **rest})]


def chain(board: BoardDoc, nodes: Sequence[Node]) -> list[Point] | str:
    """The end points of straight segments that form one collinear chain, in order, or why not.

    Each inner joint must be the meeting of exactly two of them, with nothing else of the board
    there, and all must have one net, width and layer and point the same way.
    """
    facts = [facts_of(n) for n in nodes]
    if any(n.head != "segment" for n in nodes) or len(nodes) < 2:
        return "not_adjacent"
    if len({(f["net"], f["layer"]) for f in facts}) > 1:
        return "different_layer"
    if any(not math.isclose(f["width"], facts[0]["width"], abs_tol=1e-9) for f in facts):
        return "different_width"
    path = [facts[0]["start"], facts[0]["end"]]
    left = facts[1:]
    while left:
        for f in left:
            if same_point(f["start"], path[-1]) or same_point(f["end"], path[-1]):
                far = f["end"] if same_point(f["start"], path[-1]) else f["start"]
                path.append(far)
            elif same_point(f["start"], path[0]) or same_point(f["end"], path[0]):
                far = f["end"] if same_point(f["start"], path[0]) else f["start"]
                path.insert(0, far)
            else:
                continue
            left.remove(f)
            break
        else:
            return "not_adjacent"
    direction = math.atan2(path[-1][1] - path[0][1], path[-1][0] - path[0][0])
    for a, b in itertools.pairwise(path):
        step = math.atan2(b[1] - a[1], b[0] - a[0])
        if abs((step - direction + math.pi) % (2 * math.pi) - math.pi) > _PARALLEL_RAD:
            return "not_collinear"
    ours = {id(n) for n in nodes}
    for joint in path[1:-1]:
        if _others_at(board, joint, ours, facts[0]["layer"]):
            return "not_adjacent"
    return path


def _others_at(board: BoardDoc, point: Point, ours: set[int], layer: str) -> bool:
    """Whether a track end or via of the board other than ``ours`` is at ``point``."""
    for node in board.items():
        if id(node) in ours or node.head not in ("segment", "arc", "via"):
            continue
        facts = facts_of(node)
        if node.head == "via":
            if same_point(facts["position"], point):
                return True
        elif facts["layer"] == layer and any(same_point(facts[e], point) for e in ("start", "end")):
            return True
    return False


def merge(edit: BoardEdit, nodes: Sequence[Node]) -> Node | str:
    path = chain(edit.board, nodes)
    if isinstance(path, str):
        return path
    facts = facts_of(nodes[0])
    rest = {k: facts[k] for k in ("net", "layer", "width")} | {"locked": False}
    edit.delete(list(nodes))
    return create(edit, "track", {"start": path[0], "end": path[-1], **rest})


async def edit_track_geometry(
    args: EditTrackGeometryInput, ctx: ToolContext
) -> EditTrackGeometryOutput:
    needed = {"fillet": "radius", "chamfer": "distance", "break": "point"}
    if (name := needed.get(args.operation)) and getattr(args, name) is None:
        raise bad(name, f"{name}_required", f"{args.operation} needs {name}.")

    def plan(edit: BoardEdit) -> tuple[list[Node], list[Node], list[Row], list[Row]]:
        nodes = by_uuid(edit.board, args.uuids)
        only(nodes, ["segment", "arc"], "not_a_track", "Give tracks or arcs.")
        layers = edit.board.layers
        created: list[Node] = []
        skipped: list[Row] = []
        deleted: list[Row] = []
        if args.operation == "break":
            if len(nodes) != 1:
                raise bad("uuids", "one_track", "Break one track at a time.")
            assert args.point is not None
            created = _break(edit, nodes[0], args.point.point)
        elif args.operation == "merge":
            rows = [track_row(layers, n) for n in nodes]
            result = merge(edit, nodes)
            if isinstance(result, str):
                raise bad("uuids", result, "The tracks are not one straight chain.")
            created, deleted = [result], rows
        else:
            for first, second in _pairs(nodes, args.corners):
                made = _corner(edit, first, second, args)
                if isinstance(made, str):
                    skipped.append({"uuids": [item_id(first), item_id(second)], "reason": made})
                else:
                    created += made
        refuse_contact(edit.board, created, "edit_track_geometry")
        changed = {id(n): n for n, _ in edit.updated if n.parent is not None}
        return created, list(changed.values()), deleted, skipped

    done = await carry_out(ctx, args, plan, "edit_track_geometry")
    created, modified, deleted, skipped = done.value
    return EditTrackGeometryOutput(
        created=[done.row(n) for n in created],
        modified=[done.row(n) for n in modified],
        deleted=deleted,
        skipped=skipped,
        **done.fields,
    )
