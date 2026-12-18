# SPDX-License-Identifier: Apache-2.0
"""add_copper_thieving: balancing copper in the empty parts of copper layers (A-INV-RTE-06)."""

from __future__ import annotations

import math
from collections.abc import Iterator
from typing import Annotated, Any, Literal

import pyclipper
from pydantic import Field

from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Box, Point, facts_of, item_id
from open_kicad_mcp.kicad.board.access import edit_board
from open_kicad_mcp.kicad.board.connectivity import Island, islands
from open_kicad_mcp.kicad.board.contact import CopperMap, Shape, Stroke, gap, inside, pads_of
from open_kicad_mcp.kicad.board.geometry import polygon_area, to_nm
from open_kicad_mcp.kicad.board.groups import new_group
from open_kicad_mcp.kicad.board.routing import copper_layer
from open_kicad_mcp.kicad.board.schemas import XY, BoardEditOutput
from open_kicad_mcp.kicad.board.zones import board_loops
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import PlanInput, Row, bad, carry_out_plan, reason, refuse
from .zones import all_zones

_LIB: Any = pyclipper  # it has no type information
#: The most lattice points looked at, whatever max_elements says.
_MAX_POINTS = 2_000_000
_CIRCLE_SIDES = 32


class AddCopperThievingInput(PlanInput):
    layers: Annotated[list[str], Field(min_length=1, description="Copper layers.")]
    region: Annotated[
        list[XY] | None,
        Field(min_length=3, description="A polygon that limits the pattern. Default: the board."),
    ] = None
    pattern: Literal["dots", "squares", "crosshatch"] = "dots"
    element_size: Annotated[
        float,
        Field(gt=0, description="Dot diameter, square side or crosshatch line width, mm."),
    ] = 1.0
    pitch: Annotated[float, Field(gt=0, description="Centre to centre, mm.")] = 2.0
    stagger: Annotated[bool, Field(description="Shift every other row by half a pitch.")] = True
    clearance: Annotated[float, Field(ge=0, description="To any other copper, mm.")] = 1.0
    edge_clearance: Annotated[float, Field(ge=0, description="To the board edge, mm.")] = 1.0
    respect_rule_areas: Annotated[
        bool, Field(description="Keep out of rule areas that forbid zones, tracks or pads.")
    ] = True
    group_name: str = "thieving"
    max_elements: Annotated[int, Field(gt=0)] = 20000


class ThievingLayer(Record):
    layer: str
    element_count: int
    copper_area_added: Annotated[float, Field(description="mm²")]
    area_fraction_before: float
    area_fraction_after: float


class AddCopperThievingOutput(BoardEditOutput):
    dry_run: bool
    plan: list[ThievingLayer]
    plan_revision: str
    group_uuid: str | None = None


# Areas ------------------------------------------------------------------------------------------


def _circle(c: Point, r: float) -> list[Point]:
    return [
        (c[0] + r * math.cos(2 * math.pi * i / _CIRCLE_SIDES),
         c[1] + r * math.sin(2 * math.pi * i / _CIRCLE_SIDES))
        for i in range(_CIRCLE_SIDES)
    ]  # fmt: skip


def _paths(shape: Shape) -> list[list[tuple[int, int]]]:
    """The outlines of a shape as clipper paths."""
    found: list[list[tuple[int, int]]] = []
    for stroke in shape:
        ints = [(to_nm(x), to_nm(y)) for x, y in stroke.points]
        if len(stroke.points) == 1 or len(set(ints)) == 1:
            if stroke.radius > 0:
                found.append(
                    [(to_nm(x), to_nm(y)) for x, y in _circle(stroke.points[0], stroke.radius)]
                )
            continue
        if stroke.radius <= 0:
            if stroke.filled:
                found.append(ints)
            continue
        offset = _LIB.PyclipperOffset()
        kind = _LIB.ET_CLOSEDPOLYGON if stroke.filled else _LIB.ET_OPENROUND
        offset.AddPath(ints, _LIB.JT_ROUND, kind)
        grown = offset.Execute(to_nm(stroke.radius))
        if stroke.filled:
            found += [ints, *grown]
        else:
            found += grown
    return found


def _island_paths(island: Island) -> list[list[tuple[int, int]]]:
    clipper = _LIB.Pyclipper()
    clipper.AddPath([(to_nm(x), to_nm(y)) for x, y in island.outer], _LIB.PT_SUBJECT, True)
    for hole in island.holes:
        if len(hole) >= 3:
            clipper.AddPath([(to_nm(x), to_nm(y)) for x, y in hole], _LIB.PT_CLIP, True)
    return clipper.Execute(_LIB.CT_DIFFERENCE, _LIB.PFT_NONZERO, _LIB.PFT_NONZERO)


