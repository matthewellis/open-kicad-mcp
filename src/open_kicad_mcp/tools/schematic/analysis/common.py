# SPDX-License-Identifier: Apache-2.0
"""Inputs, records and lookups shared by the connectivity tools."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias, TypedDict

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.libraries import nearest
from open_kicad_mcp.kicad.netlist import Netlist
from open_kicad_mcp.kicad.schematic.checks import design_shorts
from open_kicad_mcp.kicad.schematic.connectivity import (
    Junction,
    Label,
    NameSource,
    NetName,
    NoConnect,
    Pin,
    SheetGraph,
    SheetPin,
    Wire,
)
from open_kicad_mcp.kicad.schematic.design import DesignTrace, project_variables
from open_kicad_mcp.kicad.schematic.edit import SheetEdit
from open_kicad_mcp.kicad.schematic.hierarchy import (
    Hierarchy,
    SheetFile,
    SheetInstance,
    check_inside,
    find_hierarchy,
)
from open_kicad_mcp.kicad.schematic.nets import DesignNets, read_netlist
from open_kicad_mcp.kicad.schematic.symbols import (
    PlacedSymbol,
    Point,
    mm,
    stacked_numbers,
    to_units,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

LabelKind: TypeAlias = Literal["local", "global", "hierarchical", "power", "power_flag"]
SourceKind: TypeAlias = Literal["local_label", "global_label", "hierarchical_label", "power_symbol"]
Connectivity: TypeAlias = Literal["netlist", "file_trace"]

SchematicPath = Annotated[str, Field(description="A .kicad_sch file: any sheet of the design.")]
SheetPath = Annotated[str, Field(description="The .kicad_sch file of one sheet.")]
SourceChoice = Annotated[
    Literal["auto", "netlist", "file_trace"],
    Field(
        description="netlist asks kicad-cli, file_trace reads the files only. auto uses the "
        "netlist when it can."
    ),
]
InstancePath = Annotated[
    str | None,
    Field(description="Which use of the sheet, as /<root uuid>/<sheet uuid>. Default: any."),
]
Scope = Literal["file", "hierarchy"]
Coordinate = Annotated[float, Field(allow_inf_nan=False, ge=-100_000, le=100_000)]


class Region(ToolInput):
    """A rectangle on a sheet, in mm. Its corners may be in any order."""

    x1: Coordinate
    y1: Coordinate
    x2: Coordinate
    y2: Coordinate

    @property
    def box(self) -> Box:
        (left, right), (top, bottom) = sorted((self.x1, self.x2)), sorted((self.y1, self.y2))
        return Box(to_units(left), to_units(top), to_units(right), to_units(bottom))


# Records --------------------------------------------------------------------------------------


class Position(Record):
    x: float
    y: float


class WireItem(Record):
    uuid: str
    x1: float
    y1: float
    x2: float
    y2: float


class LabelItem(Record):
    uuid: str
    type: LabelKind
    text: str
    x: float
    y: float


class PinItem(Record):
    reference: str
    pin: str
    pin_name: str
    pin_type: str
    x: float
    y: float


class PointItem(Record):
    uuid: str
    x: float
    y: float


class SheetPinItem(Record):
    uuid: str
    sheet_name: str
    pin: str
    x: float
    y: float


class XY(TypedDict):
    x: float
    y: float


def xy(point: Point) -> XY:
    return {"x": mm(point[0]), "y": mm(point[1])}


def wire_item(wire: Wire) -> WireItem:
    (x1, y1), (x2, y2) = wire.ends
    return WireItem(uuid=wire.uuid, x1=mm(x1), y1=mm(y1), x2=mm(x2), y2=mm(y2))


def point_item(item: Junction | NoConnect) -> PointItem:
    return PointItem(uuid=item.uuid, **xy(item.at))


def sheet_pin_item(pin: SheetPin) -> SheetPinItem:
    return SheetPinItem(uuid=pin.uuid, sheet_name=pin.sheet_name, pin=pin.name, **xy(pin.at))


def tag_item(name: NetName) -> LabelItem:
    """A label or power symbol that names a net."""
    item = name.item
    if isinstance(item, Pin):
        return LabelItem(uuid=item.symbol.uuid, type="power", text=name.text, **xy(item.at))
    return label_item(item)


def label_item(label: Label) -> LabelItem:
    assert label.type != "directive"
    return LabelItem(uuid=label.uuid, type=label.type, text=label.text, **xy(label.at))


def power_item(graph: SheetGraph, pin: Pin) -> LabelItem:
    """A power symbol, or a PWR_FLAG, which names nothing. At its pin, not its origin."""
    name = graph.net_name(pin)
    if name is not None:
        return tag_item(name)
    text = pin.symbol.stored_value
    return LabelItem(uuid=pin.symbol.uuid, type="power_flag", text=text, **xy(pin.at))


def label_items(graph: SheetGraph, items: Iterable[Label | Pin]) -> list[LabelItem]:
    """Labels and power symbols among these items."""
    found: list[LabelItem] = []
    for item in items:
        if isinstance(item, Pin):
            if item.symbol.is_power:
                found.append(power_item(graph, item))
        elif item.type != "directive":
            found.append(label_item(item))
    return found


def source_kind(source: NameSource) -> SourceKind:
    return "power_symbol" if source == "local_power" else source


# One sheet ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sheet:
    """One sheet file, as it is used first in its design."""

    file: SheetFile
    graph: SheetGraph
    design: Hierarchy
    use: SheetInstance

    @classmethod
    def of(cls, edit: SheetEdit) -> Sheet:
        """A sheet that is being edited, as it was saved."""
        design = edit.hierarchy
        use = design.uses(edit.path)[0]
        return cls(use.file, edit.before, design, use)

    def reference(self, symbol: PlacedSymbol) -> str:
        return symbol.reference(self.design.project_name, self.use.uuid_path)

    def symbols(self, reference: str) -> list[PlacedSymbol]:
        """The placed units of a component. Raises when it is not on the sheet."""
        found = [s for s in self.graph.symbols if self.reference(s) == reference]
        if not found:
            raise no_reference(reference, self.file.path, map(self.reference, self.graph.symbols))
        return found

    def pin_item(self, pin: Pin) -> PinItem:
        return PinItem(
            reference=self.reference(pin.symbol),
            pin=pin.pin.number,
            pin_name=pin.pin.name,
            pin_type=pin.pin.type,
            **xy(pin.at),
        )


def load_sheet(raw: str, ctx: ToolContext) -> Sheet:
    path = input_path(raw, "schematic", ".kicad_sch", ctx.settings)
    design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    uses = design.uses(path)
    if len(uses) > 1:
        ctx.warn(
            "sheet_used_several_times",
            f"{path.name} is used {len(uses)} times. References are those of its first use, "
            f"{uses[0].sheet_path}.",
        )
    graph = SheetGraph(uses[0].root, project_variables(design))
    _warn_about(graph, path, ctx)
    return Sheet(uses[0].file, graph, design, uses[0])


def _warn_about(graph: SheetGraph, path: Path, ctx: ToolContext) -> None:
    if graph.unclear_points:
        places = ", ".join(f"({mm(x):g}, {mm(y):g})" for x, y in graph.unclear_points[:5])
        ctx.warn(
            "unclear_contact",
            f"{path.name}: KiCad versions disagree about what is joined at {places}. A junction "
            "or a split wire there makes it clear.",
        )
    if unknown := missing_definitions(graph.symbols):
        names = ", ".join(sorted({s.stored_reference for s in unknown})[:10])
        ctx.warn(
            "symbol_definition_missing",
            f"{path.name}: the file has no definition for the symbols of {names}, so their pins "
            "are unknown.",
        )


def missing_definitions(symbols: Iterable[PlacedSymbol]) -> list[PlacedSymbol]:
    return [s for s in symbols if s.definition is None]


def no_reference(reference: str, path: Path, known: Iterable[str]) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        f"{reference} is not on {path.name}.",
        what="reference",
        references=[reference],
        candidates=nearest(reference, sorted({k for k in known if not k.startswith("#")})),
    )


def choose_pins(pins: Iterable[Pin], wanted: str, reference: str) -> list[Pin]:
    """The pins with this number, else those with this name if they share one number.

    Several pins are returned when units share a pin or a symbol repeats a number.
    """
    listed = list(pins)
    if found := [p for p in listed if wanted in (p.pin.number, *stacked_numbers(p.pin.number))]:
        return found
    named = [p for p in listed if p.pin.name and p.pin.name == wanted]
    numbers = sorted({p.pin.number for p in named})
    if len(numbers) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{reference} has several pins called {wanted!r}. Give the pin number.",
            what="pin",
            candidates=numbers,
        )
    if not named:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference} has no placed pin {wanted!r}.",
            what="pin",
            candidates=sorted({p.pin.number for p in listed})[:20],
        )
    return named


def expect_plan(expected: str | None, actual: str) -> None:
    """Refuse to apply anything but the plan that a dry run showed."""
    if expected is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Applying needs the plan_revision of a dry run.",
            reason="plan_revision_required",
            field="expected_plan_revision",
        )
    if expected != actual:
        raise OkmError(
            ErrorKind.STALE_TARGET,
            "The plan no longer fits the file. Make a new dry run.",
            reason="plan_revision_mismatch",
        )


# The whole design -----------------------------------------------------------------------------


async def load_nets(
    raw: str, source: Literal["auto", "netlist", "file_trace"], ctx: ToolContext
) -> tuple[Path, DesignNets]:
    """The nets of the design that a sheet belongs to (A-SCH-53)."""
    path = input_path(raw, "schematic", ".kicad_sch", ctx.settings)
    design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    try:
        netlist = await _netlist(design, source, ctx)
    except OkmError as exc:
        if exc.kind is not ErrorKind.CONFLICT:
            raise
        # A file was saved in the meantime. Read everything once more.
        design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
        netlist = await _netlist(design, source, ctx)
    if source == "auto" and design.project_file is None:
        ctx.warn(
            "no_project_root",
            f"No project uses {path.name}, so only this sheet and those below it were traced.",
        )
    nets = DesignNets(DesignTrace(design), netlist)
    _warn_about_design(nets, ctx)
    return path, nets


async def _netlist(
    design: Hierarchy, source: Literal["auto", "netlist", "file_trace"], ctx: ToolContext
) -> Netlist | None:
    """KiCad's netlist, or None when the files have to be traced instead."""
    if source == "file_trace" or (source == "auto" and design.project_file is None):
        return None
    try:
        check_inside(design)
        runner = ctx.kicad.cli_runner()
        return await read_netlist(runner, await ctx.kicad.cli_version(), design)
    except OkmError as exc:
        if exc.kind is ErrorKind.CONFLICT:
            raise
        if source == "auto":
            ctx.warn(
                "netlist_unavailable",
                f"The nets were traced from the files instead of by kicad-cli. {exc.message}",
            )
            return None
        if exc.kind in (ErrorKind.EXTERNAL_TOOL_FAILED, ErrorKind.PATH_NOT_ALLOWED):
            raise
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"kicad-cli cannot be used: {exc.message}",
            reason="kicad_cli_unavailable",
            hint=exc.hint,
            tool="kicad-cli",
        ) from exc


