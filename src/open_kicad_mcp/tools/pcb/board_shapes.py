# SPDX-License-Identifier: Apache-2.0
"""transform_board_shapes: KiCad's shape modification tools (A-INV-PCB-01)."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.kicad.board import BoardEdit, board_path, item_id
from open_kicad_mcp.kicad.board import shapes as s
from open_kicad_mcp.kicad.board.planned import PlannedInput, PlannedOutput, edit_planned
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import XY
from open_kicad_mcp.kicad.board.setup import read_project_section
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class TransformBoardShapesInput(PlannedInput):
    items: Annotated[
        list[str],
        Field(min_length=1, description="UUIDs of graphics or zones; for subtract the first is "
              "the one cut from."),
    ]  # fmt: skip
    operation: s.Operation
    radius: Annotated[Positive | None, Field(description="fillet, dogbone; mm.")] = None
    distance: Annotated[
        float | None,
        Field(
            allow_inf_nan=False,
            description="chamfer (> 0); offset (signed, > 0 grows); heal: largest gap to close.",
        ),
    ] = None
    tolerance: Annotated[Positive, Field(description="simplify: largest deviation, mm.")] = 0.005
    convert_to: Annotated[
        s.Target | None, Field(description="convert; zone and tracks need net.")
    ] = None
    net: Annotated[
        str | None, Field(description="convert to zone or tracks; add_similar_zone.")
    ] = None
    layer: Annotated[str | None, Field(description="duplicate_to_layer, convert.")] = None
    outline: Annotated[
        list[XY] | None, Field(min_length=3, description="add_cutout, add_similar_zone; mm.")
    ] = None
    keep_originals: Annotated[
        bool, Field(description="Booleans, offset and convert: keep the items they start from.")
    ] = False


class ShapeRow(Record):
    uuid: str | None = None
    kind: str
    layer: str | None
    vertex_count: int
    area: float


class Gap(Record):
    x: float
    y: float
    gap: float | None = None


class ShapePlan(Record):
    created: list[ShapeRow]
    modified: list[ShapeRow]
    deleted: list[ShapeRow]
    gaps_closed: list[Gap]
    open_ends: list[Gap]


class TransformBoardShapesOutput(PlannedOutput):
    plan: ShapePlan
    created: Annotated[
        list[str] | None, Field(description="UUIDs of new items. Null on a dry run.")
    ] = None
    modified: list[str] | None = None


async def transform_board_shapes(
    args: TransformBoardShapesInput, ctx: ToolContext
) -> TransformBoardShapesOutput:
    project: Any = NetClasses.of_board(board_path(ctx, args.board)).project
    classes = NetClasses(project)
    request = s.Request(
        operation=args.operation,
        radius=args.radius,
        distance=args.distance,
        tolerance=args.tolerance,
        convert_to=args.convert_to,
        net=args.net,
        layer=args.layer,
        outline=[p.point for p in args.outline] if args.outline else None,
        keep_originals=args.keep_originals,
        max_error=float(read_project_section(project, "arc_approximation")["max_error"]),
        track_width=lambda net: classes.setting(net, "track_width").value,
    )
    results: list[s.Done] = []

    def plan(edit: BoardEdit) -> dict[str, Any]:
        done = s.transform(
            edit, args.items, request, lambda name: resolve_net(edit.board, name, ctx.warn)
        )
        results.append(done)
        return done.plan()

    outcome = await edit_planned(ctx, args, plan, operation="transform_board_shapes")
    done = results[-1]
    for corner in done.clamped:
        ctx.warn(
            f"{args.operation}_radius_clamped" if args.operation == "fillet" else "size_clamped",
            f"At ({corner['x']}, {corner['y']}) the {args.operation} was made smaller to fit the "
            "lines.",
        )
    if done.holes_split:
        ctx.warn(
            "holes_as_polygons",
            "A result has holes. Board polygons cannot hold holes, so each hole is an unfilled "
            "polygon of its own.",
        )
    if any(row["kind"] == "zone" for row in [*done.created, *done.modified]):
        ctx.warn("zones_need_refill", "The changed zones are not filled. Fill the zones.")
    applied = not args.dry_run
    return TransformBoardShapesOutput(
        plan=ShapePlan(**done.plan()),
        created=[item_id(n) or "" for n in done.new_nodes] if applied else None,
        modified=[row["uuid"] for row in done.modified] if applied else None,
        **outcome.fields(),
    )
