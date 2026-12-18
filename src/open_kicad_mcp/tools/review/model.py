# SPDX-License-Identifier: Apache-2.0
"""The design that the schematic audits judge, and the records they answer with (A-REV-01)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.netlist import natural_key
from open_kicad_mcp.kicad.safety import kicad_lock_path
from open_kicad_mcp.kicad.schematic import Hierarchy, SheetInstance, find_hierarchy
from open_kicad_mcp.kicad.schematic.connectivity import NoConnect
from open_kicad_mcp.kicad.schematic.fields import attributes_of
from open_kicad_mcp.kicad.schematic.nets import DesignNets, NetPin, NetView
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, Point, mm, read_symbols
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..schematic.analysis.common import load_nets
from . import classify

Severity: TypeAlias = Literal["error", "warning", "info"]
Scope: TypeAlias = Literal["file", "hierarchy"]
Status: TypeAlias = Literal["complete", "partial", "failed"]
RANK: dict[str, int] = {"error": 0, "warning": 1, "info": 2}

#: Where nets come from. The tests without KiCad use our own trace instead.
NET_SOURCE: Literal["netlist", "file_trace"] = "netlist"
_DIAGNOSTIC = {"sheet_unreadable": "schematic_parse_failed"}


# Records ------------------------------------------------------------------------------------------


class Place(Record):
    x: float
    y: float


class PinRef(Record):
    reference: str
    pin: str
    pin_name: str


class Finding(Record):
    severity: Severity
    code: str
    category: str
    references: list[str] = Field(default_factory=list[str])
    net: str | None = None
    pin: PinRef | None = None
    sheet_path: str | None = None
    location: Place | None = Field(None, description="In mm, on the sheet or the board.")
    message: str
    recommendation: str


class Counts(Record):
    error: int = 0
    warning: int = 0
    info: int = 0


class Diagnostic(Record):
    """Something that kept a check from seeing the whole design."""

    code: str
    message: str
    source: str | None = None


class NotChecked(Record):
    check: str
    reason: str


class Coverage(Record):
    root: str
    sheet_instances: int
    schematic_files: int
    subject_parts: int
    nets: int | None


class AuditOutput(ToolOutput):
    audit: str
    schematic_scope: Scope
    status: Status = Field(
        description="partial: diagnostics say what could not be seen. failed: nothing was checked."
    )
    coverage: Coverage
    findings: list[Finding]
    counts: Counts
    diagnostics: list[Diagnostic]
    not_checked: list[NotChecked] = Field(description="Checks that were not made, and why.")


class ScopedInput(ToolInput):
    schematic: Annotated[str, Field(description="A .kicad_sch file.")]
    schematic_scope: Annotated[
        Scope,
        Field(
            description="file: judge the parts on this sheet, with their nets across the design. "
            "hierarchy: judge every part; schematic must be the root sheet."
        ),
    ] = "file"


def count(findings: Iterable[Finding]) -> Counts:
    found = [f.severity for f in findings]
    return Counts(
        error=found.count("error"), warning=found.count("warning"), info=found.count("info")
    )


def order(finding: Finding) -> tuple[Any, ...]:
    return (
        RANK[finding.severity],
        natural_key(finding.references[0] if finding.references else ""),
        natural_key(finding.pin.pin if finding.pin else ""),
        finding.net or "",
        finding.code,
    )


# Parts --------------------------------------------------------------------------------------------


@dataclass
class Part:
    """One component of the design, with every placed unit."""

    reference: str
    units: list[tuple[SheetInstance, PlacedSymbol]]
    value: str
    footprint: str
    dnp: bool
    in_bom: bool
    on_board: bool
    #: User fields of all units. A field that is set in any unit counts as set.
    fields: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def fitted(self) -> bool:
        return self.on_board and not self.dnp

    @property
    def sheet(self) -> SheetInstance:
        return self.units[0][0]

    @property
    def at(self) -> Point:
        return self.units[0][1].at


def set_text(text: str) -> str:
    """A stored text, where ``~`` is KiCad's way to write that there is none."""
    return "" if text.strip() == "~" else text.strip()


