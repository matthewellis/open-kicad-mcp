# SPDX-License-Identifier: Apache-2.0
"""``apply_specctra_ses`` and ``autoroute``: import a routed session behind a DRC gate.

The gate runs on a candidate copy of the board with the imported copper, before KiCad or the
board file is touched. Only a candidate that passes is committed, so a failed gate leaves
nothing to roll back (A-RTE-18).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import freerouting as fr
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, board_path, edit_board, item_id
from open_kicad_mcp.kicad.board.routing import create
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.drc import check_board, copper_zones
from open_kicad_mcp.kicad.ses_plan import Plan, sha256
from open_kicad_mcp.kicad.specctra import SNode, SpecctraError, parse_specctra
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .autoroute import (
    ExportOptionsInput,
    PlanSpecctraSesImportOutput,
    RouterOptions,
    _options,  # pyright: ignore[reportPrivateUsage]
    bad,
    check_router_options,
    existing,
    find_engine,
    make_dsn,
    make_plan,
    new_file,
    plan_output,
    route_once,
)

Json = dict[str, Any]
Gate = Literal["imported_errors", "none"]
OPERATION = "import_specctra_session"


# Items ------------------------------------------------------------------------------------------


def add_items(edit: BoardEdit, plan: Plan) -> list[str]:
    """Create the planned copper; the new UUIDs."""
    nodes = []
    for t in plan.tracks:
        facts = {k: t[k] for k in ("start", "end", "width", "layer", "net")}
        nodes.append(create(edit, "track", {**facts, "locked": False}))
    for a in plan.arcs:
        facts = {k: a[k] for k in ("start", "mid", "end", "width", "layer", "net")}
        nodes.append(create(edit, "arc_track", {**facts, "locked": False}))
    copper = edit.board.layers.copper
    for v in plan.vias:
        facts = {
            "position": v["position"],
            "diameter": v["diameter"],
            "drill": v["drill"],
            "start_layer": copper[0],
            "end_layer": copper[-1],
            "via_type": "through",
            "net": v["net"],
            "free": True,
            "locked": False,
        }
        nodes.append(create(edit, "via", facts))
    return [item_id(n) or "" for n in nodes]


def routing_counts(board: BoardDoc) -> tuple[int, int, int]:
    root = board.root
    return (
        sum(1 for _ in root.find_all("segment")),
        sum(1 for _ in root.find_all("arc")),
        sum(1 for _ in root.find_all("via")),
    )


# The gate ---------------------------------------------------------------------------------------


class ImportedError(Record):
    rule: str
    description: str
    uuids: list[str]


class DrcGate(Record):
    gate: Gate
    clean: bool | None
    violations: int | None
    unconnected_items: int | None
    schematic_parity: None = None
    imported_item_errors: list[ImportedError]
    zones_refilled: bool
    report_path: str | None
    gaps: list[str] = Field(default_factory=list[str])


_LIBRARY_RULES = frozenset({"lib_footprint_issues", "lib_footprint_mismatch"})


def _copy_beside(source: Path, target: Path, suffix: str) -> None:
    sibling = source.with_suffix(suffix)
    if sibling.is_file():
        shutil.copyfile(sibling, target.with_suffix(suffix))


async def run_gate(
    ctx: ToolContext,
    runner: CliRunner,
    board: Path,
    candidate: bytes,
    created: set[str],
    gate: Gate,
    keep: Path | None,
    refill: bool,
) -> DrcGate:
    """DRC of the candidate board, with the board's own project settings and rules."""
    with tempfile.TemporaryDirectory(prefix="okm-candidate-", ignore_cleanup_errors=True) as raw:
        target = keep or Path(os.path.realpath(raw)) / board.name
        fr.publish_new(candidate, target)
        _copy_beside(board, target, ".kicad_pro")
        _copy_beside(board, target, ".kicad_dru")
        check = await check_board(
            runner, target, parity=False, refill=refill, allowed_roots=ctx.settings.allowed_roots
        )
    violations = check.categories["violations"]
    if violations is not None:
        # The copy sits away from the project's library tables, so KiCad cannot find its
        # footprint libraries; those checks say nothing about the routing.
        violations = [v for v in violations if v.rule not in _LIBRARY_RULES]
    unconnected = check.categories["unconnected_items"]
    imported = [
        ImportedError(
            rule=v.rule,
            description=v.description,
            uuids=sorted(i.uuid for i in v.items if i.uuid in created),
        )
        for rows in (violations, unconnected)
        for v in rows or ()
        if v.severity == "error" and any(i.uuid in created for i in v.items)
    ]
    report: str | None = None
    if keep is not None:
        report_path = keep.with_name(keep.stem + ".drc.json")
        rows = [
            {
                "rule": v.rule,
                "severity": v.severity,
                "description": v.description,
                "uuids": [i.uuid for i in v.items],
            }
            for v in (*(violations or ()), *(unconnected or ()))
        ]
        fr.publish_new((json.dumps({"violations": rows}, indent=1) + "\n").encode(), report_path)
        report = str(report_path)
    found = (
        None if violations is None or unconnected is None else len(violations) + len(unconnected)
    )
    return DrcGate(
        gate=gate,
        clean=None if found is None or check.gaps else found == 0,
        violations=None if violations is None else len(violations),
        unconnected_items=None if unconnected is None else len(unconnected),
        imported_item_errors=imported,
        zones_refilled=check.zones_refilled,
        report_path=report,
        gaps=[code for code, _ in check.gaps],
    )


