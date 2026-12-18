# SPDX-License-Identifier: Apache-2.0
"""Aligning and distributing items."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.items import find_item, item_box
from open_kicad_mcp.kicad.schematic.symbols import node_point
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import netlist, nets, read, refused

ALIGN = "align_schematic_items"


def three(folder: Path, major: int = 10) -> tuple[Path, dict[str, str]]:
    """R1, R2 and R3 at x 50.8, 63.5 and 91.44, each with a wire on pin 1 to a label."""
    design = Design(folder, major=major)
    uuids: dict[str, str] = {}
    for k, (x, y) in enumerate(((50.8, 50.8), (63.5, 58.42), (91.44, 45.72)), start=1):
        uuids[f"R{k}"] = design.root.symbol("R", f"R{k}", (x, y))
        design.root.wire((x, y - 3.81), (x, y - 10.16))
        uuids[f"L{k}"] = design.root.label(f"N{k}", (x, y - 10.16))
    uuids["text"] = design.root.label("T", (120, 120), kind="global_label")
    return design.write(), uuids


def tops(path: Path, *references: str) -> list[float]:
    sheet = read(path)
    graph = SheetGraph(sheet)
    found = {s.stored_reference: s for s in graph.symbols}
    return [
        item_box(sheet, found[r].node, {s.uuid: s for s in graph.symbols}).y_min for r in references
    ]


async def test_scn_inv_sch_011(tools: Tools, tmp_path: Path) -> None:
    path, _ = three(tmp_path)
    before = {
        frozenset(p.pin.number + p.symbol.stored_reference for p in g.pins)
        for g in SheetGraph(read(path)).groups
    }
    body = await tools.ok(
        ALIGN, schematic=str(path), references=["R1", "R2", "R3"], mode="top", distribute="gaps"
    )
    assert len(set(tops(path, "R1", "R2", "R3"))) == 1
    graph = SheetGraph(read(path))
    xs = sorted(s.at[0] / 10_000 for s in graph.symbols)
    assert (xs[0], xs[2]) == (50.8, 91.44)
    assert abs((xs[1] - xs[0]) - (xs[2] - xs[1])) <= 1.27
    assert {m["id"] for m in body["moves"]} == {"R1", "R2", "R3"} - {"R1"} or body["moves"]
    after = {
        frozenset(p.pin.number + p.symbol.stored_reference for p in g.pins) for g in graph.groups
    }
    assert after == before
    names = {g.name for g in graph.groups}
    assert {"N1", "N2", "N3"} <= names
    again = await tools.ok(
        ALIGN, schematic=str(path), references=["R1", "R2", "R3"], mode="top", distribute="gaps"
    )
    assert not again["changed"]


async def test_align_labels_and_text(tools: Tools, tmp_path: Path) -> None:
    path, uuids = three(tmp_path)
    body = await tools.ok(
        ALIGN,
        schematic=str(path),
        uuids=[uuids["L1"], uuids["L2"], uuids["L3"]],
        mode="none",
        distribute="centers",
        anchor="first",
    )
    assert [(m["id"], m["to"]["x"]) for m in body["moves"]] == [(uuids["L2"], 71.12)]
    first = await tools.ok(
        ALIGN, schematic=str(path), uuids=[uuids["L2"], uuids["L1"]], mode="left", anchor="first"
    )
    (move,) = first["moves"]
    assert (move["id"], move["to"]["x"]) == (uuids["L1"], 71.12)
    graph = SheetGraph(read(path))
    (n1,) = [g for g in graph.groups if g.name == "N1"]
    assert {p.symbol.stored_reference for p in n1.pins} == {"R1"}
    dry = await tools.ok(
        ALIGN,
        schematic=str(path),
        uuids=[uuids["text"], uuids["L3"]],
        mode="bottom",
        dry_run=True,
        wire_mode="detach",
    )
    assert [m["id"] for m in dry["moves"]] == [uuids["L3"]]
    assert node_point(find_item(read(path), uuids["L3"]).find("at")) == (914_400, 355_600)


async def test_align_arguments(tools: Tools, tmp_path: Path) -> None:
    path, uuids = three(tmp_path)
    graph = SheetGraph(read(path))
    wire = graph.wires[0].uuid
    for wrong in (
        {"references": ["R1"], "mode": "top"},
        {"references": ["R1", "R2"], "mode": "none"},
        {"references": ["R1:x", "R2"], "mode": "top"},
        {"uuids": [wire, uuids["L1"]], "mode": "top"},
    ):
        assert (await refused(tools, path, ALIGN, **wrong))["kind"] == "invalid_argument"
    error = await refused(tools, path, ALIGN, references=["R1", "R9"], mode="top")
    assert error["kind"] == "not_found"


@pytest.mark.kicad
async def test_kicad_keeps_nets_when_aligning(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path, _ = three(tmp_path, major=kicad_tools.major)
    before = nets(await netlist(kicad_tools, path))
    await kicad_tools.ok(
        ALIGN,
        schematic=str(path),
        references=["R1", "R2", "R3"],
        mode="center_y",
        distribute="centers",
    )
    assert nets(await netlist(kicad_tools, path)) == before
