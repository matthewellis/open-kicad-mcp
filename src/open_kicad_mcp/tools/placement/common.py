# SPDX-License-Identifier: Apache-2.0
"""What the placement tools share: reading parts, DRC evidence, scores and the planner contract."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass
from itertools import combinations
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, Box, Point, edit_board, read_board
from open_kicad_mcp.kicad.board.access import BoardRead
from open_kicad_mcp.kicad.board.footprint_geometry import pad_box
from open_kicad_mcp.kicad.board.footprint_messages import changed_by_api, lost_by_api
from open_kicad_mcp.kicad.board.footprint_model import normal_angle
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, SourceEvidence, xy
from open_kicad_mcp.kicad.cli import run_drc
from open_kicad_mcp.kicad.placement.parts import Area, Layout, Part, overlap
from open_kicad_mcp.kicad.placement.score import (
    DrcEvidence,
    Score,
    has_open_question,
    score_layout,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

DrcMode = Literal["auto", "require", "off"]
References = Annotated[list[str] | None, Field(min_length=1, description="Default: all.")]
_DRC_TIMEOUT_S = 300


def bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


# Parts ------------------------------------------------------------------------------------------


def pick(layout: Layout, references: Sequence[str], field: str = "references") -> list[Part]:
    """The parts with these references, in this order. Each must exist once."""
    if len(set(references)) != len(references):
        twice = sorted({r for r in references if references.count(r) > 1})
        raise bad(field, "duplicate", f"Listed more than once: {', '.join(twice)}.")
    if missing := [r for r in references if r not in layout.by_reference]:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"Not on the board: {', '.join(missing)}.",
            what="footprint",
            name=missing[0],
            missing=missing,
            field=field,
        )
    for reference in references:
        if len(found := layout.by_reference[reference]) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{len(found)} footprints are called {reference}.",
                hint="Give each footprint its own reference first.",
                field=field,
            )
    return [layout.by_reference[r][0] for r in references]


def selected(layout: Layout, references: Sequence[str] | None) -> list[Part]:
    return layout.parts if references is None else pick(layout, references)


def pairs_with(parts: Sequence[Part], chosen: Sequence[Part]) -> list[tuple[Part, Part]]:
    """The pairs of ``parts`` that include a chosen part: the rest of the board is in the way."""
    ids = {id(p) for p in chosen}
    return [(a, b) for a, b in combinations(parts, 2) if id(a) in ids or id(b) in ids]


async def read_layout(ctx: ToolContext, board: str, source: Any) -> tuple[BoardRead, Layout]:
    read = await read_board(ctx, board, source)
    layout = Layout.read(read.board)
    if layout.skipped:
        ctx.warn(
            "footprints_skipped",
            f"{layout.skipped} footprints without a reference were left out.",
        )
    return read, layout


# Records ----------------------------------------------------------------------------------------


class BoxRecord(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float


def box_record(box: Box) -> BoxRecord:
    return BoxRecord(**{k: round(v, 3) for k, v in vars(box).items()})


class Region(ToolInput):
    """A rectangle in mm; y points down."""

    x1: float = Field(allow_inf_nan=False)
    y1: float = Field(allow_inf_nan=False)
    x2: float = Field(allow_inf_nan=False)
    y2: float = Field(allow_inf_nan=False)

    def box(self, field: str) -> Box:
        box = Box(
            min(self.x1, self.x2),
            min(self.y1, self.y2),
            max(self.x1, self.x2),
            max(self.y1, self.y2),
        )
        if box.width <= 0 or box.height <= 0:
            raise bad(field, "empty_region", "The rectangle has no area.")
        return box


class XYPoint(Record):
    x: float
    y: float


# DRC evidence -----------------------------------------------------------------------------------


class DrcInfo(Record):
    ran: bool
    kicad_cli_version: str | None = None
    rules_source: Literal["saved_project"] = "saved_project"
    reason: str = Field(description="Why DRC ran or did not.")


async def drc_evidence(
    ctx: ToolContext, read: BoardRead, layout: Layout, mode: DrcMode
) -> tuple[DrcEvidence | None, DrcInfo]:
    """KiCad's own view of the courtyards and the board edge, when it is wanted and possible."""
    if mode == "off":
        return None, DrcInfo(ran=False, reason="drc_evidence is off.")
    rules = read.path.with_suffix(".kicad_dru")
    custom = rules.is_file() and "courtyard" in rules.read_text("utf-8", "replace").lower()
    if mode == "auto" and not custom and not has_open_question(layout):
        return None, DrcInfo(ran=False, reason="The boxes leave nothing for DRC to settle.")
    # run_drc refuses a creepage rule without a closed outline, on which kicad-cli would hang.
    try:
        return await _run(ctx, read, layout)
    except OkmError as exc:
        if mode == "require":
            raise
        return None, DrcInfo(ran=False, reason=f"DRC could not run: {exc.message}")


