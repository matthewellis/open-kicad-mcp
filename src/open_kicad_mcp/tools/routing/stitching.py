# SPDX-License-Identifier: Apache-2.0
"""Stitching vias (A-RTE-07)."""

from __future__ import annotations

import math
import shutil
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Box, Facts, Point, facts_of, read_board
from open_kicad_mcp.kicad.board import item_id as id_of
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import (
    CopperMap,
    Shape,
    Stroke,
    distance_to,
    inside,
    pads_of,
    point_segment_distance,
    reference_of,
)
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.routing import create, resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardEditOutput, PositiveMm, xy
from open_kicad_mcp.kicad.board.zones import OUTLINE_FLAT_MM, Region, board_loops, filled_regions
from open_kicad_mcp.kicad.cli import CliProbe, run_drc
from open_kicad_mcp.kicad.netclasses import read_project
from open_kicad_mcp.server import ToolContext

from .common import PlanInput, Row, bad, carry_out_plan, reason, refuse, within
from .zones import all_zones

GROUND = ("GND", "/GND", "GROUND", "VSS", "AGND", "DGND")
#: KiCad's own defaults, for projects that do not set them.
HOLE_TO_HOLE_MM = HOLE_CLEARANCE_MM = 0.25
MAX_CANDIDATES = 100_000
DRC_BUDGET_S = 480.0
#: KiCad reports at most 199 violations of most kinds, and 499 of a few.
DRC_CAP = 199
DRC_RULES = {
    "annular_width",
    "clearance",
    "copper_edge_clearance",
    "drill_out_of_range",
    "hole_clearance",
    "hole_near_hole",
    "hole_to_hole",
    "holes_co_located",
    "items_not_allowed",
    "shorting_items",
    "tracks_crossing",
    "via_diameter",
}
Spacing = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class AddStitchingViasInput(PlanInput):
    net: Annotated[
        str | None, Field(min_length=1, description=f"Default: the first of {', '.join(GROUND)}.")
    ] = None
    strategies: Annotated[
        list[Literal["grid", "around_references", "in_zones"]],
        Field(min_length=1, description="in_zones keeps only vias inside zones of the net."),
    ] = ["grid"]  # noqa: RUF012
    diameter: PositiveMm = 0.6
    drill: PositiveMm = 0.3
    clearance: Annotated[Spacing, Field(description="mm to other copper.")] = 0.2
    pitch: PositiveMm = 5.0
    references: Annotated[list[str], Field(description="For around_references.")] = []  # noqa: RUF012
    reference_radius: Annotated[
        int, Field(ge=0, le=50, description="Grid cells on each side: 2 gives 5 by 5 vias.")
    ] = 2
    edge_margin: Annotated[Spacing, Field(description="mm from copper to the board edge.")] = 0.5
    max_vias: Annotated[int | None, Field(ge=1)] = None
    verify_with_drc: Annotated[
        bool, Field(description="Also run DRC on a copy of the board and drop rejected vias.")
    ] = False


class AddStitchingViasOutput(BoardEditOutput):
    dry_run: bool
    net: str
    placed: list[Row]
    plan_revision: str
    summary: Row
    parameters: Row


# Choosing the places ----------------------------------------------------------------------------


@dataclass
class _Layout:
    net: str
    spots: list[Point] = field(default_factory=list[Point])
    skips: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(("outside_zone", "collision", "keepout"), 0)
    )
    evaluated: int = 0
    note: str | None = None


@dataclass
class _Verdict:
    """What DRC found wrong with a layout."""

    rejected: dict[Point, str] = field(default_factory=dict[Point, str])
    runs: int = 0
    note: str | None = None


def _ground(board: BoardDoc) -> str:
    known = board.net_names()
    for name in GROUND:
        if name in known:
            return name
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The board has none of the ground nets {', '.join(GROUND)}.",
        hint="Give net.",
        what="net",
        candidates=list(GROUND),
    )


def _minimums(board: Path) -> Row:
    path = board.with_suffix(".kicad_pro")
    project: Any = read_project(path)[0] if path.is_file() else {}
    return ((project.get("board") or {}).get("design_settings") or {}).get("rules") or {}


