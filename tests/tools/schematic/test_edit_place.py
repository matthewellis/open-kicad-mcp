# SPDX-License-Identifier: Apache-2.0
"""Placing symbols through the tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import Tools

from .builder import SYMBOLS, Design, P, write_library
from .conftest import KiCadTools
from .edit_support import NAMES, blank, broken_rules, netlist, read, refused, stock_libraries

ADD = "add_schematic_component"
BATCH = "batch_add_schematic_components"


@pytest.fixture(autouse=True)
def _private_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))


async def test_scn_sch_001(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    body = await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=100.1, y=50, reference="R1")
    assert (body["x"], body["y"], body["value"], body["unit"]) == (100.33, 49.53, "R", 1)
    assert (body["outcome"]["status"], body["outcome"]["source"]) == (
        "complete",
        "saved_file_readback",
    )
    root = read(path)
    library = root.find("lib_symbols")
    assert library is not None
    assert [n.get(0) for n in library.find_all("symbol")] == ["lib:R"]
    (symbol,) = root.find_all("symbol")
    assert len(list(symbol.find_all("pin"))) == 2
    assert len(body["instances"]) == 1


async def test_scn_sch_002(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    body = await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0, verbose=True)
    assert body["reference"] == "R?"
    hidden = {name: field["hide"] for name, field in body["fields"].items()}
    assert hidden["Reference"] is hidden["Value"] is False
    assert hidden["Footprint"] is hidden["Datasheet"] is True
    (entry,) = body["instances"]
    assert entry["path"] == f"/{read(path).value_of('uuid')}"
    assert (entry["project"], entry["reference"]) == ("main", "R?")


async def test_scn_sch_003(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0, reference="R1")
    body = await tools.ok(
        ADD,
        schematic=str(path),
        lib_id="lib:ASYM",
        x=50.8,
        y=50.8,
        reference="A1",
        value="100n",
        rotation=90,
        mirror="x",
        include_pins=True,
    )
    assert (body["rotation"], body["mirror"], body["value"]) == (90, "x", "100n")
    assert list(read(path).find_all("symbol"))[1].value_of("mirror") == "x"
    listed = await tools.ok("list_schematic_components", schematic=str(path), include_pins=True)
    assert listed["components"][1]["pins"] == body["pins"]
    assert listed["components"][1]["mirror"] == "x"


async def test_scn_sch_004(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    error = await refused(tools, path, ADD, lib_id="Nope:Nada", x=0, y=0)
    assert (error["kind"], error["what"]) == ("not_found", "symbol_library")
    assert "register_symbol_library" in error["hint"]
    error = await refused(tools, path, ADD, lib_id="lib:ASYN", x=0, y=0)
    assert (error["kind"], error["what"]) == ("not_found", "symbol")
    assert "ASYM" in str(error["suggestions"])
    error = await refused(tools, path, ADD, lib_id="R", x=0, y=0)
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_005(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    error = await refused(tools, path, ADD, lib_id="lib:OPAMP2", x=0, y=0, unit=7)
    assert error["kind"] == "invalid_argument"
    assert "1..3" in error["message"]
    for unit in (1, 2):
        body = await tools.ok(
            ADD,
            schematic=str(path),
            lib_id="lib:OPAMP2",
            x=50.8 * unit,
            y=50.8,
            unit=unit,
            reference="U1",
        )
        assert (body["unit_count"], body["warnings"]) == (unit, [])
    part = await tools.ok("get_schematic_component", schematic=str(path), reference="U1")
    assert (part["unit_count"], part["symbol_unit_count"]) == (2, 3)
    assert [u["unit"] for u in part["units"]] == [1, 2]
    again = await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0, reference="U1")
    assert [w["code"] for w in again["warnings"]] == ["duplicate_reference"]


async def test_scn_sch_007(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    child.symbol("GND", "#PWR01", (50.8, 50.8))
    path = design.write()
    write_library(tmp_path, NAMES)
    found = [
        (await tools.ok(ADD, schematic=str(path), lib_id=f"lib:{n}", x=25.4 * i, y=0))["reference"]
        for i, n in enumerate(("GND", "GND", "PWR_FLAG"), 1)
    ]
    assert found == ["#PWR02", "#PWR03", "#FLG01"]


async def test_scn_sch_008(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path, major=9)
    version = read(path).value_of("version")
    await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0)
    root = read(path)
    assert root.value_of("version") == version
    heads = {n.head for n in root.walk()}
    assert not heads & {"body_style", "in_pos_files", "show_name", "do_not_autoplace"}


async def test_scn_sch_009(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    design.root.box("B", child, (150, 100), page="3")
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.write()
    write_library(tmp_path, NAMES)
    body = await tools.ok(ADD, schematic=str(child.path), lib_id="lib:R", x=0, y=0, reference="R5")
    assert [i["reference"] for i in body["instances"]] == ["R5", "R2"]


async def test_scn_sch_010(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "a").write()
    write_library(root.parent, NAMES)
    loose = root.parent / "loose.kicad_sch"
    loose.write_bytes(blank(tmp_path).read_bytes())
    error = await refused(tools, loose, ADD, lib_id="lib:R", x=0, y=0)
    assert (error["kind"], error["reason"]) == ("conflict", "no_unique_project_owner")
    assert error["candidates"] == [str(root)]
    await tools.ok(ADD, schematic=str(root), lib_id="lib:R", x=0, y=0, reference="R1")
    key = read(root).value_of("uuid") or ""
    text = root.read_text()
    root.write_text(
        text.replace(f'(path "/{key}"', '(path "/00000000-0000-0000-0000-000000000000"')
    )
    error = await refused(tools, root, ADD, lib_id="lib:R", x=0, y=0)
    assert (error["kind"], error["reason"]) == ("stale_target", "stale_instance_metadata")
    assert error["symbols"][0]["reference"] == "R1"


async def test_scn_sch_011(tools: Tools, tmp_path: Path) -> None:
    path = Design(tmp_path).write()
    write_library(tmp_path, NAMES)
    power = [{"lib_id": "lib:GND", "x": 100 + 10 * i, "y": 150} for i in range(3)]
    body = await tools.ok(
        BATCH,
        schematic=str(path),
        items=[
            {"lib_id": "lib:R", "x": 100, "y": 100, "reference": "R1", "value": "10k"},
            {"lib_id": "lib:ASYM", "x": 120, "y": 100, "reference": "C1", "footprint": "No:Such"},
            *power,
            {"lib_id": "lib:IC", "x": 150, "y": 100, "reference": "U1", "include_pins": True},
        ],
    )
    assert body["placed_count"] == 6
    assert [p["reference"] for p in body["placed"]][2:5] == ["#PWR01", "#PWR02", "#PWR03"]
    assert len(body["placed"][5]["pins"]) == 7
    assert [w["code"] for w in body["warnings"]] == ["footprint_not_found"]
    library = read(path).find("lib_symbols")
    assert library is not None
    assert len(list(library.find_all("symbol"))) == 4
    first = body["placed"][0]["body_bbox"]
    assert (first["x_min"], first["x_max"]) == (100.33 - 1.27, 100.33 + 1.27)
    assert body["placement_bbox"]["x_min"] <= first["x_min"]


async def test_scn_sch_012(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    items = [
        {"lib_id": "lib:R", "x": 0, "y": 0, "reference": "R1"},
        {"lib_id": "lib:Nope", "x": 25.4, "y": 0},
        {"lib_id": "lib:ASYM", "x": 25.4, "y": 0, "unit": 4},
    ]
    error = await refused(tools, path, BATCH, items=items)
    assert error["kind"] == "not_found"
    assert [f["index"] for f in error["outcome"]["failed_items"]] == [1, 2]
    body = await tools.ok(BATCH, schematic=str(path), items=items, atomic=False)
    assert (body["outcome"]["status"], body["placed_count"]) == ("partial", 1)
    library = read(path).find("lib_symbols")
    assert library is not None
    assert [n.get(0) for n in library.find_all("symbol")] == ["lib:R"]
    body = await tools.ok(BATCH, schematic=str(path), items=[items[0]], origin_x=10, origin_y=20)
    assert (body["placed"][0]["x"], body["placed"][0]["y"]) == (10.16, 20.32)


async def test_scn_sch_013(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    items = [{"lib_id": "lib:R", "x": 50.8, "y": 50.8, "rotation": r} for r in (0, 90, 180)]
    items.append({"lib_id": "lib:IC", "x": 50.8, "y": 50.8})
    body = await tools.ok(BATCH, schematic=str(path), items=items, auto_position_fields=True)

    def spots(i: int) -> list[float]:
        placed = body["placed"][i]
        a, b = placed["reference_position"], placed["value_position"]
        return [round(v - 50.8, 4) for v in (a["x"], a["y"], b["x"], b["y"])]

    assert spots(0) == spots(2) == [-2.54, 0, 2.54, 0]
    assert spots(1) == [0, -2.54, 0, 2.54]
    assert spots(3) == [0, -2.54, 0, 15.24]
    units = (await tools.ok("get_schematic_component", schematic=str(path), reference="R?"))[
        "units"
    ]
    looks = [
        (u["rotation"], p["rotation"], p["justify"])
        for u in units
        for p in [u["field_placements"]["Reference"]]
    ]
    assert looks == [(0, 0, "right"), (90, 90, "center"), (180, 0, "left")]
    plain = await tools.ok(BATCH, schematic=str(path), items=items[:1])
    assert plain["placed"][0]["reference_position"] == {"x": 50.8, "y": 50.8}


async def test_scn_sch_089(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0, reference="R1")
    seen = await tools.ok("get_schematic_component", schematic=str(path), reference="R1")
    path.write_bytes(path.read_bytes() + b"\n")
    arguments = {"lib_id": "lib:R", "x": 25.4, "y": 0, "reference": "R2"}
    error = await refused(tools, path, ADD, **arguments, expected_revision=seen["revision"])
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")


async def test_scn_sch_091(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R9", (50.8, 50.8))
    path = design.write()
    write_library(tmp_path, NAMES)
    text = path.read_text()
    text = text.replace("(lib_symbols", '(from_the_future (a "b (c") 1.50)\n\t(lib_symbols', 1)
    text = text.replace("(dnp no)\n\t\t(uuid", "(dnp no)\n\t\t(sparkle  yes)\n\t\t(uuid", 1)
    path.write_text(text)
    version = read(path).value_of("version")
    await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=0, y=0, reference="R1")
    after = path.read_text()
    assert '(from_the_future (a "b (c") 1.50)' in after
    assert "(sparkle  yes)" in after
    assert read(path).value_of("version") == version


async def test_scn_inv_sch_036(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    styles = [P(str(n), (0, 2.54 * n, 270), style=s) for s in (1, 2, 3) for n in (1, 2)]
    monkeypatch.setitem(SYMBOLS, "THREE", styles)
    path = blank(tmp_path)
    library = write_library(tmp_path, ["THREE"])
    named = '(symbol "THREE"\n\t\t(body_styles "Box" "Round" "Flat")'
    library.write_text(library.read_text().replace('(symbol "THREE"', named, 1))
    body = await tools.ok(
        ADD, schematic=str(path), lib_id="lib:THREE", x=0, y=0, reference="T1", body_style=3
    )
    assert (body["body_style"], body["body_style_name"]) == (3, "Flat")
    error = await refused(tools, path, ADD, lib_id="lib:THREE", x=0, y=0, body_style=4)
    assert error["kind"] == "invalid_argument"
    assert "1..3" in error["message"]
    assert error["names"] == ["Box", "Round", "Flat"]
    old = tmp_path / "old.kicad_sch"
    from open_kicad_mcp.kicad.documents import blank_schematic

    old.write_bytes(blank_schematic(major=9).to_bytes())
    error = await refused(tools, old, ADD, lib_id="lib:THREE", x=0, y=0, body_style=3)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_body_styles")


async def test_pin_on_a_wire_splits_it(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.wire((25.4, 50.8), (76.2, 50.8))
    design.root.label("A", (25.4, 50.8))
    design.root.label("B", (50.8, 43.18))
    path = design.write()
    write_library(tmp_path, NAMES)
    body = await tools.ok(ADD, schematic=str(path), lib_id="lib:R", x=38.1, y=54.61)
    assert (body["wires_split"], body["junctions_added"]) == (1, [{"x": 38.1, "y": 50.8}])


async def test_joining_two_nets_is_refused(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("VCC", "#PWR01", (50.8, 46.99))
    path = design.write()
    write_library(tmp_path, NAMES)
    error = await refused(tools, path, ADD, lib_id="lib:GND", x=50.8, y=46.99)
    assert error["kind"] == "plan_blocked"
    assert error["reasons"][0]["nets"] == ["GND", "VCC"]


@pytest.mark.kicad
async def test_kicad_reads_a_batch(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """Scenarios 1, 3, 5, 6, 7, 8 and 11 with KiCad's own symbols."""
    path = Design(tmp_path, major=kicad_tools.major).write()
    stock_libraries(kicad_tools, "Device", "power", "Amplifier_Operational", "MCU_Microchip_ATtiny")
    opamp = "Amplifier_Operational:LM358"
    body = await kicad_tools.ok(
        BATCH,
        schematic=str(path),
        auto_position_fields=True,
        items=[
            {"lib_id": "Device:R", "x": 100, "y": 100, "reference": "R1", "value": "10k"},
            {"lib_id": "Device:C", "x": 120, "y": 100, "reference": "C1", "rotation": 90},
            {"lib_id": opamp, "x": 50, "y": 50, "reference": "U1"},
            {"lib_id": opamp, "x": 80, "y": 50, "reference": "U1", "unit": 2},
            {"lib_id": "MCU_Microchip_ATtiny:ATtiny85-20P", "x": 170, "y": 80, "reference": "U2"},
            *({"lib_id": "power:GND", "x": 100 + 10 * i, "y": 150} for i in range(3)),
        ],
    )
    assert "DIP-8" in next(
        p.get(1) or ""
        for s in read(path).find_all("symbol")
        for p in s.find_all("property")
        if p.get(0) == "Footprint" and "DIP" in (p.get(1) or "")
    )
    assert body["placed_count"] == 8
    found = await netlist(kicad_tools, path)
    assert {c.reference: c.value for c in found.components} == {
        "R1": "10k",
        "C1": "C",
        "U1": "LM358",
        "U2": "ATtiny85-20P",
    }
    assert not await broken_rules(kicad_tools, path) & {
        "lib_symbol_mismatch",
        "lib_symbol_issues",
        "duplicate_reference",
        "unannotated",
    }


@pytest.mark.kicad
async def test_scn_sch_006(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = blank(tmp_path, major=kicad_tools.major)
    library = tmp_path / "lib.kicad_sym"
    child = (
        '(symbol "CHILD" (extends "ASYM") (property "Reference" "A" (at 0 0 0))'
        ' (property "Value" "CHILD" (at 0 0 0)))'
    )
    library.write_text(library.read_text().rstrip().removesuffix(")") + child + ")\n")
    await kicad_tools.ok(
        ADD, schematic=str(path), lib_id="lib:CHILD", x=50.8, y=50.8, reference="A1"
    )
    embedded = read(path).find("lib_symbols")
    assert embedded is not None
    (symbol,) = embedded.find_all("symbol")
    assert symbol.get(0) == "lib:CHILD"
    assert symbol.find("extends") is None
    assert all(str(body.get(0)).startswith("CHILD_") for body in symbol.find_all("symbol"))
    found = await netlist(kicad_tools, path)
    pins = {pin.pin for net in found.nets for pin in net.nodes if pin.reference == "A1"}
    assert pins == {"1", "2", "3", "4"}