async def _run(ctx: ToolContext, read: BoardRead, layout: Layout) -> tuple[DrcEvidence, DrcInfo]:
    runner = ctx.kicad.cli_runner()
    version = await ctx.kicad.cli_version()
    with tempfile.TemporaryDirectory(prefix="okm-place-") as folder:
        path = Path(folder) / read.path.name
        path.write_bytes(read.board.document.to_bytes())
        for suffix in (".kicad_pro", ".kicad_dru"):
            side = read.path.with_suffix(suffix)
            if side.is_file():
                shutil.copyfile(side, path.with_suffix(suffix))
        report, _ = await run_drc(
            runner,
            path,
            extra_args=["--severity-error", "--severity-warning"],
            timeout_s=_DRC_TIMEOUT_S,
        )
    owners = {p.uuid: p.reference for p in layout.parts}
    for part in layout.parts:
        owners.update({pad.node.value_of("uuid") or "": part.reference for pad in part.pads})
    evidence = DrcEvidence(set(), set())
    for violation in report.violations or ():
        if violation.excluded:
            continue
        names = {owners[i.uuid] for i in violation.items if i.uuid in owners}
        if violation.rule == "courtyards_overlap" and len(names) == 2:
            evidence.overlaps.add(frozenset(names))
        elif violation.rule in ("copper_edge_clearance", "edge_clearance", "silk_edge_clearance"):
            evidence.edge.update(names)
    source = "the live snapshot" if read.source == "live" else "the saved file"
    return evidence, DrcInfo(ran=True, kicad_cli_version=version, reason=f"DRC ran on {source}.")


# Scores -----------------------------------------------------------------------------------------


class HardFailure(Record):
    kind: Literal["courtyard_overlap", "outside_outline"]
    references: list[str]
    detail: str
    evidence: Literal["drc", "geometry"]


class Deduction(Record):
    kind: Literal["courtyard_overlap", "outside_outline", "connector_edge", "decoupling"]
    points: int
    references: list[str]
    detail: str


class Candidate(Record):
    references: list[str]
    overlap_area: float


class Unsettled(Record):
    kind: str
    references: list[str]
    detail: str


class ConnectorEdge(Record):
    reference: str
    edge_distance: float


class DecouplingAssociation(Record):
    reference: str
    value: str
    ic: str
    qualifying_net: str
    net_reference_count: int
    distance: float
    limit: float
    status: Literal["within_limit", "interface_filter", "too_far"]


class UnprovenCap(Record):
    reference: str
    value: str
    reason: Literal["no_nets", "ground_only", "fanout_exceeded", "no_ic_on_net"]


class FilterCap(Record):
    reference: str
    value: str
    connector: str
    connector_distance: float
    limit: float


Verdict = Literal["hard_fail", "needs_evidence", "outline_missing", "outline_unproven", "pass"]


class ScoreFields(ToolOutput):
    verdict: Verdict
    score: int
    outline_shape: Literal["rectangular", "unproven", "missing"]
    hard_failures: list[HardFailure]
    deductions: list[Deduction]
    courtyard_candidates: list[Candidate] = Field(
        description="Box overlaps that KiCad's DRC does not report, so no failure."
    )
    needs_evidence: list[Unsettled]
    connector_edges: list[ConnectorEdge]
    decoupling_associations: list[DecouplingAssociation]
    uncoupled_caps: list[str] = Field(description="Capacitors without an IC to serve.")
    unproven_decoupling_caps: list[UnprovenCap]
    interface_filter_caps: list[FilterCap]
    footprints_scored: int
    footprints_skipped: int


