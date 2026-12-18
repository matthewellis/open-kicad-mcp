# SPDX-License-Identifier: Apache-2.0
"""Moving and turning components through the tools. The wiring itself is tested in tests/kicad."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.schematic import DesignTrace, walk_hierarchy
from tests.helpers import Tools
from tests.kicad.schematic.oracle import traced_nets

from .builder import Design
from .conftest import KiCadTools
from .edit_support import netlist, nets, read, refused

MOVE = "move_schematic_component"
GROUP = "batch_move_schematic_components"
REGION = "move_schematic_region"
ROTATE = "rotate_schematic_component"
STRAIGHT = {"wires_left_diagonal": [], "detached": []}


def joined(path: Path) -> set[frozenset[tuple[str, str]]]:
    return set(traced_nets(DesignTrace(walk_hierarchy(path))))


def wired(folder: Path, major: int = 10) -> Path:
    """R1 with an L-shaped wire from each pin, to R2 and C1."""
    design = Design(folder, major=major)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.symbol("R", "R2", (76.2, 38.1))
    sheet.symbol("R", "C1", (76.2, 63.5))
    sheet.wire((50.8, 46.99), (50.8, 34.29))
    sheet.wire((50.8, 34.29), (76.2, 34.29))
    sheet.wire((50.8, 54.61), (50.8, 59.69))
    sheet.wire((50.8, 59.69), (76.2, 59.69))
    return design.write()


async def test_scn_sch_022(tools: Tools, tmp_path: Path) -> None:
    path = wired(tmp_path)
    before = joined(path)
    body = await tools.ok(MOVE, schematic=str(path), reference="R1", dx=10.16)
    assert body["wires_straightened"] == 2
    assert {k: body[k] for k in STRAIGHT} == STRAIGHT
    assert body["moved_units"] == [
        {"unit": 1, "from": {"x": 50.8, "y": 50.8}, "to": {"x": 60.96, "y": 50.8}}
    ]
    assert joined(path) == before
    for wire in read(path).find_all("wire"):
        pts = wire.find("pts")
        assert pts is not None
        (a, b) = ([p.get_float(i) for i in (0, 1)] for p in pts.find_all("xy"))
        assert a[0] == b[0] or a[1] == b[1]
    part = await tools.ok("get_schematic_component", schematic=str(path), reference="R1")
    assert part["units"][0]["field_placements"]["Reference"]["x"] == 60.96
    again = await tools.ok(MOVE, schematic=str(path), reference="R1", x=60.96, y=50.8)
    assert (again["changed"], again["moved_units"]) == (False, [])
    for bad in ({}, {"x": 1, "dx": 1}):
        error = await refused(tools, path, MOVE, reference="R1", **bad)
        assert error["kind"] == "invalid_argument"


async def test_scn_sch_023(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R2", (120.65, 49.53))
    label = design.root.label("A", (120.65, 45.72))
    design.root.no_connect((120.65, 53.34))
    path = design.write()
    body = await tools.ok(
        MOVE, schematic=str(path), reference="R2", x=121, y=60, wire_mode="detach"
    )
    assert body["moved_units"][0]["to"] == {"x": 120.65, "y": 59.69}
    (flag,) = body["no_connects_moved"]
    assert (flag["from"], flag["to"]) == ({"x": 120.65, "y": 53.34}, {"x": 120.65, "y": 63.5})
    assert body["detached"] == [{"item": "label", "uuid": label, "at": {"x": 120.65, "y": 45.72}}]


async def test_scn_sch_024(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.symbol("R", "R2", (50.8, 58.42))
    design.root.symbol("OPAMP2", "U1", (101.6, 50.8), unit=1)
    design.root.symbol("OPAMP2", "U1", (101.6, 76.2), unit=2)
    path = design.write()
    before = joined(path)
    body = await tools.ok(MOVE, schematic=str(path), reference="R1", dx=5.08)
    assert (body["wires_added"], joined(path)) == (1, before)
    body = await tools.ok(MOVE, schematic=str(path), reference="U1", unit=2, dy=2.54)
    assert [u["unit"] for u in body["moved_units"]] == [2]
    body = await tools.ok(MOVE, schematic=str(path), reference="U1", x=127, y=50.8)
    assert [u["to"] for u in body["moved_units"]] == [
        {"x": 127, "y": 50.8},
        {"x": 127, "y": 78.74},
    ]
    error = await refused(tools, path, MOVE, reference="U1", unit=3, dx=2.54)
    assert (error["kind"], error["placed_units"]) == ("not_found", [1, 2])


async def test_scn_sch_025(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.label("A", (50.8, 46.99))
    design.root.wire((60.96, 46.99), (60.96, 40.64))
    design.root.label("B", (60.96, 40.64))
    path = design.write()
    error = await refused(tools, path, MOVE, reference="R1", dx=10.16)
    assert error["kind"] == "plan_blocked"
    assert (error["reasons"][0]["code"], error["reasons"][0]["nets"]) == ("net_merge", ["A", "B"])


def group(folder: Path) -> Path:
    design = Design(folder)
    sheet = design.root
    sheet.symbol("R", "R1", (50.8, 50.8))
    sheet.symbol("R", "R2", (50.8, 63.5))
    sheet.symbol("R", "C1", (76.2, 76.2))
    sheet.wire((50.8, 54.61), (50.8, 59.69))
    sheet.wire((50.8, 67.31), (50.8, 72.39))
    sheet.wire((50.8, 72.39), (76.2, 72.39))
    sheet.no_connect((50.8, 46.99))
    return design.write()


async def test_scn_sch_026(tools: Tools, tmp_path: Path) -> None:
    path = group(tmp_path)
    before = joined(path)
    body = await tools.ok(GROUP, schematic=str(path), references=["R1", "R2"], dx=2.5, dy=0)
    assert ([w["code"] for w in body["warnings"]], body["dx"]) == (["offset_snapped"], 2.54)
    assert body["internal_items_moved"] == {
        "wires": 1,
        "labels": 0,
        "junctions": 0,
        "no_connects": 1,
    }
    assert body["moved"][1]["placements"] == [
        {"unit": 1, "old_x": 50.8, "old_y": 63.5, "new_x": 53.34, "new_y": 63.5}
    ]
    assert joined(path) == before
    other = group(tmp_path / "b")
    body = await tools.ok(
        GROUP, schematic=str(other), references=["R1", "R2"], dx=2.54, dy=0, wire_mode="detach"
    )
    assert [d["item"] for d in body["detached"]] == ["wire"]
    error = await refused(tools, other, GROUP, references=["R1", "R7"], dx=2.54, dy=0)
    assert error["kind"] == "not_found"


def region(folder: Path) -> Path:
    design = Design(folder)
    sheet = design.root
    sheet.symbol("R", "R1", (100.33, 49.53))
    sheet.wire((100.33, 45.72), (100.33, 43.18))
    sheet.label("A", (100.33, 43.18))
    sheet.symbol("R", "R2", (127, 49.53))
    return design.write()


async def test_scn_sch_027(tools: Tools, tmp_path: Path) -> None:
    box = {"x1": 110, "y1": 60, "x2": 90, "y2": 40, "dx": 2.54, "dy": 0}
    path = region(tmp_path / "a")
    body = await tools.ok(REGION, schematic=str(path), include="symbols", wire_mode="detach", **box)
    assert body["moved"][0]["placements"][0]["new_x"] == 102.87
    assert (body["moved_count"], body["detached"][0]["item"]) == (1, "wire")
    path = region(tmp_path / "b")
    await tools.ok("add_schematic_text", schematic=str(path), text="T", x=95, y=55)
    await tools.ok(
        "set_schematic_rectangle",
        schematic=str(path),
        start={"x": 91, "y": 41},
        end={"x": 109, "y": 59},
    )
    before = joined(path)
    body = await tools.ok(REGION, schematic=str(path), **box)
    assert body["selected"] == {
        "symbols": 1,
        "wires": 1,
        "labels": 1,
        "junctions": 0,
        "no_connects": 0,
        "texts": 1,
        "rectangles": 1,
    }
    assert joined(path) == before
    label = next(read(path).find_all("label")).find("at")
    assert label is not None
    assert label.get_float(0) == 102.87
    texts = await tools.ok("list_schematic_texts", schematic=str(path))
    assert texts["texts"][0]["x"] == 97.54
    empty = {**box, "x1": 0, "x2": 10}
    assert (await tools.ok(REGION, schematic=str(path), **empty))["changed"] is False


async def test_scn_sch_028(tools: Tools, tmp_path: Path) -> None:
    path = wired(tmp_path)
    before = joined(path)
    body = await tools.ok(ROTATE, schematic=str(path), reference="R1", rotation=90)
    assert body["rotated_units"] == [{"unit": 1, "rotation": 90, "mirror": "none"}]
    assert joined(path) == before
    body = await tools.ok(ROTATE, schematic=str(path), reference="R1", rotation=90)
    assert body["changed"] is False
    error = await refused(tools, path, ROTATE, reference="R1", rotation=45)
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_029(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    path = design.write()

    async def turn(**arguments: Any) -> str | None:
        await tools.ok(ROTATE, schematic=str(path), reference="R1", rotation=0, **arguments)
        return next(read(path).find_all("symbol")).value_of("mirror")

    assert [await turn(mirror="x"), await turn(), await turn(mirror="none")] == ["x", "x", None]


@pytest.mark.kicad
async def test_kicad_keeps_the_nets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """Scenarios 22, 26, 27 and 28 one after the other."""
    path = wired(tmp_path, kicad_tools.major)
    before = nets(await netlist(kicad_tools, path))
    for name, arguments in (
        (MOVE, {"reference": "R1", "dx": 10.16, "dy": 2.54}),
        (ROTATE, {"reference": "R1", "rotation": 90}),
        (GROUP, {"references": ["R1", "R2"], "dx": -5.08, "dy": 0}),
        (REGION, {"x1": 0, "y1": 0, "x2": 250, "y2": 150, "dx": 12.7, "dy": 12.7}),
    ):
        body = await kicad_tools.ok(name, schematic=str(path), **arguments)
        assert body["changed"]
        assert nets(await netlist(kicad_tools, path)) == before