def _area(paths: list[list[tuple[int, int]]], within: list[list[tuple[int, int]]]) -> float:
    """The area of the union of ``paths`` inside ``within``, mm²."""
    if not paths:
        return 0.0
    union = _LIB.Pyclipper()
    union.AddPaths(paths, _LIB.PT_SUBJECT, True)
    merged = union.Execute(_LIB.CT_UNION, _LIB.PFT_NONZERO, _LIB.PFT_NONZERO)
    if not merged:
        return 0.0
    clip = _LIB.Pyclipper()
    clip.AddPaths(merged, _LIB.PT_SUBJECT, True)
    clip.AddPaths(within, _LIB.PT_CLIP, True)
    tree = clip.Execute(_LIB.CT_INTERSECTION, _LIB.PFT_NONZERO, _LIB.PFT_EVENODD)
    return sum(_LIB.Area(p) for p in tree) / 1e12


# Placing ----------------------------------------------------------------------------------------


class _Layer:
    """What a thieving element on one layer must keep clear of."""

    def __init__(
        self,
        board: BoardDoc,
        layer: str,
        args: AddCopperThievingInput,
        copper: CopperMap,
        fills: list[Island],
    ) -> None:
        self.layer, self.args = layer, args
        self.copper = copper
        self.fills = [i for i in fills if i.layer == layer]
        self.areas: list[Shape] = []
        if args.respect_rule_areas:
            for zone, _ in all_zones(board):
                f = facts_of(zone)
                rules = f.get("keepouts")
                if (
                    rules
                    and layer in f["layers"]
                    and any(rules.get(k) for k in ("copper_fill", "tracks", "pads"))
                ):
                    self.areas.append((Stroke(tuple(f["outline"]), 0, True),))
        self.holes: list[Shape] = []
        for footprint in board.footprints():
            for pad in pads_of(footprint, board.layers.copper):
                drill = pad.node.find("drill")
                if drill is not None:
                    sizes = [float(a.value) for a in drill.atoms() if a.value != "oval"]
                    self.holes.append((Stroke((pad.position,), max(sizes, default=0) / 2),))

    def clear(self, shape: Shape, box: Box) -> bool:
        reach = self.args.clearance
        for item in self.copper.near(box.grown(reach)):
            other = item.shapes.get(self.layer)
            if other is not None and gap(shape, other, reach + 1) < reach:
                return False
        if any(gap(shape, hole, reach + 1) < reach for hole in self.holes):
            return False
        if any(gap(shape, area, 1) <= 0 for area in self.areas):
            return False
        return all(self._off_fill(shape, island) for island in self.fills)

    def _off_fill(self, shape: Shape, island: Island) -> bool:
        reach = self.args.clearance
        if gap(shape, island.area, reach + 1) >= reach:
            return True
        # Wholly inside a hole of the fill, and far enough from its edge.
        first = shape[0].points[0]
        for hole in island.holes:
            if inside(first, hole):
                edges = (Stroke((*hole, hole[0]), 0.0),)
                return gap(shape, edges, reach + 1) >= reach
        return False


def _lattice(box: Box, args: AddCopperThievingInput) -> Iterator[tuple[int, int, Point]]:
    p = args.pitch
    x0, y0 = math.floor(box.x_min / p) * p, math.floor(box.y_min / p) * p
    columns = math.ceil((box.x_max - x0) / p) + 1
    rows = math.ceil((box.y_max - y0) / p) + 1
    if columns * rows > _MAX_POINTS:
        message = f"A pitch of {p:g} mm gives more than {_MAX_POINTS} places to check."
        refuse("add_copper_thieving", [reason("too_many_elements", message)])
    for k in range(rows):
        shift = p / 2 if args.stagger and k % 2 and args.pattern != "crosshatch" else 0.0
        for j in range(columns):
            yield j, k, (round(x0 + j * p + shift, 6), round(y0 + k * p, 6))


