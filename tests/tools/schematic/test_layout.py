# SPDX-License-Identifier: Apache-2.0
"""The sch_layout tools that need no KiCad."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.embedding import find_property
from open_kicad_mcp.kicad.schematic.symbols import read_symbols
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.helpers import Tools

from .builder import Design, Sheet

Json = dict[str, Any]


def loose(folder: Path) -> Design:
    return Design(folder, name="sheet", project=False)


def resistor(
    sheet: Sheet, reference: str, at: tuple[float, float], *, rotation: int = 0, value: str = "1k"
) -> str:
    """A resistor with its texts beside the body, as KiCad's library has them."""
    x, y = at
    key = sheet.symbol("RES", reference, at, rotation, value=value)
    if rotation in (0, 180):
        sheet.field("Reference", (x + 2.54, y - 1.27), 0, "left" if rotation == 0 else "right")
        sheet.field("Value", (x + 2.54, y + 1.27), 0, "left" if rotation == 0 else "right")
    else:
        sheet.field("Reference", (x, y - 5.08), 90)
        sheet.field("Value", (x, y - 2.54), 90)
    return key


def read(path: str) -> Node:
    return parse(Path(path).read_bytes()).root


def field(path: str, reference: str, name: str) -> Node:
    symbol = next(s for s in read_symbols(read(path)) if s.stored_reference == reference)
    found = find_property(symbol.node, name)
    assert found is not None
    return found


def at(node: Node) -> tuple[float, ...]:
    place = node.find("at")
    assert place is not None
    return tuple(float(a.value) for a in place.atoms())


def kinds(body: Json) -> list[str]:
    return [p["kind"] for p in body["problems"]]


# check_schematic_overlaps


async def test_scn_sc_sch_518_overlaps(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    for name, x in (("R1", 50), ("R2", 50), ("R3", 80), ("R4", 80)):
        resistor(root, name, (x, 50 if name != "R4" else 57.62))
    root.power("EARTH", (100, 50))
    root.power("EARTH", (100, 50))
    root.label("A", (20, 20))
    root.label("B", (20, 20))
    one, two = root.wire((20, 100), (40, 100)), root.wire((34.92, 100), (60, 100))
    root.wire((60, 100), (80, 100))
    path = str(design.write())

    body = await tools.ok("check_schematic_overlaps", schematic=path)
    assert body["counts"] == {"component_overlap": 2, "label_overlap": 1, "wire_overlap": 1}
    assert body["overlap_count"] == 4
    assert body["bounds_unresolved"] == []
    stacked, power, label, wire = body["overlaps"]
    assert (stacked["a"], stacked["b"], stacked["power"]) == ("R1", "R2", False)
    assert stacked["detection"] == "symbol_geometry"
    assert (stacked["overlap_x_mm"], stacked["overlap_y_mm"]) == (2.032, 7.62)
    assert stacked["bounds_a"] == {"x_min": 48.984, "y_min": 46.19, "x_max": 51.016, "y_max": 53.81}
    assert power["power"] is True
    assert (label["a"]["text"], label["b"]["text"], label["same_net"]) == ("A", "B", False)
    assert (wire["wire_a"], wire["wire_b"], wire["overlap_length"]) == (one, two, 5.08)
    assert (wire["from"], wire["to"]) == ({"x": 34.92, "y": 100}, {"x": 40, "y": 100})

    body = await tools.ok("check_schematic_overlaps", schematic=path, kinds=["wire"])
    assert body["counts"] == {"wire_overlap": 1}


async def test_overlaps_without_definitions_use_the_origins(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    root.symbol("R", "R1", (50, 50))
    root.symbol("R", "R2", (50.2, 50))
    root.symbol("R", "R3", (51, 50))
    root.missing_definitions.add("R")
    path = str(design.write())
    body = await tools.ok("check_schematic_overlaps", schematic=path)
    assert body["bounds_unresolved"] == ["R1", "R2", "R3"]
    assert body["bounds_resolved"] == 0
    [found] = body["overlaps"]
    assert (found["detection"], found["distance"]) == ("origin_fallback", 0.2)
    assert (await tools.fail("check_schematic_overlaps", schematic=path, tolerance=-1))[
        "kind"
    ] == "invalid_argument"


# find_wires_crossing_symbols


async def test_scn_sc_sch_519_wires_through_bodies(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50, 50))
    across = root.wire((40, 50), (60, 50))
    root.wire((50, 46.19), (50, 30))  # from pin 1 upwards
    passing = root.wire((40, 53.81), (60, 53.81))  # through pin 2
    path = str(design.write())

    body = await tools.ok("find_wires_crossing_symbols", schematic=path)
    assert [c["wire"]["uuid"] for c in body["crossings"]] == [across]
    assert body["crossings"][0]["reference"] == "R1"
    [pin] = body["pins_on_wire_interior"]
    assert (pin["reference"], pin["pin"], pin["wire_uuid"]) == ("R1", "2", passing)

    root.junction((50, 53.81))
    design.write()
    body = await tools.ok("find_wires_crossing_symbols", schematic=path)
    assert body["pins_on_wire_interior_count"] == 0
    assert body["crossing_count"] == 1
    error = await tools.fail("find_wires_crossing_symbols", schematic=path, references=["R9"])
    assert error["kind"] == "not_found"


async def test_a_wire_back_through_the_body_is_a_crossing(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50, 50))
    back = root.wire((50, 46.19), (50, 70))  # from pin 1 through the body and out below
    short = root.wire((50, 46.19), (50, 53.81))  # both pins
    root.wire((50, 46.19), (60, 46.19))  # sideways from the pin
    body = await tools.ok("find_wires_crossing_symbols", schematic=str(design.write()))
    assert {c["wire"]["uuid"] for c in body["crossings"]} == {back, short}