def _warn_about_design(nets: DesignNets, ctx: ToolContext) -> None:
    trace = nets.trace
    for problem in trace.hierarchy.problems:
        ctx.warn("incomplete_design", problem.message)
    for path, graph in trace.graphs.items():
        _warn_about(graph, path, ctx)
    if repeated := _repeated_references(trace):
        ctx.warn(
            "references_not_unique",
            "Several parts share a reference, so their pins are mixed up: "
            + ", ".join(repeated[:20]),
        )
    if nets.netlist is not None:
        if nets.differs:
            ctx.warn(
                "labels_uncertain",
                "Our trace joins nets that KiCad keeps apart, so labels may be listed under the "
                "wrong one of them. Pins and net names are KiCad's.",
            )
        return
    if trace.untraced_buses:
        ctx.warn(
            "buses_not_traced",
            "Buses connect sheets in this design, and the file trace does not follow them.",
        )
    if design_shorts(trace):
        ctx.warn(
            "conflicting_names",
            "Some nets carry several names that contradict each other, and KiCad may name or split "
            "those nets differently. find_shorted_nets lists them.",
        )


def _repeated_references(trace: DesignTrace) -> list[str]:
    seen: dict[tuple[str, int], str] = {}
    libraries: dict[str, str] = {}
    repeated: set[str] = set()
    for sheet in trace.hierarchy.instances:
        for symbol in trace.graphs[sheet.path].symbols:
            reference = symbol.reference(trace.hierarchy.project_name, sheet.uuid_path)
            if symbol.is_power or reference.startswith("#"):
                continue
            if (reference, symbol.unit) in seen or (
                libraries.setdefault(reference, symbol.lib_id) != symbol.lib_id
            ):
                repeated.add(reference)
            seen[(reference, symbol.unit)] = symbol.uuid
    return sorted(repeated)


