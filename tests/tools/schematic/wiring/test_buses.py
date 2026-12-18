# SPDX-License-Identifier: Apache-2.0
"""Buses, bus entries and fan-out."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad import sexpr
from open_kicad_mcp.kicad.schematic import connectivity
from tests.helpers import Tools

from ..builder import Design
from .conftest import Bench
from .test_wires import ends, line


async def test_scn_sc_sch_082_buses_and_entries(bench: Bench) -> None:
    body = await bench.ok("add_schematic_bus", **line(152.5, 110.4, 203.2, 110.49))
    assert [ends(s) for s in body["buses"][0]["segments"]] == [(152.4, 110.49, 203.2, 110.49)]
    two = [line(152.4, 50.8, 203.2, 50.8), line(152.4, 60.96, 203.2, 60.96)]
    body = await bench.ok("add_schematic_bus", buses=two)
    assert body["segment_count"] == 2
    body = await bench.ok("add_bus_entry", x=160.02, y=113.03, direction="up_right")
    assert body["bus_side"] == {"x": 162.56, "y": 110.49}
    assert body["bus_attached"] is True
    assert body["warnings"] == []
    body = await bench.ok("add_bus_entry", x=160.02, y=160.02)
    assert body["bus_side"] == {"x": 162.56, "y": 162.56}
    assert body["bus_attached"] is False
    assert [w["code"] for w in body["warnings"]] == ["no_bus_at_entry"]
    error = await bench.fail("add_bus_entry", x=1, y=1, direction="left")
    assert error["kind"] == "invalid_argument"


async def test_a_bus_entry_reads_the_sheet_no_more_than_needed(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rebuilds place hundreds of entries: one call parses the sheet three times (open, as
    saved, read-back) and traces it twice (before, after), and settle's trace serves the check."""
    design = Design(tmp_path / "p", name="entries")
    design.root.bus((50.8, 76.2), (152.4, 76.2))
    design.root.label("D[0..7]", (50.8, 76.2))
    root = design.write()
    counts = {"parse": 0, "graph": 0}
    parse, graph_init = sexpr.parse, connectivity.SheetGraph.__init__

    def counted_parse(*args: object, **kwargs: object) -> sexpr.Document:
        counts["parse"] += 1
        return parse(*args, **kwargs)  # type: ignore[arg-type]

    def counted_graph(self: connectivity.SheetGraph, *args: object, **kwargs: object) -> None:
        counts["graph"] += 1
        graph_init(self, *args, **kwargs)  # type: ignore[arg-type]

    for module in ("edit", "hierarchy"):
        monkeypatch.setattr(f"open_kicad_mcp.kicad.schematic.{module}.parse", counted_parse)
    monkeypatch.setattr(connectivity.SheetGraph, "__init__", counted_graph)
    body = await tools.ok("add_bus_entry", schematic=str(root), x=60.96, y=73.66)
    assert body["bus_attached"] is True
    assert counts == {"parse": 3, "graph": 2}


async def test_bus_t_joint(bench: Bench) -> None:
    bench.sheet.bus((50.8, 50.8), (101.6, 50.8))
    bench.sheet.label("D[0..7]", (50.8, 50.8))
    body = await bench.ok("add_schematic_bus", **line(76.2, 50.8, 76.2, 76.2))
    assert body["junctions_added"] == [{"x": 76.2, "y": 50.8}]


async def test_differently_named_buses_are_not_joined(bench: Bench) -> None:
    for y, name in ((50.8, "D[0..7]"), (76.2, "A[0..7]")):
        bench.sheet.bus((50.8, y), (101.6, y))
        bench.sheet.label(name, (50.8, y))
    bridge = line(101.6, 50.8, 101.6, 76.2)
    assert await bench.reasons("add_schematic_bus", **bridge) == ["net_merge"]


def fan(bench: Bench) -> None:
    """Pins of R1 and R2 face a bus at y 76.2 from above and below."""
    bench.sheet.bus((50.8, 76.2), (101.6, 76.2))
    bench.sheet.label("D[0..7]", (50.8, 76.2))
    bench.sheet.symbol("R", "R1", (60.96, 50.8))
    bench.sheet.symbol("R", "R2", (66.04, 101.6), 180)
    bench.sheet.symbol("R", "R3", (76.2, 50.8))


async def test_scn_sc_sch_083_fan_out(bench: Bench) -> None:
    fan(bench)
    connections = [
        {"reference": "R1", "pin": "2", "member": "D0"},
        {"reference": "R9", "pin": "1", "member": "D1"},
    ]
    tool = {"bus_y": 76.2, "connections": connections}
    assert (await bench.fail("connect_pins_to_bus", **tool))["kind"] == "not_found"
    body = await bench.ok("connect_pins_to_bus", **tool, atomic=False)
    made = body["connected"][0]
    assert made["pin_at"] == {"x": 60.96, "y": 54.61}
    assert made["entry_at"] == {"x": 60.96, "y": 73.66}
    assert [f["index"] for f in body["outcome"]["failed_items"]] == [1]
    assert (await bench.nets())["/D0"] == {"R1.2"}
    if bench.runner:
        assert not {r for r in await bench.erc() if "bus" in r or "wire" in r}


async def test_fan_out_from_both_sides_keeps_members_apart(bench: Bench) -> None:
    fan(bench)
    connections = [
        {"reference": "R1", "pin": "2", "member": "D0"},
        {"reference": "R2", "pin": "2", "member": "D1"},
        {"reference": "R3", "pin": "2", "member": "D0"},
    ]
    body = await bench.ok("connect_pins_to_bus", bus_y=76.2, connections=connections)
    assert body["connected_count"] == 3
    assert await bench.nets() == {"/D0": {"R1.2", "R3.2"}, "/D1": {"R2.2"}}


async def test_fan_out_to_a_vertical_bus(bench: Bench) -> None:
    bench.sheet.bus((101.6, 50.8), (101.6, 101.6))
    bench.sheet.label("{SDA SCL}", (101.6, 50.8))
    bench.sheet.symbol("R", "R1", (60.96, 60.96), 90)
    connections = [{"reference": "R1", "pin": "2", "member": "SDA"}]
    body = await bench.ok("connect_pins_to_bus", bus_x=101.6, connections=connections)
    assert body["connected"][0]["entry_at"] == {"x": 99.06, "y": 60.96}
    assert await bench.nets() == {"/SDA": {"R1.2"}}


async def test_fan_out_refusals(bench: Bench) -> None:
    fan(bench)
    away = [{"reference": "R1", "pin": "1", "member": "D0"}]
    error = await bench.fail("connect_pins_to_bus", bus_y=76.2, connections=away)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "pin_not_facing_bus")
    for form in ({}, {"bus_y": 76.2, "bus_x": 50.8}):
        error = await bench.fail("connect_pins_to_bus", **form, connections=away)
        assert error["kind"] == "invalid_argument"
