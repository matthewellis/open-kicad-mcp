# SPDX-License-Identifier: Apache-2.0
"""The sch_analysis tools without KiCad: sheet questions, file traces and repairs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .builder import Design

Json = dict[str, Any]


def codes(body: Json) -> set[str]:
    return {w["code"] for w in body["warnings"]}


def pins(items: list[Json]) -> set[str]:
    return {f"{i['reference']}.{i['pin']}" for i in items}


def loose(folder: Path) -> Design:
    """A single sheet without a project."""
    return Design(folder, name="sheet", project=False)


# Lists


async def test_scn_sc_sch_501_list_wires(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    first = design.root.wire((10.16, 10.16), (20.32, 10.16))
    second = design.root.wire((15.24, 0), (15.24, 25.4))
    design.root.wire((50.8, 50.8), (76.2, 50.8))
    bus = design.root.bus((101.6, 50.8), (101.6, 76.2))
    path = str(design.write())

    body = await tools.ok("list_schematic_wires", schematic=path)
    assert body["count"] == len(body["wires"]) == 3
    assert body["wires"][0] == {
        "uuid": first,
        "kind": "wire",
        "x1": 10.16,
        "y1": 10.16,
        "x2": 20.32,
        "y2": 10.16,
        "points": None,
    }
    body = await tools.ok("list_schematic_wires", schematic=path, include_buses=True)
    assert [w["uuid"] for w in body["wires"] if w["kind"] == "bus"] == [bus]
    assert body["count"] == 4
    # The second wire has no end in the region but crosses it. Corners may be in any order.
    region = {"x1": 21, "y1": 11, "x2": 10, "y2": 9}
    body = await tools.ok("list_schematic_wires", schematic=path, region=region)
    assert {w["uuid"] for w in body["wires"]} == {first, second}


async def test_region_and_diagonal_wires(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.wire((0, 0), (20, 20))
    path = str(design.write())
    for region, count in (((12, 1, 19, 8), 0), ((9, 1, 19, 10), 1), ((20, 20, 30, 30), 1)):
        box = dict(zip(("x1", "y1", "x2", "y2"), region, strict=True))
        body = await tools.ok("list_schematic_wires", schematic=path, region=box)
        assert body["count"] == count, region


async def test_scn_sc_sch_502_nets_and_labels(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root = design.root
    for i, text in enumerate(("SDA", "SCL")):
        root.label(text, (50.8, 50.8 + 5.08 * i))
    root.glabel("INT", (50.8, 66.04))
    root.hlabel("EN", (50.8, 71.12))
    root.power("+3V3", (76.2, 50.8), 90)
    root.power("GND", (76.2, 55.88))
    root.power("PWR_FLAG", (76.2, 60.96))
    path = str(design.write())

    body = await tools.ok("list_schematic_nets", schematic=path)
    assert [(n["name"], n["sources"]) for n in body["nets"]] == [
        ("+3V3", ["power_symbol"]),
        ("EN", ["hierarchical_label"]),
        ("GND", ["power_symbol"]),
        ("INT", ["global_label"]),
        ("SCL", ["local_label"]),
        ("SDA", ["local_label"]),
    ]
    assert body["revision"].startswith("r1:")
    body = await tools.ok("list_schematic_labels", schematic=path)
    assert body["count"] == 6
    assert {(x["net"], x["shape"]) for x in body["labels"] if x["shape"]} == {
        ("INT", "input"),
        ("EN", "input"),
    }
    body = await tools.ok("list_schematic_labels", schematic=path, types=["power"])
    assert [(x["net"], x["x"], x["y"], x["rotation"]) for x in body["labels"]] == [
        ("+3V3", 76.2, 50.8, 90),
        ("GND", 76.2, 55.88, 0),
    ]
    assert body["labels"][0]["reference"] == "#PWR001"
    body = await tools.ok("list_schematic_labels", schematic=path, types=["power_flag"])
    assert [(x["net"], x["type"]) for x in body["labels"]] == [("PWR_FLAG", "power_flag")]
    root.label("SDA", (101.6, 50.8))
    design.write()
    args = {"net": "SDA", "group_by_net": True}
    body = await tools.ok("list_schematic_labels", schematic=path, **args)
    assert body["groups"] == [
        {"net": "SDA", "type": "local", "at": [[50.8, 50.8, 0], [101.6, 50.8, 0]]}
    ]


# Nets by file trace


def two_sheets(folder: Path, major: int = 10) -> Design:
    """SC-SCH-504: VCC on both sheets, and a label EN that means another net on each."""
    design = Design(folder, major=major)
    root, sensor = design.root, design.sheet("sensor.kicad_sch")
    root.symbol("OPAMP2", "U1", (50.8, 50.8), unit=3)  # pin 8 at (48.26, 43.18)
    root.symbol("R", "R1", (63.5, 46.99))  # pin 1 at (63.5, 43.18), pin 2 at (63.5, 50.8)
    root.wire((48.26, 43.18), (63.5, 43.18))
    root.power("VCC", (48.26, 43.18))
    root.wire((63.5, 50.8), (76.2, 50.8))
    root.symbol("R", "C1", (76.2, 54.61))
    root.label("EN", (76.2, 58.42))
    root.box("Sensor", sensor, (101.6, 50.8))
    sensor.symbol("IC", "U2", (50.8, 50.8))  # pin 4 at (43.18, 58.42)
    sensor.power("VCC", (43.18, 58.42))
    sensor.label("EN", (43.18, 50.8))
    design.write()
    return design


async def check_504(tools: Tools, design: Design, source: str) -> None:
    root, sensor = str(design.root.path), str(design.sheet("sensor.kicad_sch").path)
    top, below = design.paths()["p.kicad_sch"][0], design.paths()["sensor.kicad_sch"][0]
    args = {"connectivity_source": source}
    body = await tools.ok("get_net_connections", schematic=sensor, net="VCC", **args)
    assert body["net"] == "VCC"
    assert body["net_names"] == ["VCC"]
    assert {(p["reference"], p["pin"], p["sheet_instance_path"]) for p in body["pins"]} == {
        ("U1", "8", top),
        ("R1", "1", top),
        ("U2", "4", below),
    }
    assert {(x["type"], x["sheet_file"]) for x in body["labels"]} == {
        ("power", root),
        ("power", sensor),
    }
    r1 = next(p for p in body["pins"] if p["reference"] == "R1")
    assert (r1["x"], r1["y"], r1["sheet_file"]) == (63.5, 43.18, root)
    assert set(body["revisions"]) == {root, sensor}
    body = await tools.ok("get_net_connections", schematic=sensor, net="VCC", scope="file", **args)
    assert pins(body["pins"]) == {"U2.4"}
    assert body["label_count"] == 1
    body = await tools.ok("get_net_components", schematic=root, net="VCC", **args)
    assert {c["reference"]: [p["pin"] for p in c["pins"]] for c in body["components"]} == {
        "R1": ["1"],
        "U1": ["8"],
        "U2": ["4"],
    }
    assert next(c for c in body["components"] if c["reference"] == "U2")["lib_id"] == "lib:IC"
    error = await tools.fail("get_net_connections", schematic=root, net="EN", **args)
    assert error["kind"] == "ambiguous_target"
    assert error["candidates"] == ["/EN", "/Sensor/EN"]
    body = await tools.ok("get_net_connections", schematic=root, net="/Sensor/EN", **args)
    assert pins(body["pins"]) == {"U2.1"}
    error = await tools.fail("get_net_components", schematic=root, net="VCCC", **args)
    assert (error["kind"], error["what"]) == ("not_found", "net")
    assert error["candidates"][0] == "VCC"
    body = await tools.ok("get_pin_connections", schematic=root, reference="R1", pin="2", **args)
    assert not body["net_named"]
    assert body["net"].startswith("Net-(")
    assert pins(body["connected"]) == {"C1.1"}


async def test_scn_sc_sch_505_file_trace_fallback(tools: Tools, tmp_path: Path) -> None:
    design = two_sheets(tmp_path / "p")
    await check_504(tools, design, "file_trace")
    args = {"schematic": str(design.root.path), "net": "VCC"}
    body = await tools.ok("get_net_connections", **args)
    assert body["connectivity_source"] == "file_trace"
    assert pins(body["pins"]) == {"U1.8", "R1.1", "U2.4"}
    assert codes(body) == {"netlist_unavailable"}
    error = await tools.fail("get_net_connections", **args, connectivity_source="netlist")
    assert error["kind"] == "external_tool_failed"


async def test_used_twice(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    child = design.sheet("c.kicad_sch")
    child.symbol("R", ("R1", "R2"), (50.8, 50.8))
    child.symbol("R", ("R?", "R?"), (76.2, 50.8))
    child.glabel("G", (50.8, 46.99))
    for i in (0, 1):
        design.root.box(f"S{i}", child, (25.4, 25.4 + 50.8 * i), page=str(i + 2))
    design.write()
    path, uses = str(child.path), design.paths()["c.kicad_sch"]
    args = {"schematic": path, "connectivity_source": "file_trace"}
    body = await tools.ok("get_net_connections", net="G", **args)
    assert pins(body["pins"]) == {"R1.1", "R2.1"}
    assert body["label_count"] == 1
    for i, reference in enumerate(("R1", "R2")):
        body = await tools.ok("get_component_nets", reference=reference, **args)
        assert [p["net"] for p in body["pins"]] == ["G", None], i
    ask = {**args, "pin": "1", "sheet_instance_path": uses[1]}
    assert (await tools.ok("get_pin_connections", **ask, reference="R2"))["net"] == "G"
    assert (await tools.fail("get_pin_connections", **ask, reference="R1"))["kind"] == "not_found"
    error = await tools.fail("get_component_nets", reference="R?", **args)
    assert (error["kind"], error["candidates"]) == ("ambiguous_target", uses)
    ask["sheet_instance_path"] = "/nowhere"
    error = await tools.fail("get_pin_connections", **ask, reference="R2")
    assert error["what"] == "sheet_instance_path"
    body = await tools.ok("list_schematic_labels", schematic=path)
    assert codes(body) == {"sheet_used_several_times"}
    assert "references_not_unique" in codes(await tools.ok("get_netlist_summary", **args))


async def test_repeated_reference_is_refused(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.symbol("R", "R1", (76.2, 50.8))
    path = str(design.write())
    error = await tools.fail("get_component_nets", schematic=path, reference="R1")
    assert (error["kind"], error["reason"]) == ("ambiguous_target", "reference_not_unique")


async def test_broken_and_unusual_files(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (50.8, 50.8))
    design.root.missing_definitions.add("R")
    gone = design.sheet("gone.kicad_sch")
    design.root.box("Gone", gone, (101.6, 50.8), file="missing.kicad_sch")
    path = str(design.write())
    body = await tools.ok("get_netlist_summary", schematic=path)
    assert {"incomplete_design", "symbol_definition_missing"} <= codes(body)
    error = await tools.fail("get_pin_connections", schematic=path, reference="R1", pin="1")
    assert error["reason"] == "symbol_geometry_unresolved"
    error = await tools.fail("get_component_nets", schematic=path, reference="R2")
    assert (error["kind"], error["candidates"]) == ("not_found", ["R1"])
    bad = tmp_path / "bad.kicad_sch"
    bad.write_text("(kicad_sch (wire")
    for name in ("list_schematic_wires", "get_netlist_summary"):
        assert (await tools.fail(name, schematic=str(bad)))["kind"] == "invalid_argument"
        error = await tools.fail(name, schematic=str(tmp_path / "none.kicad_sch"))
        assert error["kind"] == "not_found"


async def test_sheets_outside_the_roots_keep_kicad_out(tmp_path: Path) -> None:
    design = Design(tmp_path / "in" / "p")
    design.root.box("Out", design.sheet("c.kicad_sch"), (50.8, 50.8), file="../../c.kicad_sch")
    path = str(design.write())
    tools = Tools(tmp_path / "in", kicad_cli=str(tmp_path / "no-kicad-cli"))
    body = await tools.ok("get_netlist_summary", schematic=path)
    assert codes(body) == {"netlist_unavailable", "incomplete_design"}
    error = await tools.fail("get_netlist_summary", schematic=path, connectivity_source="netlist")
    assert error["kind"] == "path_not_allowed"


# One sheet


async def test_scn_sc_sch_506_t_contacts(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    a = design.root.wire((50.8, 50.8), (76.2, 50.8))
    design.root.label("N1", (50.8, 50.8))
    b = design.root.wire((63.5, 50.8), (63.5, 63.5))
    design.root.symbol("R", "R1", (63.5, 67.31))
    path = str(design.write())
    body = await tools.ok("get_net_connectivity", schematic=path, net="N1")
    point = {"x": 63.5, "y": 50.8, "wire_uuid": a}
    assert body["t_points"] == [{**point, "has_junction": False}]
    assert body["pins"] == []
    assert [w["uuid"] for w in body["wires"]] == [a]
    orphans = (await tools.ok("find_orphan_items", schematic=path))["orphans"]
    t = next(o for o in orphans if o["kind"] == "t_without_junction")
    assert (t["wire_uuid"], t["span_wire_uuid"]) == (b, a)
    assert ("dangling_wire_end", b) in {(o["kind"], o["wire_uuid"]) for o in orphans}

    design.root.junction((63.5, 50.8))
    design.write()
    body = await tools.ok("get_net_connectivity", schematic=path, net="N1")
    assert body["t_points"] == [{**point, "has_junction": True}]
    assert pins(body["pins"]) == {"R1.1"}
    assert len(body["junctions"]) == 1
    assert codes(body) == {"unclear_contact"}  # Eeschema would have split the wire
    assert (await tools.ok("get_net_connectivity", schematic=path, net="/N1"))["net"] == "N1"
    error = await tools.fail("get_net_connectivity", schematic=path, net="N2")
    assert (error["kind"], error["candidates"]) == ("not_found", ["N1"])


async def test_scn_sc_sch_508_trace_from_a_point(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root = design.root
    root.symbol("R", "R1", (50.8, 46.99))  # pin 2 at (50.8, 50.8)
    root.wire((50.8, 50.8), (101.6, 50.8))
    root.label("OUT", (63.5, 50.8))
    root.box("S", design.sheet("s.kicad_sch"), (101.6, 45.72), [("OUT", (101.6, 50.8))])
    root.wire((50.8, 76.2), (63.5, 76.2))
    root.label("OUT", (50.8, 76.2))
    root.symbol("R", "C1", (63.5, 80.01))  # pin 1 at (63.5, 76.2)
    path = str(design.write())

    bodies = [
        await tools.ok("trace_from_point", schematic=path, **where)
        for where in (
            {"x": 50.8, "y": 76.2, "tolerance": 0.0},
            {"x": 76.2, "y": 50.8},
            {"reference": "R1", "pin": "2"},
        )
    ]
    assert [b["hit"] for b in bodies] == ["label", "wire_interior", "pin"]
    for body in bodies:
        assert (body["net"], body["net_source"]) == ("OUT", "local_label")
        assert pins(body["group"]["pins"]) == {"R1.2", "C1.1"}
        assert [p["pin"] for p in body["group"]["sheet_pins"]] == ["OUT"]
        assert body["leaves_sheet"]
        assert body["kicad_net"] is None
    assert [w["x1"] for w in bodies[1]["here"]["wires"]] == [50.8]
    body = await tools.ok("trace_from_point", schematic=path, x=5, y=5)
    assert (body["hit"], body["net"], body["group"]["wires"]) == ("nothing", None, [])
    ask = {"x": 63.5, "y": 76.2, "resolve_hierarchical_net": True}
    body = await tools.ok("trace_from_point", schematic=path, **ask)
    assert (body["kicad_net"], body["connectivity_source"]) == ("/OUT", "file_trace")
    for where in (
        {"x": 1, "y": 1, "reference": "R1", "pin": "2"},
        {},
        {"x": 1},
        {"reference": "R1"},
        {"x": 1, "y": 1, "pin": "2"},
        {"x": 1, "y": 1, "tolerance": 2},
    ):
        error = await tools.fail("trace_from_point", schematic=path, **where)
        assert error["kind"] == "invalid_argument", where
    for where in ({"reference": "R9", "pin": "1"}, {"reference": "R1", "pin": "3"}):
        assert (await tools.fail("trace_from_point", schematic=path, **where))[
            "kind"
        ] == "not_found"


async def test_trace_priorities_and_flags(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.symbol("R", "R1", (50.8, 46.99))
    design.root.no_connect((50.8, 50.8))
    design.root.power("PWR_FLAG", (50.8, 43.18))
    design.root.no_connect((76.2, 50.8))
    design.root.entry((101.6, 50.8), (2.54, 2.54))
    design.root.symbol("SHARED", "U1", (127, 50.8), unit=1)
    design.root.symbol("SHARED", "U1", (152.4, 50.8), unit=2)
    path = str(design.write())

    async def trace(**where: Any) -> Json:
        return await tools.ok("trace_from_point", schematic=path, **where)

    body = await trace(x=50.8, y=50.82)
    assert body["hit"] == "pin"
    assert len(body["group"]["no_connects"]) == 1
    assert (await trace(x=50.8, y=50.9))["hit"] == "nothing"
    body = await trace(x=50.8, y=43.18)
    assert [x["type"] for x in body["group"]["labels"]] == ["power_flag"]
    assert body["net"] is None
    assert (await trace(x=76.2, y=50.8))["hit"] == "no_connect"
    assert (await trace(x=104.14, y=53.34))["hit"] == "bus_entry"
    ask = {"schematic": path, "reference": "U1", "pin": "9"}
    error = await tools.fail("trace_from_point", **ask)
    assert (error["kind"], error["candidates"]) == ("ambiguous_target", [1, 2])
    body = await tools.ok("trace_from_point", **ask, unit=2)
    assert body["query_point"] == {"x": 152.4, "y": 55.88}


async def test_scn_sc_sch_509_net_at_a_label(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.wire((50.8, 50.8), (63.5, 50.8))
    design.root.label("SIG", (50.8, 50.8))
    path = str(design.write())
    for x, hit in ((50.8, "label"), (63.5, "wire_end")):
        body = await tools.ok("trace_from_point", schematic=path, x=x, y=50.8)
        assert (body["hit"], body["net"], body["net_source"]) == (hit, "SIG", "local_label")


async def test_scn_sc_sch_510_connected_items(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    root.symbol("IC", "U1", (50.8, 50.8))  # pin 3 at (43.18, 55.88)
    root.symbol("R", "R1", (25.4, 59.69))  # pin 1 at (25.4, 55.88), pin 2 at (25.4, 63.5)
    wire = root.wire((25.4, 55.88), (43.18, 55.88))
    root.label("FB", (25.4, 63.5))
    root.symbol("R", "C1", (76.2, 54.61), value="100n")
    root.label("FB", (76.2, 50.8))
    path = str(design.write())
    body = await tools.ok("get_connected_items", schematic=path, reference="R1")
    assert [(p["net"], pins(p["connected_pins"])) for p in body["pins"]] == [
        (None, {"U1.3"}),
        ("FB", {"C1.1"}),
    ]
    others = {c["reference"]: c for c in body["connected_components"]}
    assert others["U1"]["via_pins"] == ["1"]
    assert others["C1"]["value"] == "100n"
    assert others["C1"]["via_pins"] == ["2"]
    assert others["C1"]["connected_pins"] == [{"pin": "1", "name": ""}]
    assert body["nets"] == ["FB"]
    assert body["connected_wires"] == 1
    assert body["wires"][0]["uuid"] == wire
    assert len(body["labels"]) == 2
    assert not body["leaves_sheet"]
    error = await tools.fail("get_connected_items", schematic=path, reference="R2")
    assert error["what"] == "reference"


# Loose ends


async def test_scn_sc_sch_511_orphans(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    stub = root.wire((101.6, 25.4), (114.3, 25.4))
    root.label("STUB", (101.6, 25.4))
    root.symbol("IC", "U1", (50.8, 50.8))  # pins 1..6 from (43.18, 50.8), pin 7 of type NC
    for i, text in enumerate(("N1", "N2", "N3")):
        root.label(text, (43.18, 50.8 + 2.54 * i))
    root.no_connect((43.18, 58.42))
    free = root.label("FREE", (152.4, 25.4))
    root.power("+3V3", (152.4, 50.8))
    root.symbol("R", "R1", (76.2, 80.01))  # pin 1 at (76.2, 76.2)
    near = root.wire((76.2, 63.5), (76.2, 76.17))
    root.label("R", (76.2, 63.5))
    root.label("R", (76.2, 83.82))
    path = str(design.write())

    body = await tools.ok("find_orphan_items", schematic=path)
    assert body["counts"] == {
        "dangling_wire_end": 2,
        "floating_label": 1,
        "label_without_pins": 2,
        "unconnected_pin": 4,
        "t_without_junction": 0,
    }
    assert body["orphan_count"] == 9
    assert not body["truncated"]
    by_kind: dict[str, list[Json]] = {}
    for item in body["orphans"]:
        by_kind.setdefault(item["kind"], []).append(item)
    ends = {o["wire_uuid"]: o for o in by_kind["dangling_wire_end"]}
    assert ends[stub]["end"] == "end"
    assert ends[stub]["near_target"] is None
    target = ends[near]["near_target"]
    assert (target["kind"], target["reference"], target["pin"]) == ("pin", "R1", "1")
    assert target["distance"] == pytest.approx(0.03)
    assert [o["uuid"] for o in by_kind["floating_label"]] == [free]
    assert {o["text"] for o in by_kind["label_without_pins"]} == {"STUB", "FREE"}
    loose_pins = by_kind["unconnected_pin"]
    assert {(o["reference"], o["pin"]) for o in loose_pins if not o["power_symbol"]} == {
        ("U1", "5"),
        ("U1", "6"),
        ("R1", "1"),
    }
    assert [o["reference"] for o in loose_pins if o["power_symbol"]] == ["#PWR001"]
    args = {"kinds": ["dangling_wire_end"], "near_miss_radius": 0, "max_items": 1}
    body = await tools.ok("find_orphan_items", schematic=path, **args)
    assert body["counts"] == {"dangling_wire_end": 2}
    assert body["truncated"]
    for wrong in ({"kinds": ["nope"]}, {"near_miss_radius": 0.7}):
        error = await tools.fail("find_orphan_items", schematic=path, **wrong)
        assert error["kind"] == "invalid_argument"


async def test_scn_sc_sch_512_orphan_terminations(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root = design.root
    root.hlabel("H", (50.8, 50.8))
    root.box("S", design.sheet("s.kicad_sch"), (101.6, 50.8), [("P", (101.6, 63.5))])
    root.bus((25.4, 50.8), (25.4, 101.6))
    root.entry((25.4, 76.2), (2.54, 2.54))
    root.no_connect((50.8, 101.6))
    for start in ((50.8, 50.8), (101.6, 63.5), (27.94, 78.74), (50.8, 101.6)):
        root.wire(start, (start[0], 120.65))
    for x in (50.8, 101.6, 27.94):
        root.label("END", (x, 120.65))
    path = str(design.write())
    args = {"schematic": path, "kinds": ["dangling_wire_end"]}
    assert (await tools.ok("find_orphan_items", **args))["orphan_count"] == 0


async def test_scn_sc_sch_513_shorts(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root, child = design.root, design.sheet("s.kicad_sch")
    root.wire((50.8, 50.8), (63.5, 50.8))
    root.label("A", (50.8, 50.8))
    root.label("B", (63.5, 50.8))
    root.wire((50.8, 63.5), (63.5, 63.5))
    root.label("C", (50.8, 63.5))
    root.power("GND", (63.5, 63.5))
    root.box("S", child, (101.6, 50.8), [("X", (101.6, 63.5))])
    root.wire((101.6, 63.5), (88.9, 63.5))
    root.label("Y", (88.9, 63.5))
    child.hlabel("X", (50.8, 50.8))
    path = str(design.write())
    for scope in ("file", "hierarchy"):
        body = await tools.ok("find_shorted_nets", schematic=path, scope=scope)
        found = {tuple(s["names"]): s for s in body["shorts"]}
        assert found.keys() == {("A", "B"), ("C", "GND")}, scope
        assert {s["joined_by"] for s in found.values()} == {"wire"}
    assert {i["type"] for i in found["C", "GND"]["items"]} == {"local", "power"}
    assert body["revisions"]
    assert not body["revision"]
    # Two global names that only meet inside the child, and names that join by name alone.
    child.glabel("G1", (50.8, 50.8))
    root.glabel("G2", (88.9, 63.5))
    design.write()
    body = await tools.ok("find_shorted_nets", schematic=path, scope="hierarchy")
    assert ["G1", "G2", "Y"] in [s["names"] for s in body["shorts"]]
    assert (await tools.ok("find_shorted_nets", schematic=path))["short_count"] == 3


async def test_scn_sc_sch_515_validators(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    root = design.root
    wire = root.wire((50.8, 25.4), (63.5, 25.4))
    root.label("L", (50.8, 25.4))
    root.symbol("IC", "U1", (50.8, 50.8))
    for i in range(4):
        root.label(f"N{i}", (43.18, 50.8 + 2.54 * i))
    root.symbol("HIDDEN", "U2", (101.6, 50.8))
    path = str(design.write())
    body = await tools.ok("validate_wire_connections", schematic=path)
    assert not body["valid"]
    assert body["floating_count"] == 1
    end = body["floating_endpoints"][0]
    assert (end["wire_uuid"], end["end"], end["x"]) == (wire, "end", 63.5)
    args = {"schematic": path, "references": ["U1"]}
    body = await tools.ok("validate_component_connections", **args)
    assert (body["valid"], body["checked_pin_count"], body["unconnected_count"]) == (False, 6, 2)
    assert {(p["pin"], p["pin_type"]) for p in body["unconnected_pins"]} == {
        ("5", "bidirectional"),
        ("6", "bidirectional"),
    }
    body = await tools.ok("validate_component_connections", schematic=path)
    assert body["unconnected_count"] == 4  # the invisible power pin of U2 is connected by name
    error = await tools.fail("validate_component_connections", schematic=path, references=["U99"])
    assert (error["kind"], error["references"]) == ("not_found", ["U99"])
    root.missing_definitions.add("IC")
    design.write()
    error = await tools.fail("validate_component_connections", **args)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "symbol_geometry_unresolved")
    assert error["references"] == ["U1"]


# Single-pin nets by file trace


async def test_single_pin_nets_by_trace(tools: Tools, tmp_path: Path) -> None:
    design = loose(tmp_path / "d")
    design.root.symbol("IC", "U1", (50.8, 50.8))
    design.root.label("ONE", (43.18, 50.8))
    design.root.wire((43.18, 53.34), (38.1, 53.34))
    path = str(design.write())
    body = await tools.ok("find_single_pin_nets", schematic=path)
    assert codes(body) == {"no_project_root"}
    assert body["connectivity_source"] == "file_trace"
    assert [(n["net"], n["pin_count"]) for n in body["nets"]] == [("/ONE", 1)]
    assert body["nets"][0]["location"] == {"sheet_file": path, "x": 43.18, "y": 50.8}
    for scope in ("file", "hierarchy"):
        args = {"include_unnamed": True, "schematic_scope": scope}
        body = await tools.ok("find_single_pin_nets", schematic=path, **args)
        assert body["single_pin_net_count"] == 2, scope
        assert pins([p for n in body["nets"] for p in n["pins"]]) == {"U1.1", "U1.2"}


# Repair


def near_miss(folder: Path, gap: float = 0.03, major: int = 10) -> Design:
    """A wire called N that ends just above pin 1 of R1."""
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 54.61))
    design.root.wire((50.8, 38.1), (50.8, round(50.8 - gap, 4)))
    design.root.label("N", (50.8, 38.1))
    return design


async def test_scn_sc_sch_517_near_miss_repair(tools: Tools, tmp_path: Path) -> None:
    design = near_miss(tmp_path / "p")
    path = design.write()
    before = path.read_bytes()
    args = {"schematic": str(path)}
    plan = await tools.ok("fix_connectivity", **args)
    assert path.read_bytes() == before
    assert plan["fixes_found"] == 1
    assert plan["dry_run"]
    assert not plan["applied"]
    fix = plan["fixes"][0]
    assert (fix["from"], fix["to"]) == ({"x": 50.8, "y": 50.77}, {"x": 50.8, "y": 50.8})
    assert (fix["target"]["kind"], fix["target"]["reference"]) == ("pin", "R1")
    error = await tools.fail("fix_connectivity", **args, dry_run=False)
    assert error["reason"] == "plan_revision_required"

    apply = {**args, "dry_run": False, "expected_plan_revision": plan["plan_revision"]}
    done = await tools.ok("fix_connectivity", **apply)
    assert done["applied"]
    assert done["changed"]
    assert done["revision"] != plan["revision"]
    body = await tools.ok("get_net_connections", **args, net="N")
    assert pins(body["pins"]) == {"R1.1"}
    assert path.read_bytes() == before.replace(b"50.77", b"50.8")
    assert (await tools.fail("fix_connectivity", **apply))["kind"] == "stale_target"
    again = await tools.ok("fix_connectivity", **args)
    assert (again["fixes_found"], again["revision"]) == (0, done["revision"])

    # A second end between a label and another wire end.
    design.root.wire((101.6, 50.8), (101.6, 63.5))
    design.root.label("L", (101.57, 63.5))
    design.root.wire((101.63, 63.5), (114.3, 63.5))
    before = design.write().read_bytes()
    error = await tools.fail("fix_connectivity", **args)
    assert error["kind"] == "ambiguous_target"
    assert path.read_bytes() == before
    kinds = {t["kind"] for c in error["candidates"] for t in c["targets"]}
    assert {"label", "wire_end"} <= kinds


async def test_scn_sc_sch_517_net_merge_is_refused(tools: Tools, tmp_path: Path) -> None:
    design = near_miss(tmp_path / "p", 0.04)
    design.root.label("OTHER", (50.8, 50.8))
    path = design.write()
    before = path.read_bytes()
    error = await tools.fail("fix_connectivity", schematic=str(path))
    assert error["kind"] == "plan_blocked"
    assert [(r["code"], r["nets"]) for r in error["reasons"]] == [("net_merge", ["N", "OTHER"])]
    assert path.read_bytes() == before


async def test_repair_edge_cases(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    root = design.root
    # Two ends that miss each other: one moves.
    root.wire((25.4, 25.4), (50.8, 25.4))
    root.wire((50.83, 25.4), (76.2, 25.4))
    # An end that misses the corner of two wires: they then need a junction.
    root.wire((25.4, 50.8), (50.8, 50.8))
    root.wire((50.8, 50.8), (50.8, 63.5))
    root.wire((50.84, 50.8), (76.2, 50.8))
    # A pin that is meant to stay open is no target.
    root.symbol("R", "R1", (101.6, 54.61))
    root.no_connect((101.6, 50.8))
    root.wire((101.6, 38.1), (101.6, 50.78))
    path = str(design.write())
    plan = await tools.ok("fix_connectivity", schematic=path)
    assert [f["target"]["kind"] for f in plan["fixes"]] == ["wire_end", "wire_end"]
    assert plan["junctions_added"] == [{"x": 50.8, "y": 50.8}]
    revision = plan["plan_revision"]
    apply = {"schematic": path, "dry_run": False, "expected_plan_revision": revision}
    error = await tools.fail("fix_connectivity", **apply, expected_revision="r1:old")
    assert error["kind"] == "conflict"
    lock = Path(path).with_name(f"~{Path(path).name}.lck")
    lock.write_text("{}")
    error = await tools.fail("fix_connectivity", **apply)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    lock.unlink()
    done = await tools.ok("fix_connectivity", **apply)
    body = await tools.ok("trace_from_point", schematic=path, x=76.2, y=50.8)
    assert len(body["group"]["wires"]) == 3
    assert len(body["group"]["junctions"]) == 1
    assert done["junctions_added"] == plan["junctions_added"]


async def test_repair_does_not_pull_a_wire_off_a_label(tools: Tools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p")
    design.root.symbol("R", "R1", (63.5, 54.61))
    design.root.wire((50.8, 50.77), (63.5, 50.77))
    design.root.label("MID", (58.42, 50.77))
    path = str(design.write())
    error = await tools.fail("fix_connectivity", schematic=path)
    assert [r["code"] for r in error["reasons"]] == ["connection_lost"]
