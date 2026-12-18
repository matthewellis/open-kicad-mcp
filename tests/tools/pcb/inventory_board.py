# SPDX-License-Identifier: Apache-2.0
"""The fixture boards F-inv-b9, F-inv-b10 and F-inv-b10-4L of the acceptance scenarios."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_OID, uuid5

from open_kicad_mcp.kicad.documents import blank_board, blank_project
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.sexpr import Node, build, parse, sym

from .test_board_tools import stackup

NETS = ("GND", "+3V3", "SIG")


def uid(name: str) -> str:
    return str(uuid5(NAMESPACE_OID, name))


def write_inventory_board(folder: Path, major: int = 10, layers: int = 2) -> Path:
    """A 50 x 40 mm board with R1, R2, C1, U1 and J1, some tracks and a GND zone on B.Cu."""
    folder.mkdir(parents=True, exist_ok=True)
    document = blank_board(major=major, copper_layers=layers)
    root = document.root
    table = root.find("layers")
    assert table is not None
    table.append(build("37", "User.1", sym("user")))
    if layers == 4:
        setup = root.find("setup")
        assert setup is not None
        setup.insert(1, stackup())
    tail = root.find("embedded_fonts")
    assert tail is not None
    numbered = inspect(document).supports("net_table")

    def add(node: Node) -> None:
        assert tail is not None
        root.insert_before(tail, node)

    def net(name: str, *, pad: bool = False) -> Node:
        if not numbered:
            return build("net", name)
        number = NETS.index(name) + 1
        return build("net", number, name) if pad else build("net", number)

    if numbered:
        for number, name in enumerate(NETS, 1):
            add(build("net", number, name))

    def footprint(
        reference: str, name: str, at: tuple[float, float], pads: list[Any], kind: str = "smd"
    ) -> None:
        part = build("footprint", f"okm:{name}", build("layer", "F.Cu"))
        part.append(build("uuid", uid(reference)))
        part.append(build("at", *at))
        for field, text, y in (("Reference", reference, -2), ("Value", name, 2)):
            effects = build("effects", build("font", build("size", 1, 1), build("thickness", 0.15)))
            layer = "F.SilkS" if field == "Reference" else "F.Fab"
            part.append(
                build(
                    "property",
                    field,
                    text,
                    build("at", 0, y, 0),
                    build("layer", layer),
                    build("uuid", uid(reference + field)),
                    effects,
                )
            )
        part.append(build("attr", sym(kind)))
        part.append(
            build(
                "fp_line",
                build("start", -0.3, -0.8),
                build("end", 0.3, -0.8),
                build("stroke", build("width", 0.12), build("type", sym("solid"))),
                build("layer", "F.SilkS"),
                build("uuid", uid(reference + "line")),
            )
        )
        for number, x, y, net_name in pads:
            through = kind == "through_hole"
            part.append(
                build(
                    "pad",
                    str(number),
                    sym("thru_hole" if through else "smd"),
                    sym("circle" if through else "rect"),
                    build("at", x, y),
                    build("size", *((1.7, 1.7) if through else (0.8, 0.8))),
                    build("drill", 1) if through else None,
                    build("layers", *(("*.Cu", "*.Mask") if through else ("F.Cu", "F.Mask"))),
                    net(net_name, pad=True) if net_name else None,
                    build("uuid", uid(f"{reference}.{number}")),
                )
            )
        add(part)

    footprint("R1", "R_0603", (10, 10), [(1, -0.8, 0, "SIG"), (2, 0.8, 0, "GND")])
    footprint("R2", "R_0603", (10, 20), [(1, -0.8, 0, "SIG"), (2, 0.8, 0, "+3V3")])
    footprint("C1", "C_0603", (20, 10), [(1, -0.8, 0, "+3V3"), (2, 0.8, 0, "GND")])
    rows = [(n, -2.7, 1.27 * (n - 2.5), "") for n in range(1, 5)]
    rows += [(n, 2.7, 1.27 * (6.5 - n), "") for n in range(5, 9)]
    footprint("U1", "SOIC-8", (30, 20), rows)
    pins = [(1, 0, 0, "+3V3"), (2, 0, 2.54, "GND")]
    footprint("J1", "PinHeader_1x02", (40, 10), pins, "through_hole")

    corners = [(0, 0), (50, 0), (50, 40), (0, 40), (0, 0)]
    for i, (start, end) in enumerate(itertools.pairwise(corners)):
        add(
            build(
                "gr_line",
                build("start", *start),
                build("end", *end),
                build("stroke", build("width", 0.05), build("type", sym("default"))),
                build("layer", "Edge.Cuts"),
                build("uuid", uid(f"edge{i}")),
            )
        )
    tracks = [
        ("sig1", "SIG", "F.Cu", (9.2, 10), (9.2, 15), False),
        ("sig2", "SIG", "F.Cu", (9.2, 15), (9.2, 20), False),
        ("sig3", "SIG", "F.Cu", (5, 15), (9.2, 15), True),
        ("gnd1", "GND", "F.Cu", (10.8, 10), (14, 6), False),
    ]
    if layers == 4:
        tracks += [
            ("gnd2", "GND", "In1.Cu", (14, 6), (14, 30), False),
            ("vcc1", "+3V3", "In2.Cu", (16, 6), (16, 30), False),
        ]
    for name, net_name, layer, start, end, locked in tracks:
        add(
            build(
                "segment",
                build("start", *start),
                build("end", *end),
                build("width", 0.2),
                build("locked", True) if locked else None,
                build("layer", layer),
                net(net_name),
                build("uuid", uid(name)),
            )
        )
    for name, kind, at, ends, net_name in (
        ("via1", None, (14, 6), ("F.Cu", "B.Cu"), "GND"),
        ("blind1", "blind", (14, 30), ("F.Cu", "In1.Cu"), "GND"),
    ):
        if kind is None or layers == 4:
            add(
                build(
                    "via",
                    sym(kind) if kind else None,
                    build("at", *at),
                    build("size", 0.6),
                    build("drill", 0.3),
                    build("layers", *ends),
                    net(net_name),
                    build("uuid", uid(name)),
                )
            )
    ring = [(1, 1), (49, 1), (49, 39), (1, 39)]

    def points() -> Node:
        return build("pts", *(build("xy", *p) for p in ring))

    zone = build(
        "zone",
        net("GND"),
        build("net_name", "GND") if numbered else None,
        build("layer", "B.Cu"),
        build("uuid", uid("zone")),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0.5)),
        build("min_thickness", 0.25),
        build("filled_areas_thickness", False) if numbered else None,
        build("fill", sym("yes"), build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", points()),
    )
    add(zone)
    path = folder / "inv.kicad_pcb"
    data = document.to_bytes()
    parse(data)
    path.write_bytes(data)
    project = json.loads(blank_project("inv", root_sheet_uuid=uid("sheet"), major=major))
    settings = project.setdefault("net_settings", {})
    default = {"name": "Default", "clearance": 0.2, "track_width": 0.2}
    default |= {"via_diameter": 0.6, "via_drill": 0.3}
    classes = settings.get("classes") or [default]
    settings["classes"] = [*classes, {"name": "SIG", "track_width": 0.3, "priority": 0}]
    settings["netclass_patterns"] = [{"netclass": "SIG", "pattern": "SIG"}]
    path.with_suffix(".kicad_pro").write_text(json.dumps(project))
    return path
