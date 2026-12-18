# SPDX-License-Identifier: Apache-2.0
"""Reading components, changing their fields, and deleting."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import exported, netlist, nets, read, refused

EDIT = "edit_schematic_component"
BATCH = "batch_edit_schematic_components"
SET = "set_schematic_component_property"
REMOVE = "remove_schematic_component_property"
DELETE = "delete_schematic_component"
ITEMS = "delete_schematic_items"


def divider(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    design.root.symbol("R", "R2", (50.8, 58.42), value="1k")
    design.root.label("MID", (50.8, 54.61))
    design.root.power("VCC", (50.8, 46.99))
    design.root.power("GND", (50.8, 62.23))
    return design.write()


def opamp(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    design.root.symbol("OPAMP2", "U1", (50.8, 50.8), unit=1)
    design.root.symbol("OPAMP2", "U1", (101.6, 50.8), unit=2)
    design.root.no_connect((109.22, 50.8))
    return design.write()


async def get(tools: Tools, path: Path, reference: str) -> dict[str, Any]:
    return await tools.ok("get_schematic_component", schematic=str(path), reference=reference)


# Reading


async def test_scn_sch_021(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for i, name in enumerate(("R1", "R2", "C1")):
        design.root.symbol("R", name, (25.4 * i, 0))
    design.root.power("GND", (101.6, 0))
    path = design.write()

    async def listed(**filters: Any) -> list[str]:
        body = await tools.ok("list_schematic_components", schematic=str(path), **filters)
        assert body["count"] == len(body["components"])
        return [c["reference"] for c in body["components"]]

    assert await listed(reference_prefix="C") == ["C1"]
    assert await listed(lib_id_contains="lib:R") == ["R1", "R2", "C1"]
    assert await listed(include_power=False) == ["R1", "R2", "C1"]
    assert len(await listed()) == 4


async def test_scn_sch_036_and_037(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("R", "R1", (100.33, 49.53))
    design.root.symbol("R", "C1", (139.7, 49.53), 90)
    path = design.write()
    one = await tools.ok("get_schematic_pin_locations", schematic=str(path), reference="R1")
    assert [
        (p["number"], p["x"], p["y"], p["orientation_degrees"], p["length_mm"]) for p in one["pins"]
    ] == [("1", 100.33, 45.72, 90, 1.27), ("2", 100.33, 53.34, 270, 1.27)]
    many = await tools.ok(
        "get_schematic_pin_locations", schematic=str(path), references=["R1", "C1", "ZZ"]
    )
    first, second, third = many["components"]
    assert first["pins"] == one["pins"]
    assert [(p["x"], p["orientation_degrees"]) for p in second["pins"]] == [
        (135.89, 180),
        (143.51, 0),
    ]
    assert (third["reference"], third["error"]["kind"]) == ("ZZ", "not_found")
    error = await refused(tools, path, "get_schematic_pin_locations", reference="ZZ")
    assert error["kind"] == "not_found"
    error = await refused(tools, path, "get_schematic_pin_locations")
    assert error["reason"] == "exactly_one_of"


# Editing


async def test_scn_sch_016(tools: Tools, tmp_path: Path) -> None:
    path = opamp(tmp_path)
    before = await get(tools, path, "U1")
    body = await tools.ok(
        EDIT,
        schematic=str(path),
        reference="U1",
        value="LM358B",
        footprint="Package_SO:SOIC-8",
        new_reference="U10",
    )
    assert body["changes"] == [
        {"field": "Value", "action": "set", "units": 2},
        {"field": "Footprint", "action": "created", "units": 2},
        {"field": "Reference", "action": "set", "units": 2},
    ]
    after = await get(tools, path, "U10")
    assert (after["value"], after["footprint"]) == ("LM358B", "Package_SO:SOIC-8")
    assert [i["reference"] for u in after["units"] for i in u["instances"]] == ["U10", "U10"]
    same = ("uuid", "x", "y", "unit")
    assert [[u[k] for k in same] for u in after["units"]] == [
        [u[k] for k in same] for u in before["units"]
    ]


async def test_scn_sch_017(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)

    async def edit(**change: Any) -> dict[str, Any]:
        return await tools.ok(EDIT, schematic=str(path), reference="R2", **change)

    body = await edit(fields={"MPN": "X"}, field_placements={"Value": {"x": 121, "y": 55}})
    spots = body["units"][0]["field_placements"]
    assert (spots["MPN"]["hide"], spots["MPN"]["x"], spots["MPN"]["y"]) == (True, 50.8, 58.42)
    assert (spots["Value"]["x"], spots["Value"]["y"]) == (121, 55)
    body = await edit(field_placements={"Value": {"justify": "left top"}})
    assert body["units"][0]["field_placements"]["Value"]["justify"] == "left top"
    assert "(justify left top)" in path.read_text()
    body = await edit(field_placements={"Value": {"justify": "center"}})
    assert "(justify" not in path.read_text()
    assert (await edit(field_placements={"Value": {"justify": "center"}}))["changed"] is False
    for bad in (
        {"remove_fields": ["Value"]},
        {"field_placements": {"Value": {"justify": "middle"}}},
        {"field_placements": {"Value": {"justify": "left right"}}},
        {"fields": {"Reference": "R9"}},
        {"fields": {" ": "x"}},
        {},
        {"new_reference": "R 9"},
    ):
        error = await refused(tools, path, EDIT, reference="R2", **bad)
        assert error["kind"] == "invalid_argument"
    error = await refused(tools, path, EDIT, reference="R2", new_reference="R1")
    assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use")
    error = await refused(
        tools, path, EDIT, reference="R2", fields={"N": "1"}, create_missing=False
    )
    assert (error["kind"], error["what"]) == ("not_found", "field")


async def test_placements_need_a_unit(tools: Tools, tmp_path: Path) -> None:
    path = opamp(tmp_path)
    move = {"field_placements": {"Value": {"x": 1, "rotation": 90, "hide": True, "font_size": 2}}}
    error = await refused(tools, path, EDIT, reference="U1", **move)
    assert error["kind"] == "ambiguous_target"
    error = await refused(tools, path, EDIT, reference="U1", unit=3, **move)
    assert (error["kind"], error["placed_units"]) == ("not_found", [1, 2])
    body = await tools.ok(EDIT, schematic=str(path), reference="U1", unit=2, **move)
    first, second = (u["field_placements"]["Value"] for u in body["units"])
    assert (first["x"], first["hide"]) == (50.8, False)
    assert (second["x"], second["rotation"], second["hide"]) == (1, 90, True)


async def test_scn_sch_018(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    text = 'say "hi" \\ there'
    await tools.ok(SET, schematic=str(path), reference="R1", name="Comment", value=text)
    assert (await get(tools, path, "R1"))["fields"]["Comment"] == text


async def test_scn_sch_019(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    change = {"reference": "R1", "value": "1k", "fields": {"MPN": "Z"}}
    error = await refused(tools, path, BATCH, items=[change], create_missing=False)
    assert (error["kind"], error["name"]) == ("not_found", "MPN")
    body = await tools.ok(BATCH, schematic=str(path), items=[change])
    assert {"name": "MPN", "updated_units": 0, "created_units": 1} in body["updated"][0]["fields"]
    items = [{"reference": "R1", "value": "4k7"}, {"reference": "X9", "value": "1"}]
    error = await refused(tools, path, BATCH, items=items)
    assert (error["kind"], error["outcome"]["failed_items"][0]["index"]) == ("not_found", 1)
    body = await tools.ok(BATCH, schematic=str(path), items=items, atomic=False)
    assert (body["updated_count"], body["outcome"]["status"]) == (1, "partial")
    assert (await get(tools, path, "R1"))["value"] == "4k7"
    swap = [
        {"reference": "R1", "new_reference": "R2"},
        {"reference": "R2", "new_reference": "R1"},
    ]
    await tools.ok(BATCH, schematic=str(path), items=swap)
    assert (await get(tools, path, "R2"))["value"] == "4k7"


async def test_failed_items_are_taken_back(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    items = [
        {"reference": "R1", "value": "9k", "new_reference": "R5"},
        {"reference": "R2", "value": "8k", "new_reference": "R5"},
    ]
    error = await refused(tools, path, BATCH, items=items)
    assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use")
    body = await tools.ok(BATCH, schematic=str(path), items=items, atomic=False)
    assert [f["index"] for f in body["outcome"]["failed_items"]] == [0]
    assert (await get(tools, path, "R1"))["value"] == "10k"
    assert (await get(tools, path, "R5"))["value"] == "8k"
    error = await refused(
        tools, path, BATCH, items=[{"reference": "R1", "remove_fields": ["Value"]}], atomic=False
    )
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_020(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)

    async def put(**arguments: Any) -> dict[str, Any]:
        return await tools.ok(SET, schematic=str(path), **arguments)

    body = await put(reference="R1", name="LCSC", value="C1")
    assert body["components"] == [{"reference": "R1", "added_units": 1, "updated_units": 0}]
    assert (await get(tools, path, "R1"))["units"][0]["field_placements"]["LCSC"]["hide"] is True
    body = await put(references=["R1", "R2"], name="Group", value="div")
    assert [c["added_units"] for c in body["components"]] == [1, 1]
    body = await put(reference="R1", name="LCSC", value="C1", hide=False)
    assert body["components"][0]["updated_units"] == 1
    part = await get(tools, path, "R1")
    assert part["units"][0]["field_placements"]["LCSC"]["hide"] is False
    assert path.read_text().count('"LCSC"') == 1
    body = await tools.ok(REMOVE, schematic=str(path), reference="R1", name="LCSC")
    assert (body["removed_units"], body["changed"]) == (1, True)
    again = await tools.ok(REMOVE, schematic=str(path), reference="R1", name="LCSC")
    assert (again["changed"], again["revision"]) == (False, body["revision"])
    error = await refused(tools, path, REMOVE, reference="R1", name="Value")
    assert error["kind"] == "invalid_argument"
    error = await refused(tools, path, SET, references=["R1", "R7"], name="A", value="B")
    assert error["kind"] == "not_found"


async def test_scn_x_004_and_005(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    revision = (await get(tools, path, "R1"))["revision"]
    path.write_bytes(path.read_bytes() + b"\n")
    error = await refused(tools, path, EDIT, reference="R1", value="2k", expected_revision=revision)
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    lock = path.with_name(f"~{path.name}.lck")
    lock.write_text("{}")
    await get(tools, path, "R1")
    error = await refused(tools, path, EDIT, reference="R1", value="2k")
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert lock.read_text() == "{}"


@pytest.mark.parametrize("major", [9, 10, 11])
async def test_scn_x_006(tools: Tools, tmp_path: Path, major: int) -> None:
    path = divider(tmp_path, min(major, 10))
    if major == 11:
        text = path.read_text().replace("(lib_symbols", "(novelty 1)\n\t(lib_symbols", 1)
        text = text.replace("(version 20260306)", "(version 20270101)")
        path.write_text(text)
    old = path.read_text()
    body = await tools.ok(EDIT, schematic=str(path), reference="R1", value="22k")
    assert path.read_text() == old.replace('"10k"', '"22k"')
    codes = [w["code"] for w in body["warnings"]]
    assert ("newer_format_best_effort" in codes) is (major == 11)


async def test_scn_inv_sch_037(tools: Tools, tmp_path: Path) -> None:
    path = divider(tmp_path)
    body = await tools.ok(
        EDIT, schematic=str(path), reference="R2", attributes={"dnp": True, "in_bom": False}
    )
    assert body["units"][0]["attributes"] == {
        "exclude_from_sim": False,
        "in_bom": False,
        "on_board": True,
        "dnp": True,
    }
    items = [{"reference": "R1", "attributes": {"exclude_from_sim": True, "in_pos_files": False}}]
    await tools.ok(BATCH, schematic=str(path), items=items)
    attributes = (await get(tools, path, "R1"))["attributes"]
    assert (attributes["exclude_from_sim"], attributes["in_pos_files"]) == (True, False)
    old = divider(tmp_path / "nine", 9)
    error = await refused(
        tools, old, EDIT, reference="R1", value="5", attributes={"in_pos_files": False}
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_in_pos_files")


def with_alternates(path: Path) -> None:
    """Pin 5 of the IC gets two more functions."""
    text = path.read_text()
    start = text.index('(number "5"')
    end = text.index("\n\t\t\t\t)", start)
    more = '\n\t\t\t\t\t(alternate "UART_TX" output line)\n\t\t\t\t\t(alternate "GPIO5" input line)'
    path.write_text(text[:end] + more + text[end:])


async def test_scn_inv_sch_038(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    design.root.symbol("IC", "U1", (50.8, 50.8))
    path = design.write()
    with_alternates(path)
    body = await tools.ok(
        EDIT, schematic=str(path), reference="U1", pin_alternates={"5": "UART_TX"}
    )
    assert body["units"][0]["pin_alternates"] == {"5": "UART_TX"}
    pins = (await tools.ok("get_schematic_pin_locations", schematic=str(path), reference="U1"))[
        "pins"
    ]
    assert [(p["name"], p["electrical_type"]) for p in pins if p["number"] == "5"] == [
        ("UART_TX", "output")
    ]
    error = await refused(tools, path, EDIT, reference="U1", pin_alternates={"5": "SPI"})
    assert (error["kind"], error["alternates"]) == ("invalid_argument", ["GPIO5", "UART_TX"])
    error = await refused(tools, path, EDIT, reference="U1", pin_alternates={"55": "SPI"})
    assert (error["kind"], error["what"]) == ("not_found", "pin")
    body = await tools.ok(EDIT, schematic=str(path), reference="U1", pin_alternates={"5": None})
    assert (body["changed"], body["units"][0]["pin_alternates"]) == (True, {})


# Deleting


async def test_scn_sch_014(tools: Tools, tmp_path: Path) -> None:
    path = opamp(tmp_path)
    body = await tools.ok(DELETE, schematic=str(path), reference="U1", unit=2)
    assert (body["deleted"][0]["units"], len(body["removed_no_connects"])) == ([2], 1)
    error = await refused(tools, path, DELETE, reference="U1", unit=2)
    assert (error["kind"], error["placed_units"]) == ("not_found", [1])
    body = await tools.ok(DELETE, schematic=str(path), reference="U1")
    assert body["deleted"][0]["units"] == [1]
    assert (await refused(tools, path, DELETE, reference="U1"))["kind"] == "not_found"
    error = await refused(tools, path, DELETE, references=["U1"], unit=1)
    assert error["kind"] == "invalid_argument"


async def test_scn_sch_015(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    for i, name in enumerate(("R1", "R2", "R3")):
        design.root.symbol("R", name, (25.4 * (i + 1), 50.8))
    lone = design.root.label("A", (25.4, 46.99))
    design.root.label("B", (25.4, 54.61))
    design.root.wire((25.4, 54.61), (25.4, 63.5))
    path = design.write()
    body = await tools.ok(DELETE, schematic=str(path), reference="R1", delete_attached_labels=True)
    assert body["removed_labels"] == [
        {"uuid": lone, "net": "A", "type": "local", "x": 25.4, "y": 46.99}
    ]
    assert len(list(read(path).find_all("label"))) == 1
    error = await refused(tools, path, DELETE, references=["R2", "R9"])
    assert (error["kind"], error["not_found"]) == ("not_found", ["R9"])
    body = await tools.ok(DELETE, schematic=str(path), references=["R2", "R9"], atomic=False)
    assert ([d["reference"] for d in body["deleted"]], body["not_found"]) == (["R2"], ["R9"])


async def test_scn_sch_048(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path)
    sheet = design.root
    sheet.symbol("R", "R9", (101.6, 50.8))
    sheet.no_connect((101.6, 46.99))
    sheet.wire((25.4, 50.8), (50.8, 50.8))
    sheet.wire((50.8, 50.8), (76.2, 50.8))
    branch = sheet.wire((50.8, 50.8), (50.8, 63.5))
    sheet.junction((50.8, 50.8))
    child = design.sheet("child.kicad_sch")
    box = sheet.box("A", child, (150, 100))
    path = design.write()
    text = (await tools.ok("add_schematic_text", schematic=str(path), text="T", x=0, y=0))["uuid"]
    error = await refused(tools, path, ITEMS, references=["R9"], uuids=[branch, text, "nope"])
    assert (error["kind"], error["not_found"]) == ("not_found", ["nope"])
    pin = next(next(read(path).find_all("symbol")).find_all("pin")).value_of("uuid")
    for uuid in (box, pin):
        error = await refused(tools, path, ITEMS, uuids=[uuid])
        assert (error["kind"], error["reason"]) == ("invalid_argument", "not_deletable")
    body = await tools.ok(
        ITEMS, schematic=str(path), references=["R9"], uuids=[branch, text, "nope"], atomic=False
    )
    assert {d["type"] for d in body["deleted_items"]} == {"wire", "text"}
    assert (body["deleted_count"], body["not_found"]) == (3, ["nope"])
    assert body["junctions_removed"] == [{"x": 50.8, "y": 50.8}]
    assert len(body["removed_no_connects"]) == 1
    heads = [n.head for n in read(path).nodes()]
    assert not {"symbol", "text", "junction", "no_connect"} & set(heads)


@pytest.mark.kicad
async def test_kicad_sees_the_edits(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """Scenarios 16, 18, 37 and 38, and deleting."""
    path = divider(tmp_path, kicad_tools.major)
    before = nets(await netlist(kicad_tools, path))
    text = 'say "hi" \\ there'
    item = {
        "reference": "R2",
        "new_reference": "R20",
        "fields": {"Comment": text},
        "attributes": {"dnp": True, "in_bom": False},
    }
    await kicad_tools.ok(BATCH, schematic=str(path), items=[item])
    found = await netlist(kicad_tools, path)
    part = next(c for c in found.components if c.reference == "R20")
    assert part.fields["Comment"] == text
    bom = await exported(kicad_tools, path, "bom")
    assert '"R1"' in bom
    assert "R20" not in bom
    simulate = {"reference": "R1", "attributes": {"exclude_from_sim": True}}
    await kicad_tools.ok(BATCH, schematic=str(path), items=[simulate])
    spice = await exported(kicad_tools, path, "netlist", "--format", "spice")
    assert "R20 " in spice
    assert "R1 " not in spice
    renamed = {frozenset(("R20" if r == "R2" else r, p) for r, p in net) for net in before}
    assert nets(found) == renamed
    await kicad_tools.ok(DELETE, schematic=str(path), reference="R20")
    assert {r for net in nets(await netlist(kicad_tools, path)) for r, _ in net} == {"R1"}
    chip = opamp(tmp_path / "chip", kicad_tools.major)
    await kicad_tools.ok(EDIT, schematic=str(chip), reference="U1", new_reference="U10")
    found = await netlist(kicad_tools, chip)
    assert [c.reference for c in found.components] == ["U10"]
    assert {p for net in nets(found) for _, p in net} >= {"1", "2", "3", "5", "6", "7"}
