# SPDX-License-Identifier: Apache-2.0
"""``fix_connectivity``: moves wire ends that just miss what they should touch (A-SCH-57)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.schematic.checks import (
    Target,
    WireEnd,
    dangling_ends,
    flagged,
    near_targets,
    new_joins,
    point_dict,
    refuse,
)
from open_kicad_mcp.kicad.schematic.connectivity import Pin, SheetGraph
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.kicad.schematic.wiring import Settled
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import Position, Sheet, expect_plan, xy
from .sheet import SheetInput, SheetOutput, near_target


class FixInput(SheetInput):
    snap_tolerance: Annotated[float, Field(gt=0, le=0.635)] = Field(
        0.05, description="How far (mm) a wire end may be moved."
    )
    dry_run: bool = Field(True, description="Plan only. Apply with false and the plan_revision.")
    expected_plan_revision: str | None = Field(
        None, description="The plan_revision of the dry run. Required to apply."
    )
    expected_revision: str | None = None


class FixTarget(Record):
    kind: Literal["pin", "label", "wire_end", "sheet_pin"]
    reference: str | None
    pin: str | None
    uuid: str
    text: str | None


class Fix(Record):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    wire_uuid: str
    end: Literal["start", "end"]
    origin: Position = Field(alias="from")
    to: Position
    distance: float
    target: FixTarget


class FixOutput(SheetOutput):
    fixes_found: int
    fixes: list[Fix]
    junctions_added: list[Position]
    junctions_removed: list[Position]
    plan_revision: str
    dry_run: bool
    applied: bool
    changed: bool


@dataclass(frozen=True)
class _Move:
    end: WireEnd
    target: Target

    def describe(self, sheet: Sheet) -> Fix:
        target = near_target(sheet, self.target)
        return Fix.model_validate(
            {
                "wire_uuid": self.end.wire.uuid,
                "end": self.end.end,
                "from": xy(self.end.at),
                "to": xy(self.target.at),
                "distance": target.distance,
                "target": target.model_dump(include=set(FixTarget.model_fields)),
            }
        )


def _targets(graph: SheetGraph, end: WireEnd, radius: int) -> list[Target]:
    other = end.wire.ends[1 if end.end == "start" else 0]
    return [
        target
        for target in near_targets(graph, end, radius)
        # Moving onto the wire's own other end, or onto a pin that is meant to stay open.
        if target.at != other
        and not (
            isinstance(target.item, Pin)
            and (target.item.pin.type == "no_connect" or flagged(graph, target.item))
        )
    ]


def _plan(sheet: Sheet, radius: int) -> list[_Move]:
    moves: list[_Move] = []
    ambiguous: list[dict[str, Any]] = []
    onto: dict[Point, set[Point]] = {}
    for end in dangling_ends(sheet.graph):
        targets = _targets(sheet.graph, end, radius)
        if len(targets) > 1:
            ambiguous.append(
                {
                    "wire_uuid": end.wire.uuid,
                    "end": end.end,
                    **xy(end.at),
                    "targets": [near_target(sheet, t).model_dump() for t in targets],
                }
            )
        # Two loose ends that only miss each other: one of them stays.
        elif targets and targets[0].at not in onto.get(end.at, ()):
            moves.append(_Move(end, targets[0]))
            onto.setdefault(targets[0].at, set()).add(end.at)
    if ambiguous:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(ambiguous)} wire ends are close to more than one target. Nothing was changed.",
            hint="Use a smaller snap_tolerance, or connect these ends by hand.",
            candidates=ambiguous,
        )
    return moves


async def fix_connectivity(args: FixInput, ctx: ToolContext) -> FixOutput:
    current = ""

    def plan(edit: SheetEdit) -> tuple[list[Fix], str, Settled]:
        nonlocal current
        current = edit.revision
        sheet = Sheet.of(edit)
        moves = _plan(sheet, to_units(args.snap_tolerance))
        fixes = [move.describe(sheet) for move in moves]
        revision = plan_revision(
            "fix_connectivity",
            {"snap_tolerance": args.snap_tolerance},
            {str(edit.path): edit.revision},
            [fix.model_dump() for fix in fixes],
        )
        if not args.dry_run:
            expect_plan(args.expected_plan_revision, revision)
        if not moves:
            return fixes, revision, Settled(edit.before)
        # The graph of the edit has the same wires in the same order as the one planned on.
        wires = edit.graph().wires
        for move in moves:
            twin = wires[sheet.graph.wires.index(move.end.wire)]
            _move_end(twin.node, move.end.end, move.target.at)
        edit.checks.append(_keep_nets_whole)
        return fixes, revision, edit.settle()

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        dry_run=args.dry_run,
    )
    fixes, revision, settled = result.value
    return FixOutput(
        revision=current if args.dry_run else result.sheet.revision,
        fixes_found=len(fixes),
        fixes=fixes,
        junctions_added=[Position(**xy(p)) for p in settled.junctions_added],
        junctions_removed=[Position(**xy(p)) for p in settled.junctions_removed],
        plan_revision=revision,
        dry_run=args.dry_run,
        applied=not args.dry_run,
        changed=result.changed and not args.dry_run,
    )


def _move_end(wire: Node, end: Literal["start", "end"], to: Point) -> None:
    pts = wire.find("pts")
    assert pts is not None
    corner = list(pts.find_all("xy"))[0 if end == "start" else -1]
    corner.set(0, mm(to[0]))
    corner.set(1, mm(to[1]))


def _keep_nets_whole(edit: SheetEdit) -> None:
    """A moved wire must not come off a label or junction on the middle of it."""
    refuse(
        [
            {
                "code": "connection_lost",
                "message": "The repair would move a wire off something on the middle of it.",
                "nets": sorted({t for g in broken.groups for t in g.texts}),
                "at": point_dict(broken.at),
            }
            for broken in new_joins(edit.graph(), edit.before)
        ],
        path=str(edit.path),
    )