def _check_minimums(args: AddStitchingViasInput, rules: Row) -> None:
    sizes = (
        ("min_via_diameter", args.diameter, "via diameter"),
        ("min_through_hole_diameter", args.drill, "drill"),
        ("min_via_annular_width", (args.diameter - args.drill) / 2, "annular ring"),
    )
    refuse(
        "add_stitching_vias",
        [
            reason(
                "below_board_minimum",
                f"The {what} of {value:g} mm is below the board's minimum of {rules[rule]:g} mm.",
                rule=rule,
                value=value,
                minimum=rules[rule],
            )
            for rule, value, what in sizes
            if value < (rules.get(rule) or 0) - 1e-9
        ],
    )


def _holes(board: BoardDoc) -> Iterator[tuple[Point, float, str | None]]:
    """Centre, largest radius and net of every drilled hole."""
    for node in board.items():
        if node.head == "via":
            yield point_of(node, "at"), facts_of(node)["drill"] / 2, board.net_of(node)
        elif node.head == "footprint":
            for pad in pads_of(node, board.layers.copper):
                drill = pad.node.find("drill")
                if drill is not None and pad.through:
                    sizes = [float(a.value) for a in drill.atoms() if a.value != "oval"]
                    yield pad.position, max(sizes, default=0) / 2, board.net_of(pad.node)


class _Place:
    """Decides whether a via of the wanted size may be at a point."""

    def __init__(
        self, board: BoardDoc, args: AddStitchingViasInput, net: str, rules: Row, usable: Box
    ) -> None:
        self.net, self.usable = net, usable
        self.outer, self.cutouts = board_loops(board)
        self.edges = [
            edge
            for ring in (self.outer, *self.cutouts)
            for edge in zip(ring, [*ring[1:], ring[0]], strict=True)
        ]
        self.radius = args.diameter / 2
        self.margin = args.edge_margin + self.radius + OUTLINE_FLAT_MM
        self.reach = self.radius + args.clearance
        self.copper = CopperMap(board)
        apart = rules.get("min_hole_to_hole") or HOLE_TO_HOLE_MM
        bare = rules.get("min_hole_clearance") or HOLE_CLEARANCE_MM
        self.holes = [
            (at, r + max(args.drill / 2 + apart, 0 if own == net else self.radius + bare))
            for at, r, own in _holes(board)
        ]
        zones = [facts_of(zone) for zone, _ in all_zones(board)]
        self.keepouts: list[Shape] = [
            (Stroke(tuple(z["outline"]), 0, True),)
            for z in zones
            if z["keepouts"] and z["keepouts"]["vias"]
        ]
        self.step = args.diameter + args.clearance
        self.taken: dict[tuple[int, int], list[Point]] = {}

    def on_board(self, p: Point) -> bool:
        return (
            within(p, self.usable)
            and inside(p, self.outer)
            and not any(inside(p, hole) for hole in self.cutouts)
            and all(point_segment_distance(p, a, b) >= self.margin for a, b in self.edges)
        )

    def forbidden(self, p: Point) -> bool:
        return any(distance_to(area, p) < self.radius for area in self.keepouts)

    def collides(self, p: Point) -> bool:
        if any(math.dist(p, at) < far for at, far in self.holes):
            return True
        for item in self.copper.near(Box.around([p]).grown(self.reach)):  # pyright: ignore[reportOptionalMemberAccess]
            if self.net not in item.nets and any(
                distance_to(shape, p) < self.reach for shape in item.shapes.values()
            ):
                return True
        x, y = self._cell(p)
        near = (self.taken.get((i, j), ()) for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1))
        return any(math.dist(p, other) < self.step - 1e-9 for part in near for other in part)

    def take(self, p: Point) -> None:
        self.taken.setdefault(self._cell(p), []).append(p)

    def _cell(self, p: Point) -> tuple[int, int]:
        return math.floor(p[0] / self.step), math.floor(p[1] / self.step)


