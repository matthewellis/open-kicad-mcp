# SPDX-License-Identifier: Apache-2.0
"""Boards with known faults. They start from the divider project, which passes every check."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.tools.export_manufacturing.fixtures import edit_project

RULES = """(version 1)
# keep this comment
(rule "wide"
  (condition "A.NetName == 'nothing'")
  (constraint track_width (min 0.1mm)))
"""


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"okm-verification/{name}"))


def edit_board_file(path: Path, change: Callable[[BoardDoc], None]) -> None:
    doc = BoardDoc.parse(path.read_bytes(), file_revision)
    change(doc)
    path.write_bytes(doc.document.to_bytes())


def track(
    doc: BoardDoc,
    net: str,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    width: float = 0.25,
    layer: str = "F.Cu",
    name: str | None = None,
) -> Node:
    return doc.add(
        build(
            "segment",
            build("start", *start),
            build("end", *end),
            build("width", width),
            build("layer", layer),
            doc.net_node(net),
            build("uuid", uid(name or f"{net}{start}{end}{layer}")),
        )
    )


def via(doc: BoardDoc, net: str, at: tuple[float, float], name: str) -> Node:
    return doc.add(
        build(
            "via",
            build("at", *at),
            build("size", 0.6),
            build("drill", 0.3),
            build("layers", "F.Cu", "B.Cu"),
            doc.net_node(net),
            build("uuid", uid(name)),
        )
    )


def zone(doc: BoardDoc, net: str, corners: list[tuple[float, float]], name: str) -> Node:
    """A pour on B.Cu that nobody has filled."""
    number = doc.net_node(net).get(0) if doc.info.supports("net_table") else net
    return doc.add(
        build(
            "zone",
            build("net", int(number or 0) if doc.info.supports("net_table") else net),
            *([build("net_name", net)] if doc.info.supports("net_table") else []),
            build("layer", "B.Cu"),
            build("uuid", uid(name)),
            build("hatch", sym("edge"), 0.5),
            build("connect_pads", build("clearance", 0.2)),
            build("min_thickness", 0.25),
            build("fill", build("thermal_gap", 0.3), build("thermal_bridge_width", 0.3)),
            build("polygon", build("pts", *(build("xy", *c) for c in corners))),
        )
    )


def settings_of(project: FixtureProject) -> dict[str, Any]:
    return json.loads(project.project.read_bytes())


def write_pair_project(
    folder: Path, *, major: int = 10, gap: float = 0.15, rules: str | None = RULES
) -> FixtureProject:
    """F-drc: tracks on nets A and B that are ``gap`` apart; B is in the net class HV."""
    project = write_divider_project(folder, major=major, name="pair")

    def add(doc: BoardDoc) -> None:
        track(doc, "A", (112, 108), (118, 108), width=0.2, name="a")
        track(doc, "B", (112, 108 + 0.2 + gap), (118, 108 + 0.2 + gap), width=0.2, name="b")

    def classes(data: dict[str, Any]) -> None:
        net = data["net_settings"]
        net["classes"].append({**net["classes"][0], "name": "HV", "priority": 0})
        net["netclass_patterns"] = [{"netclass": "HV", "pattern": "B"}]

    edit_board_file(project.board, add)
    edit_project(project, classes)
    if rules is not None:
        project.board.with_suffix(".kicad_dru").write_text(rules)
    return project