# check_schematic_legibility


async def test_scn_sc_sch_520_legibility(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50, 50))
    root.field("Value", (52.54, 48.73), 0)
    resistor(root, "R2", (250, 180))
    resistor(root, "R3", (100, 50))
    root.field("Reference", (110, 50), 180)
    body = await tools.ok("check_schematic_legibility", schematic=str(design.write()))
    assert body["page"] == {"paper": "A4", "width": 297, "height": 210}
    assert body["counts"]["text_over_text"] == 1
    first = body["problems"][0]
    assert first["kind"] == "text_over_text"
    assert {(i["reference"], i["field"]) for i in first["items"]} == {
        ("R1", "Reference"),
        ("R1", "Value"),
    }
    box = first["box"]
    assert box["x0"] <= 53 <= box["x1"]
    assert box["y0"] <= 48.73 <= box["y1"]
    title = [p for p in body["problems"] if p["kind"] == "on_title_block"]
    assert {i["reference"] for p in title for i in p["items"]} == {"R2"}
    [turned] = [p for p in body["problems"] if p["kind"] == "upside_down"]
    assert turned["items"][0]["reference"] == "R3"


async def test_a_tidy_sheet_has_no_problems(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    for i in range(3):
        resistor(root, f"R{i + 1}", (50 + 12.7 * i, 50))
    root.wire((50, 46.19), (50, 40.64))
    root.label("SDA", (50, 40.64), 90, "left bottom")
    root.wire((62.7, 46.19), (62.7, 38.1), (90, 38.1))
    root.label("SCL", (80, 38.1), 0, "left bottom")
    root.power("EARTH", (50, 53.81))
    root.field("Reference", (50, 60), hide=True)
    root.field("Value", (50, 58.5))
    path = str(design.write())
    body = await tools.ok("check_schematic_legibility", schematic=path)
    assert body["total"] == 0, body["problems"]
    assert set(body["counts"].values()) == {0}


async def test_each_kind_of_legibility_problem(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50, 50))
    root.field("Reference", (50, 50))  # on its own body
    resistor(root, "R2", (80, 50))
    root.label("OVER", (79, 50), 0, "left")  # on another body
    resistor(root, "R3", (110, 50))
    resistor(root, "R4", (110.5, 51))
    root.wire((130, 50), (150, 50))
    root.label("ON", (135, 50), 0, "left")  # centred on the wire
    root.wire((5, 100), (20, 100))
    path = str(design.write())
    for kind, count in (
        ("field_over_own_body", 1),
        ("text_over_body", 1),
        ("body_over_body", 1),
        ("text_over_wire", 1),
        ("outside_frame", 1),
        ("on_title_block", 0),
    ):
        body = await tools.ok("check_schematic_legibility", schematic=path, kinds=[kind])
        assert body["counts"] == {kind: count}, (kind, body["problems"])
    body = await tools.ok("check_schematic_legibility", schematic=path, max_problems=1)
    assert body["truncated"]
    assert len(body["problems"]) == 1 < body["total"]


