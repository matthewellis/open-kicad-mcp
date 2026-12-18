# SPDX-License-Identifier: Apache-2.0
"""The tools of the requirements record. The check compares it with the netlist (A-REV-10)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import Field, JsonValue

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.safety import atomic_write, document_lock, ensure_state_dir
from open_kicad_mcp.kicad.schematic.nets import NetPin, NetView
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from . import record as rec
from .model import Circuit, Counts, Part, PinRef, Place, load_circuit

ProjectPath = Annotated[str, Field(description="The .kicad_pro file or its directory.")]
Verdict: TypeAlias = Literal["met", "not_met", "unverified", "waived", "stale"]
_UNITS = {"ma": 1.0, "a": 1000.0, "v": 1.0, "mv": 0.001}


# Reading and writing ------------------------------------------------------------------------------


class ProjectInput(ToolInput):
    project: ProjectPath


class Validation(Record):
    valid: bool
    problems: list[rec.Problem]


class GetRequirementsOutput(ToolOutput):
    path: str
    record: JsonValue = Field(description="As stored, even when it is invalid. Null: no file.")
    record_sha256: str | None
    validation: Validation


async def get_design_requirements(args: ProjectInput, ctx: ToolContext) -> GetRequirementsOutput:
    file = rec.record_file(resolve_project(args.project, ctx.settings), ctx)
    stored = None if file.data is None else rec.parse(file.data, file.path)
    problems = [] if file.data is None else rec.check_record(stored)[1]
    return GetRequirementsOutput(
        path=str(file.path),
        record=stored,
        record_sha256=file.sha256,
        validation=Validation(valid=file.data is not None and not problems, problems=problems),
    )


class SetRequirementsInput(ProjectInput):
    record: dict[str, JsonValue] = Field(
        description="The complete new record: format 'okm.requirements', version 1, and any of "
        "blocks, ports, rails, components, pin_dispositions and requirements."
    )
    expected_sha256: str | None = Field(
        description="record_sha256 from get_design_requirements. Null: there must be no file yet."
    )
    dry_run: bool = Field(False, description="Check everything but write nothing.")


class SetRequirementsOutput(ToolOutput):
    path: str
    changed: bool
    record_sha256: str | None = Field(description="Of the file as it is now.")
    previous_sha256: str | None
    validation: Validation
    dry_run: bool


async def set_design_requirements(
    args: SetRequirementsInput, ctx: ToolContext
) -> SetRequirementsOutput:
    files = resolve_project(args.project, ctx.settings)
    _, problems = rec.check_record(args.record)
    if problems:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The record has {len(problems)} problems. The first is at {problems[0].path or '/'}: "
            f"{problems[0].reason}",
            field="record",
            reason="invalid_record",
            problems=[p.model_dump() for p in problems],
        )
    data = rec.canonical(args.record)
    path = rec.record_file(files, ctx).path
    with document_lock(path, ctx.settings.lock_dir):
        file = rec.record_file(files, ctx)
        if args.expected_sha256 != file.sha256:
            raise OkmError(
                ErrorKind.CONFLICT,
                "There is no requirements record yet. Pass null to create it."
                if file.data is None
                else "The requirements record is not the one you read.",
                reason="hash_mismatch",
                hint="Read it again with get_design_requirements.",
                paths=[str(path)],
                current_sha256=file.sha256,
            )
        changed = data != file.data and not args.dry_run
        if changed:
            ensure_state_dir(files.directory)
            atomic_write(
                path,
                data,
                expected_revision=None if file.data is None else file_revision(file.data),
                must_not_exist=file.data is None,
            )
    return SetRequirementsOutput(
        path=str(path),
        changed=changed,
        record_sha256=hashlib.sha256(data).hexdigest() if changed else file.sha256,
        previous_sha256=file.sha256,
        validation=Validation(valid=True, problems=[]),
        dry_run=args.dry_run,
    )


# Checking -----------------------------------------------------------------------------------------


class CheckRequirementsInput(ProjectInput):
    schematic: str | None = Field(
        None, description="The root .kicad_sch. Default: the one named like the project."
    )


class RequirementFinding(Record):
    code: str
    severity: Literal["error", "warning"]
    path: str = Field(description="JSON pointer into the record.")
    message: str
    margin: float | None = Field(
        default=None, description="Negative: by how much a limit is missed."
    )
    net: str | None = None
    pin: PinRef | None = None
    sheet_path: str | None = None
    location: Place | None = Field(default=None, description="In mm, on the sheet.")


class RequirementResult(Record):
    id: str
    verdict: Verdict
    evaluated: bool = Field(description="Whether the netlist itself decided the verdict.")
    subject_sha256: str = Field(description="Store this in a conclusion about the requirement.")
    recorded_conclusion: dict[str, JsonValue] | None


class CheckRequirementsOutput(ToolOutput):
    record_sha256: str | None
    netlist_sha256: str | None
    findings: list[RequirementFinding]
    requirements: list[RequirementResult]
    counts: Counts
    gate: Literal["pass", "fail", "blocked"] = Field(
        description="blocked: the record or the design could not be read completely."
    )


@dataclass
class _Check:
    record: rec.Requirements
    circuit: Circuit
    findings: list[RequirementFinding] = field(default_factory=list[RequirementFinding])

    def add(self, severity: Literal["error", "warning"], code: str, path: str, text: str) -> None:
        self.findings.append(
            RequirementFinding(code=code, severity=severity, path=path, message=text)
        )

    # What the record names

    def net(self, name: str, path: str) -> NetView | None:
        try:
            return self.circuit.nets.resolve(name)
        except OkmError as exc:
            if exc.kind is ErrorKind.AMBIGUOUS_TARGET:
                names = ", ".join(exc.fields["candidates"])
                text = f"{name} can be any of these nets: {names}."
                self.add("error", "ambiguous_target", path, text)
            else:
                self.add("error", "dangling_target", path, f"The design has no net {name}.")
            return None

    def part(self, reference: str, path: str) -> Part | None:
        found = self.circuit.by_reference.get(reference)
        if found is None:
            self.add("error", "dangling_target", path, f"The design has no part {reference}.")
        return found

    def pin(self, reference: str, number: str, path: str) -> list[NetView]:
        """The nets of a pin: one, unless several units share the pin."""
        part = self.part(reference, f"{path}/reference")
        if part is None:
            return []
        found = self.circuit.nets.of_pin(reference, number)
        if not found:
            text = f"{reference} has no placed pin {number}."
            self.add("error", "dangling_target", f"{path}/pin", text)
        return found

    @cached_property
    def port_nets(self) -> dict[str, NetView | None]:
        ports = enumerate(self.record.ports)
        return {p.id: self.net(p.net, rec.pointer("ports", i, "net")) for i, p in ports}

    @cached_property
    def rail_nets(self) -> dict[str, NetView | None]:
        rails = enumerate(self.record.rails)
        return {r.id: self.net(r.net, rec.pointer("rails", i, "net")) for i, r in rails}

    def voltage_on(self, part: Part) -> float | None:
        """The highest nominal voltage of the rails on a part. The sign does not matter to it."""
        nets = {id(net) for _, net in self.circuit.pins(part)}
        found = [
            abs(rail.nominal_v)
            for rail in self.record.rails
            if (net := self.rail_nets[rail.id]) is not None and id(net) in nets
        ]
        return max(found, default=None)

    # The whole record

    def check_record(self) -> None:
        circuit, record = self.circuit, self.record
        for i, block in enumerate(record.blocks):
            for j, reference in enumerate(block.references):
                self.part(reference, rec.pointer("blocks", i, "references", j))
        for i, port in enumerate(record.ports):
            if port.peer is None:
                continue
            here, there = self.port_nets[port.id], self.port_nets[port.peer]
            if here is not None and there is not None and here is not there:
                path = rec.pointer("ports", i, "peer")
                text = f"{port.id} is on {here.name}, but its peer {port.peer} is on {there.name}."
                self.add("error", "missing_peer", path, text)
                self.findings[-1].net = here.name
        for i, rail in enumerate(record.rails):
            if rail.source_reference is not None:
                self.part(rail.source_reference, rec.pointer("rails", i, "source_reference"))
            for j, load in enumerate(rail.loads):
                self.part(load.reference, rec.pointer("rails", i, "loads", j, "reference"))
            total = sum(load.max_ma for load in rail.loads)
            if rail.capacity_ma is not None and total > rail.capacity_ma:
                margin = round(rail.capacity_ma - total, 9)
                text = f"{rail.id} can supply {rail.capacity_ma:g} mA, but its loads take up to "
                path = rec.pointer("rails", i, "capacity_ma")
                self.add("error", "limit_violated", path, f"{text}{total:g} mA.")
                self.findings[-1].margin = margin
                self.findings[-1].net = rail.net
        budgeted = {id(n) for n in self.rail_nets.values() if n is not None}
        for net in circuit.rails:
            if id(net) not in budgeted:
                text = f"The supply net {net.name} is not among the rails of the record."
                self.add("warning", "unbudgeted_rail", "/rails", text)
                self.findings[-1].net = net.name
        for i, component in enumerate(record.components):
            part = self.part(component.reference, rec.pointer("components", i, "reference"))
            rating = component.ratings.voltage_v if component.ratings else None
            highest = self.voltage_on(part) if part else None
            if rating is not None and highest is not None and highest > rating:
                path = rec.pointer("components", i, "ratings", "voltage_v")
                text = f"{component.reference} is rated {rating:g} V but is on a rail of "
                self.add("error", "limit_violated", path, f"{text}{highest:g} V.")
                self.findings[-1].margin = round(rating - highest, 9)
        self._pins()

    def _pins(self) -> None:
        explained: set[tuple[str, str]] = set()
        for i, entry in enumerate(self.record.pin_dispositions):
            self.pin(entry.reference, entry.pin, rec.pointer("pin_dispositions", i))
            explained.add((entry.reference, entry.pin))
        for part in self.circuit.parts:
            for pin, net in self.circuit.pins(part):
                if (
                    len(net.pins) > 1
                    or (pin.reference, pin.number) in explained
                    or self.circuit.marked_unconnected(pin)
                ):
                    continue
                name = f" ({pin.name})" if pin.name else ""
                text = (
                    f"{pin.reference} pin {pin.number}{name} is connected to nothing, without a "
                    "no-connect flag and without a reason in the record."
                )
                self.add("warning", "unclassified_pin", "/pin_dispositions", text)
                self._locate(self.findings[-1], pin, net)

    def _locate(self, finding: RequirementFinding, pin: NetPin, net: NetView) -> None:
        finding.net = net.name
        finding.pin = PinRef(reference=pin.reference, pin=pin.number, pin_name=pin.name)
        finding.sheet_path = pin.sheet.sheet_path if pin.sheet else None
        if pin.pin is not None:
            x, y = pin.pin.at
            finding.location = Place(x=mm(x), y=mm(y))

    # One requirement

    def facts(self, target: rec.Target, path: str) -> tuple[list[Any], bool]:
        """What the design says about a target, and whether the target exists."""
        match target:
            case rec.NetTarget():
                net = self.net(target.name, f"{path}/name")
                return [_net_facts(net)], net is not None
            case rec.ComponentTarget():
                part = self.part(target.reference, f"{path}/reference")
                return [self._part_facts(target.reference)], part is not None
            case rec.PinTarget():
                nets = self.pin(target.reference, target.pin, path)
                names = sorted(n.name for n in nets)
                return [["pin", target.reference, target.pin, names]], bool(nets)
            case rec.BlockTarget():
                block = next(b for b in self.record.blocks if b.id == target.id)
                return [self._part_facts(r) for r in block.references], True
            case rec.RailTarget():
                rail = next(r for r in self.record.rails if r.id == target.id)
                net = self.rail_nets[rail.id]
                parts = [self._part_facts(load.reference) for load in rail.loads]
                return [_net_facts(net), *parts], net is not None
            case rec.PortTarget():
                net = self.port_nets[target.id]
                return [_net_facts(net)], net is not None

    def _part_facts(self, reference: str) -> list[Any]:
        part = self.circuit.by_reference.get(reference)
        if part is None:
            return ["component", reference, None]
        pins = sorted((pin.number, net.name) for pin, net in self.circuit.pins(part))
        return ["component", reference, part.value, part.footprint, part.dnp, pins]

    def requirement(self, index: int, wanted: rec.Requirement) -> RequirementResult:
        base = rec.pointer("requirements", index)
        subject: list[Any] = []
        found = True
        for j, target in enumerate(wanted.targets):
            facts, exists = self.facts(target, f"{base}/targets/{j}")
            subject += facts
            found = found and exists
        unique = sorted({json.dumps(f, ensure_ascii=True) for f in subject})
        sha256 = hashlib.sha256("\n".join(unique).encode()).hexdigest()

        outcome, why, margin = self._evaluate(wanted) if found else (None, "", None)
        conclusion = wanted.conclusion
        stale = conclusion is not None and conclusion.subject_sha256 != sha256
        waived = conclusion is not None and not stale and conclusion.status == "waived"
        if stale:
            text = f"The design has changed since {wanted.id} was judged. Judge it again."
            self.add("warning", "stale_conclusion", f"{base}/conclusion", text)
        if outcome is False:
            code = "limit_violated" if wanted.kind == "limit" else "requirement_not_met"
            if waived:
                self.add("warning", "waived_violation", base, f"{wanted.id} is waived: {why}")
            else:
                self.add("error", code, base, f"{wanted.id} is not met: {why}")
            self.findings[-1].margin = margin
        verdict: Verdict
        if stale:
            verdict = "stale"
        elif waived:
            verdict = "waived"
        elif outcome is not None:
            verdict = "met" if outcome else "not_met"
        else:
            verdict = conclusion.status if conclusion else "unverified"
            if verdict == "not_met":
                text = f"{wanted.id} is recorded as not met."
                self.add("error", "requirement_not_met", base, text)
            elif verdict == "unverified":
                text = f"Nobody has judged {wanted.id}, and the netlist cannot decide it."
                self.add("warning", "unresolved_requirement", base, text)
        return RequirementResult(
            id=wanted.id,
            verdict=verdict,
            evaluated=outcome is not None,
            subject_sha256=sha256,
            recorded_conclusion=conclusion.model_dump(exclude_none=True) if conclusion else None,
        )

    def _evaluate(self, wanted: rec.Requirement) -> tuple[bool | None, str, float | None]:
        """Whether the design meets a requirement (None: it cannot tell), why, and the margin."""
        if wanted.kind == "presence":
            parts = [t.reference for t in wanted.targets if isinstance(t, rec.ComponentTarget)]
            unfitted = [r for r in parts if self.circuit.by_reference[r].dnp]
            text = f"not fitted (DNP): {', '.join(unfitted)}."
            return (not unfitted if parts else None), text, None
        if wanted.kind == "connectivity":
            names: list[set[str]] = []
            for target in wanted.targets:
                if isinstance(target, rec.NetTarget):
                    names.append({self.circuit.nets.resolve(target.name).name})
                elif isinstance(target, rec.PinTarget):
                    nets = self.circuit.nets.of_pin(target.reference, target.pin)
                    names.append({n.name for n in nets})
            if len(names) < 2:
                return None, "", None
            listed = ", ".join(sorted(set[str]().union(*names)))
            return bool(set.intersection(*names)), f"the targets are on {listed}.", None
        if wanted.kind == "limit" and wanted.limit is not None:
            return self._limit(wanted, wanted.limit)
        return None, "", None

    def _limit(
        self, wanted: rec.Requirement, limit: rec.Limit
    ) -> tuple[bool | None, str, float | None]:
        volts = limit.quantity == "rated_voltage_margin_v"
        scale = _UNITS.get(limit.unit.strip().lower())
        if scale is None or limit.unit.strip().lower().endswith("v") != volts:
            return None, "", None
        values = [
            self._rated_margin(t.reference) if volts else self._rail_current(t.id, limit.quantity)  # pyright: ignore[reportAttributeAccessIssue]
            for t in wanted.targets
            if isinstance(t, rec.ComponentTarget if volts else rec.RailTarget)
        ]
        known = [v / scale for v in values if v is not None]
        if not values or len(known) < len(values):
            return None, "", None
        upper = limit.comparator in ("lt", "le")
        margins = {v: round(limit.value - v if upper else v - limit.value, 9) for v in known}
        worst = min(known, key=lambda v: margins[v])
        margin = margins[worst]
        met = margin > 0 or (margin == 0 and limit.comparator in ("le", "ge"))
        word = {"lt": "below", "le": "at most", "ge": "at least", "gt": "above"}[limit.comparator]
        text = f"{limit.quantity} is {worst:g} {limit.unit}, not {word} {limit.value:g}."
        return met, text, margin

    def _rail_current(self, rail_id: str, quantity: str) -> float | None:
        rail = next(r for r in self.record.rails if r.id == rail_id)
        if not rail.loads:
            return None  # nobody has listed the loads
        load = sum(entry.max_ma for entry in rail.loads)
        if quantity == "rail_load_ma":
            return load
        if quantity == "rail_headroom_ma" and rail.capacity_ma is not None:
            return rail.capacity_ma - load
        return None

    def _rated_margin(self, reference: str) -> float | None:
        ratings = [
            c.ratings.voltage_v
            for c in self.record.components
            if c.reference == reference and c.ratings and c.ratings.voltage_v is not None
        ]
        highest = self.voltage_on(self.circuit.by_reference[reference])
        return min(ratings) - highest if ratings and highest is not None else None


def _net_facts(net: NetView | None) -> list[Any]:
    if net is None:
        return ["net", None]
    pins = {(p.reference, p.number) for p in net.pins}
    return ["net", sorted(pins, key=lambda p: (natural_key(p[0]), natural_key(p[1])))]


def _answer(
    record_sha256: str | None,
    findings: Iterable[RequirementFinding],
    *,
    blocked: bool = False,
    netlist_sha256: str | None = None,
    requirements: list[RequirementResult] | None = None,
) -> CheckRequirementsOutput:
    listed = sorted(findings, key=lambda f: f.severity != "error")
    errors = sum(f.severity == "error" for f in listed)
    return CheckRequirementsOutput(
        record_sha256=record_sha256,
        netlist_sha256=netlist_sha256,
        findings=listed,
        requirements=requirements or [],
        counts=Counts(error=errors, warning=len(listed) - errors),
        gate="blocked" if blocked else "fail" if errors else "pass",
    )


def _blocking(code: str, message: str, path: str = "") -> RequirementFinding:
    return RequirementFinding(code=code, severity="error", path=path, message=message)


def _usable_record(file: rec.RecordFile) -> tuple[rec.Requirements | None, list[rec.Problem]]:
    try:
        return rec.check_record(rec.parse(file.data or b"", file.path))
    except OkmError as exc:
        return None, [rec.Problem(path="", reason=exc.message)]


async def check_design_requirements(
    args: CheckRequirementsInput, ctx: ToolContext
) -> CheckRequirementsOutput:
    files = resolve_project(args.project, ctx.settings)
    file = rec.record_file(files, ctx)
    if file.data is None:
        text = "The project has no requirements record. Create it with set_design_requirements."
        return _answer(None, [_blocking("record_missing", text)], blocked=True)
    record, problems = _usable_record(file)
    if record is None:
        findings = [_blocking("record_invalid", p.reason, p.path) for p in problems]
        return _answer(file.sha256, findings, blocked=True)
    schematic = Path(args.schematic) if args.schematic else files.roles["root_schematic"]
    circuit = await load_circuit(str(schematic), "hierarchy", ctx)
    check = _Check(record, circuit)
    check.check_record()
    results = [check.requirement(i, r) for i, r in enumerate(record.requirements)]
    unseen = [_blocking("design_incomplete", d.message) for d in circuit.diagnostics]
    netlist = circuit.nets.netlist
    return _answer(
        file.sha256,
        [*unseen, *check.findings],
        blocked=bool(unseen),
        netlist_sha256=netlist.sha256 if netlist else None,
        requirements=results,
    )
