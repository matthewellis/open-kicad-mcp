# SPDX-License-Identifier: Apache-2.0
"""add_schematic_wire, delete_schematic_wire and split_schematic_wire."""

from __future__ import annotations

from typing import Any

from .conftest import Bench

Json = dict[str, Any]


def ends(segment: Json) -> tuple[float, ...]:
    return tuple(segment[k] for k in ("x1", "y1", "x2", "y2"))


def codes(body: Json) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def line(x1: float, y1: float, x2: float, y2: float) -> Json:
    return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}


async def test_scn_sc_sch_049_wire_snapping(bench: Bench) -> None:
    body = await bench.ok("add_schematic_wire", **line(50.8, 40.64, 50.8, 30))
    assert [ends(s) for s in body["wires"][0]["segments"]] == [(50.8, 40.64, 50.8, 30.48)]
    assert body["segment_count"] == 1
    assert codes(body) == ["floating_end", "floating_end"]


async def test_scn_sc_sch_050_pin_snapping(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (63.5, 50.8))
    body = await bench.ok("add_schematic_wire", **line(51.1, 54.61, 63.5, 54.81))
    wire = body["wires"][0]
    assert wire["start"]["snapped_to"] == {"reference": "R1", "pin": "2"}
    assert wire["end"] == {"x": 63.5, "y": 54.61, "snapped_to": {"reference": "R2", "pin": "2"}}
    assert await bench.joined() == {frozenset({"R1.2", "R2.2"})}
    body = await bench.ok("add_schematic_wire", **line(50.8, 46.99, 50.8, 43.6))
    assert body["wires"][0]["end"] == {"x": 50.8, "y": 43.18, "snapped_to": None}
    assert codes(body) == ["floating_end"]


async def test_snapping_can_be_switched_off(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.9, 50.8))
    body = await bench.ok(
        "add_schematic_wire", **line(50.8, 54.61, 63.5, 54.61), snap_to_pins=False
    )
    assert body["wires"][0]["start"] == {"x": 50.8, "y": 54.61, "snapped_to": None}
    assert await bench.joined() == set()


async def test_scn_sc_sch_051_diagonal_policy(bench: Bench) -> None:
    diagonal = line(10.16, 10.16, 20.32, 15.24)
    error = await bench.fail("add_schematic_wire", **diagonal)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "diagonal_segment")
    body = await bench.ok("add_schematic_wire", **diagonal, diagonal="route_hv")
    assert [ends(s) for s in body["wires"][0]["segments"]] == [
        (10.16, 10.16, 20.32, 10.16),
        (20.32, 10.16, 20.32, 15.24),
    ]
    body = await bench.ok("add_schematic_wire", **diagonal, diagonal="route_vh")
    assert ends(body["wires"][0]["segments"][0]) == (10.16, 10.16, 10.16, 15.24)
    body = await bench.ok("add_schematic_wire", **diagonal, diagonal="allow")
    assert [ends(s) for s in body["wires"][0]["segments"]] == [(10.16, 10.16, 20.32, 15.24)]


async def test_scn_sc_sch_052_polyline_and_batch(bench: Bench) -> None:
    points = [(10.16, 10.16), (20.32, 10.16), (20.32, 20.32), (30.48, 20.32)]
    body = await bench.ok("add_schematic_wire", points=[{"x": x, "y": y} for x, y in points])
    assert body["segment_count"] == 3
    two = [line(50.8, 50.8, 60.96, 50.8), line(50.8, 60.96, 60.96, 60.96)]
    body = await bench.ok("add_schematic_wire", wires=two)
    assert len(body["wires"]) == 2
    assert body["segment_count"] == 2
    del two[1]["x2"]
    error = await bench.fail("add_schematic_wire", wires=two)
    assert (error["kind"], error["field"]) == ("invalid_argument", "wires[1].x2")


async def test_scn_sc_sch_053_t_junction(bench: Bench) -> None:
    run = bench.sheet.wire((40.64, 123.19), (60.96, 123.19))
    bench.sheet.symbol("R", "R1", (40.64, 127))
    body = await bench.ok("add_schematic_wire", **line(50.8, 110.49, 50.8, 123.19))
    assert body["wires_split"] == 1
    assert body["junctions_added"] == [{"x": 50.8, "y": 123.19}]
    wire = body["wires"][0]["segments"][0]["uuid"]
    listed = await bench.tools.ok("list_schematic_wires", schematic=str(bench.path))
    assert len(listed["wires"]) == 3
    assert run in {w["uuid"] for w in listed["wires"]}
    body = await bench.ok("delete_schematic_wire", uuid=wire)
    assert body["junctions_removed"] == [{"x": 50.8, "y": 123.19}]
    part = {"lib_id": "lib:R", "reference": "R2", "x": 45.72, "y": 127}
    body = await bench.ok("add_schematic_component", **part)
    assert body["wires_split"] == 1
    assert body["junctions_added"] == [{"x": 45.72, "y": 123.19}]
    assert await bench.joined() == {frozenset({"R1.1", "R2.1"})}