def _candidates(
    board: BoardDoc, args: AddStitchingViasInput, usable: Box, ctx: ToolContext
) -> Iterator[Point]:
    if "around_references" in args.strategies:
        anchors = {reference_of(f): point_of(f, "at") for f in board.footprints()}
        if unknown := [r for r in args.references if r not in anchors]:
            ctx.warn(
                "unknown_reference",
                f"The board has no footprint {', '.join(unknown)}.",
            )
        cells = range(-args.reference_radius, args.reference_radius + 1)
        for x, y in (anchors[r] for r in args.references if r in anchors):
            yield from ((x + i * args.pitch, y + j * args.pitch) for i in cells for j in cells)
    if "grid" in args.strategies or args.strategies == ["in_zones"]:
        columns = math.floor((usable.x_max - usable.x_min) / args.pitch + 1e-9) + 1
        rows = math.floor((usable.y_max - usable.y_min) / args.pitch + 1e-9) + 1
        if columns * rows > MAX_CANDIDATES:
            raise bad("pitch", "pitch_too_small", "This pitch gives too many places to check.")
        for i in range(columns):
            for j in range(rows):
                yield usable.x_min + i * args.pitch, usable.y_min + j * args.pitch


def _own_zones(board: BoardDoc, net: str, layout: _Layout) -> list[Region]:
    """The filled areas of the net's zones, or their outlines when one is not filled."""
    areas: list[Region] = []
    for node, _ in all_zones(board):
        facts = facts_of(node)
        if facts["net"] != net or facts["keepouts"] is not None:
            continue
        if filled := [r for regions in filled_regions(node).values() for r in regions]:
            areas += filled
        else:
            areas.append((facts["outline"], facts["cutouts"]))
            layout.note = "Zones of the net are not filled, so in_zones used their outlines."
    return areas


def _lay_out(board: BoardDoc, args: AddStitchingViasInput, rules: Row, ctx: ToolContext) -> _Layout:
    net = _ground(board) if args.net is None else resolve_net(board, args.net, ctx.warn)
    layout = _Layout(net)
    extent = Box.around(board_loops(board)[0])
    assert extent is not None
    usable = extent.grown(-(args.edge_margin + args.diameter / 2 + OUTLINE_FLAT_MM))
    if usable.x_min > usable.x_max or usable.y_min > usable.y_max:
        message = f"An edge margin of {args.edge_margin:g} mm leaves no room on this board."
        refuse("add_stitching_vias", [reason("edge_margin_too_large", message)])
    place = _Place(board, args, net, rules, usable)
    zones = _own_zones(board, net, layout) if "in_zones" in args.strategies else None
    for raw in _candidates(board, args, usable, ctx):
        if args.max_vias is not None and len(layout.spots) >= args.max_vias:
            break
        spot = (round(raw[0], 3), round(raw[1], 3))
        if not place.on_board(spot):
            continue
        layout.evaluated += 1
        if zones is not None and not any(
            inside(spot, outer) and not any(inside(spot, hole) for hole in holes)
            for outer, holes in zones
        ):
            layout.skips["outside_zone"] += 1
        elif place.forbidden(spot):
            layout.skips["keepout"] += 1
        elif place.collides(spot):
            layout.skips["collision"] += 1
        else:
            place.take(spot)
            layout.spots.append(spot)
    return layout


# Checking with DRC ------------------------------------------------------------------------------

#: The verdicts of recent plans, so that applying one does not run DRC again.
_VERDICTS: dict[str, _Verdict] = {}


def _via(args: AddStitchingViasInput, board: BoardDoc, net: str, spot: Point) -> Facts:
    copper = board.layers.copper
    return {
        "position": spot,
        "diameter": args.diameter,
        "drill": args.drill,
        "start_layer": copper[0],
        "end_layer": copper[-1],
        "via_type": "through",
        "net": net,
        "free": True,
        "locked": False,
    }