# get_schematic_layout


async def test_scn_sc_sch_521_layout_and_region(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root = design.root
    resistor(root, "R1", (100, 100))
    resistor(root, "R2", (200, 100), rotation=90)
    wire = root.wire((95, 90), (120, 90))
    root.label("A", (120, 90))
    root.label("B", (150, 90))
    box = root.box("Child", design.sheet("child.kicad_sch"), (30, 30), [("IN", (30, 35))])
    path = str(design.write())

    body = await tools.ok("get_schematic_layout", schematic=path, include_wires=False)
    assert body["component_count"] == 2
    assert body["wires"] == []
    first = body["components"][0]
    assert first["bounds"] == {"x_min": 98.984, "y_min": 96.19, "x_max": 101.016, "y_max": 103.81}
    assert (first["reference"], first["rotation"], first["pins"]) == ("R1", 0, None)
    assert body["bounding_box"]["x_max"] == 203.81
    assert body["bounding_box"]["height"] == 7.62
    assert [x["net"] for x in body["labels"]] == ["A", "B"]
    [sheet] = body["sheets"]
    assert (sheet["uuid"], sheet["name"], sheet["width"]) == (box, "Child", 20.32)
    assert sheet["pins"][0]["name"] == "IN"

    region = {"x1": 90, "y1": 85, "x2": 110, "y2": 110}
    body = await tools.ok("get_schematic_layout", schematic=path, region=region, include_pins=True)
    assert [c["reference"] for c in body["components"]] == ["R1"]
    assert {(p["pin"], p["x"], p["y"]) for p in body["components"][0]["pins"]} == {
        ("1", 100, 96.19),
        ("2", 100, 103.81),
    }
    assert [w["uuid"] for w in body["wires"]] == [wire]
    assert body["labels"] == []
    assert body["sheets"] == []
    assert body["region"] == region
    flat = {"x1": 1, "y1": 1, "x2": 1, "y2": 5}
    error = await tools.fail("get_schematic_layout", schematic=path, region=flat)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "region_empty")


# lint_schematic_offgrid


def off_grid_sheet(folder: Path) -> tuple[Design, Sheet]:
    design = loose(folder)
    root = design.root
    root.symbol("RES", "R1", (50.8 + 0.2, 50.8), value="1k")
    root.field("Reference", (53.54, 49.53), 0, "left")
    root.field("Value", (53.54, 52.07), 0, "left")
    root.wire((51, 46.99), (51, 38.1))
    root.wire((51, 54.61), (51, 63.5))
    return design, root


async def test_scn_sc_sch_522_off_grid_report_and_fix(tools: Tools, tmp_path: Path) -> None:
    design, root = off_grid_sheet(tmp_path / "d")
    far = root.wire((101.6, 50.8), (110.49 + 0.6, 50.8))
    path = str(design.write())
    before = Path(path).read_bytes()

    body = await tools.ok("lint_schematic_offgrid", schematic=path)
    assert body["offender_count"] == 6
    assert not body["changed"]
    assert body["counts"]["symbol_origin"] == 1
    assert body["counts"]["wire_endpoint"] == 5
    [symbol] = [o for o in body["offenders"] if o["kind"] == "symbol_origin"]
    assert (symbol["reference"], symbol["x"], symbol["snapped_x"]) == ("R1", 51, 50.8)
    assert symbol["offset_mm"] == 0.2
    [human] = [o for o in body["offenders"] if o["needs_human"]]
    assert (human["uuid"], body["needs_human"]) == (far, 1)
    assert Path(path).read_bytes() == before

    body = await tools.ok(
        "lint_schematic_offgrid", schematic=path, fix=True, expected_revision=body["revision"]
    )
    assert (body["fixed"], body["needs_human"], body["changed"]) == (5, 1, True)
    assert at(field(path, "R1", "Reference")) == (53.34, 49.53, 0)
    graph = SheetGraph(read(path))
    assert all(len(g.pins) == 1 for g in graph.groups if len(g.wires) == 1 and g.pins)
    assert sum(1 for g in graph.groups if g.wires and g.pins) == 2
    # Only the numbers that were off are different.
    old, new = before.decode().splitlines(), Path(path).read_text().splitlines()
    changed = [(a, b) for a, b in zip(old, new, strict=True) if a != b]
    assert len(changed) == 5
    assert all("51" in a or "53.54" in a for a, _ in changed)

    body = await tools.ok("lint_schematic_offgrid", schematic=path, fix=True)
    assert (body["fixed"], body["changed"], body["offender_count"]) == (0, False, 1)


