# SPDX-License-Identifier: Apache-2.0
"""``check_pcb_readiness``: one answer about the design data (A-VER-14, A-VER-16).

Blocked beats fail, and fail beats pass. A check that could not be made is blocked, never passed.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Literal, get_args

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.board import BoardRead, read_board
from open_kicad_mcp.kicad.board.contact import arc_path, inside, path_of
from open_kicad_mcp.kicad.board.geometry import Point as Place
from open_kicad_mcp.kicad.board.geometry import bezier_points, same_point
from open_kicad_mcp.kicad.board.items import facts_of, points_of
from open_kicad_mcp.kicad.board.schemas import ReadSource
from open_kicad_mcp.kicad.board.sync import SyncPlan, plan_board_sync
from open_kicad_mcp.kicad.design_rules import ERC_RULES, ProjectSettings, severities
from open_kicad_mcp.kicad.drc import BoardCheck, Category, copper_zones, revisions_of
from open_kicad_mcp.kicad.sexpr import Node, read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import CheckTimeout, report_path
from .drc import CheckedSource, check
from .erc import RunErcInput, RunErcOutput, run_erc

CheckId = Literal[
    "erc",
    "erc_exclusions",
    "schematic_board_sync",
    "drc",
    "unconnected",
    "schematic_parity",
    "board_outline",
    "zones_filled",
]
CHECKS: tuple[CheckId, ...] = get_args(CheckId)
Status = Literal["pass", "fail", "blocked", "not_requested"]
#: A board may not count as checked when one of these is switched off.
_CORE_CHECKS = ("clearance", "shorting_items", "tracks_crossing")
_CORE_ERC = ("pin_not_connected", "pin_to_pin")
#: Which checks a gap in the DRC leaves open. Gaps that are not listed leave all of them open.
_GAPS: dict[str, tuple[CheckId, ...]] = {
    "custom_rules_ignored": ("drc",),
    "zones_unfilled": ("drc", "unconnected"),
    "incomplete_design": ("schematic_parity",),
}


class CheckPcbReadinessInput(ToolInput):
    project: str = Field(description="Project file or directory.")
    board_source: ReadSource = "auto"
    checks: list[CheckId] | None = Field(
        None, description="Only these checks. The verdict is then INCOMPLETE at best."
    )
    output: str | None = Field(None, description="Also write the result to this JSON file.")
    timeout_seconds: CheckTimeout = 600


class Blocker(Record):
    code: str
    message: str
    reference: str | None = None
    location: dict[str, Any] | None = None


class Evidence(Record):
    tool: str
    counts: dict[str, int | None] = Field(default_factory=dict[str, "int | None"])
    report_kicad_version: str | None = None
    revision: str | None = None
    checked_source: CheckedSource | None = Field(
        default=None,
        description="DRC checks: live_copy when a copy of the board open in KiCad was checked.",
    )


class CheckResult(Record):
    id: CheckId
    status: Status
    summary: str
    evidence: Evidence | None = None
    blockers: list[Blocker] = Field(default_factory=list[Blocker])
    warnings: list[str] = Field(default_factory=list[str])


class ReadinessRevisions(Record):
    schematic: str | None
    board: str | None
    project: str | None


class CheckPcbReadinessOutput(ToolOutput):
    verdict: Literal["READY", "NOT READY", "INCOMPLETE"]
    gate_status: Literal["pass", "fail", "blocked"]
    checks: list[CheckResult]
    blockers_total: int
    revisions: ReadinessRevisions
    kicad_cli_version: str | None
    output: str | None = None


def _blocked(name: CheckId, error: OkmError) -> CheckResult:
    blocker = Blocker(code=error.reason or error.kind.value, message=error.message)
    return CheckResult(
        id=name,
        status="blocked",
        summary=f"Could not be checked: {error.message}",
        blockers=[blocker],
    )


def _result(
    name: CheckId,
    evidence: Evidence,
    failures: list[Blocker],
    gaps: list[Blocker],
    warnings: list[str] | None = None,
) -> CheckResult:
    """Gaps beat failures, and the result lists both."""
    if gaps:
        status, summary = "blocked", f"Not fully checked: {gaps[0].message}"
        if failures:
            summary += f" Also found: {len(failures)} faults."
    elif failures:
        status, summary = "fail", f"{len(failures)} faults: {failures[0].message}"
    else:
        status, summary = "pass", "No faults."
    return CheckResult(
        id=name,
        status=status,
        summary=summary,
        evidence=evidence,
        blockers=[*gaps, *failures],
        warnings=warnings or [],
    )


# The single checks ----------------------------------------------------------------------------


def _erc(result: RunErcOutput, notices: list[tuple[str, str]], ignored: list[str]) -> CheckResult:
    evidence = Evidence(
        tool="run_erc",
        counts={"errors": result.error_count, "warnings": result.warning_count},
        report_kicad_version=result.report_kicad_version,
    )
    gaps = [Blocker(code=c, message=m) for c, m in notices if c == "incomplete_design"]
    if off := [rule for rule in ignored if rule in _CORE_ERC]:
        message = f"The project switches off {', '.join(off)}."
        gaps.append(Blocker(code="checks_disabled", message=message))
    failures = [
        Blocker(
            code=v.rule,
            message=v.description,
            location={"sheet": v.sheet.path, "pos": v.pos.model_dump() if v.pos else None},
        )
        for v in result.violations
        if v.severity == "error"
    ]
    minor = [f"{v.rule}: {v.description}" for v in result.violations if v.severity != "error"]
    if ignored:
        minor.append(f"The project switches these checks off: {', '.join(ignored)}.")
    return _result("erc", evidence, failures, gaps, minor)


def _erc_exclusions(result: RunErcOutput) -> CheckResult:
    exclusions = result.exclusions
    if exclusions is None:
        error = OkmError(ErrorKind.EXTERNAL_TOOL_FAILED, "The exclusions were not reported.")
        return _blocked("erc_exclusions", error)
    evidence = Evidence(
        tool="run_erc",
        counts={"exclusions": exclusions.count},
        report_kicad_version=result.report_kicad_version,
    )
    messages = {
        "missing_reason": "This exclusion gives no reason.",
        "stale": "This exclusion hides nothing any more.",
        "unrecognized": "This entry is not an exclusion that KiCad writes.",
    }
    failures = [
        Blocker(code=e.status, message=f"{e.rule or 'Unknown rule'}: {messages[e.status]}")
        for e in exclusions.entries
        if e.status in messages
    ]
    unsure = sum(e.status == "unverified" for e in exclusions.entries)
    unsure += sum(v.exclusion_status == "unverified" for v in exclusions.hidden_violations)
    message = f"{unsure} exclusions could not be matched with a violation."
    gaps = [Blocker(code="exclusions_unverified", message=message)] if unsure else []
    return _result("erc_exclusions", evidence, failures, gaps)


#: Counters of a sync plan that are not changes to the board.
_NOT_CHANGES = frozenset({"board_only_preserved", "skipped_by_flag", "conflicts"})


def _sync(plan: SyncPlan) -> CheckResult:
    """The dry run of update_pcb_from_schematic: nothing to do passes; pending changes fail."""
    counts: dict[str, int | None] = {
        **plan.counters,
        "changes": len(plan.changes),
        "conflicts": len(plan.conflicts),
    }
    evidence = Evidence(tool="update_pcb_from_schematic", counts=counts)
    minor = [d["message"] for d in plan.diagnostics if d not in plan.conflicts]
    if plan.status == "conflict":
        gaps = [
            Blocker(code=d["code"], message=d["message"], reference=d.get("reference"))
            for d in plan.conflicts
        ]
        return _result("schematic_board_sync", evidence, [], gaps, minor)
    failures = [
        Blocker(
            code=name,
            message=f"Updating the board from the schematic would make {count} "
            f"{name.replace('_', ' ')}.",
        )
        for name, count in plan.counters.items()
        if count and name not in _NOT_CHANGES
    ]
    if plan.changes and not failures:
        failures.append(
            Blocker(
                code="changes_pending",
                message=f"Updating the board from the schematic would make {len(plan.changes)} "
                "changes.",
            )
        )
    return _result("schematic_board_sync", evidence, failures, [], minor)


def _drc(found: BoardCheck, source: CheckedSource) -> list[CheckResult]:
    results: list[CheckResult] = []
    plan: tuple[tuple[CheckId, Category], ...] = (
        ("drc", "violations"),
        ("unconnected", "unconnected_items"),
        ("schematic_parity", "schematic_parity"),
    )
    for name, category in plan:
        rows = found.categories[category]
        gaps = [
            Blocker(code=code, message=message)
            for code, message in found.gaps
            if name in _GAPS.get(code, CHECKS)
        ]
        if rows is None:
            message = f"KiCad did not report {category.replace('_', ' ')}."
            gaps.append(Blocker(code="not_reported", message=message))
        off = [rule for rule in found.disabled if rule in _CORE_CHECKS]
        if name == "drc" and off:
            message = f"The project switches off {', '.join(off)}."
            gaps.append(Blocker(code="checks_disabled", message=message))
        bad = [v for v in rows or () if name != "drc" or v.severity == "error"]
        minor = [f"{v.rule}: {v.description}" for v in rows or () if v not in bad]
        others = [rule for rule in found.disabled if rule not in off]
        if name == "drc" and others:
            minor.append(f"The project switches these checks off: {', '.join(others)}.")
        failures = [
            Blocker(
                code=v.rule,
                message=" / ".join([v.description, *(i.description for i in v.items)]),
                location={"pos": {"x": v.pos.x, "y": v.pos.y}} if v.pos else None,
            )
            for v in bad
        ]
        evidence = Evidence(
            tool="run_drc",
            counts={category: None if rows is None else len(rows), "errors": len(bad)},
            report_kicad_version=found.report.kicad_version,
            revision=found.revisions["board"],
            checked_source=source,
        )
        results.append(_result(name, evidence, failures, gaps, minor))
    return results


def _piece(node: Node) -> list[Place]:
    """The points along one Edge.Cuts graphic, in drawing order.

    Each kind is read through the facts it has: a circle is a centre and a radius, a rectangle two
    corners, a polygon and a curve their ``pts``. Rounded rectangle corners are not drawn out; they
    do not change which loop lies inside which.
    """
    facts = facts_of(node)
    if node.head == "gr_arc":
        return arc_path(facts["start"], facts["mid"], facts["end"], 0.001)
    if node.head == "gr_curve":
        p = points_of(node)
        return list(bezier_points((p[0], p[1], p[2], p[3]), 64)) if len(p) == 4 else p
    if node.head == "gr_circle":
        (x, y), r = facts["center"], float(facts["radius"])
        half = arc_path((x - r, y), (x, y - r), (x + r, y), 0.001)
        return [*half, *arc_path((x + r, y), (x, y + r), (x - r, y), 0.001)[1:]]
    if node.head == "gr_rect":
        (x1, y1), (x2, y2) = facts["start"], facts["end"]
        return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    if node.head == "gr_poly":
        return path_of(node)
    return [facts["start"], facts["end"]]


def _ring(loop: list[Node]) -> list[Place]:
    """The corners of a closed loop in order."""
    first, *rest = [piece for node in loop if (piece := _piece(node))] or [[]]
    ring = list(first)
    while rest:
        for i, piece in enumerate(rest):
            if same_point(piece[0], ring[-1], 0.001):
                ring += piece[1:]
            elif same_point(piece[-1], ring[-1], 0.001):
                ring += piece[-2::-1]
            else:
                continue
            del rest[i]
            break
        else:
            break
    return ring


def _source(read: BoardRead) -> tuple[str, list[str]]:
    """The evidence tool for a board read, and the warning that says what it covers."""
    if read.source == "live":
        return "kicad_ipc", [
            (
                "Read from the board open in KiCad, with its unsaved changes; ERC checks the "
                "saved schematic."
            )
        ]
    return "board_file", []


def _has_area(ring: list[Place]) -> bool:
    return len({(round(x, 6), round(y, 6)) for x, y in ring}) >= 3


def _outline(read: BoardRead) -> CheckResult:
    board = read.board
    outline = board.outline
    # A loop with no area (a zero-radius circle, a polygon of fewer than three corners) bounds
    # nothing, so it is neither an outer outline nor a cutout.
    rings = [ring for loop in outline.loops if _has_area(ring := _ring(loop))]
    outer = [
        ring
        for i, ring in enumerate(rings)
        if not any(inside(ring[0], other) for j, other in enumerate(rings) if j != i)
    ]
    failures: list[Blocker] = []
    if outline.open_pieces:
        message = f"{len(outline.open_pieces)} lines on Edge.Cuts do not close."
        failures.append(Blocker(code="outline_open", message=message))
    if len(outer) != 1:
        message = f"The board has {len(outer)} closed outer outlines instead of one."
        failures.append(
            Blocker(code="outline_missing" if not outer else "outlines", message=message)
        )
    counts: dict[str, int | None] = {"outer_loops": len(outer), "cutouts": len(rings) - len(outer)}
    tool, notes = _source(read)
    evidence = Evidence(tool=tool, counts=counts, revision=board.revision)
    return _result("board_outline", evidence, failures, [], notes)


def _zones(read: BoardRead) -> CheckResult:
    board = read.board
    zones = copper_zones(board)
    empty = [z for z in zones if z.find("filled_polygon") is None]
    failures = [
        Blocker(
            code="zone_unfilled",
            message=f"A zone on net {board.net_of(z) or 'none'} has no fill.",
            location={"uuid": z.value_of("uuid")},
        )
        for z in empty
    ]
    counts: dict[str, int | None] = {"zones": len(zones), "unfilled": len(empty)}
    tool, notes = _source(read)
    evidence = Evidence(tool=tool, counts=counts, revision=board.revision)
    return _result("zones_filled", evidence, failures, [], notes)


# The gate -------------------------------------------------------------------------------------


def _need(files: ProjectFiles, role: str) -> None:
    path = files.roles[role]
    if not path.is_file():
        what = role.replace("_", " ")
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The project has no {what} {path.name}.",
            what=role,
            name=path.name,
            path=str(path),
        )


def _ignored(files: ProjectFiles) -> list[str]:
    """ERC checks that the project ignores although KiCad makes them."""
    stored = severities(ProjectSettings(files.project_file).data, "erc")
    return [
        rule
        for rule, check in ERC_RULES.items()
        if stored.get(rule) == "ignore" and check.in_9 != "ignore" and check.in_10 != "ignore"
    ]


def gate(results: list[CheckResult]) -> Literal["pass", "fail", "blocked"]:
    states = {r.status for r in results}
    if states & {"blocked", "not_requested"} or {r.id for r in results} != set(CHECKS):
        return "blocked"
    return "fail" if "fail" in states else "pass"


async def check_pcb_readiness(
    args: CheckPcbReadinessInput, ctx: ToolContext
) -> CheckPcbReadinessOutput:
    target = None
    if args.output is not None:
        target = report_path(args.output, ctx)
        if target.suffix.lower() != ".json":
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "The output must be a .json file.",
                field="output",
                reason="output_is_not_json",
            )
    files = resolve_project(args.project, ctx.settings)
    _need(files, "root_schematic")
    _need(files, "board")
    path = files.roles["board"]
    wanted = set(args.checks if args.checks is not None else CHECKS)
    done: dict[CheckId, CheckResult] = {}

    def family(*names: CheckId) -> list[CheckId]:
        return [name for name in names if name in wanted]

    if names := family("erc", "erc_exclusions"):
        # Its own warnings belong to its result, not to this one.
        own = dataclasses.replace(ctx, warnings=[])
        request = RunErcInput(
            project=str(files.project_file),
            schematic=None,
            output=None,
            include_exclusions=True,
            severity="info",
            limit=100_000,
            timeout_seconds=args.timeout_seconds,
        )
        try:
            erc = await run_erc(request, own)
            notices = [(w.code, w.message) for w in own.warnings]
            done |= {
                "erc": _erc(erc, notices, _ignored(files)),
                "erc_exclusions": _erc_exclusions(erc),
            }
        except OkmError as exc:
            done |= {name: _blocked(name, exc) for name in names}
    if "schematic_board_sync" in wanted:
        try:
            plan = await plan_board_sync(ctx, str(files.roles["root_schematic"]), str(path))
            done["schematic_board_sync"] = _sync(plan)
        except OkmError as exc:
            done["schematic_board_sync"] = _blocked("schematic_board_sync", exc)
    if names := family("drc", "unconnected", "schematic_parity"):
        try:
            # The DRC honours board_source too: a copy of the board open in KiCad, unless the
            # saved file is asked for.
            found, source = await check(
                ctx,
                path,
                parity=True,
                refill=True,
                timeout=args.timeout_seconds,
                live=args.board_source != "saved",
            )
            done |= {r.id: r for r in _drc(found, source.source)}
        except OkmError as exc:
            done |= {name: _blocked(name, exc) for name in names}
    if names := family("board_outline", "zones_filled"):
        try:
            # These two look at the board itself, so they honour board_source: the editor's
            # board with its unsaved changes when KiCad holds it, else the saved file.
            read = await read_board(ctx, str(path), args.board_source)
            done |= {"board_outline": _outline(read), "zones_filled": _zones(read)}
        except OkmError as exc:
            done |= {name: _blocked(name, exc) for name in names}

    results = [
        done[name]
        if name in wanted
        else CheckResult(id=name, status="not_requested", summary="Not requested.")
        for name in CHECKS
    ]
    status = gate(results)
    revisions = revisions_of(path, with_schematic=True, allowed_roots=ctx.settings.allowed_roots)
    program = ctx.kicad.cli().path
    try:
        version = None if program is None else await cli.CliProbe(program).version()
    except OkmError:
        version = None
    result = CheckPcbReadinessOutput(
        verdict={"pass": "READY", "fail": "NOT READY", "blocked": "INCOMPLETE"}[status],  # pyright: ignore[reportArgumentType]
        gate_status=status,
        checks=results,
        blockers_total=sum(len(r.blockers) for r in results),
        revisions=ReadinessRevisions(
            schematic=revisions["schematic"],
            board=revisions["board"],
            project=file_revision(read_bytes(files.project_file)),
        ),
        kicad_cli_version=version,
        output=None if target is None else str(target),
    )
    if target is not None:
        cli.publish_data(result.model_dump_json(indent=2).encode() + b"\n", target)
    return result