async def _verify(
    ctx: ToolContext, args: AddStitchingViasInput, data: bytes, layout: _Layout, name: Path
) -> _Verdict:
    """Run DRC on a private copy of the board with the planned vias."""
    runner = ctx.kicad.cli_runner()
    refills = await CliProbe(runner.path).has_flag("pcb drc", "--refill-zones")
    verdict = _Verdict(
        note=None
        if refills
        else "This kicad-cli cannot refill zones, so violations with zones were ignored."
    )
    flags = ["--all-track-errors", *(["--refill-zones"] if refills else [])]
    end = time.monotonic() + DRC_BUDGET_S
    while True:
        board = BoardDoc.parse(data, lambda _: "", path=name.name)
        edit = BoardEdit(board, live=False)
        spots = {
            id_of(create(edit, "via", _via(args, board, layout.net, p))): p
            for p in layout.spots
            if p not in verdict.rejected
        }
        zones = {id_of(zone) for zone, _ in all_zones(board)}
        with tempfile.TemporaryDirectory(prefix="okm-stitch-") as folder:
            copy = Path(folder) / name.name
            copy.write_bytes(board.document.to_bytes())
            for suffix in (".kicad_pro", ".kicad_dru"):
                if name.with_suffix(suffix).is_file():
                    shutil.copyfile(name.with_suffix(suffix), copy.with_suffix(suffix))
            left = max(30.0, end - time.monotonic())
            report, _ = await run_drc(runner, copy, extra_args=flags, timeout_s=left)
        verdict.runs += 1
        before, counts = len(verdict.rejected), dict[str, int]()
        for violation in report.violations or ():
            if violation.rule not in DRC_RULES:
                continue
            counts[violation.rule] = counts.get(violation.rule, 0) + 1
            ids = {item.uuid for item in violation.items}
            if not refills and ids & zones:
                continue
            for uuid in ids & spots.keys():
                verdict.rejected.setdefault(spots[uuid], violation.rule)
        capped = any(count >= DRC_CAP for count in counts.values())
        if not capped or len(verdict.rejected) == before:
            if capped:
                verdict.note = "DRC reached its limit of violations, so some may be missing."
            return verdict
        if time.monotonic() > end:
            verdict.note = "The time for DRC ran out before every via was checked."
            return verdict


async def add_stitching_vias(
    args: AddStitchingViasInput, ctx: ToolContext
) -> AddStitchingViasOutput:
    if args.drill >= args.diameter:
        raise bad("drill", "drill_too_large", "The drill must be smaller than the via's diameter.")
    if "around_references" in args.strategies and not args.references:
        raise bad("references", "references_required", "around_references needs references.")
    path = board_path(ctx, args.board)
    rules = _minimums(path)
    _check_minimums(args, rules)
    verdict = _Verdict()
    if args.verify_with_drc:
        read = await read_board(ctx, args.board)
        board = read.board
        key = plan_revision(
            "stitching_drc",
            args.model_dump(mode="json", exclude={"dry_run", "expected_plan_revision"}),
            {"board": board.revision},
            rules,
        )
        found = None if args.dry_run else _VERDICTS.get(key)
        if found is None:
            data = board.document.to_bytes()
            found = await _verify(ctx, args, data, _lay_out(board, args, rules, ctx), path)
            while len(_VERDICTS) >= 16:
                _VERDICTS.pop(next(iter(_VERDICTS)))
            _VERDICTS[key] = found
        verdict = found

    def plan(edit: BoardEdit) -> _Layout:
        layout = _lay_out(edit.board, args, rules, ctx)
        layout.spots = [p for p in layout.spots if p not in verdict.rejected]
        for spot in layout.spots:
            create(edit, "via", _via(args, edit.board, layout.net, spot), ctx.warn)
        return layout

    done = await carry_out_plan(ctx, args, plan, "add_stitching_vias")
    layout = done.value
    names: Sequence[str] = ("strategies", "diameter", "drill", "clearance", "pitch", "references")
    names = (*names, "reference_radius", "edge_margin", "max_vias", "verify_with_drc")
    return AddStitchingViasOutput(
        dry_run=args.dry_run,
        net=layout.net,
        placed=[xy(p) for p in layout.spots],
        summary={
            "candidates_evaluated": layout.evaluated,
            "placed_count": len(layout.spots),
            **{f"skipped_{why}": count for why, count in layout.skips.items()},
            "drc_rejected": [{**xy(p), "rule": rule} for p, rule in verdict.rejected.items()],
            "drc_runs": verdict.runs,
            "drc_note": verdict.note,
            "zone_note": layout.note,
        },
        parameters={name: getattr(args, name) for name in names},
        **done.fields,
    )