def _sheet_flags(design: Hierarchy) -> dict[str, dict[str, bool]]:
    """The attributes that each use of a sheet passes on to its parts."""
    found: dict[str, dict[str, bool]] = {}
    by_path = {i.uuid_path: i for i in design.instances}

    def flags(sheet: SheetInstance) -> dict[str, bool]:
        if sheet.uuid_path not in found:
            own = {"dnp": False, "in_bom": True, "on_board": True}
            if sheet.box is not None:
                own = {k: v for k, v in attributes_of(sheet.box).items() if k in own}
            if (parent := by_path.get(sheet.parent or "")) is not None:
                above = flags(parent)
                own = {
                    "dnp": own["dnp"] or above["dnp"],
                    "in_bom": own["in_bom"] and above["in_bom"],
                    "on_board": own["on_board"] and above["on_board"],
                }
            found[sheet.uuid_path] = own
        return found[sheet.uuid_path]

    for instance in design.instances:
        flags(instance)
    return found


def read_parts(design: Hierarchy, symbols: dict[Path, list[PlacedSymbol]]) -> list[Part]:
    """The components of a design in natural order. Parts without a number stay apart."""
    inherited = _sheet_flags(design)
    placed: dict[tuple[str, str], list[tuple[SheetInstance, PlacedSymbol]]] = {}
    for sheet in design.instances:
        for symbol in symbols[sheet.path]:
            reference = symbol.reference(design.project_name, sheet.uuid_path)
            if symbol.is_power or reference.startswith("#"):
                continue
            numbered = reference and not reference.endswith("?")
            key = "" if numbered else f"{sheet.uuid_path}/{symbol.uuid}"
            placed.setdefault((reference, key), []).append((sheet, symbol))
    parts: list[Part] = []
    for (reference, _), units in placed.items():
        properties: dict[str, str] = {}
        flags: list[dict[str, bool]] = []
        for sheet, symbol in units:
            for node in symbol.node.find_all("property"):
                name = node.get(0) or ""
                properties[name] = properties.get(name) or set_text(node.get(1) or "")
            own, above = attributes_of(symbol.node), inherited[sheet.uuid_path]
            flags.append(
                {
                    "dnp": own["dnp"] or above["dnp"],
                    "in_bom": own["in_bom"] and above["in_bom"],
                    "on_board": own["on_board"] and above["on_board"],
                }
            )
        parts.append(
            Part(
                reference=reference,
                units=units,
                value=properties.pop("Value", ""),
                footprint=properties.pop("Footprint", ""),
                # Units should agree. When they do not, the part is judged, not skipped.
                dnp=all(f["dnp"] for f in flags),
                in_bom=any(f["in_bom"] for f in flags),
                on_board=any(f["on_board"] for f in flags),
                fields=properties,
            )
        )
    return sorted(parts, key=lambda p: natural_key(p.reference))


# The design ---------------------------------------------------------------------------------------


@dataclass
class Design:
    """The files of a design, its parts, and the parts that are judged."""

    path: Path
    hierarchy: Hierarchy
    scope: Scope
    parts: list[Part]
    subjects: list[Part]
    diagnostics: list[Diagnostic]
    named_nets: int = 0

    @cached_property
    def by_reference(self) -> dict[str, Part]:
        return {p.reference: p for p in self.parts}

    def coverage(self, nets: int | None) -> Coverage:
        return Coverage(
            root=str(self.hierarchy.root.path),
            sheet_instances=len(self.hierarchy.instances),
            schematic_files=len(self.hierarchy.files),
            subject_parts=len(self.subjects),
            nets=nets,
        )