async def test_scn_sc_sch_523_off_grid_guard(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.wire((50.8 - 0.3, 50.8), (40.64, 50.8))
    design.root.wire((50.8 + 0.4, 50.8), (60.96, 50.8))
    path = str(design.write())
    before = Path(path).read_bytes()
    for wrong in ({"grid": 0}, {"grid": 1.27, "max_auto_offset": 0.7}):
        error = await tools.fail("lint_schematic_offgrid", schematic=path, **wrong)
        assert error["kind"] == "invalid_argument"
    error = await tools.fail("lint_schematic_offgrid", schematic=path, fix=True)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "connectivity_changed")
    assert error["reasons"][0]["at"] == {"x": 50.8, "y": 50.8}
    assert Path(path).read_bytes() == before
    # The default limit fits a finer grid.
    body = await tools.ok("lint_schematic_offgrid", schematic=path, grid=0.1)
    assert body["offender_count"] == 2
    assert body["needs_human"] == 0
    body = await tools.ok("lint_schematic_offgrid", schematic=path, grid=2.54)
    assert [w["code"] for w in body["warnings"]] == ["coarse_grid"]


async def test_off_grid_sheet_boxes_keep_their_pins(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    child = design.sheet("child.kicad_sch")
    design.root.box("C", child, (50.8 + 0.1, 50.8), [("IN", (50.8 + 0.1, 55.88))])
    design.root.wire((50.9, 55.88), (40.64, 55.88))
    path = str(design.write())
    body = await tools.ok("lint_schematic_offgrid", schematic=path, fix=True)
    assert body["counts"]["sheet"] == 2
    assert body["counts"]["sheet_pin"] == 1
    box = next(read(path).find_all("sheet"))
    assert at(box) == (50.8, 50.8)
    size = box.find("size")
    assert size is not None
    assert [a.value for a in size.atoms()] == ["20.32", "20.32"]
    assert at(next(box.find_all("pin")))[:2] == (50.8, 55.88)


# lint_schematic_cosmetic


async def test_scn_sc_sch_524_cosmetic(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50.8, 50.8), rotation=90)
    root.symbol("IC", "U1", (101.6, 50.8))
    pin = 46.99
    key = root.label("SIG", (pin, 50.8), 0, "left bottom")
    root.label("LOOSE", (20.32, 20.32), 0, "left bottom")
    path = str(design.write())
    before = Path(path).read_bytes()

    body = await tools.ok("lint_schematic_cosmetic", schematic=path, dry_run=True)
    assert body["counts"] == {"hide_pin_names": 1, "orient_labels": 1}
    assert not body["changed"]
    assert Path(path).read_bytes() == before
    assert body["changes"] == [
        {"pass": "hide_pin_names", "target": "lib:RES", "from": "shown", "to": "hidden"},
        {"pass": "orient_labels", "target": key, "from": "0 left bottom", "to": "180 right bottom"},
    ]
    assert body["skipped_labels"] == 1

    assert (await tools.ok("lint_schematic_cosmetic", schematic=path))["changed"]
    root_node = read(path)
    label = next(n for n in root_node.find_all("label") if n.value_of("uuid") == key)
    assert at(label) == (pin, 50.8, 180)
    library = root_node.find("lib_symbols")
    assert library is not None
    hidden = {s.get(0): s.find("pin_names") is not None for s in library.find_all("symbol")}
    assert hidden == {"lib:RES": True, "lib:IC": False}
    assert not (await tools.ok("lint_schematic_cosmetic", schematic=path))["changed"]


