# SPDX-License-Identifier: Apache-2.0
"""Fixture projects, built fresh for every case in its own folder, in KiCad 9 or 10 format."""

from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from pathlib import Path

from open_kicad_mcp.kicad.documents import blank_board, blank_schematic
from open_kicad_mcp.kicad.schematic.design_blocks import relabel
from open_kicad_mcp.kicad.sexpr import Document, Node, build, parse, sym
from tests.fixtures.eagle import write_eagle
from tests.fixtures.generator import (
    divider_board,
    divider_schematic,
    write_divider_project,
    write_empty_project,
)
from tests.tools.placement.boards import SYMBOLS, channel, routed, write_board

NAME = "demo"
_SHEET_UUID = "5f0b6c1e-3a51-4a0c-9d55-0f2f6b7f3c01"

_PLY = '(thickness {}) (material "FR4") (epsilon_r 4.5) (loss_tangent 0.02)'
_STACKUP = f"""(stackup
  (layer "F.SilkS" (type "Top Silk Screen"))
  (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
  (layer "F.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 1" (type "prepreg") {_PLY.format("0.1 locked")}
    addsublayer {_PLY.format("0.2")})
  (layer "In1.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 2" (type "core") {_PLY.format("0.9")})
  (layer "In2.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 3" (type "prepreg") {_PLY.format("0.1")})
  (layer "B.Cu" (type "copper") (thickness 0.035))
  (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
  (layer "B.SilkS" (type "Bottom Silk Screen"))
  (copper_finish "None")
  (dielectric_constraints no))"""


def _titled(path: Path) -> None:
    doc = parse(path.read_bytes())
    anchor = doc.root.find("paper")
    assert anchor is not None
    doc.root.insert_after(anchor, build("title_block", build("title", NAME)))
    path.write_bytes(doc.to_bytes())


def _resistor(major: int = 10) -> Node:
    """R1 from the test suite's divider, which has the pins and instance data KiCad needs."""
    for symbol in divider_schematic(NAME, major).root.find_all("symbol"):
        if any(p.get(0) == "Reference" and p.get(1) == "R1" for p in symbol.find_all("property")):
            return symbol.copy()
    raise LookupError("the divider fixture has no R1")


def _add_symbol(doc: Document, symbol: Node, major: int = 10) -> None:
    libraries = doc.root.find("lib_symbols")
    source = divider_schematic(NAME, major).root.find("lib_symbols")
    assert libraries is not None and source is not None
    libraries.append(next(source.find_all("symbol")).copy())
    doc.root.insert_after(libraries, symbol)


def empty(work: Path, major: int = 10) -> None:
    """F-EMPTY."""


def demo(work: Path, major: int = 10) -> None:
    """F-DEMO: what create_project should produce for the name ``demo``."""
    project = write_empty_project(work / NAME, major=major, name=NAME)
    _titled(project.schematic)
    _titled(project.board)


def demo_r1(work: Path, major: int = 10) -> None:
    """F-DEMO-R1."""
    demo(work, major)
    path = work / NAME / f"{NAME}.kicad_sch"
    doc = parse(path.read_bytes())
    _add_symbol(doc, _resistor(major), major)
    path.write_bytes(doc.to_bytes())


def hier(work: Path, major: int = 10) -> None:
    """F-HIER: a child sheet with C1, which borrows the two-pin fixture symbol."""
    demo_r1(work, major)
    path = work / NAME / f"{NAME}.kicad_sch"
    doc = parse(path.read_bytes())
    root_uuid = doc.root.value_of("uuid") or ""
    capacitor = _resistor(major)
    for node in capacitor.walk():
        if node.head == "property" and node.get(0) == "Reference":
            node.set(1, "C1")
        elif node.head == "reference":
            node.set(0, "C1")
        elif node.head == "path":
            node.set(0, f"/{root_uuid}/{_SHEET_UUID}")
    child = blank_schematic(major=major, page=None)
    _add_symbol(child, capacitor, major)
    (work / NAME / "child.kicad_sch").write_bytes(child.to_bytes())

    def text(name: str, value: str, y: float) -> Node:
        font = build("effects", build("font", build("size", 1.27, 1.27)))
        return build("property", name, value, build("at", 152.4, y, 0), font)

    sheet = build(
        "sheet",
        build("at", 152.4, 76.2),
        build("size", 25.4, 12.7),
        build("stroke", build("width", 0.1524), build("type", sym("solid"))),
        build("fill", build("color", 0, 0, 0, 0.0)),
        build("uuid", _SHEET_UUID),
        text("Sheetname", "child", 75),
        text("Sheetfile", "child.kicad_sch", 90),
        build(
            "instances", build("project", NAME, build("path", f"/{root_uuid}", build("page", "2")))
        ),
    )
    tail = doc.root.find("sheet_instances")
    assert tail is not None
    doc.root.insert_before(tail, sheet)
    path.write_bytes(doc.to_bytes())