# apply_specctra_ses -----------------------------------------------------------------------------


class ApplySpecctraSesInput(ToolInput):
    board: str
    ses: str
    manifest: str
    expected_plan_revision: str = Field(description="From plan_specctra_ses_import.")
    drc_gate: Gate = "imported_errors"
    candidate_output: str | None = Field(
        None, description="A new .kicad_pcb to keep the checked candidate in."
    )
    expected_revision: str | None = None


class ApplySpecctraSesOutput(ToolOutput):
    created_count: int
    track_count: int
    arc_count: int
    via_count: int
    created_uuids: list[str]
    preserved_locked_routing: dict[str, int]
    readback: Literal["exact_count_match"]
    drc: DrcGate
    schematic_parity_note: str
    candidate_output: str | None
    next_step: str
    saved: bool | None
    revision: str
    changed: bool
    source: str
    undo: dict[str, int] | None = None


def _candidate(raw: str | None, ctx: ToolContext) -> Path | None:
    if raw is None:
        return None
    path = new_file(raw, "candidate_output", ".kicad_pcb", ctx)
    for suffix in (".drc.json", ".kicad_pro", ".kicad_dru"):
        sibling = path.with_name(path.stem + suffix)
        if sibling.exists():
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{sibling.name} exists already, and the candidate needs that name.",
                reason="output_exists",
                field="candidate_output",
                paths=[str(sibling)],
            )
    return path


