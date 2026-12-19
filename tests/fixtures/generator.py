# SPDX-License-Identifier: Apache-2.0
"""Builds small KiCad projects with our own writer. Output is the same on every run.

``write_empty_project`` writes a project with nothing in it. ``write_divider_project`` writes a
resistor divider with a connector: schematic, routed two-layer board and both libraries.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from open_kicad_mcp.kicad.documents import (
    LibTableRow,
    blank_board,
    blank_project,
    blank_schematic,
    blank_symbol_library,
    library_table,
)
from open_kicad_mcp.kicad.formats import FileType, inspect, stamp
from open_kicad_mcp.kicad.sexpr import Document, Node, build, sym

LIBRARY = "okm_fixture"
# The schematic uses local labels, so KiCad prefixes these with the sheet path "/" on the board.
NETS = ("VIN", "OUT", "GND")
EXPECTED_NETLIST = {
    "VIN": {("J1", "1"), ("R1", "1")},
    "OUT": {("J1", "2"), ("R1", "2"), ("R2", "1")},
    "GND": {("J1", "3"), ("R2", "2")},
}


@dataclass(frozen=True)
class FixtureProject:
    folder: Path
    name: str
    major: int

    @property
    def project(self) -> Path:
        return self.folder / f"{self.name}.kicad_pro"

    @property
    def schematic(self) -> Path:
        return self.folder / f"{self.name}.kicad_sch"

    @property
    def board(self) -> Path:
        return self.folder / f"{self.name}.kicad_pcb"

    @property
    def symbol_library(self) -> Path:
        return self.folder / f"{LIBRARY}.kicad_sym"

    @property
    def footprint_library(self) -> Path:
        return self.folder / f"{LIBRARY}.pretty"


@dataclass(frozen=True)
class _Part:
    reference: str
    symbol: str
    footprint: str
    value: str
    position: tuple[float, float]


_PARTS = (
    _Part("R1", "R", "R_0805", "10k", (101.6, 76.2)),
    _Part("R2", "R", "R_0805", "4k7", (101.6, 91.44)),
    _Part("J1", "Conn_01x03", "Conn_01x03", "IN_OUT", (127, 81.28)),
)
_PIN_COUNT = {"R": 2, "Conn_01x03": 3}


def _uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, "okm-fixture/" + "/".join(map(str, parts))))


def _stroke(width: float) -> Node:
    return build("stroke", build("width", width), build("type", sym("default")))


def _sch_font(size: float = 1.27) -> Node:
    return build("font", build("size", size, size))


# Symbols


def _symbol_property(
    major: int, name: str, value: str, x: float, y: float, *, hide: bool = False
) -> Node:
    info = inspect(Document(build("kicad_sch", build("version", stamp(FileType.SCHEMATIC, major)))))
    direct = info.supports("property_hide_direct")
    return build(
        "property",
        name,
        value,
        build("at", x, y, 0),
        build("hide", True) if hide and direct else None,
        build("effects", _sch_font(), build("hide", True) if hide and not direct else None),
    )


def _pin(number: int, x: float, y: float, angle: int) -> Node:
    return build(
        "pin",
        sym("passive"),
        sym("line"),
        build("at", x, y, angle),
        build("length", 1.27),
        build("name", "", build("effects", _sch_font())),
        build("number", str(number), build("effects", _sch_font())),
    )


def _library_symbol(major: int, name: str, *, prefix: str = "") -> Node:
    if name == "R":
        reference, corner = "R", (1.016, 2.54)
        pins = [_pin(1, 0, 3.81, 270), _pin(2, 0, -3.81, 90)]
    else:
        reference, corner = "J", (3.81, 3.81)
        pins = [_pin(i + 1, -5.08, 2.54 - 2.54 * i, 0) for i in range(3)]
    x, y = corner
    return build(
        "symbol",
        prefix + name,
        build("exclude_from_sim", False),
        build("in_bom", True),
        build("on_board", True),
        _symbol_property(major, "Reference", reference, 0, 6.35),
        _symbol_property(major, "Value", name, 0, -6.35),
        _symbol_property(major, "Footprint", "", 0, 0, hide=True),
        _symbol_property(major, "Datasheet", "", 0, 0, hide=True),
        _symbol_property(major, "Description", "", 0, 0, hide=True),
        build(
            "symbol",
            f"{name}_0_1",
            build(
                "rectangle",
                build("start", -x, y),
                build("end", x, -y),
                _stroke(0.254),
                build("fill", build("type", sym("none"))),
            ),
        ),
        build("symbol", f"{name}_1_1", *pins),
        build("embedded_fonts", False),
    )


def symbol_library(major: int) -> Document:
    doc = blank_symbol_library(major=major)
    for name in _PIN_COUNT:
        doc.root.append(_library_symbol(major, name))
    return doc


def divider_schematic(project: str, major: int) -> Document:
    sheet = _uid(project, "sheet")
    doc = blank_schematic(major=major, sheet_uuid=sheet)
    root = doc.root
    lib_symbols, tail = root.find("lib_symbols"), root.find("sheet_instances")
    assert lib_symbols is not None
    assert tail is not None
    for name in _PIN_COUNT:
        lib_symbols.append(_library_symbol(major, name, prefix=f"{LIBRARY}:"))

    wires = [
        ((101.6, 69.85), (101.6, 72.39)),
        ((101.6, 80.01), (101.6, 87.63)),
        ((101.6, 95.25), (101.6, 97.79)),
        *(((119.38, y), (121.92, y)) for y in (78.74, 81.28, 83.82)),
    ]
    for i, (start, end) in enumerate(wires):
        root.insert_before(
            tail,
            build(
                "wire",
                build("pts", build("xy", *start), build("xy", *end)),
                _stroke(0),
                build("uuid", _uid(project, "wire", i)),
            ),
        )
    labels = [
        ("VIN", 101.6, 69.85),
        ("OUT", 101.6, 83.82),
        ("GND", 101.6, 97.79),
        ("VIN", 119.38, 78.74),
        ("OUT", 119.38, 81.28),
        ("GND", 119.38, 83.82),
    ]
    for i, (text, x, y) in enumerate(labels):
        root.insert_before(
            tail,
            build(
                "label",
                text,
                build("at", x, y, 0),
                build("effects", _sch_font(), build("justify", sym("left"), sym("bottom"))),
                build("uuid", _uid(project, "label", i)),
            ),
        )
    for part in _PARTS:
        root.insert_before(tail, _placed_symbol(project, major, sheet, part))
    return doc


def _placed_symbol(project: str, major: int, sheet: str, part: _Part) -> Node:
    x, y = part.position
    return build(
        "symbol",
        build("lib_id", f"{LIBRARY}:{part.symbol}"),
        build("at", x, y, 0),
        build("unit", 1),
        build("exclude_from_sim", False),
        build("in_bom", True),
        build("on_board", True),
        build("dnp", False),
        build("uuid", _uid(project, part.reference)),
        _symbol_property(major, "Reference", part.reference, x + 6.35, y - 1.27),
        _symbol_property(major, "Value", part.value, x + 6.35, y + 1.27),
        _symbol_property(major, "Footprint", f"{LIBRARY}:{part.footprint}", x, y, hide=True),
        _symbol_property(major, "Datasheet", "", x, y, hide=True),
        _symbol_property(major, "Description", "", x, y, hide=True),
        *(
            build("pin", str(n + 1), build("uuid", _uid(project, part.reference, "pin", n)))
            for n in range(_PIN_COUNT[part.symbol])
        ),
        build(
            "instances",
            build(
                "project",
                project,
                build("path", f"/{sheet}", build("reference", part.reference), build("unit", 1)),
            ),
        ),
    )


# Footprints


def _footprint_property(name: str, value: str, y: float, layer: str, key: str) -> Node:
    return build(
        "property",
        name,
        value,
        build("at", 0, y, 0),
        build("layer", layer),
        build("uuid", _uid(key, name)),
        build("effects", build("font", build("size", 1, 1), build("thickness", 0.15))),
    )


def _footprint_body(name: str, reference: str, value: str, key: str) -> list[Node]:
    smd = name == "R_0805"
    top, bottom = (-1.2, 1.2) if smd else (-1.5, 6.58)
    side = 1.8 if smd else 1.5
    pads = []
    for i in range(2 if smd else 3):
        common = (build("uuid", _uid(key, "pad", i)),)
        if smd:
            pads.append(
                build(
                    "pad",
                    str(i + 1),
                    sym("smd"),
                    sym("rect"),
                    build("at", -1 + 2 * i, 0),
                    build("size", 1, 1.4),
                    build("layers", "F.Cu", "F.Mask", "F.Paste"),
                    *common,
                )
            )
        else:
            pads.append(
                build(
                    "pad",
                    str(i + 1),
                    sym("thru_hole"),
                    sym("circle"),
                    build("at", 0, 2.54 * i),
                    build("size", 1.7, 1.7),
                    build("drill", 1),
                    build("layers", "*.Cu", "*.Mask"),
                    build("remove_unused_layers", False),
                    *common,
                )
            )
    return [
        _footprint_property("Reference", reference, top - 1, "F.SilkS", key),
        _footprint_property("Value", value, bottom + 1, "F.Fab", key),
        build("attr", sym("smd" if smd else "through_hole")),
        build(
            "fp_rect",
            build("start", -side, top),
            build("end", side, bottom),
            build("stroke", build("width", 0.05), build("type", sym("solid"))),
            build("fill", False),
            build("layer", "F.CrtYd"),
            build("uuid", _uid(key, "courtyard")),
        ),
        *pads,
        build("embedded_fonts", False),
    ]


def library_footprint(name: str, major: int) -> Document:
    return Document(
        build(
            "footprint",
            name,
            build("version", stamp(FileType.FOOTPRINT, major)),
            build("generator", "open_kicad_mcp"),
            build("generator_version", "0"),
            build("layer", "F.Cu"),
            *_footprint_body(name, "REF**", name, f"lib/{name}"),
        )
    )


def divider_board(project: str, major: int) -> Document:
    doc = blank_board(major=major)
    root = doc.root
    tail = root.find("embedded_fonts")
    assert tail is not None
    net_table = inspect(doc).supports("net_table")
    if net_table:
        for number, name in enumerate(NETS, 1):
            root.insert_before(tail, build("net", number, f"/{name}"))

    def net(name: str, *, pad: bool = False) -> Node:
        number = NETS.index(name) + 1
        if not net_table:
            return build("net", f"/{name}")
        return build("net", number, f"/{name}") if pad else build("net", number)

    pad_nets = {pin: name for name, pins in EXPECTED_NETLIST.items() for pin in pins}
    places = {"R1": (120.0, 100.0, 0), "R2": (120.0, 105.08, 180), "J1": (110.0, 100.0, 0)}
    for part in _PARTS:
        x, y, angle = places[part.reference]
        key = f"{project}/board/{part.reference}"
        footprint = build(
            "footprint",
            f"{LIBRARY}:{part.footprint}",
            build("layer", "F.Cu"),
            build("uuid", _uid(key)),
            build("at", x, y, angle or None),
            *_footprint_body(part.footprint, part.reference, part.value, key),
        )
        attributes = footprint.find("attr")
        assert attributes is not None
        # Linked as an update from the schematic links them, so that the pair starts in sync.
        # KiCad 10 names the root sheet after the project; KiCad 9 gives it no name, and its
        # path "/" stands in.
        footprint.insert_before(attributes, build("path", f"/{_uid(project, part.reference)}"))
        footprint.insert_before(attributes, build("sheetname", project if major >= 10 else "/"))
        footprint.insert_before(attributes, build("sheetfile", f"{project}.kicad_sch"))
        for pad in footprint.find_all("pad"):
            at, pad_uuid = pad.find("at"), pad.find("uuid")
            assert at is not None
            assert pad_uuid is not None
            if angle:
                at.set(2, angle)
            pin = (part.reference, pad.get(0) or "")
            pad.insert_before(pad_uuid, net(pad_nets[pin], pad=True))
        root.insert_before(tail, footprint)

    root.insert_before(
        tail,
        build(
            "gr_rect",
            build("start", 105, 95),
            build("end", 127, 110),
            build("stroke", build("width", 0.05), build("type", sym("default"))),
            build("fill", False),
            build("layer", "Edge.Cuts"),
            build("uuid", _uid(project, "outline")),
        ),
    )
    tracks = [
        ("VIN", (110, 100), (119, 100)),
        ("OUT", (110, 102.54), (121, 102.54)),
        ("OUT", (121, 100), (121, 102.54)),
        ("OUT", (121, 102.54), (121, 105.08)),
        ("GND", (110, 105.08), (119, 105.08)),
    ]
    for i, (name, start, end) in enumerate(tracks):
        root.insert_before(
            tail,
            build(
                "segment",
                build("start", *start),
                build("end", *end),
                build("width", 0.25),
                build("layer", "F.Cu"),
                net(name),
                build("uuid", _uid(project, "track", i)),
            ),
        )
    return doc


# Projects


def write_symbol_library(path: Path, major: int) -> None:
    path.write_bytes(symbol_library(major).to_bytes())


def write_footprint_library(folder: Path, major: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("R_0805", "Conn_01x03"):
        (folder / f"{name}.kicad_mod").write_bytes(library_footprint(name, major).to_bytes())


def write_empty_project(folder: Path, *, major: int = 10, name: str = "empty") -> FixtureProject:
    folder.mkdir(parents=True, exist_ok=True)
    fixture = FixtureProject(folder, name, major)
    sheet = _uid(name, "sheet")
    fixture.project.write_bytes(blank_project(name, root_sheet_uuid=sheet, major=major))
    fixture.schematic.write_bytes(blank_schematic(major=major, sheet_uuid=sheet).to_bytes())
    fixture.board.write_bytes(blank_board(major=major).to_bytes())
    return fixture


def write_divider_project(
    folder: Path, *, major: int = 10, name: str = "divider"
) -> FixtureProject:
    fixture = write_empty_project(folder, major=major, name=name)
    write_symbol_library(fixture.symbol_library, major)
    write_footprint_library(fixture.footprint_library, major)
    for file_name, file_type, suffix in (
        ("sym-lib-table", FileType.SYMBOL_LIB_TABLE, "kicad_sym"),
        ("fp-lib-table", FileType.FOOTPRINT_LIB_TABLE, "pretty"),
    ):
        row = LibTableRow(LIBRARY, f"${{KIPRJMOD}}/{LIBRARY}.{suffix}")
        (folder / file_name).write_bytes(library_table(file_type, [row]).to_bytes())
    fixture.schematic.write_bytes(divider_schematic(name, major).to_bytes())
    fixture.board.write_bytes(divider_board(name, major).to_bytes())
    return fixture
