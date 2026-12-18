# SPDX-License-Identifier: Apache-2.0
"""generate_placement_rule_areas: KiCad's Generate Placement Rule Areas (A-INV-PLC-02)."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, item_id
from open_kicad_mcp.kicad.board.routing import ZONE, create
from open_kicad_mcp.kicad.board.schemas import ExpectedRevision
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.placement.areas import (
    PlannedArea,
    Shape,
    SourceType,
    footprint_rings,
    mark_overlaps,
    outline_for,
    placement_areas,
    polygon_area,
    sheet_of,
    sources_of,
    unplaced,
)
from open_kicad_mcp.kicad.placement.parts import Layout
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import Plan, PlannerInput, PlanOutput, XYPoint, bad, point, run_planner

_LAYERS = {"front": ["F.Cu"], "back": ["B.Cu"], "both": ["F.Cu", "B.Cu"]}
_SAME_MM = 0.001
_KEEPOUTS = ("copper_fill", "tracks", "vias", "pads", "footprints")


class GeneratePlacementRuleAreasInput(PlannerInput):
    source: SourceType
    sources: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="Sheet paths such as /ch1/, component class or group names. Default: all.",
        ),
    ] = None
    shape: Shape = "bbox"
    margin: float = Field(1.0, ge=0, le=100, allow_inf_nan=False, description="mm")
    layer: Literal["front", "back", "both"] = "both"
    name_pattern: str = Field(
        "{source}", min_length=1, description="With {source} and {index}, counted from 1."
    )
    replace_existing: bool = Field(
        True, description="Replace the areas made earlier for the same sources."
    )
    min_footprints: int = Field(1, ge=1, le=100_000)
    expected_revision: ExpectedRevision = None


class AreaRow(Record):
    name: str
    source_type: SourceType
    source: str
    footprint_count: int
    footprints: list[str]
    outline: list[XYPoint]
    area: float
    overlaps_with: list[str]
    status: Literal["new", "unchanged"] = Field(
        description="unchanged: the board already has this area, which stays."
    )


class SkippedSource(Record):
    source: str
    reason: Literal["no_footprints", "below_min", "unplaced"]


class ReplacedArea(Record):
    uuid: str
    name: str
    source: str


class AreaPlan(Record):
    areas: list[AreaRow]
    skipped: list[SkippedSource]
    replaced: list[ReplacedArea]


class GeneratePlacementRuleAreasOutput(PlanOutput):
    plan: AreaPlan
    uuids: list[str] | None = Field(None, description="On apply: the areas, in the plan's order.")


def _check_source(board: BoardDoc, args: GeneratePlacementRuleAreasInput) -> None:
    if args.source == "component_class" and not board.info.supports("fmt_component_classes_pcb"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad 9 boards have no component classes.",
            capability="fmt_component_classes_pcb",
            required_version="10",
        )
    if args.source == "group" and not board.info.supports("fmt_zone_group_placement"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad 9 boards cannot hold a placement area for a group.",
            capability="fmt_zone_group_placement",
            required_version="10",
        )


def _area_plan(
    board: BoardDoc, args: GeneratePlacementRuleAreasInput, ctx: ToolContext
) -> tuple[list[PlannedArea], list[SkippedSource], list[ReplacedArea]]:
    _check_source(board, args)
    layout = Layout.read(board)
    found = sources_of(board, args.source)
    if args.source == "component_class" and not found:
        raise bad("source", "no_component_classes", "No footprint on this board has a class.")
    if args.source == "sheet":
        linked = [n for n in board.footprints() if sheet_of(n)]
        if board.footprints() and not linked:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "The footprints know no sheets. Update the board from the schematic first.",
                reason="footprints_unlinked",
                hint="Run update_pcb_from_schematic, then retry.",
            )
        if missing := len(board.footprints()) - len(linked):
            ctx.warn("footprints_unlinked", f"{missing} footprints know no sheet and are left out.")
    names = args.sources or list(found)
    if unknown := [n for n in names if n not in found]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Not on this board: {', '.join(unknown)}.",
            reason="unknown_source",
            field="sources",
            names=unknown,
            candidates=list(found)[:20],
        )
    parts = {p.uuid: p for p in layout.parts}
    planned: list[PlannedArea] = []
    skipped: list[SkippedSource] = []
    for name in dict.fromkeys(names):
        members = [parts[u] for n in found[name] if (u := item_id(n) or "") in parts]
        placed = [p for p in members if not unplaced(layout, p)]
        why = (
            "no_footprints"
            if not members
            else "unplaced"
            if not placed
            else "below_min"
            if len(placed) < args.min_footprints
            else None
        )
        if why:
            skipped.append(SkippedSource(source=name, reason=why))
            continue
        rings = [ring for p in placed for ring in footprint_rings(p)]
        outline = outline_for(rings, args.shape, args.margin)
        index = str(len(planned) + 1)
        title = args.name_pattern.replace("{source}", name).replace("{index}", index)
        references = sorted((p.reference for p in placed), key=natural_key)
        planned.append(PlannedArea(title, name, references, outline, polygon_area(outline)))
    mark_overlaps(planned)
    replaced: list[ReplacedArea] = []
    if args.replace_existing:
        replaced = _replace(board, args, planned)
    return planned, skipped, replaced


def _replace(
    board: BoardDoc, args: GeneratePlacementRuleAreasInput, planned: list[PlannedArea]
) -> list[ReplacedArea]:
    """Keep the existing areas that already are as planned; replace the others of each source."""
    wanted = {a.source: a for a in planned}
    replaced: list[ReplacedArea] = []
    for node, placement in placement_areas(board):
        area = wanted.get(placement["source"])
        if placement["source_type"] != args.source or area is None:
            continue
        facts = ZONE.read(node)
        uuid = item_id(node) or ""
        same = (
            area.kept is None
            and facts["name"] == area.name
            and facts["layers"] == _LAYERS[args.layer]
            and not facts["cutouts"]
            and len(facts["outline"]) == len(area.outline)
            and all(
                math.dist(a, b) <= _SAME_MM
                for a, b in zip(facts["outline"], area.outline, strict=True)
            )
        )
        if same:
            area.kept = uuid
        else:
            replaced.append(ReplacedArea(uuid=uuid, name=facts["name"], source=area.source))
    return replaced


async def generate_placement_rule_areas(
    args: GeneratePlacementRuleAreasInput, ctx: ToolContext
) -> GeneratePlacementRuleAreasOutput:
    def planner(board: BoardDoc) -> Plan:
        areas, skipped, replaced = _area_plan(board, args, ctx)
        details = {"areas": areas, "skipped": skipped, "replaced": replaced}
        return Plan({}, [], None, None, details)

    def apply(_: ToolContext, edit: BoardEdit, plan: Plan) -> None:
        gone = {r.uuid for r in plan.details["replaced"]}
        edit.delete([n for n, _ in placement_areas(edit.board) if item_id(n) in gone])
        for area in plan.details["areas"]:
            if area.kept:
                uuids.append(area.kept)
                continue
            facts = {
                "name": area.name,
                "net": None,
                "layers": _LAYERS[args.layer],
                "outline": area.outline,
                "clearance": 0.0,
                "keepouts": dict.fromkeys(_KEEPOUTS, False),
                "placement": {"source_type": args.source, "source": area.source},
            }
            uuids.append(item_id(create(edit, "zone", facts, ctx.warn)) or "")

    uuids: list[str] = []
    settings = args.model_dump(
        exclude={"dry_run", "expected_plan_revision", "expected_revision", "board_source"}
    )
    plan, fields, _ = await run_planner(
        ctx, args, "generate_placement_rule_areas", settings, planner, apply
    )
    rows = [
        AreaRow(
            name=a.name,
            source_type=args.source,
            source=a.source,
            footprint_count=len(a.footprints),
            footprints=a.footprints,
            outline=[point(p) for p in a.outline],
            area=round(a.area, 3),
            overlaps_with=a.overlaps_with,
            status="unchanged" if a.kept else "new",
        )
        for a in plan.details["areas"]
    ]
    result = AreaPlan(
        areas=rows, skipped=plan.details["skipped"], replaced=plan.details["replaced"]
    )
    return GeneratePlacementRuleAreasOutput(
        plan=result, uuids=None if args.dry_run else uuids, **fields
    )