def _diagnostics(
    design: Hierarchy, symbols: dict[Path, list[PlacedSymbol]], parts: Sequence[Part]
) -> list[Diagnostic]:
    found = [
        Diagnostic(
            code=_DIAGNOSTIC.get(p.kind, p.kind),
            message=p.message,
            source=p.file or str(p.parent),
        )
        for p in design.problems
    ]
    for path, listed in symbols.items():
        if unknown := sorted({s.stored_reference for s in listed if s.definition is None}):
            message = f"{path.name} has no definition for the symbols of {', '.join(unknown)}."
            found.append(
                Diagnostic(code="unresolved_library_symbol", message=message, source=str(path))
            )
    repeated = [
        p.reference
        for p in parts
        if len({(s.unit) for _, s in p.units}) < len(p.units)
        or len({s.lib_id for _, s in p.units}) > 1
    ]
    if repeated:
        message = f"Several parts share a reference: {', '.join(repeated)}."
        found.append(Diagnostic(code="references_not_unique", message=message))
    if unnumbered := [p for p in parts if not p.reference or p.reference.endswith("?")]:
        message = f"{len(unnumbered)} parts have no number yet. Annotate the schematic."
        found.append(Diagnostic(code="not_annotated", message=message))
    return found


def build_design(
    path: Path,
    hierarchy: Hierarchy,
    scope: Scope,
    ctx: ToolContext,
    symbols: dict[Path, list[PlacedSymbol]] | None = None,
) -> Design:
    if scope == "hierarchy" and hierarchy.root.path != path:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is a sheet of {hierarchy.root.path.name}. "
            "The scope hierarchy needs the root sheet.",
            field="schematic",
            reason="not_root_sheet",
            root=str(hierarchy.root.path),
        )
    warn_if_open(hierarchy.files, ctx)
    symbols = symbols or {p: read_symbols(f.root) for p, f in hierarchy.files.items()}
    parts = read_parts(hierarchy, symbols)
    here = {i.uuid_path for i in hierarchy.uses(path)}
    subjects = [
        p for p in parts if scope == "hierarchy" or any(s.uuid_path in here for s, _ in p.units)
    ]
    return Design(path, hierarchy, scope, parts, subjects, _diagnostics(hierarchy, symbols, parts))


def warn_if_open(files: Iterable[Path], ctx: ToolContext) -> None:
    if held := [p.name for p in files if kicad_lock_path(p).exists()]:
        ctx.warn(
            "open_in_kicad",
            f"A lock file says that KiCad has {', '.join(held)} open. Only saved work is judged.",
        )


def load_design(raw: str, scope: Scope, ctx: ToolContext) -> Design:
    """The files alone, without kicad-cli."""
    path = input_path(raw, "schematic", ".kicad_sch", ctx.settings)
    return build_design(
        path, find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots), scope, ctx
    )


@dataclass
class Circuit(Design):
    """A design with its nets."""

    nets: DesignNets = field(kw_only=True)

    @cached_property
    def rails(self) -> list[NetView]:
        """The supply nets that reach a pin."""
        return [n for n in self.nets.nets if n.pins and self.is_rail(n)]

    def is_ground(self, net: NetView) -> bool:
        return classify.is_ground(net.name) or any(map(classify.is_ground, _power_symbols(net)))

    def is_rail(self, net: NetView) -> bool:
        if not net.named or self.is_ground(net):
            return False
        return classify.is_power_name(net.name) or bool(_power_symbols(net))

    def part(self, pin: NetPin) -> Part | None:
        return self.by_reference.get(pin.reference)

    def fitted_parts(self, net: NetView) -> list[Part]:
        """The parts on a net that will be on the board, each once."""
        found = {p.reference: p for pin in net.pins if (p := self.part(pin)) and p.fitted}
        return list(found.values())

    def pins(self, part: Part) -> list[tuple[NetPin, NetView]]:
        return self._pins_of.get(part.reference, [])

    @cached_property
    def _pins_of(self) -> dict[str, list[tuple[NetPin, NetView]]]:
        found: dict[str, list[tuple[NetPin, NetView]]] = {}
        for net in self.nets.nets:
            for pin in net.pins:
                found.setdefault(pin.reference, []).append((pin, net))
        for listed in found.values():
            listed.sort(key=lambda entry: natural_key(entry[0].number))
        return found

    def marked_unconnected(self, pin: NetPin) -> bool:
        """Whether a no-connect flag, or the type of the pin, says that it stays open."""
        if pin.type == "no_connect":
            return True
        netlist = self.nets.netlist
        if netlist is not None and any(
            node.no_connect
            for net in netlist.nets_of(pin.reference, pin.number)
            for node in net.nodes
            if (node.reference, node.pin) == (pin.reference, pin.number)
        ):
            return True
        if pin.sheet is None or pin.pin is None:
            return False
        graph = self.nets.trace.graphs[pin.sheet.path]
        return any(isinstance(item, NoConnect) for item in graph.at(pin.pin.at))


