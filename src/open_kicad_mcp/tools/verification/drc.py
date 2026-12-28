# SPDX-License-Identifier: Apache-2.0
"""``run_drc`` and ``get_drc_violations``: KiCad's design rules check (A-VER-04 to A-VER-07)."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.board import board_path, open_live_board
from open_kicad_mcp.kicad.board.access import SETTLE_S
from open_kicad_mcp.kicad.board.schemas import BoardPath
from open_kicad_mcp.kicad.drc import (
    CATEGORIES,
    BoardCheck,
    Category,
    Owner,
    check_board,
    owners,
    revisions_of,
)
from open_kicad_mcp.kicad.export import explain_newer_format, input_path
from open_kicad_mcp.kicad.ipc import outcome_uncertain
from open_kicad_mcp.kicad.live_copy import (
    UNSAVED,
    CheckedBoard,
    board_for_check,
    same_board,
    saved_board,
    unsaved_work,
)
from open_kicad_mcp.kicad.netclasses import read_project
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import MODE_ALLOWS, Record, ToolInput, ToolOutput

from .common import RANKS, CheckTimeout, Point, Severity, point, report_path
from .exclusions import ExclusionEntry, HiddenStatus, judge

__all__ = ["unsaved_work"]

CheckedSource = Literal["saved_file", "live_copy"]


class _DrcOptions(ToolInput):
    board: BoardPath
    refill_zones: bool = Field(
        True, description="Refill zones for the check only. Needs a kicad-cli from KiCad 10."
    )
    schematic_parity: bool = Field(
        True, description="Also compare with the schematic beside the board."
    )
    sync_live_board: bool = Field(
        False, description="First let KiCad save the board that it has open."
    )
    timeout_seconds: CheckTimeout = 600


class RunDrcInput(_DrcOptions):
    severity: Severity = Field("warning", description="Lowest severity to return.")
    limit: Annotated[int, Field(ge=0, le=100_000, description="Most violations to return.")] = 50
    include_exclusions: bool = Field(
        False, description="Also return violations that the project excludes, and judge each entry."
    )
    output: str | None = Field(
        None, description="Also write the result with every violation to this JSON file."
    )


class GetDrcViolationsInput(_DrcOptions):
    from_report: str | None = Field(
        None, description="Read an output file of run_drc instead of running the check."
    )
    allow_stale_report: bool = Field(
        False, description="Accept a report although the board, its settings or rules changed."
    )
    severity: Literal["error", "warning", "info", "all"] = Field(
        "all", description="Lowest severity to return."
    )
    rules: list[str] | None = Field(None, description="Only these rules, such as clearance.")
    categories: list[Category] | None = None
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int | None, Field(ge=0)] = None


class ItemOwner(Record):
    kind: Literal["board", "footprint"]
    reference: str | None = None
    uuid: str | None = None


class DrcItem(Record):
    description: str
    uuid: str | None
    pos: Point | None
    ownership_status: Literal["resolved", "uuid_missing", "not_found", "ambiguous", "unavailable"]
    item_kind: str | None = None
    layer: str | None = None
    owner: ItemOwner | None = None


class DrcViolation(Record):
    category: Category
    rule: str
    severity: str
    description: str
    pos: Point | None = Field(description="The first item's position, in mm.")
    items: list[DrcItem]


class HiddenDrcViolation(DrcViolation):
    exclusion_status: HiddenStatus


class DrcExclusions(Record):
    count: int
    entries: list[ExclusionEntry]
    hidden_violations: list[HiddenDrcViolation]


class ParityDiagnostic(Record):
    expected_schematic: str
    exists: bool


class CheckedRevisions(Record):
    """Files that decide the result. Null: there was no such file."""

    board: str | None
    project: str | None
    rules: str | None
    schematic: str | None = Field(description="Of every sheet together, when parity was checked.")


class SyncEvidence(Record):
    board_state: Literal["live_saved"]
    detail: str
    saved_revision: str


class DrcOutput(ToolOutput):
    board: str
    status: Literal["clean", "violations", "incomplete"] = Field(
        description="incomplete: something was not checked; the warnings say what."
    )
    total_violations: int = Field(description="All categories, before any filter.")
    design_rule_violations: int | None
    unconnected_items: int | None
    schematic_parity: int | None = Field(description="Null: not checked.")
    categories_not_reported: list[Category]
    schematic_parity_diagnostic: ParityDiagnostic | None
    by_rule: dict[str, int] = Field(description="Before any filter.")
    excluded_count: int = Field(description="Violations hidden by the project's exclusions.")
    disabled_checks: list[str] = Field(
        description="Checks that the project ignores but KiCad makes by default."
    )
    error_count: int
    warning_count: int
    filtered_count: int
    shown: int
    truncated: bool
    violations: list[DrcViolation]
    exclusions: DrcExclusions | None = None
    zones_refilled: bool
    zone_refill_note: str
    checked_source: CheckedSource = Field(
        "saved_file",
        description="live_copy: a copy of the board open in KiCad, unsaved changes included.",
    )
    live_board_synced: bool
    source_evidence: SyncEvidence | None = None
    board_revision: str
    checked_revisions: CheckedRevisions
    kicad_cli_version: str
    report_kicad_version: str | None
    output: str | None = None


class GetDrcViolationsOutput(DrcOutput):
    report_source: Literal["fresh_run", "report_file"]
    report_board_revision: str


# The board in KiCad ---------------------------------------------------------------------------


async def _sync(ctx: ToolContext, raw: str) -> SyncEvidence:
    """Let KiCad save the board and prove that the file now holds it (A-VER-04)."""
    if "write" not in MODE_ALLOWS[ctx.settings.mode]:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"sync_live_board saves the board, which {ctx.settings.mode} mode does not allow.",
            reason="mode",
            mode=ctx.settings.mode,
        )
    live = await open_live_board(ctx, raw)
    expected = await live.snapshot()
    await live.command(lambda b: b.save(), operation="save_board", capability="ipc_board_save")
    deadline = time.monotonic() + SETTLE_S
    while True:
        try:
            saved = saved_board(live.path)
            if same_board(saved, expected):
                break
        except OkmError:
            pass  # KiCad may still be writing
        if time.monotonic() > deadline:
            error = outcome_uncertain("save_board", "readback_mismatch")
            error.message = (
                "KiCad was asked to save the board, but the file does not hold what KiCad shows. "
                "DRC was not run."
            )
            raise error
        await asyncio.sleep(0.1)
    return SyncEvidence(
        board_state="live_saved",
        detail="KiCad saved the board, and the file holds what KiCad shows.",
        saved_revision=saved.revision,
    )


# Presenting a check ---------------------------------------------------------------------------


def _item(item: cli.ReportItem, index: dict[str, list[Owner]]) -> DrcItem:
    facts: dict[str, Any] = {
        "description": item.description,
        "uuid": item.uuid,
        "pos": point(item.pos),
    }
    if not item.uuid:
        return DrcItem(**facts, ownership_status="uuid_missing")
    found = index.get(item.uuid.lower(), [])
    if len(found) != 1:
        return DrcItem(**facts, ownership_status="ambiguous" if found else "not_found")
    owner = found[0]
    part = ItemOwner(kind="footprint", reference=owner.reference, uuid=owner.footprint_uuid)
    return DrcItem(
        **facts,
        ownership_status="resolved",
        item_kind=owner.kind,
        layer=owner.layer,
        owner=ItemOwner(kind="board") if owner.reference is None else part,
    )


def _facts(
    category: str, violation: cli.Violation, index: dict[str, list[Owner]]
) -> dict[str, Any]:
    return {
        "category": category,
        "rule": violation.rule,
        "severity": violation.severity,
        "description": violation.description,
        "pos": point(violation.pos),
        "items": [_item(i, index) for i in violation.items],
    }


def _exclusions(check: BoardCheck, index: dict[str, list[Owner]]) -> tuple[DrcExclusions, bool]:
    try:
        project, _ = read_project(check.path.with_suffix(".kicad_pro"))
        settings: Any = (project.get("board") or {}).get("design_settings") or {}
        stored: Any = settings.get("drc_exclusions") or []
        stored = stored if isinstance(stored, list) else None  # pyright: ignore
    except (OkmError, AttributeError):
        stored = [] if check.revisions["project"] is None else None
    hidden = [(name, v) for name in CATEGORIES for v in check.hidden[name]]
    judged = judge([v for _, v in hidden], stored, True)
    rows = [
        HiddenDrcViolation(**_facts(name, v, index), exclusion_status=status)
        for (name, v), status in zip(hidden, judged.statuses, strict=True)
    ]
    result = DrcExclusions(
        count=len(judged.entries), entries=judged.entries, hidden_violations=rows
    )
    return result, judged.complete


def _shown_error(exc: OkmError, source: CheckedBoard) -> None:
    """Point an error at the user's board, not at the private copy."""
    exc.message = source.shown(exc.message)
    if exc.hint is not None:
        exc.hint = source.shown(exc.hint)
    for key, value in exc.fields.items():
        if isinstance(value, str):
            exc.fields[key] = source.shown(value)


