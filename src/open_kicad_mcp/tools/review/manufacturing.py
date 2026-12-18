# SPDX-License-Identifier: Apache-2.0
"""``audit_manufacturing``: a saved board against what a fab house can make (A-REV-07)."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import fab_houses
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.json_file import MISSING, get_at, read_json
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.sexpr import Node, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..config import store
from . import board_checks
from .board_checks import Found
from .model import (
    Counts,
    Diagnostic,
    Finding,
    NotChecked,
    Place,
    Severity,
    Status,
    count,
    order,
    warn_if_open,
)

NAME = "audit_manufacturing"
CLOSE_MM = 1.0
#: Differences below KiCad's own resolution of 1 nm are rounding.
_ROUNDING = 1e-6
_RULE = ("board", "design_settings", "rules", "min_track_width")

FabHouseChoice = Annotated[
    str | None,
    Field(
        description="jlcpcb, pcbway, oshpark or generic. Default: the project's preference, then "
        "the user's, then jlcpcb."
    ),
]


class ManufacturingInput(ToolInput):
    board: Annotated[str, Field(description="The .kicad_pcb file.")]
    fab_house: FabHouseChoice = None


class FabCapability(Record):
    min_track_width_mm: float


class Sides(Record):
    front: int
    back: int


class BoardCoverage(Record):
    board: str
    footprints: int
    pads: int
    tracks: int
    named_nets: int


class ManufacturingOutput(ToolOutput):
    audit: str = NAME
    status: Status
    coverage: BoardCoverage
    findings: list[Finding]
    counts: Counts
    diagnostics: list[Diagnostic]
    not_checked: list[NotChecked] = Field(description="Checks that were not made, and why.")
    fab_house: str
    fab_house_source: str = Field(description="argument, project_config, user_config or default.")
    fab_capability: FabCapability
    components: Sides
    min_track_width_on_board_mm: float | None


def resolve_fab_house(
    raw: str | None, document: Path, ctx: ToolContext
) -> tuple[fab_houses.FabHouse, str]:
    """The fab house for a board or schematic, and where the choice comes from (A-EXP-09)."""

    def stored(path: Path) -> Any:
        found = get_at(store.load(path).data, ("fab_constraints", "fab_house"))
        return None if found is MISSING else found

    if raw is not None:
        return fab_houses.choose([("argument", raw)])
    project = resolve_path(str(document.parent / ".okm" / "project.json"), ctx.settings)
    return fab_houses.choose(
        [
            ("project_config", stored(project)),
            ("user_config", stored(ctx.settings.data_dir / "config.json")),
        ]
    )


@dataclass
class BoardAudit:
    path: Path
    board: BoardDoc
    fab: fab_houses.FabHouse
    fab_source: str
    coverage: BoardCoverage
    findings: list[Finding] = field(default_factory=list[Finding])
    diagnostics: list[Diagnostic] = field(default_factory=list[Diagnostic])
    not_checked: list[NotChecked] = field(default_factory=list[NotChecked])
    sides: Sides = field(default_factory=lambda: Sides(front=0, back=0))
    narrowest: float | None = None

    def add(
        self,
        severity: Severity,
        code: str,
        message: str,
        recommendation: str,
        *,
        references: Sequence[str] = (),
        net: str | None = None,
        at: tuple[float, float] | None = None,
    ) -> None:
        self.findings.append(
            Finding(
                severity=severity,
                code=code,
                category=NAME,
                references=list(references),
                net=net,
                location=Place(x=at[0], y=at[1]) if at else None,
                message=message,
                recommendation=recommendation,
            )
        )

    def skip(self, check: str, reason: str) -> None:
        self.not_checked.append(NotChecked(check=check, reason=reason))

    @property
    def empty(self) -> bool:
        return not (self.coverage.footprints or self.coverage.tracks)

    @property
    def status(self) -> Status:
        return "partial" if self.diagnostics else "complete"


def _at(node: Node, head: str = "at") -> tuple[float, float]:
    found = node.find(head)
    if found is None:
        return (0.0, 0.0)
    return (found.get_float(0, 0) or 0.0, found.get_float(1, 0) or 0.0)


def _has_outline(board: BoardDoc) -> bool:
    if board.outline.geometry:
        return True
    return any(
        child.head.startswith("fp_")
        and child.head != "fp_text"
        and child.value_of("layer") == "Edge.Cuts"
        for footprint in board.footprints()
        for child in footprint.nodes()
    )


def manufacturing(
    path: Path, board: BoardDoc, fab: fab_houses.FabHouse, fab_source: str
) -> BoardAudit:
    footprints = board.footprints()
    tracks = [n for n in board.items() if n.head in ("segment", "arc")]
    audit = BoardAudit(
        path,
        board,
        fab,
        fab_source,
        BoardCoverage(
            board=str(path),
            footprints=len(footprints),
            pads=sum(sum(1 for _ in f.find_all("pad")) for f in footprints),
            tracks=len(tracks),
            named_nets=len(board.net_names()),
        ),
    )
    minimum = fab_houses.CAPABILITIES[fab].min_track_width_mm
    if not _has_outline(board):
        audit.add(
            "error",
            "missing_outline",
            "The board has no outline on Edge.Cuts.",
            "Draw a closed outline on Edge.Cuts.",
        )
    _tracks(audit, tracks, minimum)
    _rule(audit, minimum)
    _footprints(audit, footprints)
    _copper(audit, board)
    if not tracks:
        audit.skip("track_widths", "The board has no tracks.")
    if not footprints:
        audit.skip("footprints", "The board has no footprints.")
    return audit


def _copper(audit: BoardAudit, board: BoardDoc) -> None:
    checks: tuple[tuple[Callable[[BoardDoc], Iterable[Found]], Severity, str, str], ...] = (
        (
            board_checks.vias_in_pads,
            "warning",
            "via_in_pad",
            "Solder flows into an open via. Fill and cap the via, or move it out of the pad.",
        ),
        (
            board_checks.acid_traps,
            "info",
            "acid_trap",
            "An acute angle can trap etchant. Join the tracks at 90 degrees or more.",
        ),
        (
            board_checks.silk_over_pads,
            "warning",
            "silkscreen_over_pad",
            "Fabs clip silkscreen on pads. Move the silkscreen off the pad.",
        ),
    )
    for find, severity, code, recommendation in checks:
        for found in find(board):
            audit.add(
                severity,
                code,
                found.message,
                recommendation,
                references=sorted(found.references, key=natural_key),
                net=found.net,
                at=found.at,
            )
    audit.skip(
        "acid_traps_on_arcs_and_pads",
        "Only straight tracks that meet each other are judged, not arcs or tracks meeting pads.",
    )
    audit.skip(
        "silkscreen_text_over_pads",
        "Only silkscreen lines and shapes are judged. DRC's silk_over_copper check covers text "
        "where the project enables it.",
    )


def _tracks(audit: BoardAudit, tracks: list[Node], minimum: float) -> None:
    widths = [(float(t.value_of("width") or 0), t) for t in tracks]
    if not widths:
        return
    audit.narrowest, _ = min(widths, key=lambda w: w[0])
    narrow = sorted(
        ((w, t) for w, t in widths if w < minimum - _ROUNDING), key=lambda entry: entry[0]
    )
    if narrow:
        width, track = narrow[0]
        nets = sorted({n for _, t in narrow if (n := audit.board.net_of(t))})
        audit.add(
            "error",
            "track_below_fab_minimum",
            f"{len(narrow)} tracks are narrower than the {minimum:g} mm that {audit.fab} can make. "
            f"The narrowest is {width:g} mm wide. Nets: {', '.join(nets[:10]) or 'none'}.",
            f"Widen these tracks to at least {minimum:g} mm, or choose another fab house.",
            net=audit.board.net_of(track),
            at=_at(track, "start"),
        )


def _rule(audit: BoardAudit, minimum: float) -> None:
    project = audit.path.with_suffix(".kicad_pro")
    if not project.is_file():
        audit.skip("minimum_track_rule", "The board has no project file.")
        return
    try:
        rule = get_at(read_json(project), _RULE)
    except OkmError as exc:
        audit.diagnostics.append(
            Diagnostic(code="project_unreadable", message=exc.message, source=str(project))
        )
        return
    if isinstance(rule, bool) or not isinstance(rule, int | float) or rule <= 0:
        audit.skip(
            "minimum_track_rule",
            "The project sets no minimum track width, so DRC does not enforce one.",
        )
    elif rule < minimum - _ROUNDING:
        audit.add(
            "warning",
            "rule_below_fab_minimum",
            f"The project allows tracks of {rule:g} mm, but {audit.fab} needs {minimum:g} mm.",
            f"Set the minimum track width in the board setup to {minimum:g} mm or more.",
        )


def _footprints(audit: BoardAudit, footprints: list[Node]) -> None:
    back = sum(1 for f in footprints if f.value_of("layer") == "B.Cu")
    audit.sides = Sides(front=len(footprints) - back, back=back)
    if audit.sides.front and back:
        audit.add(
            "info",
            "two_sided_assembly",
            f"There are parts on both sides: {audit.sides.front} on the front, {back} on the back.",
            "Assembly on both sides costs more. Move the parts to one side if you can.",
        )
    # Only footprints in the same or a neighbouring 1 mm square can be closer than 1 mm.
    squares: dict[tuple[int, int], list[tuple[str, tuple[float, float]]]] = defaultdict(list)
    close: list[tuple[str, str, float, tuple[float, float]]] = []
    for footprint in footprints:
        at, name = _at(footprint), reference_of(footprint)
        column, row = math.floor(at[0] / CLOSE_MM), math.floor(at[1] / CLOSE_MM)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other, place in squares.get((column + dx, row + dy), ()):
                    distance = math.dist(at, place)
                    if distance < CLOSE_MM - _ROUNDING:
                        first, second = sorted((name, other), key=natural_key)
                        close.append((first, second, distance, at))
        squares[(column, row)].append((name, at))
    for first, second, distance, at in close:
        audit.add(
            "warning",
            "footprint_origins_close",
            f"The origins of {first} and {second} are {distance:.2f} mm apart. The footprints may "
            "overlap.",
            "Check that they are not placed on top of each other.",
            references=[first, second],
            at=at,
        )


def saved_board(path: Path, ctx: ToolContext) -> BoardDoc:
    board = BoardDoc.parse(read_bytes(path), file_revision, path=str(path))
    for code in board.info.warnings:
        ctx.warn(code, f"{path.name} is in a newer format than this server knows.")
    return board


def board_audit(raw: str, fab_house: str | None, ctx: ToolContext) -> BoardAudit:
    path = board_path(ctx, raw)
    fab, source = resolve_fab_house(fab_house, path, ctx)
    warn_if_open([path], ctx)
    return manufacturing(path, saved_board(path, ctx), fab, source)


async def audit_manufacturing(args: ManufacturingInput, ctx: ToolContext) -> ManufacturingOutput:
    audit = board_audit(args.board, args.fab_house, ctx)
    audit.findings.sort(key=order)
    return ManufacturingOutput(
        status=audit.status if not audit.empty else "failed",
        coverage=audit.coverage,
        findings=audit.findings,
        counts=count(audit.findings),
        diagnostics=audit.diagnostics,
        not_checked=audit.not_checked,
        fab_house=audit.fab,
        fab_house_source=audit.fab_source,
        fab_capability=FabCapability(
            min_track_width_mm=fab_houses.CAPABILITIES[audit.fab].min_track_width_mm
        ),
        components=audit.sides,
        min_track_width_on_board_mm=audit.narrowest,
    )
