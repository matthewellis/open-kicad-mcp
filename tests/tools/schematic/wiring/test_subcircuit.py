# SPDX-License-Identifier: Apache-2.0
"""batch_add_and_connect."""

from __future__ import annotations

from typing import Any

from .conftest import Bench

Json = dict[str, Any]
TOOL = "batch_add_and_connect"


def part(name: str, x: float, reference: str | None = None, **nets: str) -> Json:
    item = {"lib_id": f"lib:{name}", "x": x, "y": 50.8, "nets": {k[1:]: v for k, v in nets.items()}}
    return item if reference is None else {**item, "reference": reference}


async def test_scn_sc_sch_081_add_and_connect(bench: Bench) -> None:
    items = [
        part("R", 50.8, "R1", _2="MID"),
        part("R", 71.12, "R2", _1="MID", _2="GND"),
        {**part("GND", 91.44, _GND="GND"), "lib_id": "power:GND"},
    ]
    body = await bench.ok(TOOL, items=items)
    assert [p["reference"] for p in body["placed"]] == ["R1", "R2", "#PWR01"]
    assert [(c["index"], c["reference"], c["pin"], c["net"]) for c in body["connected"]] == [
        (0, "R1", "2", "MID"),
        (1, "R2", "1", "MID"),
        (1, "R2", "2", "GND"),
        (2, "#PWR01", "1", "GND"),
    ]
    assert body["connected"][3]["note"] == "already_connected"
    ground = body["connected"][2]["item"]
    assert (ground["kind"], ground["reference"]) == ("power_symbol", "#PWR02")
    assert await bench.nets() == {"/MID": {"R1.2", "R2.1"}, "GND": {"R2.2"}}
    assert body["outcome"]["completed"] == 3
    box = body["placement_bbox"]
    assert box["x_min"] < 50.8
    assert box["x_max"] >= 91.44
    bad = [part("R", 111.76, "R3", _1="MID"), part("NOPE", 132.08, "R4")]
    error = await bench.fail(TOOL, items=bad)
    assert error["kind"] == "not_found"
    assert error["failed_items"][0]["index"] == 1


async def test_units_of_one_part_share_their_pins(bench: Bench) -> None:
    items = [
        part("OPAMP2", 50.8, "U1", _1="OUT", _8="VCC", _4="GND"),
        {**part("OPAMP2", 81.28, "U1", _7="OUT2"), "unit": 2},
        {**part("OPAMP2", 111.76, "U1"), "unit": 3},
    ]
    body = await bench.ok(TOOL, items=items, label_type="net_label", origin_y=10.16)
    assert [c["index"] for c in body["connected"]] == [0, 0, 0, 1]
    assert body["placed"][0]["y"] == 60.96
    assert await bench.nets() == {
        "/OUT": {"U1.1"},
        "/VCC": {"U1.8"},
        "/GND": {"U1.4"},
        "/OUT2": {"U1.7"},
    }


async def test_parts_without_a_number_keep_their_own_pins(bench: Bench) -> None:
    items = [part("R", 50.8, _1="A"), part("R", 71.12, _1="B")]
    bench.write()
    bench_ok = await bench.tools.ok(TOOL, schematic=str(bench.path), items=items, stub_length=2.54)
    assert [(c["x"], c["net"]) for c in bench_ok["connected"]] == [(50.8, "A"), (71.12, "B")]


async def test_net_safety_covers_placement_and_connections(bench: Bench) -> None:
    bench.sheet.wire((40.64, 46.99), (60.96, 46.99))
    bench.sheet.label("SIG", (40.64, 46.99))
    items = [part("R", 50.8, "R1", _1="OTHER")]
    error = await bench.fail(TOOL, items=items)
    assert error["kind"] == "plan_blocked"
    assert [(r["index"], r["code"]) for r in error["reasons"]] == [(0, "net_merge")]
    items[0]["nets"] = {"1": "SIG", "9": "X"}
    error = await bench.fail(TOOL, items=items)
    assert [p["number"] for p in error["failed_items"][0]["available_pins"]] == ["1", "2"]
    items[0]["nets"] = {"1": "SIG", "2": "X"}
    body = await bench.ok(TOOL, items=items)
    assert [c["note"] for c in body["connected"]] == ["already_connected", None]
    assert await bench.nets() == {"/SIG": {"R1.1"}, "/X": {"R1.2"}}


async def test_facing_labels(bench: Bench) -> None:
    items = [
        {**part("R", 50.8, "R1", _2="N"), "rotation": 90},
        {**part("R", 66.04, "R2", _1="N"), "rotation": 90},
    ]
    body = await bench.ok(TOOL, items=items, reuse_facing_labels=True, auto_position_fields=True)
    assert [c["note"] for c in body["connected"]] == [None, "wired_to_existing_label"]
    assert await bench.nets() == {"/N": {"R1.2", "R2.1"}}