@asynccontextmanager
async def checked(
    ctx: ToolContext,
    path: Path,
    *,
    parity: bool,
    refill: bool,
    timeout: int,
    live: bool = True,
    synced: bool = False,
) -> AsyncIterator[tuple[BoardCheck, CheckedBoard]]:
    """One guarded DRC with its gaps as warnings, on a copy of the board open in KiCad when there
    is one. The copy's files stay there until the block ends. ``synced``: the caller has just
    proved that the saved file holds what KiCad shows, so it is checked as it is."""
    runner = ctx.kicad.cli_runner()
    async with _just_saved(path) if synced else board_for_check(ctx, path, live=live) as source:
        try:
            result = await check_board(
                runner,
                source.board,
                parity=parity,
                refill=refill,
                timeout_s=timeout,
                allowed_roots=ctx.settings.allowed_roots,
            )
        except OkmError as exc:
            await explain_newer_format(exc, source.board, cli.CliProbe(runner.path))
            _shown_error(exc, source)
            raise
        if source.unsaved:
            result.gaps.append((UNSAVED, source.unsaved))
        result.gaps[:] = [(code, source.shown(text)) for code, text in result.gaps]
        result.notes[:] = [(code, source.shown(text)) for code, text in result.notes]
        yield result, source


@asynccontextmanager
async def _just_saved(path: Path) -> AsyncIterator[CheckedBoard]:
    # Comparing with KiCad once more would only repeat the proof, and could fail on a slow reply.
    real = path.resolve()
    yield CheckedBoard(real, real, "saved_file")


