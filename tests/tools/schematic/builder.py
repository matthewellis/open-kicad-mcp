# SPDX-License-Identifier: Apache-2.0
"""Draws small schematics for the schematic tests. Every UUID is the same on every run."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from open_kicad_mcp.kicad.documents import (
    LibTableRow,
    blank_project,
    blank_schematic,
    blank_symbol_library,
    library_table,
)
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.sexpr import Node, build, sym

Point = tuple[float, float]


@dataclass(frozen=True)
class P:
    """A library pin. ``at`` is x, y and angle in the library frame (+Y up)."""

    number: str
    at: tuple[float, float, int]
    name: str = "~"
    type: str = "passive"
    unit: int = 1
    hidden: bool = False
    length: float = 1.27
    style: int = 1


def _row(names: Sequence[str], type_: str = "bidirectional") -> list[P]:
    """Pins 1, 2, 3 ... down the left side, 2.54 mm apart."""
    return [P(str(i + 1), (-7.62, -2.54 * i, 0), n, type_) for i, n in enumerate(names)]


POWER_PIN = [P("1", (0, 0, 90), type="power_in", length=0)]
SYMBOLS: dict[str, list[P]] = {
    "R": [P("1", (0, 3.81, 270)), P("2", (0, -3.81, 90))],
    # No symmetry at all, so every rotation and mirror puts the pins somewhere else.
    "ASYM": [
        P("1", (-5.08, 2.54, 0), "A"),
        P("2", (-5.08, 0, 0), "B"),
        P("3", (7.62, 2.54, 180), "C"),
        P("4", (2.54, -10.16, 90), "D"),
    ],
    "OPAMP2": [
        P("3", (-7.62, 2.54, 0), "+", "input", 1),
        P("2", (-7.62, -2.54, 0), "-", "input", 1),
        P("1", (7.62, 0, 180), "~", "output", 1),
        P("5", (-7.62, 2.54, 0), "+", "input", 2),
        P("6", (-7.62, -2.54, 0), "-", "input", 2),
        P("7", (7.62, 0, 180), "~", "output", 2),
        P("8", (-2.54, 7.62, 270), "V+", "power_in", 3),
        P("4", (-2.54, -7.62, 90), "V-", "power_in", 3),
    ],
    "IC": [*_row(["A", "B", "C", "D", "GND", "GND"]), P("7", (7.62, 0, 180), "NC", "no_connect")],
    # Pin 3 is invisible and tied to the net VDD by its name.
    "HIDDEN": [*_row(["A", "B"]), P("3", (0, 5.08, 270), "VDD", "power_in", hidden=True)],
    # Pin 9 belongs to every unit.
    "SHARED": [
        P("1", (-5.08, 0, 0), "A", unit=1),
        P("2", (-5.08, 0, 0), "B", unit=2),
        P("9", (0, -5.08, 90), "COM", unit=0),
    ],
    "PWR_FLAG": [P("1", (0, 0, 90), type="power_out", length=0)],
    # Like R, with a drawn body.
    "RES": [P("1", (0, 3.81, 270)), P("2", (0, -3.81, 90))],
}


def _polyline(*points: Point) -> Node:
    return build("polyline", build("pts", *(build("xy", *p) for p in points)), *_line_style())


def _line_style() -> tuple[Node, Node]:
    stroke = build("stroke", build("width", 0.254), build("type", sym("default")))
    return stroke, build("fill", build("type", sym("none")))


def _graphics(name: str) -> list[Node]:
    """Drawings in the library frame (+Y up). Most symbols have pins only."""
    if name == "RES":
        corners = build("start", -1.016, -2.54), build("end", 1.016, 2.54)
        return [build("rectangle", *corners, *_line_style())]
    if name == "EARTH":
        return [
            _polyline((0, 0), (0, -1.27), (1.27, -1.27), (0, -2.54), (-1.27, -1.27), (0, -1.27))
        ]
    return []


def power_kind(name: str) -> str | None:
    """Names that are not in SYMBOLS are power symbols; ``local:X`` is a KiCad 10 local one."""
    if name.startswith("local:"):
        return "local"
    return "global" if name == "PWR_FLAG" or name not in SYMBOLS else None


def _effects(*extra: Node) -> Node:
    return build("effects", build("font", build("size", 1.27, 1.27)), *extra)


def library_symbol(name: str) -> Node:
    pins = SYMBOLS.get(name, POWER_PIN)
    kind = power_kind(name)
    short = name.removeprefix("local:")
    power = None
    if kind:
        power = build("power") if kind == "global" else build("power", sym("local"))
    node = build("symbol", f"lib:{short}", power)
    prefix = "#FLG" if name == "PWR_FLAG" else "#PWR" if kind else short[0]
    for key, value in (("Reference", prefix), ("Value", short)):
        node.append(build("property", key, value, build("at", 0, 0, 0), _effects()))
    for unit in sorted({p.unit for p in pins}):
        for style in sorted({p.style for p in pins if p.unit == unit}):
            body = node.append(build("symbol", f"{short}_{unit}_{style}"))
            for shape in _graphics(name):
                body.append(shape)
            for p in pins:
                if (p.unit, p.style) == (unit, style):
                    body.append(
                        build(
                            "pin",
                            sym(p.type),
                            sym("line"),
                            build("at", *p.at),
                            build("length", p.length),
                            build("hide", True) if p.hidden else None,
                            build("name", p.name, _effects()),
                            build("number", p.number, _effects()),
                        )
                    )
    return node


def write_library(folder: Path, names: Sequence[str], *, major: int = 10) -> Path:
    """The same symbols as a project library with the nickname ``lib``."""
    doc = blank_symbol_library(major=major)
    for name in names:
        node = library_symbol(name)
        node.set(0, name.removeprefix("local:"))
        doc.root.append(node)
    path = folder / "lib.kicad_sym"
    path.write_bytes(doc.to_bytes())
    table = library_table(
        FileType.SYMBOL_LIB_TABLE, [LibTableRow("lib", "${KIPRJMOD}/lib.kicad_sym")]
    )
    (folder / "sym-lib-table").write_bytes(table.to_bytes())
    return path


@dataclass
class _Symbol:
    node: Node
    references: tuple[str, ...]
    unit: int


@dataclass
class Sheet:
    design: Design
    file: str
    uuid: str
    items: list[Node] = field(default_factory=list[Node])
    symbols: list[_Symbol] = field(default_factory=list[_Symbol])
    used: dict[str, None] = field(default_factory=dict[str, None])
    boxes: list[tuple[str, Sheet, str]] = field(default_factory=list["tuple[str, Sheet, str]"])
    missing_definitions: set[str] = field(default_factory=set[str])

    @property
    def path(self) -> Path:
        return self.design.folder / self.file

    def _add(self, node: Node) -> str:
        key = self.design.uid()
        node.append(build("uuid", key))
        self.items.append(node)
        return key

    def symbol(
        self,
        name: str,
        reference: str | Sequence[str],
        at: Point,
        rotation: int = 0,
        mirror: str | None = None,
        *,
        unit: int = 1,
        value: str | None = None,
        **attributes: bool,
    ) -> str:
        """Place a symbol. Several references go to the uses of this sheet, in order."""
        references = (reference,) if isinstance(reference, str) else tuple(reference)
        short = name.removeprefix("local:")
        self.used[name] = None
        flags = {"exclude_from_sim": False, "in_bom": True, "on_board": True, "dnp": False}
        key = self.design.uid()
        node = build(
            "symbol",
            build("lib_id", f"lib:{short}"),
            build("at", *at, rotation),
            build("mirror", sym(mirror)) if mirror else None,
            build("unit", unit),
            *(build(k, v) for k, v in {**flags, **attributes}.items()),
            build("uuid", key),
        )
        for prop, text in (("Reference", references[0]), ("Value", value or short)):
            node.append(build("property", prop, text, build("at", *at, 0), _effects()))
        for number in {p.number: None for p in SYMBOLS.get(name, POWER_PIN) if p.unit in (0, unit)}:
            node.append(build("pin", number, build("uuid", self.design.uid())))
        self.symbols.append(_Symbol(node, references, unit))
        return key

    def field(
        self, name: str, at: Point, angle: int = 0, justify: str = "", *, hide: bool = False
    ) -> None:
        """Put a field of the symbol placed last somewhere, as the file stores it."""
        node = next(p for p in self.symbols[-1].node.find_all("property") if p.get(0) == name)
        node.set_child("at", *at, angle)
        effects = node.find("effects")
        assert effects is not None
        if justify:
            effects.append(build("justify", *map(sym, justify.split())))
        if hide:
            effects.append(build("hide", True))

    def power(self, name: str, at: Point, rotation: int = 0, *, value: str | None = None) -> str:
        prefix = "#FLG" if name == "PWR_FLAG" else "#PWR"
        self.design.power_count += 1
        return self.symbol(name, f"{prefix}{self.design.power_count:03}", at, rotation, value=value)

    def wire(self, *points: Point, kind: str = "wire") -> str:
        return self._add(
            build(
                kind,
                build("pts", *(build("xy", *p) for p in points)),
                build("stroke", build("width", 0), build("type", sym("default"))),
            )
        )

    def bus(self, *points: Point) -> str:
        return self.wire(*points, kind="bus")

    def entry(self, at: Point, size: Point) -> str:
        return self._add(
            build(
                "bus_entry",
                build("at", *at),
                build("size", *size),
                build("stroke", build("width", 0), build("type", sym("default"))),
            )
        )

    def label(
        self, text: str, at: Point, rotation: int = 0, justify: str = "", *, kind: str = "label"
    ) -> str:
        shape = None if kind == "label" else build("shape", sym("input"))
        effects = _effects(*([build("justify", *map(sym, justify.split()))] if justify else []))
        return self._add(build(kind, text, shape, build("at", *at, rotation), effects))

    def glabel(self, text: str, at: Point) -> str:
        return self.label(text, at, kind="global_label")

    def hlabel(self, text: str, at: Point) -> str:
        return self.label(text, at, kind="hierarchical_label")

    def junction(self, at: Point) -> str:
        return self._add(
            build("junction", build("at", *at), build("diameter", 0), build("color", 0, 0, 0, 0))
        )

    def no_connect(self, at: Point) -> str:
        return self._add(build("no_connect", build("at", *at)))

    def box(
        self,
        name: str,
        child: Sheet,
        at: Point,
        pins: Sequence[tuple[str, Point]] = (),
        *,
        page: str = "2",
        file: str | None = None,
    ) -> str:
        """A 20.32 x 20.32 sheet box. Pins name points on its left or right edge.

        ``file`` replaces the child's file name, for example by one that does not exist.
        """
        node = build(
            "sheet",
            build("at", *at),
            build("size", 20.32, 20.32),
            build("stroke", build("width", 0), build("type", sym("default"))),
            build("fill", build("color", 0, 0, 0, 0)),
            build("property", "Sheetname", name, build("at", *at, 0), _effects()),
            build("property", "Sheetfile", file or child.file, build("at", *at, 0), _effects()),
        )
        for text, point in pins:
            angle = 180 if point[0] == at[0] else 0
            pin = build("pin", text, sym("bidirectional"), build("at", *point, angle), _effects())
            pin.append(build("uuid", self.design.uid()))
            node.append(pin)
        key = self._add(node)
        self.boxes.append((key, child, page))
        return key


class Design:
    """A project with a root sheet. Draw on ``root`` and ``sheet(...)``, then ``write()``."""

    def __init__(
        self, folder: Path, *, major: int = 10, name: str = "p", project: bool = True
    ) -> None:
        self.folder, self.major, self.name, self.project = folder, major, name, project
        self.power_count = 0
        self._count = 0
        self.sheets: dict[str, Sheet] = {}
        self.root = self.sheet(f"{name}.kicad_sch")

    def uid(self) -> str:
        self._count += 1
        return str(uuid.uuid5(uuid.NAMESPACE_OID, f"okm-sch/{self.name}/{self._count}"))

    def sheet(self, file: str) -> Sheet:
        if file not in self.sheets:
            self.sheets[file] = Sheet(self, file, self.uid())
        return self.sheets[file]

    def paths(self) -> dict[str, list[str]]:
        """The instance paths of every sheet file, in drawing order."""
        found: dict[str, list[str]] = {file: [] for file in self.sheets}

        def visit(sheet: Sheet, path: str, trail: tuple[str, ...]) -> None:
            found[sheet.file].append(path)
            for key, child, _ in sheet.boxes:
                if child.file not in trail:
                    visit(child, f"{path}/{key}", (*trail, child.file))

        visit(self.root, f"/{self.root.uuid}", (self.root.file,))
        return found

    def write(self) -> Path:
        """Write every file and return the root schematic."""
        self.folder.mkdir(parents=True, exist_ok=True)
        if self.project:
            body = blank_project(self.name, root_sheet_uuid=self.root.uuid, major=self.major)
            (self.folder / f"{self.name}.kicad_pro").write_bytes(body)
        paths = self.paths()
        for sheet in self.sheets.values():
            doc = blank_schematic(
                major=self.major,
                sheet_uuid=sheet.uuid,
                page="1" if sheet is self.root else None,
            )
            library = doc.root.find("lib_symbols")
            assert library is not None
            for name in sheet.used:
                if name not in sheet.missing_definitions:
                    library.append(library_symbol(name))
            pages = {key: page for key, _, page in sheet.boxes}
            for item in sheet.items:
                node = doc.root.append(item.copy())
                if page := pages.get(node.value_of("uuid") or ""):
                    uses = (build("path", p, build("page", page)) for p in paths[sheet.file])
                    node.append(build("instances", build("project", self.name, *uses)))
            for placed in sheet.symbols:
                node = placed.node.copy()
                project = build("project", self.name)
                for i, path in enumerate(paths[sheet.file]):
                    reference = placed.references[min(i, len(placed.references) - 1)]
                    entry = build("reference", reference)
                    project.append(build("path", path, entry, build("unit", placed.unit)))
                node.append(build("instances", project))
                doc.root.append(node)
            sheet.path.write_bytes(doc.to_bytes())
        return self.root.path
