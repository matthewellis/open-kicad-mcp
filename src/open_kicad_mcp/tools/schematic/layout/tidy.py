# SPDX-License-Identifier: Apache-2.0
"""Tools that tidy a sheet without changing what is connected."""

from __future__ import annotations

from collections import Counter
from typing import Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, read_schematic
from open_kicad_mcp.kicad.schematic.fields import justify_of, require_units
from open_kicad_mcp.kicad.schematic.geometry import read_bodies
from open_kicad_mcp.kicad.schematic.grid import GRID_KINDS, GridKind, OffGrid, off_grid
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.schematic.tidy import (
    away_from_pins,
    declutter,
    hide_pin_names,
    justify_for,
    points_to,
    turn,
    turnable,
    wordless_symbols,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..analysis.common import expect_plan
from ..common import ExpectedRevision, SheetInput, SheetOutput
from .common import bad_argument, tidy_sheet

# lint_schematic_offgrid -------------------------------------------------------------------------


class OffGridInput(SheetInput):
    grid: float = Field(1.27, gt=0, le=1000, allow_inf_nan=False, description="Spacing in mm.")
    kinds: list[GridKind] = Field(default=list(GRID_KINDS), min_length=1)
    fix: bool = Field(False, description="Move what is off by no more than max_auto_offset.")
    max_auto_offset: float = Field(
        0.5,
        ge=0,
        allow_inf_nan=False,
        description="mm, less than half the grid. If omitted, at most 0.4 of a finer grid.",
    )
    expected_revision: ExpectedRevision = None


class Offender(Record):
    kind: GridKind
    uuid: str
    reference: str | None = Field(None, description="Symbols only.")
    x: float
    y: float
    snapped_x: float
    snapped_y: float
    offset_mm: float
    needs_human: bool = Field(description="Too far off to be moved by fix.")


class OffGridOutput(SheetOutput):
    grid: float
    offender_count: int
    counts: dict[GridKind, int]
    offenders: list[Offender] = Field(description="As they were before a fix.")
    fixed: int
    needs_human: int


async def lint_schematic_offgrid(args: OffGridInput, ctx: ToolContext) -> OffGridOutput:
    limit = args.max_auto_offset
    if "max_auto_offset" not in args.model_fields_set:
        limit = min(limit, 0.4 * args.grid)
    if limit >= args.grid / 2:
        raise bad_argument(
            "max_auto_offset",
            "out_of_range",
            f"max_auto_offset must be less than half the grid, which is {args.grid / 2:g} mm.",
        )
    if abs(args.grid - 2.54) < 1e-6:
        ctx.warn(
            "coarse_grid",
            "Half of all valid pin positions are on odd multiples of 1.27 mm, so they are off "
            "this grid.",
        )

    def easy(point: OffGrid) -> bool:
        return point.offset <= limit + 1e-9

    if not args.fix:
        sheet = await read_schematic(ctx, args.schematic)
        found, moved = off_grid(sheet.root, args.grid, args.kinds), 0
        result = {"schematic": str(sheet.path), "revision": sheet.revision, "changed": False}
    else:

        def plan(edit: SheetEdit) -> tuple[list[OffGrid], int]:
            found = off_grid(edit.root, args.grid, args.kinds)
            for point in filter(easy, found):
                point.move()
            return found, sum(map(easy, found))

        (found, moved), result = await tidy_sheet(
            ctx, args.schematic, plan, expected_revision=args.expected_revision
        )
    counted = Counter(p.kind for p in found)
    return OffGridOutput(
        **result,
        grid=args.grid,
        offender_count=len(found),
        counts={kind: counted[kind] for kind in GRID_KINDS if kind in args.kinds},
        offenders=[
            Offender(
                kind=p.kind,
                uuid=p.node.value_of("uuid") or "",
                reference=node_property(p.node, "Reference") if p.kind == "symbol_origin" else None,
                x=p.x,
                y=p.y,
                snapped_x=p.snapped[0],
                snapped_y=p.snapped[1],
                offset_mm=p.offset,
                needs_human=not easy(p),
            )
            for p in found
        ],
        fixed=moved,
        needs_human=sum(not easy(p) for p in found),
    )


# lint_schematic_cosmetic ------------------------------------------------------------------------

Pass = Literal["hide_pin_names", "orient_labels"]
PASSES: tuple[Pass, ...] = ("hide_pin_names", "orient_labels")


class CosmeticInput(SheetInput):
    passes: list[Pass] = Field(default=list(PASSES), min_length=1)
    references: list[str] | None = Field(
        None, min_length=1, description="Only the symbols of these parts and the labels on them."
    )
    dry_run: bool = False
    expected_revision: ExpectedRevision = None


class CosmeticChange(Record):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    pass_: Pass = Field(serialization_alias="pass")
    target: str = Field(description="The symbol, or the UUID of the label.")
    old: str = Field(serialization_alias="from")
    to: str


class CosmeticOutput(SheetOutput):
    dry_run: bool
    counts: dict[Pass, int]
    changes: list[CosmeticChange]
    skipped_labels: int = Field(description="Labels that are not on a pin.")


async def lint_schematic_cosmetic(args: CosmeticInput, ctx: ToolContext) -> CosmeticOutput:
    def plan(edit: SheetEdit) -> tuple[list[CosmeticChange], int]:
        changes: list[CosmeticChange] = []
        skipped = 0
        parts = [s for r in args.references or () for s in require_units(edit.root, r)]
        for step in dict.fromkeys(args.passes):
            if step == "hide_pin_names":
                names = {s.value_of("lib_name") or s.value_of("lib_id") or "" for s in parts}
                chosen = names if args.references is not None else None
                for symbol in list(wordless_symbols(edit.root, chosen)):
                    hide_pin_names(symbol)
                    name = symbol.get(0) or ""
                    changes.append(
                        CosmeticChange(pass_=step, target=name, old="shown", to="hidden")
                    )
                continue
            graph = edit.graph()
            mine = {id(s) for s in parts}
            places = {p.at for p in graph.pins if id(p.symbol.node) in mine}
            for label, way in away_from_pins(graph).items():
                if way is None:
                    skipped += 1
                elif (args.references is None or label.at in places) and not points_to(label, way):
                    old = f"{label.rotation} {justify_of(label.node)}"
                    new = f"{way} {justify_for(label, way)}"
                    turn(label, way)
                    changes.append(CosmeticChange(pass_=step, target=label.uuid, old=old, to=new))
        return changes, skipped

    (changes, skipped), fields = await tidy_sheet(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    counted = Counter(c.pass_ for c in changes)
    return CosmeticOutput(
        **fields,
        dry_run=args.dry_run,
        counts={step: counted[step] for step in PASSES},
        changes=changes,
        skipped_labels=skipped,
    )


# suggest_schematic_declutter --------------------------------------------------------------------


class DeclutterInput(SheetInput):
    margin: float = Field(
        0.3, ge=0, le=100, allow_inf_nan=False, description="Room to keep around texts, in mm."
    )
    obstacle_references: list[str] | None = Field(
        None, description="Parts whose bodies are in the way. Default: all."
    )
    dry_run: bool = Field(True, description="Plan only. Apply with false and the plan_revision.")
    expected_plan_revision: str | None = Field(
        None, description="The plan_revision of the dry run. Required to apply."
    )


class Proposal(Record):
    label_uuid: str
    type: Literal["local", "global", "hierarchical"]
    name: str
    at: tuple[float, float]
    from_angle: int
    to_angle: int
    from_justify: str
    to_justify: str


class Score(Record):
    overlaps_before: int
    overlaps_after: int


class DeclutterSummary(Record):
    labels: int
    obstacles: int
    reoriented: int
    margin_mm: float


class DeclutterOutput(SheetOutput):
    proposals: list[Proposal]
    score: Score
    summary: DeclutterSummary
    plan_revision: str
    dry_run: bool
    applied: bool


async def suggest_schematic_declutter(args: DeclutterInput, ctx: ToolContext) -> DeclutterOutput:
    def plan(edit: SheetEdit) -> tuple[list[Proposal], Score, DeclutterSummary, str]:
        graph = edit.graph()
        symbols = graph.symbols
        if args.obstacle_references is not None:
            chosen = {
                id(node) for r in args.obstacle_references for node in require_units(edit.root, r)
            }
            symbols = [s for s in symbols if id(s.node) in chosen]
        boxes = [b.box for b in read_bodies(edit.root, symbols) if b.box is not None]
        labels = turnable(graph)
        found = declutter(labels, boxes, args.margin)
        proposals: list[Proposal] = []
        for item in found.turns:
            label = item.label
            assert label.type != "directive"
            proposals.append(
                Proposal(
                    label_uuid=label.uuid,
                    type=label.type,
                    name=label.text,
                    at=(mm(label.at[0]), mm(label.at[1])),
                    from_angle=label.rotation,
                    to_angle=item.direction,
                    from_justify=justify_of(label.node),
                    to_justify=justify_for(label, item.direction),
                )
            )
        revision = plan_revision(
            "suggest_schematic_declutter",
            {"margin": args.margin, "obstacle_references": args.obstacle_references},
            {str(edit.path): edit.revision},
            [p.model_dump() for p in proposals],
        )
        if not args.dry_run:
            expect_plan(args.expected_plan_revision, revision)
        for item in found.turns:
            turn(item.label, item.direction)
        return (
            proposals,
            Score(overlaps_before=found.before, overlaps_after=found.after),
            DeclutterSummary(
                labels=len(labels),
                obstacles=len(boxes),
                reoriented=len(proposals),
                margin_mm=args.margin,
            ),
            revision,
        )

    (proposals, score, summary, revision), fields = await tidy_sheet(
        ctx, args.schematic, plan, dry_run=args.dry_run
    )
    return DeclutterOutput(
        **fields,
        proposals=proposals,
        score=score,
        summary=summary,
        plan_revision=revision,
        dry_run=args.dry_run,
        applied=fields["changed"],
    )
