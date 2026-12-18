# SPDX-License-Identifier: Apache-2.0
"""Exchanging and refreshing library symbols through the tools."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import Node, build, parse
from tests.helpers import Tools

from .builder import SYMBOLS, Design, P, write_library
from .conftest import KiCadTools
from .edit_support import broken_rules, netlist, nets, read, refused, stock_libraries

REPLACE = "replace_schematic_symbol"
UPDATE = "update_symbols_from_library"
EMBEDDED = "set_embedded_symbol_property"
REMAP = "remap_symbol_lib_ids"
NAMES = ["R", "RSMALL", "RLONG", "ASYM", "OPAMP2", "OPAMP3"]


@pytest.fixture(autouse=True)
def _library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    small = [P("1", (0, 2.54, 270), length=0.5), P("2", (0, -2.54, 90), length=0.5)]
    monkeypatch.setitem(SYMBOLS, "RSMALL", small)
    monkeypatch.setitem(SYMBOLS, "RLONG", [P("1", (0, 6.35, 270)), P("2", (0, -3.81, 90))])
    monkeypatch.setitem(SYMBOLS, "OPAMP3", SYMBOLS["OPAMP2"])
    write_library(tmp_path, NAMES)


async def get(tools: Tools, path: Path, reference: str) -> dict[str, Any]:
    return await tools.ok("get_schematic_component", schematic=str(path), reference=reference)


async def test_scn_sch_038(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R2", (50.8, 50.8), 90)
    design.root.symbol("R", "R3", (76.2, 50.8), value="47k")
    path = design.write()
    await tools.ok(
        "edit_schematic_component",
        schematic=str(path),
        reference="R2",
        fields={"MPN": "X"},
        field_placements={"Value": {"x": 60, "y": 61}, "MPN": {"x": 62, "y": 63}},
    )
    before = (await get(tools, path, "R2"))["units"][0]
    arguments = {"reference": "R2", "new_lib_id": "lib:RSMALL"}
    saved = path.read_bytes()
    plan = await tools.ok(REPLACE, schematic=str(path), dry_run=True, **arguments)
    assert (plan["fields"]["Value"], path.read_bytes()) == ("RSMALL", saved)
    body = await tools.ok(REPLACE, schematic=str(path), **arguments)
    assert (body["old_lib_id"], body["lib_id"], body["units_replaced"]) == (
        "lib:R",
        "lib:RSMALL",
        1,
    )
    assert body["fields_taken_from_library"] == ["Value"]
    assert [(c["pin"], c["connected"]) for c in body["pin_changes"]] == [("1", False), ("2", False)]
    after = body["units"][0]
    for key in ("uuid", "x", "y", "rotation", "field_placements", "instances"):
        assert after[key] == before[key]
    body = await tools.ok(REPLACE, schematic=str(path), reference="R3", new_lib_id="lib:RSMALL")
    assert body["fields"]["Value"] == "47k"


def wired(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.wire((50.8, 46.99), (76.2, 46.99))
    design.root.label("A", (76.2, 46.99))
    design.root.label("B", (50.8, 54.61))
    return design.write()


async def test_scn_sch_039(tools: Tools, tmp_path: Path) -> None:
    path = wired(tmp_path)
    error = await refused(tools, path, REPLACE, reference="R1", new_lib_id="lib:NONE")
    assert error["kind"] == "not_found"
    error = await refused(tools, path, REPLACE, reference="R1", new_lib_id="lib:RLONG")
    assert error["kind"] == "plan_blocked"
    assert [(r["code"], r["pin"]) for r in error["reasons"]] == [("connected_pin_moved", "1")]
    body = await tools.ok(
        REPLACE,
        schematic=str(path),
        reference="R1",
        new_lib_id="lib:RLONG",
        allow_pin_moves=True,
    )
    assert body["broken_connections"] == [
        {"reference": "R1", "pin": "1", "unit": 1, "at": {"x": 50.8, "y": 46.99}}
    ]


async def test_flags_follow_or_refuse(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.no_connect((50.8, 46.99))
    design.root.symbol("OPAMP2", "U1", (101.6, 50.8), unit=1)
    design.root.no_connect((109.22, 50.8))
    path = design.write()
    body = await tools.ok(REPLACE, schematic=str(path), reference="R1", new_lib_id="lib:RLONG")
    assert body["no_connects_moved"][0]["to"] == {"x": 50.8, "y": 44.45}
    error = await refused(
        tools, path, REPLACE, reference="R1", new_lib_id="lib:OPAMP2", unit=3, allow_pin_moves=True
    )
    assert error["reasons"][0]["code"] == "no_connect_unmappable"


async def test_scn_sch_040(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for unit in (1, 2):
        design.root.symbol("OPAMP2", "U1", (50.8 * unit, 50.8), unit=unit)
    path = design.write()
    body = await tools.ok(REPLACE, schematic=str(path), reference="U1", new_lib_id="lib:OPAMP3")
    assert (body["units_replaced"], [u["unit"] for u in body["units"]]) == (2, [1, 2])
    error = await refused(tools, path, REPLACE, reference="U1", new_lib_id="lib:R")
    assert [r["code"] for r in error["reasons"]] == ["unit_missing"]
    error = await refused(tools, path, REPLACE, reference="U1", new_lib_id="lib:R", unit=1)
    assert error["kind"] == "invalid_argument"


def lengthen_pins(path: Path, lib_id: str = "lib:R") -> None:
    """Change the drawing of an embedded symbol, but not where its pins are."""
    document = parse(path.read_bytes())
    library = document.root.find("lib_symbols")
    assert library is not None
    symbol = next(s for s in library.find_all("symbol") if s.get(0) == lib_id)
    for node in symbol.walk():
        if node.head == "length":
            node.set(0, 2.54)
        elif node.head in ("xy", "start"):
            node.set(0, 1.11)
    path.write_bytes(document.to_bytes())


def embedded(root: Node) -> dict[str, Node]:
    library = root.find("lib_symbols")
    assert library is not None
    return {s.get(0) or "": s for s in library.find_all("symbol")}


async def test_scn_sch_041(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.symbol("ASYM", "C1", (76.2, 50.8))
    design.root.missing_definitions.add("ASYM")
    path = design.write()
    lengthen_pins(path)
    saved = path.read_bytes()
    plan = await tools.ok(UPDATE, schematic=str(path))
    (sheet,) = plan["results"]
    assert (sheet["updated"], sheet["injected"], plan["dry_run"]) == (["lib:R"], ["lib:ASYM"], True)
    assert path.read_bytes() == saved
    error = await tools.fail(UPDATE, schematic=str(path), dry_run=False)
    assert error["kind"] == "invalid_argument"
    body = await tools.ok(
        UPDATE,
        schematic=str(path),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (body["updated_count"], body["injected_count"], body["changed"]) == (1, 1, True)
    assert set(embedded(read(path))) == {"lib:R", "lib:ASYM"}
    again = await tools.ok(UPDATE, schematic=str(path))
    assert (again["unchanged_count"], again["changed"]) == (2, False)
    only = await tools.ok(UPDATE, schematic=str(path), references=["C1"])
    assert only["results"][0]["unchanged"] == ["lib:ASYM"]


async def test_scn_sch_042(tools: Tools, tmp_path: Path) -> None:
    path = wired(tmp_path)
    old, SYMBOLS["R"] = SYMBOLS["R"], SYMBOLS["RLONG"]
    try:
        write_library(tmp_path, ["R"])
    finally:
        SYMBOLS["R"] = old
    plan = await tools.ok(UPDATE, schematic=str(path))
    assert plan["results"][0]["pins_moved"] == [{"lib_id": "lib:R", "pins": ["1"]}]
    assert (plan["updated_count"], plan["pins_moved_count"]) == (0, 1)
    plan = await tools.ok(UPDATE, schematic=str(path), allow_pin_moves=True)
    assert plan["results"][0]["updated"] == ["lib:R"]


async def test_scn_sch_043(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    child = design.sheet("child.kicad_sch")
    design.root.box("A", child, (100, 100))
    for sheet in (design.root, child):
        sheet.symbol("R", "R1", (50.8, 50.8))
    root = design.write()
    for path in (root, child.path):
        lengthen_pins(path)
    plan = await tools.ok(UPDATE, project=str(tmp_path))
    assert [r["updated"] for r in plan["results"]] == [["lib:R"]] * 2
    root.write_bytes(root.read_bytes() + b"\n")
    arguments = {"project": str(tmp_path), "dry_run": False}
    error = await tools.fail(UPDATE, **arguments, expected_plan_revision=plan["plan_revision"])
    assert error["kind"] == "stale_target"
    plan = await tools.ok(UPDATE, project=str(tmp_path))
    body = await tools.ok(UPDATE, **arguments, expected_plan_revision=plan["plan_revision"])
    assert set(body["revisions"]) == {str(root), str(child.path)}
    assert not list((tmp_path / ".okm").rglob("journal/*.json"))
    for bad in ({}, {"schematic": str(root), "project": str(tmp_path)}):
        assert (await tools.fail(UPDATE, **bad))["kind"] == "invalid_argument"
    both = [str(root), str(child.path)]
    error = await tools.fail(UPDATE, schematics=both, references=["R1"])
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_044(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for reference, x in (("R1", 25.4), ("R2", 50.8)):
        design.root.symbol("R", reference, (x, 50.8))
    path = design.write()
    arguments: dict[str, Any] = {"schematic": str(path), "lib_id": "lib:R", "name": "MPN"}
    body = await tools.ok(EMBEDDED, **arguments, value="RC0603", x=1, y=2, hide=True)
    assert (body["action"], body["instances_without_property"]) == ("created", 2)
    assert [w["code"] for w in body["warnings"]] == ["instances_not_updated"]
    heads = [n.head for n in embedded(read(path))["lib:R"].nodes()]
    assert heads.index("symbol") > max(i for i, h in enumerate(heads) if h == "property")
    body = await tools.ok(EMBEDDED, **arguments, value="RC0402")
    assert (body["action"], body["value"]) == ("updated", "RC0402")
    (field,) = [p for p in embedded(read(path))["lib:R"].find_all("property") if p.get(0) == "MPN"]
    at = field.find("at")
    assert at is not None
    assert (at.get_float(0), at.get_float(1)) == (1, 2)
    assert field.value_of("hide") == "yes"
    error = await refused(tools, path, EMBEDDED, lib_id="lib:X", name="MPN", value="1")
    assert error["kind"] == "not_found"


def imported(folder: Path, major: int = 10) -> Path:
    """Two capacitors as an importer leaves them: one a copy that is drawn turned."""
    design = Design(folder, major=major)
    design.root.symbol("R", "C1", (25.4, 50.8))
    design.root.symbol("R", "C2", (76.2, 50.8))
    path = design.write()
    document = parse(path.read_bytes())
    library = document.root.find("lib_symbols")
    assert library is not None
    (original,) = list(library.find_all("symbol"))
    names = ["eagle_import:C_100n", "eagle_import:C_100n__m90"]
    for name in names:
        twin = library.append(original.copy())
        twin.set(0, name)
        for body in twin.find_all("symbol"):
            body.set(0, f"{name.partition(':')[2]}_1_1")
        if name.endswith("m90"):
            pins = [n for n in twin.walk() if n.head == "pin"]
            for pin, at in zip(pins, ((-3.81, 0, 0), (3.81, 0, 180)), strict=True):
                old = pin.find("at")
                assert old is not None
                pin.replace(old, build("at", *at))
    library.remove(original)
    for symbol, name in zip(document.root.find_all("symbol"), names, strict=True):
        symbol.set_child("lib_id", name)
    path.write_bytes(document.to_bytes())
    return path


MAPPING = {"eagle_import:C_100n": "lib:R", "eagle_import:C_100n__m90": "lib:R"}


async def test_scn_sch_045(tools: Tools, tmp_path: Path) -> None:
    path = imported(tmp_path)
    arguments: dict[str, Any] = {
        "schematic": str(path),
        "mapping": MAPPING,
        "source_library": "eagle_import",
    }
    saved = path.read_bytes()
    for dry_run in (True, False):
        body = await tools.ok(REMAP, **arguments, dry_run=dry_run)
        assert (body["replaced_count"], body["remaining"]) == (2, 0)
        assert [r["rotation"] for r in body["replaced"]] == [0, 90]
        assert (body["embedded"], body["pin_changes"]) == (["lib:R"], [])
        assert (path.read_bytes() == saved) is dry_run
    assert "lib:R" in embedded(read(path))
    path.write_bytes(saved)
    body = await tools.ok(REMAP, **arguments, embed_definitions=False)
    assert [w["code"] for w in body["warnings"]] == ["definition_missing"]
    assert "lib:R" not in embedded(read(path))
    body = await tools.ok(REMAP, schematic=str(path), mapping={"a:b": "c:d"})
    assert (body["changed"], body["replaced_count"]) == (False, 0)
    for bad, kind in (({}, "invalid_argument"), ({"x": "lib:R"}, "invalid_argument")):
        assert (await refused(tools, path, REMAP, mapping=bad))["kind"] == kind
    path.write_bytes(saved)
    error = await refused(tools, path, REMAP, mapping={"eagle_import:C_100n": "lib:NOPE"})
    assert error["kind"] == "not_found"


@pytest.mark.kicad
async def test_kicad_sees_the_same_nets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """Scenarios 38, 40, 41 and 45 with KiCad's own symbols."""
    path = Design(tmp_path, major=kicad_tools.major).write()
    stock_libraries(kicad_tools, "Device", "Amplifier_Operational")
    opamp = "Amplifier_Operational:LM358"
    await kicad_tools.ok(
        "batch_add_schematic_components",
        schematic=str(path),
        items=[
            {"lib_id": "Device:C", "x": 50.8, "y": 50.8, "reference": "C1"},
            {"lib_id": "Device:C", "x": 50.8, "y": 58.42, "reference": "C2"},
            {"lib_id": opamp, "x": 101.6, "y": 50.8, "reference": "U1"},
            {"lib_id": opamp, "x": 101.6, "y": 76.2, "reference": "U1", "unit": 2},
        ],
    )
    before = nets(await netlist(kicad_tools, path))
    assert any(len(net) == 2 for net in before)
    for reference, lib_id in (
        ("C1", "Device:C_Polarized"),
        ("U1", "Amplifier_Operational:LM2904"),
    ):
        await kicad_tools.ok(REPLACE, schematic=str(path), reference=reference, new_lib_id=lib_id)
    await kicad_tools.ok(REMAP, schematic=str(path), mapping={"Device:C": "Device:C_Polarized"})
    lengthen_pins(path, "Device:C_Polarized")
    plan = await kicad_tools.ok(UPDATE, schematic=str(path))
    assert plan["results"][0]["updated"] == ["Device:C_Polarized"]
    assert "lib_symbol_mismatch" in await broken_rules(kicad_tools, path)
    await kicad_tools.ok(
        UPDATE,
        schematic=str(path),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert nets(await netlist(kicad_tools, path)) == before
    assert "lib_symbol_mismatch" not in await broken_rules(kicad_tools, path)