def _power_symbols(net: NetView) -> list[str]:
    return [n.text for _, n in net.tags if n.source in ("power_symbol", "local_power")]


async def load_circuit(raw: str, scope: Scope, ctx: ToolContext) -> Circuit:
    """The design with KiCad's nets. Raises when kicad-cli cannot export them."""
    path, nets = await load_nets(raw, NET_SOURCE, ctx)
    trace = nets.trace
    symbols = {p: g.symbols for p, g in trace.graphs.items()}
    design = build_design(path, trace.hierarchy, scope, ctx, symbols)
    facts = {name: getattr(design, name) for name in Design.__dataclass_fields__}
    if nets.netlist is not None:
        # KiCad has resolved the text variables in values.
        for part in design.parts:
            if known := nets.netlist.by_reference.get(part.reference):
                part.value = set_text(known.value)
    if trace.untraced_buses and nets.netlist is None:
        message = "Buses connect sheets, and the file trace does not follow them."
        design.diagnostics.append(Diagnostic(code="buses_not_traced", message=message))
    circuit = Circuit(**facts, nets=nets)
    circuit.named_nets = sum(1 for n in nets.nets if n.named and n.pins)
    return circuit


# Answers ------------------------------------------------------------------------------------------


@dataclass
class Audit:
    """What one audit found. ``extra`` holds the output fields of its own."""

    name: str
    design: Design
    nets: int | None
    findings: list[Finding] = field(default_factory=list[Finding])
    not_checked: list[NotChecked] = field(default_factory=list[NotChecked])
    extra: dict[str, Any] = field(default_factory=dict[str, Any])

    def add(
        self,
        severity: Severity,
        code: str,
        message: str,
        recommendation: str,
        *,
        part: Part | None = None,
        references: Sequence[str] = (),
        net: NetView | None = None,
        pin: NetPin | None = None,
    ) -> None:
        sheet, at = (part.sheet, part.at) if part else (None, None)
        if pin is not None and pin.sheet is not None:
            sheet = pin.sheet
            at = pin.pin.at if pin.pin else at
        elif net is not None and net.tags and part is None:
            sheet, name = net.tags[0]
            at = name.item.at
        self.findings.append(
            Finding(
                severity=severity,
                code=code,
                category=self.name,
                references=list(references)
                or ([pin.reference] if pin else [part.reference] if part else []),
                net=net.name if net else None,
                pin=PinRef(reference=pin.reference, pin=pin.number, pin_name=pin.name)
                if pin
                else None,
                sheet_path=sheet.sheet_path if sheet else None,
                location=Place(x=mm(at[0]), y=mm(at[1])) if at else None,
                message=message,
                recommendation=recommendation,
            )
        )

    def skip(self, check: str, reason: str) -> None:
        self.not_checked.append(NotChecked(check=check, reason=reason))

    @property
    def status(self) -> Status:
        if not self.design.subjects:
            return "failed"
        return "partial" if self.design.diagnostics else "complete"

    def fields(self) -> dict[str, Any]:
        self.findings.sort(key=order)
        if not self.design.subjects:
            self.skip(self.name, "There is no part to judge.")
        return {
            "audit": self.name,
            "schematic_scope": self.design.scope,
            "status": self.status,
            "coverage": self.design.coverage(self.nets),
            "findings": self.findings,
            "counts": count(self.findings),
            "diagnostics": self.design.diagnostics,
            "not_checked": self.not_checked,
            **self.extra,
        }
