# SPDX-License-Identifier: Apache-2.0
"""``run_design_review``: every check at once, with a verdict that needs evidence (A-REV-08)."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias, cast

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import cli
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.design_rules import ERC_RULES, severities
from open_kicad_mcp.kicad.drc import Owner, check_board, owners
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.safety import current_revision
from open_kicad_mcp.kicad.schematic.hierarchy import load_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..verification.erc import RunErcInput, run_erc
from .audits import connections, decoupling, power_rails, read_budget
from .bom import bom_health, read_sourcing
from .manufacturing import FabHouseChoice, manufacturing, resolve_fab_house, saved_board
from .model import (
    RANK,
    Audit,
    Circuit,
    Counts,
    Design,
    Diagnostic,
    Finding,
    NotChecked,
    Place,
    Severity,
    Status,
    count,
    load_circuit,
    load_design,
    warn_if_open,
)

CheckName: TypeAlias = Literal[
    "erc", "decoupling", "connections", "power_rails", "bom_health", "manufacturing", "drc"
]
CIRCUIT_AUDITS: dict[CheckName, Callable[[Circuit], Audit]] = {
    "decoupling": decoupling,
    "connections": connections,
    "power_rails": power_rails,
}
TIMEOUT_S = 600
#: Checks that a design cannot be called ready without, even when the project switches them off.
NEEDED = {
    "erc": ("pin_not_connected", "pin_to_pin"),
    "drc": ("clearance", "shorting_items", "tracks_crossing"),
}
_SYMBOL = re.compile(r"\bSymbol (#?[^\s\[]+)")


class ReviewInput(ToolInput):
    schematic: Annotated[str, Field(description="The root .kicad_sch of the design.")]
    board: Annotated[
        str | None, Field(description="The .kicad_pcb. Without it no board check is made.")
    ] = None
    fab_house: FabHouseChoice = None
    run_erc: bool = Field(True, description="Without ERC the verdict is INCOMPLETE.")
    run_drc: bool = Field(True, description="Without DRC of a given board it is INCOMPLETE.")
    severity_filter: Literal["error", "warning", "info"] = Field(
        "warning", description="Lowest severity to list. The counts cover everything."
    )
    max_findings_per_check: Annotated[int, Field(ge=1, le=1000)] = 50


class ReviewItem(Record):
    description: str
    uuid: str | None
    location: Place | None


class ReviewFinding(Finding):
    check: CheckName
    rule: str | None = Field(default=None, description="KiCad's rule, for ERC and DRC.")
    items: list[ReviewItem] | None = None


class CheckSummary(Record):
    status: Literal["complete", "partial", "failed", "skipped"]
    counts: Counts
    findings_listed: int = 0
    findings_truncated: bool = False
    skipped_reason: str | None = None


class SchematicCoverage(Record):
    sheet_instances: int
    schematic_files: int
    symbol_instances: int
    resolved_symbols: int
    unresolved_symbols: int
    named_nets: int | None = Field(description="Null when the netlist could not be made.")
    multi_unit_symbols: int


class ReviewBoardCoverage(Record):
    footprints: int
    pads: int
    named_nets: int


class ReviewCoverage(Record):
    schematic: SchematicCoverage
    board: ReviewBoardCoverage | None


class Retry(Record):
    safe: Literal[True] = True
    scope: list[CheckName]
    instruction: str


class ReviewOutput(ToolOutput):
    verdict: Literal["READY", "NEEDS_REVIEW", "NOT_READY", "INCOMPLETE"]
    gate: Literal["pass", "fail", "blocked"]
    status: Status
    counts: Counts = Field(description="Of every check, before the filter and the cap.")
    checks: dict[CheckName, CheckSummary]
    findings: list[ReviewFinding]
    coverage: ReviewCoverage
    diagnostics: list[Diagnostic] = Field(
        description="What kept the review from being complete. Any entry makes it INCOMPLETE."
    )
    not_checked: list[NotChecked] = Field(description="Checks that were not made, and why.")
    retry: Retry | None


@dataclass
class _Check:
    status: Literal["complete", "partial", "failed", "skipped"]
    findings: list[ReviewFinding] = field(default_factory=list[ReviewFinding])
    skipped_reason: str | None = None
    #: The check raised, so another try may help.
    raised: bool = False


@dataclass
class _Review:
    args: ReviewInput
    ctx: ToolContext
    path: Path
    design: Design
    circuit: Circuit | None = None
    checks: dict[CheckName, _Check] = field(default_factory=dict[CheckName, _Check])
    diagnostics: list[Diagnostic] = field(default_factory=list[Diagnostic])
    not_checked: list[NotChecked] = field(default_factory=list[NotChecked])
    board: ReviewBoardCoverage | None = None

    def diagnose(self, code: str, message: str, source: str | None = None) -> None:
        entry = Diagnostic(code=code, message=message, source=source)
        if entry not in self.diagnostics:
            self.diagnostics.append(entry)

    def skip(self, check: str, reason: str) -> None:
        entry = NotChecked(check=check, reason=reason)
        if entry not in self.not_checked:
            self.not_checked.append(entry)

    def skip_check(self, name: CheckName, reason: str) -> None:
        self.checks[name] = _Check("skipped", skipped_reason=reason)
        self.skip(name, reason)

    async def attempt(
        self, name: CheckName, code: str, run: Callable[[ToolContext], Awaitable[None]]
    ) -> None:
        """Run one check. Whatever it raises becomes evidence that it did not run."""
        own = dataclasses.replace(self.ctx, warnings=[])
        try:
            await run(own)
        except Exception as exc:  # noqa: BLE001 - the review must report any failure of a check
            known = isinstance(exc, OkmError)
            message = exc.message if known else f"{type(exc).__name__}: {exc}"
            self.diagnose(code, message, name)
            self.checks[name] = _Check("failed", raised=True)
        for notice in own.warnings:
            if notice not in self.ctx.warnings:
                self.ctx.warnings.append(notice)

    def audited(self, name: CheckName, audit: Audit) -> None:
        facts = audit.fields()
        for entry in audit.not_checked:
            self.skip(entry.check, entry.reason)
        findings = [ReviewFinding(**f.model_dump(), check=name) for f in audit.findings]
        self.checks[name] = _Check(facts["status"], findings)

    # The checks

    async def erc(self, ctx: ToolContext) -> None:
        request = RunErcInput(
            project=None,
            schematic=str(self.path),
            severity="info",
            include_exclusions=False,
            limit=100_000,
            output=None,
            timeout_seconds=TIMEOUT_S,
        )
        result = await run_erc(request, ctx)
        self.disabled("erc", _ignored_erc(self.design))
        findings: list[ReviewFinding] = []
        for v in result.violations:
            items = [
                ReviewItem(
                    description=i.description,
                    uuid=i.uuid,
                    location=Place(x=i.pos.x, y=i.pos.y) if i.pos else None,
                )
                for i in v.items
            ]
            references = [m[1] for i in v.items if (m := _SYMBOL.search(i.description))]
            findings.append(_violation("erc", v.rule, v.severity, v.description, items, references))
            findings[-1].sheet_path = v.sheet.path
        self.checks["erc"] = _Check(
            "partial" if result.status == "incomplete" else "complete", findings
        )

    async def manufacturing(self, ctx: ToolContext, path: Path) -> None:
        fab, source = resolve_fab_house(self.args.fab_house, path, ctx)
        board = saved_board(path, ctx)
        audit = manufacturing(path, board, fab, source)
        facts = audit.coverage
        self.board = ReviewBoardCoverage(
            footprints=facts.footprints, pads=facts.pads, named_nets=facts.named_nets
        )
        if not facts.footprints:
            self.diagnose("zero_footprints", "The board has no footprints.", str(path))
        if not facts.pads:
            self.diagnose("zero_pads", "The board has no pads.", str(path))
        for entry in audit.diagnostics:
            self.diagnose(entry.code, entry.message, entry.source)
        for entry in audit.not_checked:
            self.skip(entry.check, entry.reason)
        findings = [ReviewFinding(**f.model_dump(), check="manufacturing") for f in audit.findings]
        self.checks["manufacturing"] = _Check(audit.status, findings)

    async def drc(self, ctx: ToolContext, path: Path) -> None:
        found = await check_board(
            ctx.kicad.cli_runner(),
            path,
            timeout_s=TIMEOUT_S,
            allowed_roots=ctx.settings.allowed_roots,
        )
        for code, message in found.gaps:
            self.diagnose(code, message, "drc")
        for code, message in found.notes:
            if code != "checks_disabled":
                ctx.warn(code, message)
        self.disabled("drc", found.disabled)
        if hidden := sum(map(len, found.hidden.values())):
            self.skip(
                "drc_exclusions",
                f"The project excludes {hidden} violations. run_drc with include_exclusions lists "
                "them.",
            )
        index = owners(found.board)
        findings: list[ReviewFinding] = []
        for category, rows in found.categories.items():
            if rows is None:
                message = f"KiCad's report says nothing about {category}."
                if category == "schematic_parity":
                    schematic = path.with_suffix(".kicad_sch")
                    why = "could not read" if schematic.is_file() else "found no"
                    message += f" It {why} {schematic.name}."
                self.diagnose("drc_category_not_reported", message, "drc")
            findings.extend(_board_violation(violation, index) for violation in rows or ())
        self.checks["drc"] = _Check("complete" if found.complete else "partial", findings)

    def disabled(self, check: Literal["erc", "drc"], rules: Iterable[str]) -> None:
        """Rules that the project ignores were not checked, whatever the report says."""
        listed = list(rules)
        if needed := [r for r in listed if r in NEEDED[check]]:
            message = f"The project switches off {', '.join(needed)}."
            self.diagnose("checks_disabled", message, check)
        for rule in listed:
            if rule not in needed:
                self.skip(f"{check}:{rule}", "The project switches this check off.")

    # The whole

    async def schematic_checks(self) -> None:
        design = self.design
        for entry in design.diagnostics:
            self.diagnose(entry.code, entry.message, entry.source)
        if not design.parts:
            self.diagnose("zero_symbol_instances", "The design has no parts.", str(self.path))
        if not self.args.run_erc:
            self.skip_check("erc", "run_erc is false.")
        else:
            await self.attempt("erc", "erc_unavailable", self.erc)
            project = load_project(design.hierarchy.project_file)
            if hidden := _exclusion_count(project):
                self.skip(
                    "erc_exclusions",
                    f"The project excludes {hidden} violations. run_erc with include_exclusions "
                    "lists them.",
                )

        async def load(ctx: ToolContext) -> None:
            self.circuit = await load_circuit(str(self.path), design.scope, ctx)

        circuit_error: _Check | None = None
        await self.attempt("decoupling", "netlist_export_failed", load)
        if self.circuit is None:
            circuit_error = self.checks["decoupling"]
        elif not self.circuit.named_nets:
            self.diagnose("zero_named_nets", "The design has no named nets.", str(self.path))
        for name, audit in CIRCUIT_AUDITS.items():
            if circuit_error is not None:
                self.checks[name] = circuit_error
                self.diagnose("check_failed", "There is no netlist to judge.", name)
                continue

            async def judge(
                ctx: ToolContext,
                name: CheckName = name,
                audit: Callable[[Circuit], Audit] = audit,
            ) -> None:
                circuit = cast(Circuit, self.circuit)
                if name == "power_rails":
                    found = power_rails(circuit, budget=read_budget(circuit, ctx))
                elif name == "decoupling" and self.args.board is not None:
                    found = decoupling(circuit, board=self.layout(ctx))
                else:
                    found = audit(circuit)
                self.audited(name, found)

            await self.attempt(name, "check_failed", judge)

        async def bom(ctx: ToolContext) -> None:
            self.audited("bom_health", bom_health(design, sourcing=read_sourcing(design, ctx)))

        await self.attempt("bom_health", "check_failed", bom)

    def layout(self, ctx: ToolContext) -> BoardDoc | None:
        """The given board for the capacitor distances, or None when it cannot be read."""
        try:
            return saved_board(board_path(ctx, cast(str, self.args.board)), ctx)
        except OkmError:  # the manufacturing check reports an unreadable board
            return None

    async def board_checks(self, path: Path | None) -> None:
        if path is None:
            for name in ("manufacturing", "drc"):
                self.skip_check(name, "no board given")
            return
        schematic = path.with_suffix(".kicad_sch")
        if schematic.is_file() and schematic.resolve() != self.design.hierarchy.root.path:
            self.diagnose(
                "board_of_another_design",
                f"KiCad compares {path.name} with {schematic.name}, not with "
                f"{self.design.hierarchy.root.path.name}.",
                str(path),
            )
        await self.attempt(
            "manufacturing", "board_parse_failed", lambda ctx: self.manufacturing(ctx, path)
        )
        if not self.args.run_drc:
            self.skip_check("drc", "run_drc is false.")
        else:
            await self.attempt("drc", "drc_unavailable", lambda ctx: self.drc(ctx, path))

    def coverage(self) -> ReviewCoverage:
        placed = [s for p in self.design.parts for _, s in p.units]
        resolved = sum(s.definition is not None for s in placed)
        files = self.design.hierarchy
        schematic = SchematicCoverage(
            sheet_instances=len(files.instances),
            schematic_files=len(files.files),
            symbol_instances=len(placed),
            resolved_symbols=resolved,
            unresolved_symbols=len(placed) - resolved,
            named_nets=self.circuit.named_nets if self.circuit else None,
            multi_unit_symbols=sum(
                len({s.unit for _, s in p.units}) > 1 for p in self.design.parts
            ),
        )
        return ReviewCoverage(schematic=schematic, board=self.board)

    def answer(self) -> ReviewOutput:
        switched_off = any(
            c.status == "skipped" and c.skipped_reason != "no board given"
            for c in self.checks.values()
        )
        everything = [f for c in self.checks.values() for f in c.findings]
        counts = count(everything)
        ran = [c.status for c in self.checks.values() if c.status != "skipped"]
        status: Status = "complete"
        if all(s == "failed" for s in ran):
            status = "failed"
        elif self.diagnostics or any(s != "complete" for s in ran):
            status = "partial"
        if status != "complete" or switched_off:
            gate, verdict = "blocked", "INCOMPLETE"
        elif counts.error:
            gate, verdict = "fail", "NOT_READY"
        elif counts.warning:
            gate, verdict = "pass", "NEEDS_REVIEW"
        else:
            gate, verdict = "pass", "READY"
        listed, summaries = self._listed()
        again: list[CheckName] = [name for name, c in self.checks.items() if c.raised]
        instruction = "Remove the cause that the diagnostics name, then run the review again."
        return ReviewOutput(
            verdict=verdict,
            gate=gate,
            status=status,
            counts=counts,
            checks=summaries,
            findings=listed,
            coverage=self.coverage(),
            diagnostics=self.diagnostics,
            not_checked=self.not_checked,
            retry=Retry(scope=again, instruction=instruction) if again else None,
        )

    def _listed(self) -> tuple[list[ReviewFinding], dict[CheckName, CheckSummary]]:
        least = RANK[self.args.severity_filter]
        listed: list[ReviewFinding] = []
        summaries: dict[CheckName, CheckSummary] = {}
        for name, check in self.checks.items():
            wanted = sorted((f for f in check.findings if RANK[f.severity] <= least), key=_order)
            kept = wanted[: self.args.max_findings_per_check]
            listed += kept
            summaries[name] = CheckSummary(
                status=check.status,
                counts=count(check.findings),
                findings_listed=len(kept),
                findings_truncated=len(kept) < len(wanted),
                skipped_reason=check.skipped_reason,
            )
        return sorted(listed, key=_order), summaries


def _order(finding: ReviewFinding) -> tuple[Any, ...]:
    reference = natural_key(finding.references[0]) if finding.references else ()
    return RANK[finding.severity], finding.check, reference, finding.code, finding.net or ""


def _violation(
    check: CheckName,
    rule: str,
    severity: str,
    description: str,
    items: Sequence[ReviewItem],
    references: Iterable[str],
) -> ReviewFinding:
    # An unknown level is taken for the worst.
    level = cast(Severity, severity if severity in RANK else "error")
    where = "schematic" if check == "erc" else "board"
    return ReviewFinding(
        check=check,
        severity=level,
        code=rule,
        rule=rule,
        category=check,
        references=sorted(set(references), key=natural_key),
        location=items[0].location if items else None,
        message=" / ".join([description, *(i.description for i in items)]),
        recommendation=f"Correct the {where}, or exclude this violation in KiCad with a reason.",
        items=list(items),
    )


def _board_violation(violation: cli.Violation, index: dict[str, list[Owner]]) -> ReviewFinding:
    items = [
        ReviewItem(
            description=i.description,
            uuid=i.uuid,
            location=Place(x=i.pos.x, y=i.pos.y) if i.pos else None,
        )
        for i in violation.items
    ]
    references = [
        owner.reference
        for item in violation.items
        for owner in index.get((item.uuid or "").lower(), [])
        if owner.reference
    ]
    return _violation(
        "drc", violation.rule, violation.severity, violation.description, items, references
    )


def _ignored_erc(design: Design) -> list[str]:
    """ERC checks that the project ignores although KiCad makes them."""
    stored = severities(load_project(design.hierarchy.project_file), "erc")
    return [
        rule
        for rule, check in ERC_RULES.items()
        if stored.get(rule) == "ignore" and "ignore" not in (check.in_9, check.in_10)
    ]


def _exclusion_count(project: dict[str, Any]) -> int:
    erc: Any = project.get("erc")
    stored: Any = cast("dict[str, Any]", erc).get("erc_exclusions") if isinstance(erc, dict) else []
    return len(cast("list[Any]", stored)) if isinstance(stored, list) else 0


def _revisions(files: Iterable[Path]) -> dict[Path, str | None]:
    return {path: current_revision(path) for path in files}


async def run_design_review(args: ReviewInput, ctx: ToolContext) -> ReviewOutput:
    path = input_path(args.schematic, "schematic", ".kicad_sch", ctx.settings)
    board = None if args.board is None else board_path(ctx, args.board)
    resolve_fab_house(args.fab_house, board or path, ctx)  # refuse an unknown name at once
    design = load_design(str(path), "file", ctx)
    review = _Review(args, ctx, path, design)
    if design.hierarchy.root.path == path:
        design.scope, design.subjects = "hierarchy", design.parts
    else:
        root = design.hierarchy.root.path
        message = f"{path.name} is a sheet of {root.name}. Review the root to judge the design."
        review.diagnose("not_root_sheet", message, str(root))
    project = design.hierarchy.project_file
    files = [*design.hierarchy.files, *([project] if project else [])]
    if board is not None:
        files += [board, *(p for p in [board.with_suffix(".kicad_pro")] if p not in files)]
        warn_if_open([board], ctx)
    before = {**_revisions(files), **{p: f.revision for p, f in design.hierarchy.files.items()}}
    await review.schematic_checks()
    await review.board_checks(board)
    if changed := [p.name for p, revision in _revisions(files).items() if before[p] != revision]:
        review.diagnose(
            "changed_during_review",
            f"{', '.join(changed)} changed during the review, so the checks saw different designs.",
        )
    return review.answer()
