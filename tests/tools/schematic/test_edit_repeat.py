# SPDX-License-Identifier: Apache-2.0
"""Restyling many items, and repeating one."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.items import find_item
from open_kicad_mcp.kicad.schematic.repeating import count_on
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import blank, netlist, nets, read, refused

RESTYLE = "restyle_schematic_items"
REPEAT = "repeat_schematic_item"
RED = {"r": 255, "g": 0, "b": 0, "a": 1}


def divider(folder: Path, major: int = 10) -> tuple[Path, dict[str, str]]:
    design = Design(folder, major=major)
    root = design.root
    uuids = {
        "R1": root.symbol("R", "R1", (50.8, 50.8), value="10k"),
        "R2": root.symbol("R", "R2", (50.8, 76.2), value="10k"),
        "wire": root.wire((50.8, 54.61), (50.8, 63.5)),
        "wire2": root.wire((50.8, 63.5), (50.8, 72.39)),
        "label": root.label("MID", (50.8, 63.5)),
        "vcc": root.power("VCC", (50.8, 46.99)),
        "gnd": root.power("GND", (50.8, 80.01)),
    }
    return design.write(), uuids


async def test_scn_inv_sch_007(tools: Tools, tmp_path: Path) -> None:
    path, uuids = divider(tmp_path)
    wires: dict[str, Any] = {"kinds": ["wire"], "stroke": {"width": 0.3, "color": RED}}
    before = path.read_bytes()
    plan = await tools.ok(RESTYLE, schematic=str(path), dry_run=True, **wires)
    assert path.read_bytes() == before
    assert [(i["uuid"], i["kind"], i["properties"]) for i in plan["changed_items"]] == [
        (uuids[w], "wire", ["stroke.width", "stroke.color"]) for w in ("wire", "wire2")
    ]
    done = await tools.ok(RESTYLE, schematic=str(path), **wires)
    assert done["changed_items"] == plan["changed_items"]
    assert not (await tools.ok(RESTYLE, schematic=str(path), **wires))["changed"]
    fields = await tools.ok(
        RESTYLE,
        schematic=str(path),
        kinds=["field"],
        references=["R1", "R2"],
        fields=["Value"],
        text={"size": 1.0},
    )
    assert [(i["reference"], i["field"], i["properties"]) for i in fields["changed_items"]] == [
        ("R1", "Value", ["text.size"]),
        ("R2", "Value", ["text.size"]),
    ]
    assert nets_of(path) == nets_of_bytes(before)


def nets_of(path: Path) -> set[frozenset[str]]:
    return nets_of_bytes(path.read_bytes())


def nets_of_bytes(data: bytes) -> set[frozenset[str]]:
    graph = SheetGraph(parse(data).root)
    return {frozenset(f"{p.symbol.uuid}:{p.pin.number}" for p in g.pins) for g in graph.groups}


async def test_restyle_by_uuid_and_region(tools: Tools, tmp_path: Path) -> None:
    path, uuids = divider(tmp_path)
    body = await tools.ok(
        RESTYLE,
        schematic=str(path),
        uuids=[uuids["wire"], uuids["label"]],
        text={"bold": True, "font": "Arial", "color": RED, "italic": False},
    )
    (label,) = body["changed_items"]
    assert (label["uuid"], label["properties"]) == (
        uuids["label"],
        ["text.font", "text.bold", "text.color"],
    )
    (wire,) = body["skipped"]
    assert wire == {"uuid": uuids["wire"], "kind": "wire", "reason": "not_applicable"}
    body = await tools.ok(
        RESTYLE,
        schematic=str(path),
        kinds=["wire", "label"],
        region={"x1": 60, "y1": 64, "x2": 40, "y2": 50},
        stroke={"style": "dash"},
    )
    assert [i["uuid"] for i in body["changed_items"]] == [uuids["wire"]]
    for wrong in (
        {"kinds": ["wire"]},
        {"stroke": {"width": 1}},
        {"kinds": ["wire"], "uuids": ["x"], "stroke": {"width": 1}},
        {"kinds": ["wire"], "fields": ["Value"], "stroke": {"width": 1}},
        {"kinds": ["nope"], "stroke": {"width": 1}},
        {"kinds": ["wire"], "stroke": {}},
    ):
        assert (await refused(tools, path, RESTYLE, **wrong))["kind"] == "invalid_argument"
    for missing in ({"uuids": ["x"]}, {"kinds": ["field"], "references": ["X9"]}):
        error = await refused(tools, path, RESTYLE, text={"size": 1}, **missing)
        assert error["kind"] == "not_found"


async def test_restyle_junctions(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    key = design.root.junction((50.8, 50.8))
    path = design.write()
    body = await tools.ok(RESTYLE, schematic=str(path), kinds=["junction"], junction_diameter=1.5)
    assert body["changed_items"][0]["properties"] == ["junction_diameter"]
    assert find_item(read(path), key).value_of("diameter") == "1.5"


def test_count_on() -> None:
    cases = {
        ("D0", 1): "D1",
        ("A09", 1): "A10",
        ("A007", 2): "A009",
        ("DATA-1", 1): "DATA-2",
        ("-1", 1): "0",
        ("V+3V3", 1): "V+3V4",
        ("IN2_P", -1): "IN1_P",
        ("NODIGIT", 1): None,
        ("two\nlines 1", 1): "two\nlines 2",
    }
    for (text, step), expected in cases.items():
        assert count_on(text, step) == expected


async def test_scn_inv_sch_008(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    key = design.root.label("D0", (50, 50))
    design.root.wire((50, 50), (55.08, 50))
    path = design.write()
    body = await tools.ok(REPEAT, schematic=str(path), uuid=key, count=7, dy=2.54, increment=1)
    assert [i["text"] for i in body["created"]] == [f"D{k}" for k in range(1, 8)]
    assert [i["y"] for i in body["created"]] == [round(50 + 2.54 * k, 4) for k in range(1, 8)]
    last = body["created"][-1]["uuid"]
    renamed = await tools.ok(REPEAT, schematic=str(path), uuid=last, in_place=True, increment=1)
    assert (renamed["updated"]["text"], renamed["created"]) == ("D8", [])
    names = {g.name for g in SheetGraph(read(path)).groups}
    assert names == {"D0", "D1", "D2", "D3", "D4", "D5", "D6", "D8"}
    text = await tools.ok("add_schematic_text", schematic=str(path), text="NODIGIT", x=10, y=10)
    copied = await tools.ok(REPEAT, schematic=str(path), uuid=text["uuid"])
    assert copied["created"][0]["text"] == "NODIGIT"
    assert copied["warnings"][0]["code"] == "no_number_to_increment"


async def test_repeat_refuses_to_join_nets(tools: Tools, tmp_path: Path) -> None:
    path, uuids = divider(tmp_path)
    onto = {"uuid": uuids["label"], "dy": 16.51, "increment": 0}
    error = await refused(tools, path, REPEAT, **onto)
    assert (error["reason"], error["reasons"][0]["nets"]) == ("net_merge", ["GND", "MID"])
    body = await tools.ok(REPEAT, schematic=str(path), allow_net_merge=True, **onto)
    assert body["created"][0]["text"] == "MID"


async def test_repeat_symbols_and_wires(tools: Tools, tmp_path: Path) -> None:
    path, uuids = divider(tmp_path)
    body = await tools.ok(REPEAT, schematic=str(path), reference="R1", count=2, dx=25.4, dy=0)
    assert [(i["kind"], i["x"], i["y"]) for i in body["created"]] == [
        ("symbol", 76.2, 50.8),
        ("symbol", 101.6, 50.8),
    ]
    again = await tools.ok("list_schematic_components", schematic=str(path))
    assert sum(c["reference"] == "R?" for c in again["components"]) == 2
    power = await tools.ok(REPEAT, schematic=str(path), uuid=uuids["gnd"], dx=25.4, dy=0)
    new = find_item(read(path), power["created"][0]["uuid"])
    assert new.find("instances") is not None
    references = {c["reference"] for c in again["components"]}
    listed = await tools.ok("list_schematic_components", schematic=str(path))
    assert {c["reference"] for c in listed["components"]} - references == {"#PWR03"}
    wire = await tools.ok(REPEAT, schematic=str(path), uuid=uuids["wire"], dx=2.54, dy=0)
    assert wire["created"][0]["kind"] == "wire"
    for wrong in (
        {},
        {"uuid": "x", "reference": "R1"},
        {"uuid": uuids["label"], "in_place": True, "count": 2},
        {"uuid": uuids["wire"], "in_place": True},
        {"uuid": uuids["wire"], "dx": 0, "dy": 0},
        {"uuid": uuids["wire"], "dy": 0.1},
        {"uuid": uuids["wire"], "count": 257},
    ):
        assert (await refused(tools, path, REPEAT, **wrong))["kind"] == "invalid_argument"
    assert (await refused(tools, path, REPEAT, uuid="x"))["kind"] == "not_found"


async def test_repeat_a_sheet_pin(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("ch.kicad_sch")
    design.root.box("ch", child, (101.6, 50.8), [("D0", (101.6, 53.34)), ("D4", (101.6, 63.5))])
    path = design.write()
    sheet = read(path).find("sheet")
    assert sheet is not None
    pin = sheet.find("pin")
    assert pin is not None
    key = pin.value_of("uuid")
    body = await tools.ok(REPEAT, schematic=str(path), uuid=key, count=3)
    assert [(i["kind"], i["text"]) for i in body["created"]] == [
        ("sheet_pin", f"D{k}") for k in (1, 2, 3)
    ]
    for wrong, reason in (
        ({"dy": 10.16}, "position_taken"),
        ({"dy": 2.54, "dx": 2.54}, "pin_not_on_edge"),
        ({"in_place": True, "increment": 4}, "duplicate_name"),
    ):
        assert (await refused(tools, path, REPEAT, uuid=key, **wrong))["reason"] == reason


@pytest.mark.kicad
async def test_kicad_reads_copies_and_styles(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path, uuids = divider(tmp_path, major=kicad_tools.major)
    before = nets(await netlist(kicad_tools, path))
    await kicad_tools.ok(
        RESTYLE,
        schematic=str(path),
        kinds=["wire", "label", "field"],
        stroke={"width": 0.3, "style": "dash", "color": RED},
        text={"size": 1, "bold": True, "font": "Arial", "color": RED, "thickness": 0.2},
    )
    assert nets(await netlist(kicad_tools, path)) == before
    for source in ("gnd", "vcc", "wire", "wire2", "label"):
        await kicad_tools.ok(REPEAT, schematic=str(path), uuid=uuids[source], dx=25.4, dy=0)
    await kicad_tools.ok(REPEAT, schematic=str(path), reference="R1", dx=25.4, dy=0)
    await kicad_tools.ok(REPEAT, schematic=str(path), reference="R2", dx=25.4, dy=0)
    await kicad_tools.ok("annotate_schematic", schematic=str(path))
    found = {
        n.name.lstrip("/"): {m.reference for m in n.nodes}
        for n in (await netlist(kicad_tools, path)).nets
    }
    assert found["MID"] == {"R1", "R2", "R3", "R4"}
    assert found["GND"] | found["VCC"] == {"R1", "R2", "R3", "R4"}


async def test_blank_sheet_has_nothing_to_style(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    body = await tools.ok(RESTYLE, schematic=str(path), kinds=["wire"], stroke={"width": 1})
    assert (body["count"], body["changed"]) == (0, False)