async def check(
    ctx: ToolContext, path: Path, *, parity: bool, refill: bool, timeout: int, live: bool = True
) -> tuple[BoardCheck, CheckedBoard]:
    """Like :func:`checked`, for a caller that needs nothing from the copy's folder."""
    async with checked(
        ctx, path, parity=parity, refill=refill, timeout=timeout, live=live
    ) as found:
        return found


async def _fresh(args: _DrcOptions, ctx: ToolContext, exclusions: bool = False) -> DrcOutput:
    """Run the check and return everything it found, unfiltered."""
    path = board_path(ctx, args.board)
    ctx.kicad.cli_runner()  # refuse before KiCad saves anything
    evidence = await _sync(ctx, args.board) if args.sync_live_board else None
    try:
        # After a sync the file holds what KiCad shows, so it is checked itself.
        async with checked(
            ctx,
            path,
            parity=args.schematic_parity,
            refill=args.refill_zones,
            timeout=args.timeout_seconds,
            synced=evidence is not None,
        ) as (result, source):
            return _present(result, source, ctx, evidence, exclusions)
    except OkmError as exc:
        if evidence is not None:
            exc.fields["source_evidence"] = evidence.model_dump()
        raise


def _present(
    check: BoardCheck,
    source: CheckedBoard,
    ctx: ToolContext,
    evidence: SyncEvidence | None,
    exclusions: bool,
) -> DrcOutput:
    index = owners(check.board) if any(check.categories.values()) or exclusions else {}
    found = [(name, v) for name in CATEGORIES for v in check.categories[name] or ()]
    hidden = None
    if exclusions:
        hidden, complete = _exclusions(check, index)
        if not complete:
            check.gaps.append(
                ("exclusions_unverified", "Some exclusions could not be matched with a violation.")
            )
    for code, message in (*check.gaps, *check.notes):
        ctx.warn(code, message)
    counts = {n: None if rows is None else len(rows) for n, rows in check.categories.items()}
    schematic = source.original.with_suffix(".kicad_sch")
    diagnostic = None
    if check.parity and counts["schematic_parity"] is None:
        diagnostic = ParityDiagnostic(expected_schematic=str(schematic), exists=schematic.is_file())
    severities = Counter(v.severity for _, v in found)
    return DrcOutput(
        board=str(source.original),
        status=check.status,
        total_violations=len(found),
        design_rule_violations=counts["violations"],
        unconnected_items=counts["unconnected_items"],
        schematic_parity=counts["schematic_parity"],
        categories_not_reported=[n for n in CATEGORIES if counts[n] is None],
        schematic_parity_diagnostic=diagnostic,
        by_rule=dict(sorted(Counter(v.rule for _, v in found).items())),
        excluded_count=sum(map(len, check.hidden.values())),
        disabled_checks=list(check.disabled),
        error_count=severities["error"],
        warning_count=severities["warning"],
        filtered_count=len(found),
        shown=len(found),
        truncated=False,
        violations=[DrcViolation(**_facts(name, v, index)) for name, v in found],
        exclusions=hidden,
        zones_refilled=check.zones_refilled,
        zone_refill_note=check.refill_note,
        checked_source=source.source,
        live_board_synced=evidence is not None,
        source_evidence=evidence,
        board_revision=check.revisions["board"] or "",
        checked_revisions=CheckedRevisions(**check.revisions),
        kicad_cli_version=check.cli_version,
        report_kicad_version=check.report.kicad_version,
        warnings=ctx.warnings,
    )


