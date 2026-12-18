# SPDX-License-Identifier: Apache-2.0
"""A small board with what a fab file shows: a via, plain holes, both sides, a zone, a variant."""

from __future__ import annotations

from pathlib import Path

from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.fixtures.generator import FixtureProject, write_divider_project

from .fixtures import edit, edit_project, reference_of, uid

#: Hole diameter to the number of holes: the via and the pins of J1, then H1.
PLATED = {0.4: 1, 1.0: 3}
UNPLATED = {2.0: 1}


def footprint(root: Node, reference: str) -> Node:
    return next(f for f in root.find_all("footprint") if reference_of(f) == reference)


def _property(name: str, value: str, layer: str, key: str) -> Node:
    font = build("font", build("size", 1, 1), build("thickness", 0.15))
    return build(
        "property",
        name,
        value,
        build("at", 0, 2, 0),
        build("layer", layer),
        build("uuid", uid(key, name)),
        build("effects", font),
    )


def _hole(project: str) -> Node:
    return build(
        "footprint",
        "okm_fixture:Hole_2mm",
        build("layer", "F.Cu"),
        build("uuid", uid(project, "H1")),
        build("at", 125, 108),
        _property("Reference", "H1", "F.SilkS", f"{project}/H1"),
        _property("Value", "Hole", "F.Fab", f"{project}/H1"),
        build("attr", sym("exclude_from_pos_files"), sym("exclude_from_bom")),
        build(
            "pad",
            "",
            sym("np_thru_hole"),
            sym("circle"),
            build("at", 0, 0),
            build("size", 2, 2),
            build("drill", 2),
            build("layers", "*.Cu", "*.Mask"),
            build("uuid", uid(project, "H1", "pad")),
        ),
    )


def _back_part(project: str) -> Node:
    """R3, a resistor on the back at (115, 97)."""
    pads = [
        build(
            "pad",
            str(i + 1),
            sym("smd"),
            sym("rect"),
            build("at", -1 + 2 * i, 0),
            build("size", 1, 1.4),
            build("layers", "B.Cu", "B.Mask", "B.Paste"),
            build("uuid", uid(project, "R3", "pad", i)),
        )
        for i in range(2)
    ]
    return build(
        "footprint",
        "okm_fixture:R_0805",
        build("layer", "B.Cu"),
        build("uuid", uid(project, "R3")),
        build("at", 115, 97),
        _property("Reference", "R3", "B.SilkS", f"{project}/R3"),
        _property("Value", "1k", "B.Fab", f"{project}/R3"),
        build("attr", sym("smd")),
        *pads,
    )


def write_fab_project(folder: Path, *, major: int = 10, name: str = "demo") -> FixtureProject:
    """The divider plus a via, an unplated hole H1, R3 on the back and an unfilled GND zone."""
    fixture = write_divider_project(folder, major=major, name=name)
    net = build("net", 3) if major == 9 else build("net", "/GND")
    corners = ((106, 96), (126, 96), (126, 109), (106, 109))
    via = build(
        "via",
        build("at", 115, 105.08),
        build("size", 0.8),
        build("drill", 0.4),
        build("layers", "F.Cu", "B.Cu"),
        net.copy(),
        build("uuid", uid(name, "via")),
    )
    zone = build(
        "zone",
        net.copy(),
        build("net_name", "/GND") if major == 9 else None,
        build("layer", "B.Cu"),
        build("uuid", uid(name, "zone")),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0.3)),
        build("min_thickness", 0.25),
        build("fill", True, build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", build("pts", *(build("xy", *c) for c in corners))),
    )

    def change(root: Node) -> None:
        tail = root.find("embedded_fonts")
        assert tail is not None
        for node in (_hole(name), _back_part(name), via, zone):
            root.insert_before(tail, node)

    edit(fixture.board, change)
    return fixture


def write_fab_variant_project(folder: Path, *, name: str = "demo") -> FixtureProject:
    """The KiCad 10 fab board with a variant ``Lite`` that leaves R2 out of assembly."""
    fixture = write_fab_project(folder, name=name)

    def clause(root: Node) -> None:
        part = footprint(root, "R2")
        flags = (build("dnp", True), build("exclude_from_pos_files", True))
        variant = build("variant", build("name", "Lite"), *flags)
        part.insert_before(next(part.find_all("pad")), variant)

    edit(fixture.board, clause)
    edit_project(fixture, lambda data: data["schematic"].update(variants=[{"name": "Lite"}]))
    return fixture


def add_models(fixture: FixtureProject, models: dict[str, str]) -> None:
    """Give each named footprint one 3D model."""

    def change(root: Node) -> None:
        for reference, path in models.items():
            parts = (("offset", 0), ("scale", 1), ("rotate", 0))
            placing = [build(head, build("xyz", n, n, n)) for head, n in parts]
            footprint(root, reference).append(build("model", path, *placing))

    edit(fixture.board, change)