async def test_cosmetic_passes_can_be_limited(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    resistor(root, "R1", (50.8, 50.8))
    root.symbol("R", "R2", (76.2, 50.8))
    one = root.label("A", (50.8, 46.99), 0, "left bottom")
    two = root.label("B", (76.2, 46.99), 0, "left bottom")
    path = str(design.write())
    body = await tools.ok("lint_schematic_cosmetic", schematic=path, references=["R2"])
    assert [c["target"] for c in body["changes"]] == ["lib:R", two]
    body = await tools.ok("lint_schematic_cosmetic", schematic=path, passes=["orient_labels"])
    assert [(c["target"], c["to"]) for c in body["changes"]] == [(one, "90 left bottom")]
    error = await tools.fail("lint_schematic_cosmetic", schematic=path, references=["R7"])
    assert error["kind"] == "not_found"


# suggest_schematic_declutter


async def test_scn_sc_sch_525_declutter(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    one = root.label("LONG_NAME_A", (50.8, 50.8), 0, "left bottom")
    two = root.label("LONG_NAME_B", (55.88, 50.8), 0, "left bottom")
    far = root.label("LONG_NAME_A", (50.8, 101.6), 0, "left bottom")
    path = str(design.write())
    before = Path(path).read_bytes()

    plan = await tools.ok("suggest_schematic_declutter", schematic=path)
    assert plan["dry_run"]
    assert not plan["applied"]
    assert Path(path).read_bytes() == before
    assert plan["score"]["overlaps_before"] == 1
    assert plan["score"]["overlaps_after"] == 0
    [proposal] = plan["proposals"]
    assert proposal["label_uuid"] in (one, two)
    assert (proposal["from_angle"], proposal["to_angle"]) == (0, 180)
    assert proposal["to_justify"] == "right bottom"

    error = await tools.fail("suggest_schematic_declutter", schematic=path, dry_run=False)
    assert error["reason"] == "plan_revision_required"
    error = await tools.fail(
        "suggest_schematic_declutter",
        schematic=path,
        dry_run=False,
        margin=0.5,
        expected_plan_revision=plan["plan_revision"],
    )
    assert error["kind"] == "stale_target"
    body = await tools.ok(
        "suggest_schematic_declutter",
        schematic=path,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert body["applied"]
    assert body["changed"]
    places = {n.value_of("uuid"): at(n) for n in read(path).find_all("label")}
    assert places[far] == (50.8, 101.6, 0)
    assert places[proposal["label_uuid"]] == (*proposal["at"], 180)
    body = await tools.ok("suggest_schematic_declutter", schematic=path)
    assert body["proposals"] == []


# autoplace_schematic_fields


async def test_scn_sc_sch_526_autoplace(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    for i in range(5):
        root.symbol("RES", f"R{i + 1}", (50.8 + 5.08 * i, 50.8), value=f"{i}k")
        if i == 2:
            root.field("Value", (50.8 + 5.08 * i, 50.8), hide=True)
    path = str(design.write())
    body = await tools.ok("check_schematic_legibility", schematic=path)
    assert body["total"] > 0
    body = await tools.ok("autoplace_schematic_fields", schematic=path)
    assert body["moved_count"] == 9
    assert body["unchanged"] == [{"reference": "R3", "unit": 1, "field": "Value"}]
    check = await tools.ok("check_schematic_legibility", schematic=path)
    assert check["total"] == 0, check["problems"]
    assert body["failed"] == [], check["problems"]
    again = await tools.ok("autoplace_schematic_fields", schematic=path)
    assert not again["changed"]


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
@pytest.mark.parametrize("mirror", [None, "x", "y"])
async def test_autoplaced_fields_read_from_left_to_right(
    tools: Tools, tmp_path: Path, rotation: int, mirror: str | None
) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    root.symbol("RES", "R1", (50.8, 50.8), rotation, mirror)
    root.symbol("ASYM", "U1", (101.6, 50.8), rotation, mirror)
    path = str(design.write())
    body = await tools.ok("autoplace_schematic_fields", schematic=path)
    assert body["failed"] == []
    assert body["moved_count"] == 4
    assert {m["to"]["angle"] for m in body["moved"]} == {90 if rotation in (90, 270) else 0}
    body = await tools.ok("check_schematic_legibility", schematic=path)
    assert body["total"] == 0, body["problems"]


async def test_autoplace_avoids_wires_and_reports_bad_names(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    root.symbol("RES", "R1", (50.8, 50.8))
    root.wire((54.61, 40.64), (54.61, 60.96))  # through the texts on the right
    path = str(design.write())
    body = await tools.ok(
        "autoplace_schematic_fields",
        schematic=path,
        references=["R1", "R9"],
        fields=["Reference", "Nope"],
        dry_run=True,
    )
    assert body["not_found"] == ["R9"]
    assert body["no_property"][0]["field"] == "Nope"
    assert body["moved"][0]["to"]["x"] < 50.8
    assert not body["changed"]


async def test_scn_sc_sch_527_library_positions(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    root.symbol("RES", "R2", (50.8, 50.8), 90)
    root.field("Value", (150, 150))
    path = str(design.write())
    text = Path(path).read_text()
    # The library of these tests has every field at its origin. Give Value a place of its own.
    spot = text.index('"Value"')
    text = text[:spot] + text[spot:].replace("(at 0 0 0)", "(at 2.54 1.27 90)", 1)
    Path(path).write_text(text)
    body = await tools.ok("autoplace_schematic_fields", schematic=path, mode="library")
    assert body["unchanged"] == [{"reference": "R2", "unit": 1, "field": "Reference"}]
    [moved] = body["moved"]
    assert moved["from"] == {"x": 150, "y": 150, "angle": 0}
    # (2.54, 1.27) with +Y up, turned a quarter to the left.
    assert moved["to"] == {"x": 49.53, "y": 48.26, "angle": 90}


# set_schematic_field_position


async def test_scn_sc_sch_528_field_positions(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    resistor(design.root, "R1", (50.8, 50.8), rotation=90)
    path = str(design.write())
    item = {"reference": "R1", "field": "Reference", "x": 60, "y": 40, "angle": 0}
    body = await tools.ok("set_schematic_field_position", schematic=path, items=item)
    [done] = body["applied"]
    assert (done["stored_angle"], done["drawn_angle"], done["x"], done["y"]) == (90, 0, 60, 40)
    assert at(field(path, "R1", "Reference")) == (60, 40, 90)
    assert body["outcome"]["status"] == "complete"

    error = await tools.fail(
        "set_schematic_field_position", schematic=path, items=[{**item, "angle": 45}]
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "bad_angle")
    body = await tools.ok(
        "set_schematic_field_position",
        schematic=path,
        items=[
            {**item, "x": 70, "justify": "left top", "visible": False},
            {**item, "reference": "R9"},
        ],
    )
    assert body["outcome"]["status"] == "partial"
    assert [f["kind"] for f in body["outcome"]["failed_items"]] == ["not_found"]
    [done] = body["applied"]
    assert done["effective_justify"] == {"horizontal": "left", "vertical": "top"}
    assert done["stored_justify"] == "right bottom"
    assert not done["visible"]


async def test_fields_of_a_unit_need_the_unit(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    for unit in (1, 2):
        design.root.symbol("OPAMP2", "U1", (50.8, 50.8 * unit), unit=unit)
    path = str(design.write())
    item = {"reference": "U1", "field": "Value", "x": 60, "y": 40}
    error = await tools.fail("set_schematic_field_position", schematic=path, items=[item])
    assert error["kind"] == "ambiguous_target"
    body = await tools.ok(
        "set_schematic_field_position", schematic=path, items=[{**item, "unit": 2}]
    )
    assert body["applied"][0]["unit"] == 2


# Baselines without KiCad


async def test_no_baseline_is_not_an_error(tools: Tools, tmp_path: Path) -> None:
    path = str(loose(tmp_path / "d").write())
    body = await tools.ok("compare_visual_baseline", schematic=path)
    assert (body["status"], body["name"]) == ("no_baseline", "sheet")
    error = await tools.fail("set_visual_baseline", schematic=path)
    assert (error["kind"], error["reason"]) == ("external_tool_failed", "kicad_cli_not_found")
    assert not (tmp_path / "d/.okm").exists()