@dataclass(frozen=True)
class Component:
    """The placed units of one component, on any sheet of the design."""

    reference: str
    units: list[tuple[SheetInstance, PlacedSymbol]]

    @property
    def first(self) -> PlacedSymbol:
        return self.units[0][1]


def find_component(
    nets: DesignNets, path: Path, reference: str, instance_path: str | None
) -> Component:
    """The component with a unit on this sheet, and its units on other sheets."""
    trace = nets.trace
    uses = trace.hierarchy.uses(path)
    if instance_path is not None:
        chosen = [u for u in uses if u.uuid_path == instance_path.rstrip("/")]
        if not chosen:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{path.name} is not used at {instance_path}.",
                what="sheet_instance_path",
                candidates=[u.uuid_path for u in uses],
            )
        uses = chosen

    def placed(sheets: Iterable[SheetInstance]) -> list[tuple[SheetInstance, PlacedSymbol]]:
        return [
            (sheet, symbol)
            for sheet in sheets
            for symbol in trace.graphs[sheet.path].symbols
            if symbol.reference(trace.hierarchy.project_name, sheet.uuid_path) == reference
            and not symbol.is_power
        ]

    here = placed(uses)
    if not here:
        name = trace.hierarchy.project_name
        known = [s.reference(name, u.uuid_path) for u in uses for s in trace.graphs[path].symbols]
        raise no_reference(reference, path, known)
    where = list(dict.fromkeys(sheet.uuid_path for sheet, _ in here))
    if len(where) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{reference} is in {len(where)} uses of {path.name}. Give sheet_instance_path.",
            what="sheet_instance_path",
            candidates=where,
        )
    if len({symbol.unit for _, symbol in here}) < len(here):
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"Several parts on {path.name} are called {reference}. Annotate the schematic first.",
            what="reference",
            reason="reference_not_unique",
            candidates=[symbol.uuid for _, symbol in here],
        )
    units = {symbol.unit: (sheet, symbol) for sheet, symbol in here}
    if not reference.endswith("?"):
        for sheet, symbol in placed(trace.hierarchy.instances):
            if symbol.lib_id == here[0][1].lib_id:
                units.setdefault(symbol.unit, (sheet, symbol))
    return Component(reference, [units[unit] for unit in sorted(units)])


def sheet_files(nets: DesignNets) -> dict[str, Any]:
    """Output fields that every design-wide answer has."""
    return {
        "connectivity_source": nets.source,
        "revisions": nets.trace.hierarchy.revisions,
    }
