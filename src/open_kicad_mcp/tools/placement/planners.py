# SPDX-License-Identifier: Apache-2.0
"""place_decoupling_caps, plan_placement and plan_bga_fanout. Each plans; apply needs the plan."""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Box
from open_kicad_mcp.kicad.board.footprint_model import normal_angle
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.placement.fanout import (
    Fanout,
    add_fanout,
    plan_fanout,
    smallest_gap,
)
from open_kicad_mcp.kicad.placement.fanout import conflicts as copper_conflicts
from open_kicad_mcp.kicad.placement.parts import Layout, Part, keepouts
from open_kicad_mcp.kicad.placement.plans import (
    Options,
    decoupling_row,
    grouped,
    hpwl,
    make_board,
    relax,
)
from open_kicad_mcp.kicad.placement.score import board_region, inside, new_failures
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import (
    BlockingReason,
    Plan,
    PlannerInput,
    PlanOutput,
    Region,
    ScoredPlan,
    XYPoint,
    bad,
    conflicts,
    finish_plan,
    pick,
    point,
    run_planner,
)

PositiveMm = Annotated[float, Field(gt=0, le=100, allow_inf_nan=False)]


def _block(code: str, references: list[str], detail: str) -> BlockingReason:
    return BlockingReason(code=code, references=references, detail=detail)


# place_decoupling_caps --------------------------------------------------------------------------


class PlaceDecouplingCapsInput(PlannerInput):
    ic_reference: str = Field(min_length=1)
    capacitor_references: Annotated[list[str], Field(min_length=1)]
    side: Literal["auto", "left", "right", "top", "bottom"] = "auto"
    spacing: float = Field(0.5, ge=0, le=100, allow_inf_nan=False, description="mm")


class RowMove(Record):
    reference: str
    start: XYPoint = Field(serialization_alias="from")
    to: XYPoint
    rotation: float


class AppliedPart(Record):
    reference: str
    x: float
    y: float
    rotation: float


class PlaceDecouplingCapsOutput(ScoredPlan):
    ic_reference: str
    side: Literal["left", "right", "top", "bottom"]
    planned_moves: list[RowMove]
    applied: list[AppliedPart] | None = None


def _invalid(field: str, error: OkmError) -> OkmError:
    if error.kind in (ErrorKind.NOT_FOUND, ErrorKind.AMBIGUOUS_TARGET):
        return OkmError(
            ErrorKind.INVALID_ARGUMENT, error.message, field=field, reason="unknown_reference"
        )
    return error


async def place_decoupling_caps(
    args: PlaceDecouplingCapsInput, ctx: ToolContext
) -> PlaceDecouplingCapsOutput:
    side = "bottom" if args.side == "auto" else args.side

    def planner(board: BoardDoc) -> Plan:
        layout = Layout.read(board)
        try:
            [ic] = pick(layout, [args.ic_reference], "ic_reference")
            caps = pick(layout, args.capacitor_references, "capacitor_references")
        except OkmError as exc:
            raise _invalid(exc.fields.get("field", "capacitor_references"), exc) from exc
        if ic in caps:
            raise bad("capacitor_references", "is_the_ic", f"{ic.reference} is the IC.")
        for cap in caps:
            if cap.is_point:
                raise bad(
                    "capacitor_references",
                    "no_geometry",
                    f"{cap.reference} has no courtyard or pads.",
                )
        caps.sort(key=lambda c: natural_key(c.reference))
        targets = decoupling_row(ic, caps, side, args.spacing)
        moves = {c.uuid: (targets[c.reference], c.rotation) for c in caps}
        plan = finish_plan(layout, moves, [], {"side": side})
        plan.blocking = _row_blocking(layout, caps, plan)
        return plan

    options = args.model_dump(exclude={"dry_run", "expected_plan_revision", "board_source"})
    plan, fields, after = await run_planner(ctx, args, "place_decoupling_caps", options, planner)
    layout = Layout.read(after) if after is not None else None
    applied = None
    if layout is not None:
        applied = [
            AppliedPart(
                reference=p.reference,
                x=round(p.position[0], 6),
                y=round(p.position[1], 6),
                rotation=p.rotation,
            )
            for p in layout.parts
            if p.uuid in plan.moves
        ]
    return PlaceDecouplingCapsOutput(
        ic_reference=args.ic_reference,
        side=side,  # type: ignore[arg-type]
        planned_moves=plan.details["moves"],
        applied=applied,
        **fields,
    )