async def test_scn_sc_sch_054_delete_wire(bench: Bench) -> None:
    a = bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    b = bench.sheet.wire((50.8, 60.96), (60.96, 60.96))
    bench.sheet.wire((50.8, 71.12), (60.96, 71.12))
    body = await bench.ok("delete_schematic_wire", uuid=a)
    assert [s["uuid"] for s in body["deleted"]] == [a]
    error = await bench.fail("delete_schematic_wire", **line(50.8, 60.96, 50.8, 71.12))
    assert error["kind"] == "not_found"
    assert [(w["uuid"], w["at"]) for w in error["wires_at_start"]] == [(b, "start")]
    assert [w["at"] for w in error["wires_at_end"]] == ["start"]
    error = await bench.fail("delete_schematic_wire", uuids=[b, "nope"])
    assert error["not_found"] == ["nope"]
    body = await bench.ok("delete_schematic_wire", uuids=[b, "nope"], atomic=False)
    assert body["deleted_count"] == 1
    assert body["not_found"] == ["nope"]
    await bench.ok("delete_schematic_wire", **line(60.96, 71.12, 50.8, 71.12))


async def test_scn_sc_sch_055_delete_split_run(bench: Bench) -> None:
    bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    bench.sheet.wire((60.96, 50.8), (71.12, 50.8))
    bench.sheet.wire((60.96, 50.8), (60.96, 60.96))
    bench.sheet.junction((60.96, 50.8))
    error = await bench.fail("delete_schematic_wire", **line(50.8, 50.8, 71.12, 50.8))
    assert error["kind"] == "not_found"
    assert [w["at"] for w in error["wires_at_start"]] == ["start"]
    assert [w["at"] for w in error["wires_at_end"]] == ["end"]
    near = line(51.1, 50.8, 60.96, 50.8)
    assert (await bench.fail("delete_schematic_wire", **near))["kind"] == "not_found"
    body = await bench.ok("delete_schematic_wire", **near, match_tolerance=0.5)
    assert body["deleted_count"] == 1
    assert body["junctions_removed"] == [{"x": 60.96, "y": 50.8}]


async def test_scn_sc_sch_056_split(bench: Bench) -> None:
    wire = bench.sheet.wire((40.64, 50.8), (71.12, 50.8))
    other = bench.sheet.wire((50.8, 40.64), (50.8, 50.8))
    bench.sheet.symbol("R", "R1", (60.96, 54.61))
    at = {"x": 45.72, "y": 50.8}
    for spot, item in (((50.8, 50.8), {"uuid": other}), ((60.96, 50.8), {"reference": "R1"})):
        error = await bench.fail("split_schematic_wire", x=spot[0], y=spot[1])
        assert error["kind"] == "plan_blocked"
        assert item.items() <= error["reasons"][0]["item"].items()
    body = await bench.ok("split_schematic_wire", **at)
    assert body["split_at"] == at
    assert ends(body["wire_a"]) == (40.64, 50.8, 45.72, 50.8)
    assert body["wire_a"]["uuid"] == wire
    assert ends(body["wire_b"]) == (45.72, 50.8, 71.12, 50.8)
    assert body["junction"]["uuid"]
    assert (await bench.fail("split_schematic_wire", x=45.72, y=53.34))["kind"] == "not_found"


async def test_wires_do_not_join_named_nets(bench: Bench) -> None:
    bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    bench.sheet.label("A", (50.8, 50.8))
    bench.sheet.wire((50.8, 60.96), (60.96, 60.96))
    bench.sheet.label("B", (50.8, 60.96))
    bridge = line(60.96, 50.8, 60.96, 60.96)
    assert await bench.reasons("add_schematic_wire", **bridge) == ["net_merge"]
    await bench.ok("add_schematic_wire", **bridge, allow_net_merge=True)


async def test_a_wire_drawn_twice_changes_nothing(bench: Bench) -> None:
    bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    body = await bench.ok("add_schematic_wire", **line(50.8, 50.8, 60.96, 50.8))
    assert body["changed"] is False
    assert body["segment_count"] == 1
