# SPDX-License-Identifier: Apache-2.0
"""``validate_for_manufacturing``: a verdict that rests on evidence (A-EXP-14).

Blocked outranks fail, which outranks pass: a check that could not run never passes the board.
"""

from __future__ import annotations

from collections import Counter
from typing import Literal

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import fab_houses
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.drc import BoardCheck, check_board
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.live_copy import CheckedBoard, board_for_check
from open_kicad_mcp.kicad.safety import kicad_lock_path
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..review.manufacturing import BoardAudit, manufacturing, resolve_fab_house
from .cost import board_extent

Severity = Literal["error", "warning", "info", "blocked"]
_PARITY_REASON = (
    "KiCad could not compare the board with the schematic, so schematic parity was not checked."
)


class ReadinessInput(ToolInput):
    board: str = Field(description="The saved .kicad_pcb.")
    fab_house: str | None = Field(
        None, description="jlcpcb, pcbway, oshpark or generic. Default: the project's choice."
    )
    refill_zones: bool = Field(
        False, description="Refill zones for the check only. The saved board is never changed."
    )


class FabCapability(Record):
    min_track_width_mm: float


class Size(Record):
    width: float
    height: float


class BoardInfo(Record):
    footprint_count: int
    copper_layers: int
    net_count: int
    track_count: int
    outline_present: bool
    board_size_mm: Size | None


class DrcSummary(Record):
    ran: bool
    errors: int
    warnings: int
    unconnected_items: int
    schematic_parity: int | None
    categories_not_reported: list[str]


class Issue(Record):
    severity: Literal["error", "warning", "info"]
    code: str
    message: str
    fix: str
    blocked: bool = Field(default=False, description="The check could not be made.")


class ReadinessOutput(ToolOutput):
    verdict: Literal["READY", "NEEDS_REVIEW", "NOT_READY", "INCOMPLETE"]
    gate: Literal["pass", "fail", "blocked"]
    fab_house: str
    fab_house_source: str
    fab_capability: FabCapability
    board_info: BoardInfo
    drc: DrcSummary | None
    issues: list[Issue]
    summary: str
    checked_source: Literal["saved_file", "live_copy"] = Field(
        "saved_file",
        description="live_copy: a copy of the board open in KiCad, unsaved changes included.",
    )


def _issue(severity: Severity, code: str, message: str, fix: str) -> Issue:
    if severity == "blocked":
        return Issue(severity="error", code=code, message=message, fix=fix, blocked=True)
    return Issue(severity=severity, code=code, message=message, fix=fix)


#: The findings of the review domain's audit that bear on the verdict, under the names used here.
_AUDIT_CODES = {
    "missing_outline": "no_outline",
    "track_below_fab_minimum": "track_below_fab_minimum",
    "rule_below_fab_minimum": "rule_below_fab_minimum",
}


def _board_issues(audit: BoardAudit) -> list[Issue]:
    issues = [
        _issue(f.severity, code, f.message, f.recommendation)
        for f in audit.findings
        if (code := _AUDIT_CODES.get(f.code)) and f.severity in ("error", "warning", "info")
    ]
    board = audit.board
    if not board.footprints():
        issues.append(
            _issue(
                "error",
                "no_footprints",
                "The board has no footprints.",
                "Update the board from the schematic.",
            )
        )
    routed = any(n.head in ("segment", "arc", "via") for n in board.items())
    if len(board.net_names()) > 3 and not routed:
        issues.append(
            _issue("error", "unrouted", "The board has nets but no tracks.", "Route the board.")
        )
    return issues