def score_fields(score: Score, layout: Layout) -> dict[str, Any]:
    return {
        "verdict": score.verdict,
        "score": score.score,
        "outline_shape": score.outline_shape,
        "hard_failures": [HardFailure(**vars(f)) for f in score.hard_failures],
        "deductions": [
            Deduction(kind=f.kind, points=p, references=f.references, detail=f.detail)  # type: ignore[arg-type]
            for p, f in score.deductions
        ],
        "courtyard_candidates": [Candidate(references=r, overlap_area=a) for r, a in score.cleared],
        "needs_evidence": [
            Unsettled(kind=f.kind, references=f.references, detail=f.detail)
            for f in score.needs_evidence
        ],
        "connector_edges": [
            ConnectorEdge(reference=r, edge_distance=d) for r, d in score.connector_edges
        ],
        "decoupling_associations": [DecouplingAssociation(**vars(a)) for a in score.associations],
        "uncoupled_caps": [r for r, _, _ in score.unproven_caps],
        "unproven_decoupling_caps": [
            UnprovenCap(reference=r, value=v, reason=why)  # type: ignore[arg-type]
            for r, v, why in score.unproven_caps
        ],
        "interface_filter_caps": [
            FilterCap(reference=r, value=v, connector=j, connector_distance=d, limit=lim)
            for r, v, j, d, lim in score.filter_caps
        ],
        "footprints_scored": len(layout.parts),
        "footprints_skipped": layout.skipped,
    }


# Planners ---------------------------------------------------------------------------------------


class BlockingReason(Record):
    code: str
    references: list[str]
    detail: str


@dataclass
class Plan:
    """A planner's answer. ``moves`` maps footprint UUIDs to a position and rotation."""

    moves: dict[str, tuple[Point, float]]
    blocking: list[BlockingReason]
    before: Score | None
    after: Score | None
    #: What else the tool reports; also part of the plan revision.
    details: dict[str, Any] = field(default_factory=dict[str, Any])

    @property
    def status(self) -> Literal["applicable", "blocked"]:
        return "blocked" if self.blocking else "applicable"


class PlannerInput(BoardReadInput):
    dry_run: bool = Field(True, description="Plan only. Apply with false and the plan_revision.")
    expected_plan_revision: str | None = Field(
        None, description="The plan_revision of a dry run. Required to apply."
    )


class PlanOutput(ToolOutput):
    """On a dry run ``source`` is where the board was read from; on apply, where it changed."""

    source: Literal["live", "saved_file", "file"]
    source_evidence: SourceEvidence | None = None
    sources: dict[str, str] | None = None
    revision: str
    plan_status: Literal["applicable", "blocked"]
    blocking_reasons: list[BlockingReason]
    plan_revision: str
    dry_run: bool
    score_after: int | None = None
    verdict_after: Verdict | None = None
    changed: bool | None = None
    fallback_reason: dict[str, str] | None = None
    undo: dict[str, Any] | None = None
    saved: bool | None = None


class ScoredPlan(PlanOutput):
    score_before: int
    score_after_plan: int
    verdict_after_plan: Verdict


Planner = Callable[[BoardDoc], Plan]


def finish_plan(
    layout: Layout,
    moves: dict[str, tuple[Point, float]],
    blocking: list[BlockingReason],
    details: dict[str, Any],
) -> Plan:
    """Score before and after; ``moves`` are by UUID."""
    before = score_layout(layout)
    after = score_layout(layout.moved(moves)) if moves else before
    return Plan(moves, blocking, before, after, details)


