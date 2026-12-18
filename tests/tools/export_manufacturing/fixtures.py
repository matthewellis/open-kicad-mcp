# SPDX-License-Identifier: Apache-2.0
"""Schematic projects for the checks and exports: a hierarchy, ERC faults and a variant."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from open_kicad_mcp.kicad.documents import blank_schematic
from open_kicad_mcp.kicad.sexpr import Document, Node, build, parse_file, sym
from tests.fixtures.generator import FixtureProject, divider_schematic, write_divider_project


def uid(*parts: object) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, "okm-export/" + "/".join(map(str, parts))))


def edit(path: Path, change: Callable[[Node], None]) -> None:
    document = parse_file(path)
    change(document.root)
    path.write_bytes(document.to_bytes())


def reference_of(symbol: Node) -> str:
    return next(p.get(1) or "" for p in symbol.find_all("property") if p.get(0) == "Reference")


def symbol(root: Node, reference: str) -> Node:
    return next(s for s in root.find_all("symbol") if reference_of(s) == reference)


def set_reference(node: Node, reference: str) -> None:
    for prop in node.find_all("property"):
        if prop.get(0) == "Reference":
            prop.set(1, reference)
    for item in node.walk():
        if item.head == "reference":
            item.set(0, reference)


def add_resistor(root: Node, project: str, reference: str, x: float, y: float) -> Node:
    """A copy of the divider's R1 with nothing connected to it, at ``x``, ``y``."""
    part = symbol(root, "R1").copy()
    for node in part.walk():
        at = node if node.head == "at" else None
        if at is not None and at.parent is not None and at.parent.head in ("symbol", "property"):
            at.set(0, (at.get_float(0) or 0) - 101.6 + x)
            at.set(1, (at.get_float(1) or 0) - 76.2 + y)
        if node.head == "uuid":
            node.set(0, uid(project, reference, node.get(0)))
    set_reference(part, reference)
    tail = root.find("sheet_instances")
    assert tail is not None
    root.insert_before(tail, part)
    return part


def _child(project: str, major: int, reference: str, paths: dict[str, str]) -> Document:
    """A child sheet holding one resistor. ``paths`` maps instance paths to references."""
    doc = blank_schematic(major=major, sheet_uuid=uid(project, reference, "file"), page=None)
    source = divider_schematic(project, major).root
    libraries, own = source.find("lib_symbols"), doc.root.find("lib_symbols")
    assert libraries is not None
    assert own is not None
    own.append(next(libraries.find_all("symbol")).copy())
    part = symbol(source, "R1").copy()
    for node in part.walk():
        if node.head == "uuid":
            node.set(0, uid(project, reference, node.get(0)))
    set_reference(part, reference)
    instances = part.find("instances")
    assert instances is not None
    part.replace(
        instances,
        build(
            "instances",
            build(
                "project",
                project,
                *(
                    build("path", path, build("reference", ref), build("unit", 1))
                    for path, ref in paths.items()
                ),
            ),
        ),
    )
    doc.root.insert_after(own, part)
    return doc


def _sheet(project: str, root_uuid: str, name: str, file: str, page: str, y: float) -> Node:
    def text(key: str, value: str, at: float) -> Node:
        font = build("effects", build("font", build("size", 1.27, 1.27)))
        return build("property", key, value, build("at", 152.4, at, 0), font)

    path = build("path", f"/{root_uuid}", build("page", page))
    return build(
        "sheet",
        build("at", 152.4, y),
        build("size", 25.4, 12.7),
        build("stroke", build("width", 0.1524), build("type", sym("solid"))),
        build("fill", build("color", 0, 0, 0, 0.0)),
        build("uuid", uid(project, name)),
        text("Sheetname", name, y - 1),
        text("Sheetfile", file, y + 14),
        build("instances", build("project", project, path)),
    )


def write_hierarchy(folder: Path, *, major: int = 10, name: str = "demo") -> FixtureProject:
    """Pages 1 to 4: the divider, ``ch.kicad_sch`` twice and ``pw.kicad_sch``."""
    fixture = write_divider_project(folder, major=major, name=name)
    root_uuid = parse_file(fixture.schematic).root.value_of("uuid") or ""
    a, b, power = (f"/{root_uuid}/{uid(name, sheet)}" for sheet in ("Left", "Right", "Power"))
    child = _child(name, major, "R10", {a: "R10", b: "R11"})
    (folder / "ch.kicad_sch").write_bytes(child.to_bytes())
    (folder / "pw.kicad_sch").write_bytes(_child(name, major, "R20", {power: "R20"}).to_bytes())

    def add_sheets(root: Node) -> None:
        tail = root.find("sheet_instances")
        assert tail is not None
        for sheet, file, page, y in (
            ("Left", "ch.kicad_sch", "2", 50.8),
            ("Right", "ch.kicad_sch", "3", 76.2),
            ("Power", "pw.kicad_sch", "4", 101.6),
        ):
            root.insert_before(tail, _sheet(name, root_uuid, sheet, file, page, y))

    edit(fixture.schematic, add_sheets)
    return fixture


def write_erc_project(folder: Path, *, major: int = 10, name: str = "demo") -> FixtureProject:
    """The divider plus R9 at (50.8, 50.8) with both pins open: two errors."""
    fixture = write_divider_project(folder, major=major, name=name)
    edit(fixture.schematic, lambda root: void(add_resistor(root, name, "R9", 50.8, 50.8)))
    return fixture


def void(_: object) -> None:
    """Turns an expression into a statement inside a lambda."""


def edit_project(fixture: FixtureProject, change: Callable[[dict[str, Any]], None]) -> None:
    data: dict[str, Any] = json.loads(fixture.project.read_bytes())
    change(data)
    fixture.project.write_text(json.dumps(data, indent=2))


def write_variant_project(folder: Path, *, name: str = "demo") -> FixtureProject:
    """The KiCad 10 divider with a registered variant ``Lite`` in which R1 is not populated."""
    fixture = write_divider_project(folder, name=name)

    def clause(root: Node) -> None:
        path = next(n for n in symbol(root, "R1").walk() if n.head == "path")
        path.append(build("variant", build("name", "Lite"), build("dnp", True)))

    edit(fixture.schematic, clause)
    edit_project(fixture, lambda data: data["schematic"].update(variants=[{"name": "Lite"}]))
    return fixture
