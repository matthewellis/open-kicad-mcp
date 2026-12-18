# SPDX-License-Identifier: Apache-2.0
"""``run_erc``: KiCad's electrical rules check on a whole design."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.export import explain_newer_format, input_path
from open_kicad_mcp.kicad.schematic import Hierarchy, find_hierarchy, walk_hierarchy
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import RANKS, Point, point, report_path
from .exclusions import ExclusionEntry, HiddenStatus, judge


class RunErcInput(ToolInput):
    project: str | None = Field(None, description="Project file or directory. Or use schematic.")
    schematic: str | None = Field(None, description="The design's root .kicad_sch.")
    severity: Literal["error", "warning", "info"] = Field(
        "warning", description="Lowest severity to return."
    )
    include_exclusions: bool = Field(
        False, description="Also return violations that the project excludes, and judge each entry."
    )
    limit: Annotated[int, Field(ge=1, le=100_000, description="Most violations to return.")] = 200
    output: str | None = Field(None, description="Also write the full result to this JSON file.")
    timeout_seconds: Annotated[int, Field(ge=10, le=1800)] = 600


class SheetRef(Record):
    path: str | None
    page: str | None


class ErcItem(Record):
    description: str
    uuid: str | None
    pos: Point | None


class ErcViolation(Record):
    rule: str
    severity: str
    description: str
    sheet: SheetRef
    pos: Point | None = Field(description="The first item's position, in mm.")
    kicad_reported_pos: Point | None
    items: list[ErcItem]


class HiddenViolation(ErcViolation):
    exclusion_status: HiddenStatus


class Exclusions(Record):
    count: int
    entries: list[ExclusionEntry]
    hidden_violations: list[HiddenViolation]


class Coordinates(Record):
    status: Literal["corrected", "verbatim", "withheld"]
    scale_applied: int | None
    reason: str


class RunErcOutput(ToolOutput):
    schematic: str
    kicad_cli_version: str
    report_kicad_version: str | None
    status: Literal["clean", "violations", "incomplete"] = Field(
        description="incomplete: part of the design or of the exclusions could not be checked."
    )
    total: int = Field(description="Violations before the severity filter, without excluded ones.")
    error_count: int
    warning_count: int
    filtered_count: int
    shown: int
    truncated: bool
    violations: list[ErcViolation]
    coordinates: Coordinates
    exclusions: Exclusions | None = None
    output: str | None = None


def _design(args: RunErcInput, ctx: ToolContext) -> Hierarchy:
    """The design to check, from its project or its root sheet (A-VER-01)."""
    roots = ctx.settings.allowed_roots
    if (args.project is None) == (args.schematic is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "Give either project or schematic.", reason="one_of"
        )
    if args.project is not None:
        files = resolve_project(args.project, ctx.settings)
        root = input_path(str(files.roles["root_schematic"]), "project", ".kicad_sch", ctx.settings)
        return walk_hierarchy(root, project_file=files.project_file, allowed_roots=roots)
    path = input_path(args.schematic or "", "schematic", ".kicad_sch", ctx.settings)
    design = find_hierarchy(path, allowed_roots=roots)
    if design.root.path != path:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is a sub-sheet. ERC checks a whole design, starting at its root sheet.",
            field="schematic",
            reason="not_root_sheet",
            root=str(design.root.path),
        )
    if design.project_file is None and design.root.root.find("hierarchical_label") is not None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} has hierarchical labels but no project uses it, so ERC would report "
            "every one of them as unconnected.",
            field="schematic",
            reason="loose_sheet_with_hierarchical_labels",
        )
    return design


def _facts(violation: cli.Violation, design: Hierarchy) -> dict[str, Any]:
    page = next(
        (i.page for i in design.instances if i.uuid_path == violation.sheet_uuid_path), None
    )
    return {
        "rule": violation.rule,
        "severity": violation.severity,
        "description": violation.description,
        "sheet": SheetRef(path=violation.sheet_path, page=page),
        "pos": point(violation.pos),
        "kicad_reported_pos": point(violation.kicad_reported_pos),
        "items": [
            ErcItem(description=i.description, uuid=i.uuid, pos=point(i.pos))
            for i in violation.items
        ],
    }


def _stored_exclusions(project_file: Path | None) -> list[Any] | None:
    """The raw entries, or None when the project file cannot be read."""
    if project_file is None:
        return []
    try:
        data: Any = json.loads(project_file.read_bytes().decode("utf-8-sig"))
        entries: Any = (data.get("erc") or {}).get("erc_exclusions") or []
    except (OSError, ValueError, RecursionError, AttributeError):
        return None
    return entries if isinstance(entries, list) else None  # pyright: ignore


async def run_erc(args: RunErcInput, ctx: ToolContext) -> RunErcOutput:
    target = None if args.output is None else report_path(args.output, ctx)
    design = _design(args, ctx)
    runner = ctx.kicad.cli_runner()
    probe = cli.CliProbe(runner.path)
    flags = ["--severity-error", "--severity-warning"]
    if args.include_exclusions:
        flags.append("--severity-exclusions")
    root = design.root.path
    try:
        report, run = await cli.run_erc(
            runner, root, extra_args=flags, timeout_s=args.timeout_seconds
        )
    except OkmError as exc:
        await explain_newer_format(exc, root, probe)
        raise
    for notice in run.warnings:
        ctx.warn(notice["code"], notice["message"])

    complete = not design.problems
    for problem in design.problems:
        ctx.warn("incomplete_design", problem.message)
    active = [v for v in report.violations if not v.excluded]
    exclusions = None
    if args.include_exclusions:
        # KiCad 10 lists a stale exclusion as an excluded violation without items.
        hidden = [v for v in report.violations if v.excluded and v.items]
        stored = _stored_exclusions(design.project_file)
        judged = judge(hidden, stored, report.lists_exclusions)
        exclusions = Exclusions(
            count=len(judged.entries),
            entries=judged.entries,
            hidden_violations=[
                HiddenViolation(**_facts(v, design), exclusion_status=status)
                for v, status in zip(hidden, judged.statuses, strict=True)
            ],
        )
        complete = complete and judged.complete
        if not judged.complete:
            ctx.warn(
                "exclusions_unverified",
                "Some exclusions could not be matched with a violation. kicad-cli 9 does not "
                "report excluded violations.",
            )
    matching = [v for v in active if RANKS.get(v.severity, 2) >= RANKS[args.severity]]
    count = {level: sum(v.severity == level for v in matching) for level in ("error", "warning")}
    everything = [ErcViolation(**_facts(v, design)) for v in matching]
    result = RunErcOutput(
        schematic=str(root),
        kicad_cli_version=await probe.version(),
        report_kicad_version=report.kicad_version,
        status="incomplete" if not complete else "violations" if active else "clean",
        total=len(active),
        error_count=count["error"],
        warning_count=count["warning"],
        filtered_count=len(matching),
        shown=len(matching),
        truncated=False,
        violations=everything,
        coordinates=Coordinates(**vars(report.coordinates)),
        exclusions=exclusions,
        output=None if target is None else str(target),
        warnings=ctx.warnings,
    )
    if target is not None:
        cli.publish_data(result.model_dump_json(indent=2).encode() + b"\n", target)
    return result.model_copy(
        update={
            "violations": everything[: args.limit],
            "shown": min(args.limit, len(matching)),
            "truncated": len(matching) > args.limit,
            "warnings": [],  # the server adds the context's warnings
        }
    )