async def apply_session(
    ctx: ToolContext,
    board: str,
    ses: Path,
    manifest_path: Path,
    expected_plan: str,
    gate: Gate,
    candidate_raw: str | None,
    expected_revision: str | None,
) -> ApplySpecctraSesOutput:
    keep = _candidate(candidate_raw, ctx)
    plan, _, read, data = await make_plan(ctx, board, "auto", ses, manifest_path)
    if plan.revision != expected_plan:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The plan is not the one that was reviewed: the board, the session or the manifest "
            "changed.",
            reason="plan_revision_changed",
            expected_plan_revision=expected_plan,
            current_plan_revision=plan.revision,
            hint="Plan again with plan_specctra_ses_import.",
        )
    runner = ctx.kicad.cli_runner()

    candidate = BoardDoc.parse(data, file_revision, path=str(read.path))
    created = set(add_items(BoardEdit(candidate, live=False), plan))
    refill = bool(plan.plane_layers or copper_zones(candidate))
    try:
        checked = await run_gate(
            ctx, runner, read.path, candidate.document.to_bytes(), created, gate, keep, refill
        )
    except OkmError as exc:
        if exc.kind is ErrorKind.STALE_TARGET:
            raise
        exc.message = f"{exc.message} DRC could not check the import, so nothing was imported."
        exc.kind = ErrorKind.EXTERNAL_TOOL_FAILED
        raise
    failed = gate == "imported_errors" and (checked.imported_item_errors or checked.gaps)
    if failed:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "DRC found errors on the imported copper, so nothing was imported."
            if checked.imported_item_errors
            else "DRC could not check everything ("
            + ", ".join(checked.gaps)
            + "), so nothing was imported.",
            reason="drc_gate_failed",
            violations=[e.model_dump() for e in checked.imported_item_errors],
            gaps=checked.gaps,
            candidate_output=str(keep) if keep else None,
        )

    def plan_items(edit: BoardEdit) -> list[str]:
        if sha256(edit.board.document.to_bytes()) != sha256(data):
            raise OkmError(
                ErrorKind.STALE_TARGET,
                "The board changed after it was checked.",
                reason="board_revision_changed",
            )
        return add_items(edit, plan)

    result = await edit_board(
        ctx, board, plan_items, operation=OPERATION, expected_revision=expected_revision
    )
    before = routing_counts(read.board)
    want = (before[0] + len(plan.tracks), before[1] + len(plan.arcs), before[2] + len(plan.vias))
    if routing_counts(result.board) != want:
        await _undo(ctx, board, result.value)
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            "After the import the board does not hold the planned number of tracks and vias. "
            "The imported items were deleted again.",
            reason="readback_mismatch",
            expected=list(want),
            found=list(routing_counts(result.board)),
        )
    fields = result.fields()
    return ApplySpecctraSesOutput(
        created_count=len(result.value),
        track_count=len(plan.tracks),
        arc_count=len(plan.arcs),
        via_count=len(plan.vias),
        created_uuids=result.value,
        preserved_locked_routing=plan.preserved,
        readback="exact_count_match",
        drc=checked,
        schematic_parity_note="Parity was not judged on the candidate copy. Run run_drc on the "
        "board (with sync_live_board when KiCad has it open) for parity.",
        candidate_output=str(keep) if keep else None,
        next_step="refill_zones" if refill else "run_drc",
        saved=fields["saved"],
        revision=fields["revision"],
        changed=fields["changed"],
        source=fields["source"],
        undo=fields["undo"],
    )


async def _undo(ctx: ToolContext, board: str, uuids: Sequence[str]) -> None:
    def plan(edit: BoardEdit) -> None:
        edit.delete([n for u in uuids if (n := edit.board.item(u)) is not None])

    try:
        await edit_board(ctx, board, plan, operation="undo_" + OPERATION)
    except OkmError as exc:
        raise OkmError(
            ErrorKind.OUTCOME_UNCERTAIN,
            "The import did not read back as planned, and deleting it again failed.",
            reason="rollback_failed",
            remaining=list(uuids),
        ) from exc


async def apply_specctra_ses(
    args: ApplySpecctraSesInput, ctx: ToolContext
) -> ApplySpecctraSesOutput:
    ses = existing(args.ses, "ses", ".ses", ctx)
    manifest = existing(args.manifest, "manifest", ".json", ctx)
    return await apply_session(
        ctx,
        args.board,
        ses,
        manifest,
        args.expected_plan_revision,
        args.drc_gate,
        args.candidate_output,
        args.expected_revision,
    )


# autoroute --------------------------------------------------------------------------------------

DEFAULT_SCHEDULE = [50, 60, 65, 70, 75, 80, 85, 90, 55, 95]


class AutorouteInput(ExportOptionsInput, RouterOptions):
    board: str
    apply: bool = Field(True, description="false: stop after the plan.")
    attempts: Annotated[int, Field(ge=1, le=10)] = 1
    pass_schedule: list[Annotated[int, Field(ge=1, le=100)]] = Field(
        default_factory=lambda: list(DEFAULT_SCHEDULE), min_length=1
    )
    max_passes: Annotated[int, Field(ge=1, le=100)] = 20
    attempt_timeout_seconds: Annotated[int, Field(ge=10, le=86400)] = 300
    target_nets: list[str] = Field(default_factory=list[str])
    drc_gate: Gate = "imported_errors"
    keep_artifacts: str | None = Field(None, description="An existing folder for the files.")
    expected_revision: str | None = None