def _elements(args: AddCopperThievingInput, at: Point) -> Iterator[tuple[str, Row, Shape]]:
    """The items of one lattice point, as kind, facts and shape."""
    s, (x, y) = args.element_size, at
    if args.pattern == "dots":
        facts = {"center": at, "radius": s / 2, "width": 0.0}
        yield "circle", facts, (Stroke((at,), s / 2),)
    elif args.pattern == "squares":
        corners = ((x - s / 2, y - s / 2), (x + s / 2, y - s / 2), (x + s / 2, y + s / 2))
        corners = (*corners, (x - s / 2, y + s / 2))
        facts = {"start": corners[0], "end": corners[2], "width": 0.0}
        yield "rect", facts, (Stroke(corners, 0, True),)
    else:
        for end in ((x + args.pitch, y), (x, y + args.pitch)):
            yield "line", {"start": at, "end": end, "width": s}, (Stroke((at, end), s / 2),)


async def add_copper_thieving(
    args: AddCopperThievingInput, ctx: ToolContext
) -> AddCopperThievingOutput:
    if args.pitch <= args.element_size:
        raise bad("pitch", "pitch_not_above_size", "The pitch must be larger than element_size.")
    group: list[str | None] = [None]

    def plan(edit: BoardEdit) -> list[ThievingLayer]:
        board = edit.board
        layers = list(dict.fromkeys(copper_layer(board, n, field="layers") for n in args.layers))
        outer, cutouts = board_loops(board)
        region = [p.point for p in args.region] if args.region else None
        limit = region or outer
        edges = tuple(
            Stroke((*ring, ring[0]), 0.0)
            for ring in (outer, *cutouts, *([region] if region else []))
        )
        box = Box.around(limit)
        assert box is not None
        board_paths = [[(to_nm(x), to_nm(y)) for x, y in outer]]
        board_paths += [[(to_nm(x), to_nm(y)) for x, y in c] for c in cutouts]
        outline_area = abs(polygon_area(outer)) - sum(abs(polygon_area(c)) for c in cutouts)
        copper = CopperMap(board)
        fills, _ = islands(board)
        made: list[tuple[str, str, Row, Shape]] = []
        for layer in layers:
            keep = _Layer(board, layer, args, copper, fills)
            for _, _, at in _lattice(box, args):
                if not inside(at, limit) or any(inside(at, c) for c in cutouts):
                    continue
                for kind, facts, shape in _elements(args, at):
                    if not inside(shape[0].points[-1], limit):
                        continue
                    if gap(shape, edges, args.edge_clearance + 1) < args.edge_clearance:
                        continue
                    if keep.clear(shape, Box.union(s.box for s in shape) or box):
                        made.append((layer, kind, facts, shape))
                if len(made) > args.max_elements:
                    message = (
                        f"The pattern has more than {args.max_elements} elements. Raise the "
                        "pitch, limit the region or raise max_elements."
                    )
                    refuse("add_copper_thieving", [reason("too_many_elements", message)])
        rows: list[ThievingLayer] = []
        for layer in layers:
            before = [
                path
                for item in copper.items
                if layer in item.shapes
                for path in _paths(item.shapes[layer])
            ]
            before += [p for i in fills if i.layer == layer for p in _island_paths(i)]
            new = [p for lay, _, _, shape in made if lay == layer for p in _paths(shape)]
            area_before = _area(before, board_paths) if before else 0.0
            area_after = _area(before + new, board_paths) if new else area_before
            rows.append(
                ThievingLayer(
                    layer=layer,
                    element_count=sum(1 for lay, *_ in made if lay == layer),
                    copper_area_added=round(area_after - area_before, 4),
                    area_fraction_before=round(area_before / outline_area, 4),
                    area_fraction_after=round(area_after / outline_area, 4),
                )
            )
        common = {"net": None, "locked": False}
        nodes = [
            edit.create(kind, {**facts, **common, "layer": layer, **_filled(kind)})
            for layer, kind, facts, _ in made
        ]
        members[:] = [item_id(n) or "" for n in nodes]
        # KiCad cannot group items that it creates in the same request: live, the group follows.
        if nodes and not edit.live:
            group[0] = item_id(edit.add(new_group(args.group_name, members)))
        return rows

    members: list[str] = []
    done = await carry_out_plan(ctx, args, plan, "add_copper_thieving")
    if not args.dry_run and members and done.fields.get("source") == "live":

        def gather(edit: BoardEdit) -> str | None:
            return item_id(edit.add(new_group(args.group_name, members)))

        grouped = await edit_board(ctx, args.board, gather, operation="add_copper_thieving")
        group[0] = grouped.value
        done.fields["revision"] = grouped.board.revision
    return AddCopperThievingOutput(
        dry_run=args.dry_run,
        plan=done.value,
        plan_revision=done.fields.pop("plan_revision"),
        group_uuid=None if args.dry_run else group[0],
        **done.fields,
    )


def _filled(kind: str) -> Row:
    return {} if kind == "line" else {"fill": True}