async def run_planner(
    ctx: ToolContext,
    args: PlannerInput,
    tool: str,
    options: dict[str, Any],
    planner: Planner,
    apply_plan: Callable[[ToolContext, BoardEdit, Plan], None] | None = None,
) -> tuple[Plan, dict[str, Any], BoardDoc | None]:
    """Plan, or apply the plan that a dry run showed. Returns the plan, output fields and the
    board after an apply (None on a dry run)."""

    def revision(plan: Plan, board: BoardDoc) -> str:
        moves = {
            u: [round(p[0], 3), round(p[1], 3), round(r, 1)] for u, (p, r) in plan.moves.items()
        }
        body = {"moves": moves, "blocking": plain(plan.blocking), "details": plain(plan.details)}
        return plan_revision(tool, options, {"board": board.revision}, body)

    if args.dry_run:
        read = await read_board(ctx, args.board, args.board_source)
        plan = planner(read.board)
        return plan, {**read.fields(), **_plan_fields(plan, revision(plan, read.board), True)}, None
    if args.expected_plan_revision is None:
        raise bad(
            "expected_plan_revision",
            "plan_revision_required",
            "Applying needs the plan_revision of a dry run.",
        )
    made: list[tuple[Plan, str]] = []

    def apply(edit: BoardEdit) -> None:
        plan = planner(edit.board)
        current = revision(plan, edit.board)
        made.append((plan, current))
        if current != args.expected_plan_revision:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                "The board or the plan changed since the dry run. Make a new dry run.",
                reason="plan_revision_mismatch",
                current_plan_revision=current,
            )
        if plan.blocking:
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"The plan is blocked: {plan.blocking[0].detail} Nothing was changed.",
                reason=plan.blocking[0].code,
                reasons=[b.model_dump() for b in plan.blocking],
            )
        (apply_plan or _move)(ctx, edit, plan)

    expected = getattr(args, "expected_revision", None)
    result = await edit_board(ctx, args.board, apply, operation=tool, expected_revision=expected)
    plan, current = made[-1]
    fields = {**_plan_fields(plan, current, False), **result.fields()}
    if plan.moves:
        after = score_layout(Layout.read(result.board))
        fields |= {"score_after": after.score, "verdict_after": after.verdict}
    return plan, fields, result.board


def _plan_fields(plan: Plan, revision: str, dry_run: bool) -> dict[str, Any]:
    return {
        "plan_status": plan.status,
        "blocking_reasons": plan.blocking,
        "plan_revision": revision,
        "dry_run": dry_run,
    } | (
        {
            "score_before": plan.before.score,
            "score_after_plan": plan.after.score,
            "verdict_after_plan": plan.after.verdict,
        }
        if plan.before and plan.after
        else {}
    )


def _move(ctx: ToolContext, edit: BoardEdit, plan: Plan) -> None:
    altered: set[str] = set()
    for uuid, (position, rotation) in plan.moves.items():
        node = edit.board.item(uuid)
        assert node is not None
        if edit.live:
            if lost := lost_by_api(node, edit.version):
                raise OkmError(
                    ErrorKind.PLAN_BLOCKED,
                    f"KiCad's API would lose {lost}. Nothing was changed.",
                    reason="api_unrepresentable_footprint",
                    hint="Close the board in KiCad and retry.",
                )
            altered.update(changed_by_api(node))
        edit.update(node, {"position": position, "rotation": normal_angle(rotation)})
    if altered:
        ctx.warn(
            "api_rewrite_lossy",
            f"KiCad's API does not keep every detail: {'; '.join(sorted(altered))}.",
        )


def point(p: Point) -> XYPoint:
    return XYPoint(**xy(p))


def conflicts(layout: Layout, moved: set[str], areas: Sequence[Area]) -> list[BlockingReason]:
    """Moved parts in a rule area that forbids them, or over through pads on the other side."""
    found: list[BlockingReason] = []
    for part in layout.parts:
        if part.uuid not in moved:
            continue
        for area in areas:
            if area.owner not in moved and area.meets(part):
                name = f" {area.name}" if area.name else ""
                detail = f"{part.reference} would be in rule area{name}, which forbids it."
                found.append(
                    BlockingReason(code="in_keepout", references=[part.reference], detail=detail)
                )
        for other in layout.parts:
            if other is part or other.side == part.side:
                continue
            through = Box.union(pad_box(p) for p in other.pads if p.through)
            mine = part.blocks.get(part.side)
            if through and mine and overlap(mine, through):
                detail = (
                    f"{part.reference} would sit on the through-hole pads of {other.reference}."
                )
                found.append(
                    BlockingReason(
                        code="hits_through_pads",
                        references=[part.reference, other.reference],
                        detail=detail,
                    )
                )
    return found


def plain(value: Any) -> Any:
    """Records and dataclasses as JSON values, for plan revisions."""
    if isinstance(value, Record):
        return value.model_dump(mode="json", by_alias=True)
    if is_dataclass(value) and not isinstance(value, type):
        return plain(asdict(value))
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, float):
        return round(value, 6)
    return value