def _filtered(
    full: DrcOutput,
    severity: str,
    limit: int | None,
    *,
    offset: int = 0,
    rules: list[str] | None = None,
    categories: list[Category] | None = None,
) -> dict[str, Any]:
    least = RANKS.get(severity, 0)
    matching = [
        v
        for v in full.violations
        if RANKS.get(v.severity, 2) >= least
        and (rules is None or v.rule in rules)
        and (categories is None or v.category in categories)
    ]
    rows = matching[offset:] if limit is None else matching[offset : offset + limit]
    levels = Counter(v.severity for v in matching)
    return {
        "error_count": levels["error"],
        "warning_count": levels["warning"],
        "filtered_count": len(matching),
        "shown": len(rows),
        "truncated": offset + len(rows) < len(matching),
        "violations": rows,
        "warnings": [],  # the server adds the context's warnings
    }


async def run_drc(args: RunDrcInput, ctx: ToolContext) -> DrcOutput:
    target = None if args.output is None else report_path(args.output, ctx)
    full = await _fresh(args, ctx, args.include_exclusions)
    full.output = None if target is None else str(target)
    if target is not None:
        try:
            cli.publish_data(full.model_dump_json(indent=2).encode() + b"\n", target)
        except OkmError as exc:
            if full.source_evidence is not None:
                exc.fields["source_evidence"] = full.source_evidence.model_dump()
                exc.hint = "KiCad has saved the board already. Retry without sync_live_board."
            raise
    return full.model_copy(update=_filtered(full, args.severity, args.limit))


# Earlier reports ------------------------------------------------------------------------------


async def _read_report(args: GetDrcViolationsInput, ctx: ToolContext) -> DrcOutput:
    path = input_path(args.from_report or "", "from_report", ".json", ctx.settings)
    board = board_path(ctx, args.board)
    try:
        report = DrcOutput.model_validate_json(read_bytes(path))
    except ValidationError as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not an output file of run_drc.",
            field="from_report",
            reason="not_a_drc_report",
        ) from exc
    if Path(report.board) != board:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is about another board, {report.board}.",
            field="from_report",
            reason="report_of_another_board",
        )
    # A report of a live copy is compared with a new copy, one of the saved file with the file.
    async with board_for_check(ctx, board, live=report.checked_source == "live_copy") as source:
        now = revisions_of(
            source.board,
            with_schematic=report.checked_revisions.schematic is not None,
            allowed_roots=ctx.settings.allowed_roots,
        )
    then = report.checked_revisions.model_dump()
    changed = [name for name, revision in then.items() if now[name] != revision]
    if changed:
        message = f"Since this report, these changed: {', '.join(changed)}."
        if not args.allow_stale_report:
            raise OkmError(
                ErrorKind.STALE_TARGET,
                message,
                reason="stale_report",
                hint="Run the check again, or pass allow_stale_report.",
                expected_revision=report.board_revision,
                current_revision=now["board"],
                changed=changed,
            )
        # An old result says nothing about the board as it is now.
        report.status = "incomplete"
        ctx.warn("stale_report", message)
    for notice in report.warnings:
        ctx.warn(notice.code, notice.message)
    if source.unsaved:
        report.status = "incomplete"
        source.warn(ctx)
    return report


async def get_drc_violations(args: GetDrcViolationsInput, ctx: ToolContext) -> DrcOutput:
    if args.from_report is None:
        full, source = await _fresh(args, ctx), "fresh_run"
    else:
        if args.sync_live_board:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "sync_live_board needs a new run. Leave out from_report.",
                field="sync_live_board",
                reason="one_of",
            )
        full, source = await _read_report(args, ctx), "report_file"
    chosen = _filtered(
        full,
        args.severity,
        args.limit,
        offset=args.offset,
        rules=args.rules,
        categories=args.categories,
    )
    facts = {name: getattr(full, name) for name in DrcOutput.model_fields}
    return GetDrcViolationsOutput(
        **{**facts, **chosen},
        report_source=source,
        report_board_revision=full.board_revision,
    )