def _drc_issues(result: BoardCheck) -> tuple[DrcSummary, list[Issue]]:
    issues: list[Issue] = []
    parity = result.categories["schematic_parity"]
    found = [*(result.categories["violations"] or ()), *(parity or ())]
    errors = [v for v in found if v.severity == "error"]
    warnings = [v for v in found if v.severity == "warning"]
    issues += [
        _issue(
            "error",
            "drc_error",
            f"DRC: {violation.description} ({violation.rule}).",
            "Fix it in KiCad, or exclude it there if it is intended.",
        )
        for violation in errors
    ]
    unconnected = result.categories["unconnected_items"] or ()
    if unconnected:
        issues.append(
            _issue(
                "error",
                "drc_unconnected",
                f"{len(unconnected)} connections are not routed.",
                "Route them.",
            )
        )
    if warnings:
        kinds = Counter(v.rule for v in warnings)
        listed = ", ".join(f"{rule} ({n})" for rule, n in sorted(kinds.items()))
        issues.append(
            _issue(
                "warning",
                "drc_warning",
                f"DRC gave {len(warnings)} warnings: {listed}.",
                "Review them in KiCad.",
            )
        )
    missing = [name for name, rows in result.categories.items() if rows is None]
    for name in missing:
        reason = _PARITY_REASON if name == "schematic_parity" else f"KiCad did not report {name}."
        issues.append(
            _issue(
                "blocked",
                "drc_category_not_reported",
                reason,
                "Give the board its schematic, or switch the check back on.",
            )
        )
    for code, message in result.gaps:
        missing.append(code)
        issues.append(
            _issue(
                "blocked",
                "drc_category_not_reported",
                message,
                "Refill zones (refill_zones: true) or fix the rules, then check again.",
            )
        )
    summary = DrcSummary(
        ran=True,
        errors=len(errors),
        warnings=len(warnings),
        unconnected_items=len(unconnected),
        schematic_parity=None if parity is None else len(parity),
        categories_not_reported=missing,
    )
    return summary, issues


async def _check(
    args: ReadinessInput,
    ctx: ToolContext,
    checked: CheckedBoard,
    fab: fab_houses.FabHouse,
    source: str,
) -> tuple[BoardDoc, BoardAudit, DrcSummary | None, list[Issue]]:
    """The board audit and the DRC, on the file that ``checked`` names."""
    board = BoardDoc.parse(read_bytes(checked.board), file_revision, path=str(checked.original))
    audit = manufacturing(checked.board, board, fab, source)
    issues = _board_issues(audit)
    drc = None
    try:
        result = await check_board(
            ctx.kicad.cli_runner(),
            checked.board,
            parity=True,
            refill=args.refill_zones,
            allowed_roots=ctx.settings.allowed_roots,
        )
    except OkmError as exc:
        issues.append(
            _issue(
                "blocked",
                "drc_not_run",
                f"DRC could not run: {checked.shown(exc.message)}",
                "Make kicad-cli available and check again.",
            )
        )
    else:
        result.gaps[:] = [(code, checked.shown(text)) for code, text in result.gaps]
        drc, found_issues = _drc_issues(result)
        issues += found_issues
    return board, audit, drc, issues


async def validate_for_manufacturing(args: ReadinessInput, ctx: ToolContext) -> ReadinessOutput:
    path = input_path(args.board, "board", ".kicad_pcb", ctx.settings)
    fab, source = resolve_fab_house(args.fab_house, path, ctx)
    async with board_for_check(ctx, path) as checked:
        if not checked.live and (checked.unsaved or kicad_lock_path(path).exists()):
            why = f" {checked.unsaved}" if checked.unsaved else ""
            message = f"KiCad has {path.name} open; the saved file was checked.{why}"
            ctx.warn("open_in_kicad", message)
        board, audit, drc, issues = await _check(args, ctx, checked, fab, source)
    if any(i.blocked for i in issues):
        verdict, gate = "INCOMPLETE", "blocked"
    elif any(i.severity == "error" for i in issues):
        verdict, gate = "NOT_READY", "fail"
    elif any(i.severity == "warning" for i in issues):
        verdict, gate = "NEEDS_REVIEW", "pass"
    else:
        verdict, gate = "READY", "pass"
    extent = board_extent(board)
    tracks = sum(1 for n in board.items() if n.head in ("segment", "arc", "via"))
    counts = Counter("blocked" if i.blocked else i.severity for i in issues)
    summary = f"{verdict}: " + (
        ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items())) or "no issues"
    )
    return ReadinessOutput(
        verdict=verdict,
        gate=gate,
        fab_house=fab,
        fab_house_source=source,
        fab_capability=FabCapability(
            min_track_width_mm=fab_houses.CAPABILITIES[fab].min_track_width_mm
        ),
        board_info=BoardInfo(
            footprint_count=len(board.footprints()),
            copper_layers=len(board.layers.copper),
            net_count=len(board.net_names()),
            track_count=tracks,
            outline_present=not any(f.code == "missing_outline" for f in audit.findings),
            board_size_mm=Size(width=round(extent.width_mm, 4), height=round(extent.height_mm, 4))
            if "no_outline" not in extent.warnings
            else None,
        ),
        drc=drc,
        issues=issues,
        summary=summary,
        checked_source=checked.source,
    )