def rect(work: Path, major: int = 10) -> None:
    """F-rect: the demo project with an outline from (0, 0) to (50, 40)."""
    demo(work, major)
    path = work / NAME / f"{NAME}.kicad_pcb"
    doc = parse(path.read_bytes())
    corners = [(0, 0), (50, 0), (50, 40), (0, 40), (0, 0)]
    for number, (start, end) in enumerate(itertools.pairwise(corners)):
        doc.root.append(
            build(
                "gr_line",
                build("start", *start),
                build("end", *end),
                build("stroke", build("width", 0.1), build("type", sym("default"))),
                build("layer", "Edge.Cuts"),
                build("uuid", f"5f0b6c1e-3a51-4a0c-9d55-0f2f6b7f4c{number:02}"),
            )
        )
    path.write_bytes(doc.to_bytes())


def four_layers(work: Path, major: int = 10) -> None:
    """F-4L: a four-layer board with a stackup, in which one dielectric has two plies."""
    demo(work, major)
    doc = blank_board(major=major, copper_layers=4)
    setup = doc.root.find("setup")
    assert setup is not None
    setup.insert(1, parse(_STACKUP).root)
    (work / NAME / f"{NAME}.kicad_pcb").write_bytes(doc.to_bytes())


def divider(work: Path, major: int = 10) -> None:
    """F-DIVIDER: a board with footprints, nets and an outline."""
    write_divider_project(work / NAME, major=major, name=NAME)


def multichannel(work: Path, major: int = 10) -> None:
    """F-INV-MC: the root sheet uses ch.kicad_sch twice, as /ch1/ and /ch2/, each with R, C and U
    (R101, C101, U101 and R201, C201, U201). On the board ch1 is placed and routed at the left
    and ch2 is stacked, unplaced, at the right. The schematic symbols all have two pins."""
    demo(work, major)
    stacked: dict[str, tuple[float, float, float]] = {k: (0.0, 0.0, 0.0) for k in "RCU"}
    parts = [*channel(1, 10, 10), *channel(2, 40, 25, stacked)]
    board = write_board(work / "build", parts, major=major, items=routed())
    (work / NAME / f"{NAME}.kicad_pcb").write_bytes(board.read_bytes())
    for leftover in sorted((work / "build").iterdir()):
        leftover.unlink()
    (work / "build").rmdir()

    path = work / NAME / f"{NAME}.kicad_sch"
    doc = parse(path.read_bytes())
    root_uuid = doc.root.value_of("uuid") or ""
    sheets = [parts[0].path, parts[3].path]
    sheet_uuids = [(p or "").split("/")[1] for p in sheets]
    child = blank_schematic(major=major, page=None)
    symbols: list[Node] = []
    for i, kind in enumerate(("R", "C", "U")):
        symbol = _resistor(major)
        symbol.set_child("uuid", SYMBOLS[kind])
        at = symbol.find("at")
        assert at is not None
        at.set(0, 100 + 20 * i)
        for node in symbol.walk():
            if node.head == "property" and node.get(0) == "Reference":
                node.set(1, f"{kind}101")
            elif node.head == "pin":
                node.set_child("uuid", f"{SYMBOLS[kind][:-4]}{int(node.get(0) or 0):04}")
        instances = symbol.find("instances")
        assert instances is not None
        symbol.replace(
            instances,
            build(
                "instances",
                build(
                    "project",
                    NAME,
                    *(
                        build(
                            "path",
                            f"/{root_uuid}/{sheet}",
                            build("reference", f"{kind}{k}01"),
                            build("unit", 1),
                        )
                        for k, sheet in enumerate(sheet_uuids, 1)
                    ),
                ),
            ),
        )
        symbols.append(symbol)
    _add_symbol(child, symbols[0], major)
    for before, symbol in itertools.pairwise(symbols):
        child.root.insert_after(before, symbol)
    (work / NAME / "ch.kicad_sch").write_bytes(child.to_bytes())

    def text(name: str, value: str, x: float) -> Node:
        font = build("effects", build("font", build("size", 1.27, 1.27)))
        return build("property", name, value, build("at", x, 75, 0), font)

    tail = doc.root.find("sheet_instances")
    assert tail is not None
    for k, sheet in enumerate(sheet_uuids, 1):
        block = build(
            "sheet",
            build("at", 60 + 40 * k, 76.2),
            build("size", 25.4, 12.7),
            build("stroke", build("width", 0.1524), build("type", sym("solid"))),
            build("fill", build("color", 0, 0, 0, 0.0)),
            build("uuid", sheet),
            text("Sheetname", f"ch{k}", 60 + 40 * k),
            text("Sheetfile", "ch.kicad_sch", 60 + 40 * k),
            build(
                "instances",
                build("project", NAME, build("path", f"/{root_uuid}", build("page", str(k + 1)))),
            ),
        )
        doc.root.insert_before(tail, block)
    path.write_bytes(doc.to_bytes())