def _row_blocking(layout: Layout, caps: list[Part], plan: Plan) -> list[BlockingReason]:
    plan.details["moves"] = [
        RowMove(
            reference=c.reference,
            start=point(c.position),
            to=point(plan.moves[c.uuid][0]),
            rotation=c.rotation,
        )
        for c in caps
    ]
    found: list[BlockingReason] = []
    region, shape = board_region(layout)
    names = [c.reference for c in caps]
    if region is None:
        found.append(
            _block(
                "outline_unproven",
                [],
                f"The board outline is {shape}, so the row cannot be checked against it.",
            )
        )
    moved = layout.moved(plan.moves)
    found += [
        _block(
            "target_outside_outline", [part.reference], f"{part.reference} would leave the board."
        )
        for part in moved.parts
        if part.uuid in plan.moves and region is not None and not inside(region, part.box)
    ]
    found += conflicts(moved, set(plan.moves), keepouts(layout.board, "footprints", "pads"))
    assert plan.before
    assert plan.after
    if plan.after.score <= plan.before.score:
        detail = f"The score would go from {plan.before.score} to {plan.after.score}."
        found.append(_block("no_score_improvement", names, detail))
    found += [
        _block("introduces_hard_fail", failure.references, failure.detail)
        for failure in new_failures(plan.before, plan.after)
    ]
    if locked := [c.reference for c in caps if c.locked]:
        found.append(_block("locked_item", locked, f"Locked: {', '.join(locked)}."))
    return found


# plan_placement ---------------------------------------------------------------------------------


class PlanPlacementInput(PlannerInput):
    strategy: Literal["grouped", "connectivity"]
    group_by: Literal["sheet", "nets"] = Field("sheet", description="grouped only.")
    references: Annotated[
        list[str] | None, Field(min_length=1, description="Parts that may move. Default: all.")
    ] = None
    fixed: list[str] = Field(
        default_factory=list[str], description="Parts that stay. Locked parts always stay."
    )
    bounds: Region | None = Field(None, description="Default: the board, if it is a rectangle.")
    margin: float | None = Field(
        None,
        ge=0,
        le=100,
        allow_inf_nan=False,
        description="Courtyard gap in mm. Default: 0.35 grouped, 0.3 connectivity.",
    )
    grid: PositiveMm | None = Field(None, description="Default: 1.27 grouped, 0.5 connectivity.")
    iterations: int = Field(200, ge=1, le=10_000)
    rotate: bool = True
    rotation_steps: Annotated[list[float], Field(min_length=1)] = [0, 90, 180, 270]
    spread: bool = True
    align: bool = True
    align_tolerance: float = Field(1.5, ge=0, le=100, allow_inf_nan=False)
    power_nets: list[str] | None = Field(
        None, description="Name parts that mark high-current nets. [] for none."
    )
    power_weight: float = Field(3.0, ge=0, le=100, allow_inf_nan=False)
    decoupling_boost: float = Field(2.0, ge=0, le=100, allow_inf_nan=False)
    max_displacement: PositiveMm | None = Field(None, description="A larger move blocks the plan.")


class PlaceAt(Record):
    x: float
    y: float
    rotation: float


class PlacementMove(Record):
    reference: str
    start: PlaceAt = Field(serialization_alias="from")
    to: PlaceAt
    displacement: float


class Group(Record):
    key: str
    references: list[str]


class FixedPart(Record):
    reference: str
    reason: Literal["locked", "caller_fixed", "not_selected"]


class Metrics(Record):
    hpwl_before: float
    hpwl_after: float
    improvement_pct: float
    overlaps_before: int
    overlaps_after: int
    iterations_run: int
    converged: bool


class PlanPlacementOutput(ScoredPlan):
    strategy: Literal["grouped", "connectivity"]
    planned_moves: list[PlacementMove]
    groups: list[Group]
    fixed: list[FixedPart]
    metrics: Metrics
    applied_count: int | None = None


async def plan_placement(args: PlanPlacementInput, ctx: ToolContext) -> PlanPlacementOutput:
    grouped_ = args.strategy == "grouped"
    margin = args.margin if args.margin is not None else (0.35 if grouped_ else 0.3)
    grid = args.grid or (1.27 if grouped_ else 0.5)
    options = Options(
        iterations=args.iterations,
        rotate=args.rotate,
        rotation_steps=args.rotation_steps,
        spread=args.spread,
        align=args.align,
        align_tolerance=args.align_tolerance,
        power_weight=args.power_weight,
        decoupling_boost=args.decoupling_boost,
        grid=grid,
    )
    if args.power_nets is not None:
        options.power_nets = args.power_nets

    def planner(board: BoardDoc) -> Plan:
        return _plan_placement(args, board, margin, grid, options)

    settings = args.model_dump(exclude={"dry_run", "expected_plan_revision", "board_source"})
    plan, fields, _ = await run_planner(ctx, args, "plan_placement", settings, planner)
    details = plan.details
    return PlanPlacementOutput(
        strategy=args.strategy,
        planned_moves=details["moves"],
        groups=details["groups"],
        fixed=details["fixed"],
        metrics=details["metrics"],
        applied_count=None if args.dry_run else len(plan.moves),
        **fields,
    )