class Attempt(Record):
    attempt: int
    max_passes: int
    elapsed_seconds: float
    ok: bool
    score: int | None
    nets_routed: int | None
    wires: int | None
    vias: int | None
    targets_found: list[str]
    targets_missing: list[str]
    time_budget_reached: bool | None
    error: str | None
    rejected: str | None = None


class Artifacts(Record):
    dsn: str | None
    manifest: str | None
    ses: str | None


class AutorouteOutput(ToolOutput):
    applied: bool
    attempts: list[Attempt]
    best_attempt: int | None
    best_score: int | None
    plan: PlanSpecctraSesImportOutput | None
    plan_revision: str | None
    apply_result: ApplySpecctraSesOutput | None
    artifacts: Artifacts
    nets_left_out: list[str]
    elapsed_seconds: float
    source: str


def score_session(data: bytes, nets: Sequence[str], targets: Sequence[str]) -> Json:
    """How good a session is (A-RTE-19)."""
    root = parse_specctra(data.decode("utf-8", "replace"))
    routes = root.find("routes")
    network = routes.find("network_out") if routes is not None else None
    wires = vias = 0
    routed: set[str] = set()

    def protected(item: SNode) -> bool:
        return any(t.words()[:1] in (["protect"], ["fix"]) for t in item.find_all("type"))

    for net in network.find_all("net") if network is not None else ():
        name = (net.words() or [""])[0]
        own = [i for i in net.lists() if i.head == "wire" and not protected(i)]
        wires += len(own)
        vias += sum(1 for i in net.lists() if i.head == "via" and not protected(i))
        if own and name in nets:
            routed.add(name)
    found = sorted(t for t in targets if t in routed)
    missing = sorted(t for t in targets if t not in routed)
    score = len(routed) * 1000 + wires + (50_000 if targets and not missing else 0)
    return {
        "score": score,
        "nets_routed": len(routed),
        "wires": wires,
        "vias": vias,
        "targets_found": found,
        "targets_missing": missing,
    }