_BLOCK_TABLE = """(design_block_lib_table
  (version 7)
  (lib (name "blocks")(type "KiCad")(uri "${KIPRJMOD}/blocks.kicad_blocks")(options "")(descr ""))
)
"""


def _block(library: Path, name: str, sheet: Document, meta: dict[str, object]) -> Path:
    folder = library / f"{name}.kicad_block"
    folder.mkdir(parents=True)
    relabel(sheet.root, name)
    (folder / f"{name}.kicad_sch").write_bytes(sheet.to_bytes())
    (folder / f"{name}.json").write_text(json.dumps(meta, indent=2) + "\n")
    return folder


def blocks(work: Path, major: int = 10) -> None:
    """F-BLOCKS: F-DEMO with a project design-block library ``blocks``.

    ``led`` is a schematic-only block with R1. ``ldo`` is the divider, with its board; the
    footprint paths name the block's own symbols.
    """
    demo(work, major)
    project = work / NAME
    library = project / "blocks.kicad_blocks"
    led = blank_schematic(major=major, sheet_uuid="5f0b6c1e-3a51-4a0c-9d55-0f2f6b7f3d01")
    _add_symbol(led, _resistor(major), major)
    _block(library, "led", led, {"description": "Indicator", "keywords": "led", "fields": {}})
    ldo = divider_schematic(NAME, major)
    root_uuid = ldo.root.find("uuid")
    assert root_uuid is not None
    root_uuid.set(0, "5f0b6c1e-3a51-4a0c-9d55-0f2f6b7f3d02")
    meta = {"description": "Regulator", "keywords": "ldo power", "fields": {"Rail": "3V3"}}
    folder = _block(library, "ldo", ldo, meta)
    (folder / "ldo.kicad_pcb").write_bytes(divider_board(NAME, major).to_bytes())
    (project / "design-block-lib-table").write_text(_BLOCK_TABLE)


def eagle(work: Path, major: int = 10) -> None:
    """F-EAGLE: an Eagle board and its two-sheet schematic, written for the tests."""
    write_eagle(work / "eagle")


def eagle_board(work: Path, major: int = 10) -> None:
    """F-EAGLE-BRD: the same Eagle board without a schematic."""
    write_eagle(work / "eagle", schematic=False)


#: Each builds a project in the file format of a KiCad major release.
FIXTURES: dict[str, Callable[[Path, int], None]] = {
    "F-EMPTY": empty,
    "F-DEMO": demo,
    "F-DEMO-R1": demo_r1,
    "F-HIER": hier,
    "F-RECT": rect,
    "F-4L": four_layers,
    "F-DIVIDER": divider,
    "F-INV-MC": multichannel,
    "F-BLOCKS": blocks,
    "F-EAGLE": eagle,
    "F-EAGLE-BRD": eagle_board,
}