def _plan_placement(
    args: PlanPlacementInput, board: BoardDoc, margin: float, grid: float, options: Options
) -> Plan:
    layout = Layout.read(board)
    chosen = {p.uuid for p in pick(layout, args.references)} if args.references else None
    caller = {p.uuid for p in pick(layout, args.fixed, "fixed")}
    fixed: list[FixedPart] = []
    movable: set[str] = set()
    for part in layout.parts:
        if part.locked:
            fixed.append(FixedPart(reference=part.reference, reason="locked"))
        elif part.uuid in caller:
            fixed.append(FixedPart(reference=part.reference, reason="caller_fixed"))
        elif chosen is not None and part.uuid not in chosen:
            fixed.append(FixedPart(reference=part.reference, reason="not_selected"))
        elif not part.is_point:
            movable.add(part.uuid)
    if len(movable) < 2:
        raise bad("references", "nothing_to_optimise", "At least two parts must be free to move.")
    blocking: list[BlockingReason] = []
    region, shape = board_region(layout)
    if args.bounds is not None:
        region = args.bounds.box("bounds")
    elif region is None:
        blocking.append(
            _block(
                "outline_unproven", [], f"The board outline is {shape}; give bounds to place parts."
            )
        )
    areas = keepouts(board, "footprints", "pads")
    planner = make_board(layout, movable, region, margin, areas)
    hpwl_before = hpwl(planner.items)
    overlaps_before = len(planner.overlapping())
    groups: list[Group] = []
    iterations, converged = 0, True
    if args.strategy == "grouped":
        _, listed = grouped(planner, args.group_by, grid)
        groups = [Group(key=k, references=r) for k, r in listed]
    else:
        done = relax(planner, options)
        iterations, converged = done.iterations, done.converged
    moves: dict[str, Any] = {}
    listed_moves: list[PlacementMove] = []
    for item in planner.items:
        part = item.part
        if not item.movable:
            continue
        old = (part.position, part.rotation)
        new = ((round(item.x, 3), round(item.y, 3)), normal_angle(item.rotation))
        if (
            abs(new[0][0] - old[0][0]) < 5e-4
            and abs(new[0][1] - old[0][1]) < 5e-4
            and new[1] == old[1]
        ):
            continue
        moves[part.uuid] = new
        distance = round(math.dist(old[0], new[0]), 3)
        listed_moves.append(
            PlacementMove(
                reference=part.reference,
                start=PlaceAt(x=round(old[0][0], 3), y=round(old[0][1], 3), rotation=old[1]),
                to=PlaceAt(x=new[0][0], y=new[0][1], rotation=new[1]),
                displacement=distance,
            )
        )
    hpwl_after = hpwl(planner.items)
    overlaps_after = len(planner.overlapping())
    metrics = Metrics(
        hpwl_before=round(hpwl_before, 3),
        hpwl_after=round(hpwl_after, 3),
        improvement_pct=round(100 * (hpwl_before - hpwl_after) / hpwl_before, 1)
        if hpwl_before
        else 0.0,
        overlaps_before=overlaps_before,
        overlaps_after=overlaps_after,
        iterations_run=iterations,
        converged=converged,
    )
    details = {"moves": listed_moves, "groups": groups, "fixed": fixed, "metrics": metrics}
    plan = finish_plan(layout, moves, blocking, details)
    plan.blocking += _placement_blocking(args, planner, plan, region, metrics)
    return plan


def _placement_blocking(
    args: PlanPlacementInput, planner: Any, plan: Plan, region: Box | None, metrics: Metrics
) -> list[BlockingReason]:
    found: list[BlockingReason] = []
    if region is not None:
        out = [
            i.part.reference
            for i in planner.movable
            if any(not inside(region, b) for b in i.blocks().values())
        ]
        if out:
            found.append(
                _block("target_outside_bounds", out, f"Outside the region: {', '.join(out)}.")
            )
    if pairs := planner.overlapping():
        names = sorted({i.part.reference for pair in pairs for i in pair}, key=natural_key)
        found.append(
            _block(
                "overlaps_remain", names, f"{len(pairs)} pairs are still closer than the margin."
            )
        )
    hit = [i.part.reference for i in planner.movable if planner.in_obstacle(i)]
    if hit:
        found.append(
            _block("in_keepout", hit, f"In a rule area that forbids them: {', '.join(hit)}.")
        )
    assert plan.before
    assert plan.after
    if args.strategy == "connectivity":
        if (
            metrics.hpwl_after >= metrics.hpwl_before
            and metrics.overlaps_after >= metrics.overlaps_before
        ):
            found.append(
                _block(
                    "no_improvement", [], "Neither the wire length nor the overlaps would go down."
                )
            )
        if not metrics.converged:
            found.append(_block("not_converged", [], "Not every overlap could be removed."))
    if plan.after.score < plan.before.score:
        detail = f"The score would go from {plan.before.score} to {plan.after.score}."
        found.append(_block("no_improvement", [], detail))
    found += [
        _block("introduces_hard_fail", failure.references, failure.detail)
        for failure in new_failures(plan.before, plan.after)
    ]
    if args.max_displacement is not None:
        far = [m.reference for m in plan.details["moves"] if m.displacement > args.max_displacement]
        if far:
            found.append(
                _block(
                    "displacement_exceeded",
                    far,
                    f"Moved further than {args.max_displacement} mm: {', '.join(far)}.",
                )
            )
    return found