async def autoroute(args: AutorouteInput, ctx: ToolContext) -> AutorouteOutput:
    started = time.monotonic()
    board_path(ctx, args.board)
    keep = resolve_path(args.keep_artifacts, ctx.settings) if args.keep_artifacts else None
    if keep is not None and not keep.is_dir():
        raise bad("keep_artifacts", "keep_artifacts must be an existing folder.", "no_folder")
    several = args.attempts > 1
    with tempfile.TemporaryDirectory(prefix="okm-autoroute-", ignore_cleanup_errors=True) as raw:
        staging = Path(os.path.realpath(raw))
        stem = Path(args.board).stem
        dsn, manifest_path = staging / f"{stem}.dsn", staging / f"{stem}.dsn.okm.json"
        summary, manifest, source = await make_dsn(
            ctx, args.board, "auto", _options(args), dsn, manifest_path
        )
        layers = [row["dsn"] for row in manifest["layers"]]
        arguments = check_router_options(args, layers, several_attempts=several)
        found, java = find_engine(ctx, args.jar_path)
        nets = [row["dsn"] for row in manifest["nets"]]
        targets = list(args.target_nets)

        attempts: list[Attempt] = []
        sessions: dict[int, Path] = {}
        for i in range(1, args.attempts + 1):
            passes = (
                args.max_passes
                if not several
                else args.pass_schedule[(i - 1) % len(args.pass_schedule)]
            )
            ses = staging / f"attempt_{i}.ses"
            tick = time.monotonic()
            try:
                result, _ = await route_once(
                    ctx,
                    args,
                    dsn,
                    ses,
                    found=found,
                    java=java,
                    router_arguments=arguments,
                    layers=layers,
                    max_passes=passes,
                    threads=1 if several else None,
                    overall=args.attempt_timeout_seconds,
                )
            except OkmError as exc:
                if not several or exc.kind is not ErrorKind.EXTERNAL_TOOL_FAILED:
                    raise
                attempts.append(
                    Attempt(
                        attempt=i,
                        max_passes=passes,
                        elapsed_seconds=round(time.monotonic() - tick, 3),
                        ok=False,
                        score=None,
                        nets_routed=None,
                        wires=None,
                        vias=None,
                        targets_found=[],
                        targets_missing=list(targets),
                        time_budget_reached=None,
                        error=exc.message,
                    )
                )
                continue
            try:
                scored = score_session(ses.read_bytes(), nets, targets)
            except (OSError, SpecctraError) as exc:
                attempts.append(
                    Attempt(
                        attempt=i,
                        max_passes=passes,
                        elapsed_seconds=round(time.monotonic() - tick, 3),
                        ok=False,
                        score=None,
                        nets_routed=None,
                        wires=None,
                        vias=None,
                        targets_found=[],
                        targets_missing=list(targets),
                        time_budget_reached=result.time_budget_reached,
                        error=f"The session cannot be read: {exc}",
                    )
                )
                continue
            sessions[i] = ses
            attempts.append(
                Attempt(
                    attempt=i,
                    max_passes=passes,
                    elapsed_seconds=round(time.monotonic() - tick, 3),
                    ok=True,
                    time_budget_reached=result.time_budget_reached,
                    error=None,
                    **scored,
                )
            )
        if not sessions:
            raise OkmError(
                ErrorKind.EXTERNAL_TOOL_FAILED,
                "Every routing attempt failed.",
                reason="all_attempts_failed",
                tool="freerouting",
                attempts=[{"attempt": a.attempt, "error": a.error} for a in attempts],
            )

        ranked = sorted(sessions, key=lambda n: (-(attempts[n - 1].score or 0), n))
        plan = None
        best: int | None = None
        last_error: OkmError | None = None
        for n in ranked:
            try:
                plan, _, _, _ = await make_plan(ctx, args.board, "auto", sessions[n], manifest_path)
            except OkmError as exc:
                if exc.kind is ErrorKind.STALE_TARGET:
                    raise
                attempts[n - 1].rejected = exc.message
                last_error = exc
                continue
            best = n
            break
        if plan is None or best is None:
            assert last_error is not None
            raise last_error

        artifacts = Artifacts(dsn=None, manifest=None, ses=None)
        if keep is not None:
            copied = {}
            for path in (dsn, manifest_path, *sessions.values()):
                target = keep / path.name
                fr.publish_new(path.read_bytes(), target)
                copied[path] = target
            best_copy = keep / f"{stem}.best.ses"
            fr.publish_new(sessions[best].read_bytes(), best_copy)
            artifacts = Artifacts(
                dsn=str(copied[dsn]), manifest=str(copied[manifest_path]), ses=str(best_copy)
            )
        planned = plan_output(plan, manifest, source)
        applied = None
        if args.apply:
            applied = await apply_session(
                ctx,
                args.board,
                sessions[best],
                manifest_path,
                plan.revision,
                args.drc_gate,
                None,
                args.expected_revision,
            )
        elif keep is None:
            ctx.warn(
                "artifacts_deleted",
                "The DSN, manifest and sessions were deleted. To apply the plan later with "
                "apply_specctra_ses, run again with keep_artifacts.",
            )
    return AutorouteOutput(
        applied=applied is not None,
        attempts=attempts,
        best_attempt=best,
        best_score=attempts[best - 1].score,
        plan=planned,
        plan_revision=plan.revision,
        apply_result=applied,
        artifacts=artifacts,
        nets_left_out=summary["nets_left_out"],
        elapsed_seconds=round(time.monotonic() - started, 3),
        source=source,
    )


def needed(args: AutorouteInput) -> float:
    return args.attempts * args.attempt_timeout_seconds + 300