# plan_bga_fanout --------------------------------------------------------------------------------


class PlanBgaFanoutInput(PlannerInput):
    reference: str = Field(min_length=1)
    strategy: Literal["dogbone", "inline"] = "dogbone"
    via_diameter: PositiveMm = 0.45
    via_drill: PositiveMm = 0.2
    track_width: PositiveMm | None = Field(
        None, description="Default: 0.1 for a pitch up to 0.65 mm, else 0.15."
    )

    @model_validator(mode="after")
    def _drill_fits(self) -> PlanBgaFanoutInput:
        if self.via_drill >= self.via_diameter:
            raise ValueError("via_drill must be smaller than via_diameter")
        return self


class FanoutVia(Record):
    pad: str
    x: float
    y: float
    net: str


class FanoutStub(Record):
    pad: str
    start: XYPoint = Field(serialization_alias="from")
    to: XYPoint
    net: str


class PlanBgaFanoutOutput(PlanOutput):
    reference: str
    strategy: Literal["dogbone", "inline"]
    pitch_detected: float
    track_width: float
    via_diameter: float
    via_drill: float
    layer: str
    pads_total: int
    pads_outer_ring: int
    pads_no_net: int
    vias: list[FanoutVia]
    stubs: list[FanoutStub]
    min_clearance: float | None = Field(
        description="The smallest gap from the new copper to copper of another net, in mm. "
        "Check it against the board's rules with run_drc."
    )
    items_created: int | None = None


async def plan_bga_fanout(args: PlanBgaFanoutInput, ctx: ToolContext) -> PlanBgaFanoutOutput:
    def width_for(fanout: Fanout) -> float:
        return args.track_width or (0.1 if fanout.pitch <= 0.65 else 0.15)

    def planner(board: BoardDoc) -> Plan:
        layout = Layout.read(board)
        [part] = pick(layout, [args.reference], "reference")
        fanout = plan_fanout(part, args.strategy)
        scratch = BoardDoc.parse(board.document.to_bytes(), file_revision)
        made = add_fanout(
            BoardEdit(scratch, live=False),
            fanout,
            width_for(fanout),
            args.via_diameter,
            args.via_drill,
        )
        blocking = [
            _block(c.code, [f"{args.reference}.{c.pad}"] if c.pad else [args.reference], c.detail)
            for c in copper_conflicts(scratch, made, keepouts(scratch, "vias", "tracks"))
        ]
        if part.locked:
            blocking.append(_block("locked_item", [part.reference], f"{part.reference} is locked."))
        details = {"fanout": fanout, "width": width_for(fanout), "gap": smallest_gap(scratch, made)}
        return Plan({}, blocking, None, None, details)

    def apply(_: ToolContext, edit: BoardEdit, plan: Plan) -> None:
        details = plan.details
        made.extend(
            add_fanout(edit, details["fanout"], details["width"], args.via_diameter, args.via_drill)
        )

    made: list[Any] = []
    settings = args.model_dump(exclude={"dry_run", "expected_plan_revision", "board_source"})
    plan, fields, _ = await run_planner(ctx, args, "plan_bga_fanout", settings, planner, apply)
    fanout: Fanout = plan.details["fanout"]
    return PlanBgaFanoutOutput(
        reference=args.reference,
        strategy=args.strategy,
        pitch_detected=fanout.pitch,
        track_width=plan.details["width"],
        via_diameter=args.via_diameter,
        via_drill=args.via_drill,
        layer=fanout.layer,
        pads_total=fanout.pads_total,
        pads_outer_ring=fanout.outer_ring,
        pads_no_net=fanout.no_net,
        vias=[FanoutVia(pad=e.pad, x=e.via[0], y=e.via[1], net=e.net) for e in fanout.escapes],
        stubs=[
            FanoutStub(pad=e.pad, start=point(e.start), to=point(e.via), net=e.net)
            for e in fanout.escapes
        ],
        min_clearance=plan.details["gap"],
        items_created=None if args.dry_run else len(made),
        **fields,
    )
