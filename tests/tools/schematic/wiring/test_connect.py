# SPDX-License-Identifier: Apache-2.0
"""Pins onto nets, pins to pins, and connector to connector."""

from __future__ import annotations

from typing import Any

from .conftest import Bench
from .test_wires import ends

Json = dict[str, Any]
BATCH = "batch_connect_to_net"


def codes(body: Json) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def pin(reference: str, number: str, **more: Any) -> Json:
    return {"reference": reference, "pin": number, **more}


async def test_scn_sc_sch_068_auto_direction(bench: Bench) -> None:
    bench.sheet.symbol("R", "D1", (71.12, 50.8), 90)
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    body = await bench.ok("connect_to_net", net="LED_K", label_type="net_label", **pin("D1", "1"))
    assert body["direction"] == "left"
    assert ends(body["wire"]) == (67.31, 50.8, 64.77, 50.8)
    assert (body["item"]["x"], body["item"]["rotation"]) == (64.77, 180)
    body = await bench.ok("connect_to_net", net="TOP", stub_length=5.08, **pin("R1", "1"))
    assert (body["direction"], body["item"]["rotation"]) == ("up", 0)
    assert body["item"]["y"] == 41.91
    assert body["pin"] == {"reference": "R1", "pin": "1", "x": 50.8, "y": 46.99}
    assert await bench.nets() == {"/LED_K": {"D1.1"}, "/TOP": {"R1.1"}}
    if bench.runner:
        assert (await bench.erc()).count("pin_not_connected") == 2


async def test_scn_sc_sch_069_point_form(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    point = {"net": "N", "x": 200, "y": 200}
    assert await bench.reasons("connect_to_net", **point) == ["floating_anchor"]
    body = await bench.ok("connect_to_net", **point, allow_floating=True)
    assert body["direction"] == "right"
    assert body["pin"] is None
    assert (body["item"]["x"], body["item"]["y"]) == (202.54, 200)
    for form in ({"reference": "R1"}, {}):
        error = await bench.fail("connect_to_net", net="N", **form)
        assert error["kind"] == "invalid_argument"
    error = await bench.fail("connect_to_net", net="N", stub_length=2, **pin("R1", "1"))
    assert (error["field"], error["reason"]) == ("stub_length", "off_grid")
    shaped = {"shape": "output", "label_type": "net_label"}
    error = await bench.fail("connect_to_net", net="N", **shaped, **pin("R1", "1"))
    assert error["reason"] == "shape_not_allowed"


async def test_scn_sc_sch_070_auto_kind(bench: Bench) -> None:
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("R", "R3", (50.8, 50.8))
    child.glabel("SDA", (50.8, 54.61))
    bench.sheet.box("A", child, (101.6, 50.8))
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (71.12, 50.8))
    bench.sheet.power("+3V3", (81.28, 81.28))
    body = await bench.ok("connect_to_net", net="SDA", **pin("R1", "1"))
    assert body["label_type"] == body["item"]["kind"] == "global_label"
    body = await bench.ok("connect_to_net", net="+3V3", **pin("R2", "1"))
    assert body["label_type"] == "power_symbol"
    assert body["item"]["reference"].startswith("#PWR")
    assert await bench.nets() == {"SDA": {"R1.1", "R3.2"}, "+3V3": {"R2.1"}}


async def test_scn_sc_sch_071_idempotence(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    first = await bench.ok("connect_to_net", net="NET_A", **pin("R1", "1"))
    again = await bench.ok("connect_to_net", net="NET_A", **pin("R1", "1"))
    assert again["changed"] is False
    assert again["wire"] is None
    assert again["item"]["uuid"] == first["item"]["uuid"]
    assert await bench.reasons("connect_to_net", net="NET_B", **pin("R1", "1")) == ["net_merge"]


async def test_scn_sc_sch_072_other_directions(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8), 90)  # pin 2 at (54.61, 50.8)
    bench.sheet.symbol("R", "R2", (57.15, 54.61))  # pin 1 at (57.15, 50.8)
    target = pin("R1", "2")
    error = await bench.fail("connect_to_net", net="N", direction="right", **target)
    reason = error["reasons"][0]
    assert (reason["code"], reason["item"]["reference"]) == ("unintended_contact", "R2")
    body = await bench.ok("connect_to_net", net="N", **target)
    assert body["direction"] in ("up", "down")
    assert body["item"]["rotation"] == 0
    assert await bench.nets() == {"/N": {"R1.2"}}


def three_parts(bench: Bench) -> list[Json]:
    bench.sheet.symbol("IC", "U1", (50.8, 50.8))
    bench.sheet.symbol("R", "R1", (101.6, 50.8))
    bench.sheet.symbol("R", "R2", (127, 50.8))
    return [
        pin("R1", "1", net="NET_A"),
        pin("R2", "1", net="NET_A"),
        pin("U1", "5", net="NET_B"),
    ]


async def test_scn_sc_sch_073_batch_labels(bench: Bench) -> None:
    items = three_parts(bench)
    body = await bench.ok(BATCH, items=items)
    assert [(c["item"]["x"], c["item"]["y"], c["item"]["rotation"]) for c in body["connected"]] == [
        (101.6, 46.99, 90),
        (127, 46.99, 90),
        (43.18, 60.96, 180),
    ]
    assert [(n["net"], n["count"], n["label_type"]) for n in body["nets"]] == [
        ("NET_A", 2, "net_label"),
        ("NET_B", 1, "net_label"),
    ]
    assert await bench.nets() == {"/NET_A": {"R1.1", "R2.1"}, "/NET_B": {"U1.5"}}


async def test_scn_sc_sch_073_075_stubs_replace(bench: Bench) -> None:
    items = three_parts(bench)
    body = await bench.ok(BATCH, items=items, stub_length=2.54)
    assert all(c["wire"] for c in body["connected"])
    again = await bench.ok(BATCH, items=items, stub_length=2.54)
    assert again["changed"] is False
    assert {c["note"] for c in again["connected"]} == {"already_connected"}
    new = [{**i, "net": "NET_C"} for i in items]
    assert await bench.reasons(BATCH, items=new, stub_length=2.54) == ["net_merge"] * 3
    body = await bench.ok(BATCH, items=new, stub_length=2.54, replace=True)
    assert sorted(r["kind"] for r in body["removed"]) == ["label"] * 3 + ["wire"] * 3
    assert await bench.nets() == {"/NET_C": {"R1.1", "R2.1", "U1.5"}}


async def test_scn_sc_sch_075_dedupe_and_facing(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8), 90)  # pin 2 at (54.61, 50.8)
    bench.sheet.symbol("R", "R2", (66.04, 50.8), 90)  # pin 1 at (62.23, 50.8)
    body = await bench.ok(BATCH, net="N", pins=[pin("R1", "1"), pin("R1", "1")])
    assert [c["note"] for c in body["connected"]] == [None, "deduped"]
    facing = [pin("R1", "2", net="NET_D"), pin("R2", "1", net="NET_D")]
    body = await bench.ok(BATCH, items=facing, reuse_facing_labels=True)
    assert [c["note"] for c in body["connected"]] == [None, "wired_to_existing_label"]
    assert ends(body["connected"][1]["wire"]) == (62.23, 50.8, 54.61, 50.8)
    assert (await bench.nets())["/NET_D"] == {"R1.2", "R2.1"}


async def test_scn_sc_sch_074_batch_net_safety(bench: Bench) -> None:
    for i in range(5):
        bench.sheet.symbol("R", f"R{i + 1}", (50.8 + 10.16 * i, 50.8))
    bench.sheet.wire((76.2, 44.45), (66.04, 44.45))
    bench.sheet.label("GND", (66.04, 44.45))
    pins = [pin(f"R{i + 1}", "1") for i in range(5)]
    error = await bench.fail(BATCH, net="SIG", pins=pins, stub_length=2.54)
    assert error["kind"] == "plan_blocked"
    assert {r["index"] for r in error["reasons"]} == {2}
    assert {r["target"]["reference"] for r in error["reasons"]} == {"R3"}


async def test_scn_sc_sch_076_pwr_flag_warning(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    body = await bench.ok(BATCH, items=[pin("R1", "1", net="+3V3")], label_type="net_label")
    assert codes(body) == ["power_net_without_pwr_flag"]
    assert "+3V3" in body["warnings"][0]["message"]


async def test_scn_sc_sch_076_flagged_supply(bench: Bench) -> None:
    bench.sheet.symbol("R", "R2", (50.8, 50.8))
    bench.sheet.symbol("R", "R3", (71.12, 50.8))
    bench.sheet.power("PWR_FLAG", (91.44, 50.8))
    bench.sheet.label("+3V3", (91.44, 50.8))
    items = [pin("R2", "1", net="+3V3"), pin("R3", "1", net="VIN_SENSE")]
    assert (await bench.ok(BATCH, items=items, label_type="net_label"))["warnings"] == []


async def test_batch_refuses_unknown_pins_and_mixed_forms(bench: Bench) -> None:
    items = three_parts(bench)
    error = await bench.fail(BATCH, items=[*items, pin("R1", "9", net="X")])
    assert error["kind"] == "not_found"
    assert [p["number"] for p in error["failed_items"][0]["available_pins"]] == ["1", "2"]
    assert (await bench.fail(BATCH, items=items, net="X"))["kind"] == "invalid_argument"
    twice = [items[0], {**items[0], "net": "OTHER"}]
    assert await bench.reasons(BATCH, items=twice) == ["net_merge"]


async def test_connecting_a_pin_with_a_no_connect_flag_warns(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.no_connect((50.8, 46.99))
    body = await bench.ok("connect_to_net", net="N", **pin("R1", "1"))
    assert codes(body) == ["no_connect_on_pin"]


async def test_scn_sc_sch_077_pin_to_pin(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (76.2, 43.18), 180)  # pin 1 at (76.2, 46.99)
    body = await bench.ok("connect_pins", **{"from": pin("R1", "2"), "to": pin("R2", "1")})
    assert (body["route"], body["from"]["reference"], body["to"]["pin"]) == ("hv", "R1", "1")
    assert [ends(w) for w in body["wires"]] == [
        (50.8, 54.61, 76.2, 54.61),
        (76.2, 54.61, 76.2, 46.99),
    ]
    assert await bench.joined() == {frozenset({"R1.2", "R2.1"})}


async def test_scn_sc_sch_077_blocked_routes(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (76.2, 50.8))
    # Horizontal first passes R2's other pin, vertical first R1's.
    pair = {"from": pin("R1", "2"), "to": pin("R2", "1")}
    error = await bench.fail("connect_pins", **pair)
    touched = {(r["code"], r["item"]["reference"]) for r in error["reasons"]}
    assert touched == {("unintended_contact", "R1"), ("unintended_contact", "R2")}


async def test_connected_pins_change_nothing(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 54.61))
    bench.sheet.symbol("R", "R2", (71.12, 54.61))
    bench.sheet.wire((50.8, 50.8), (71.12, 50.8))
    pair = {"from": pin("R1", "1"), "to": pin("R2", "1")}
    body = await bench.ok("connect_pins", **pair)
    assert body["changed"] is False
    assert body["wires"] == []


async def test_names_that_differ_are_not_joined(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 54.61))
    bench.sheet.symbol("R", "R2", (71.12, 54.61))
    bench.sheet.label("A", (50.8, 50.8))
    bench.sheet.label("B", (71.12, 50.8))
    pair = {"from": pin("R1", "1"), "to": pin("R2", "1")}
    assert await bench.reasons("connect_pins", **pair) == ["net_merge"]


async def test_scn_sc_sch_078_point_to_point(bench: Bench) -> None:
    bench.sheet.wire((20.32, 40.64), (40.64, 40.64))
    bench.sheet.wire((30.48, 50.8), (20.32, 50.8))
    ends_ = {"from": {"x": 10.16, "y": 10.16}, "to": {"x": 30.48, "y": 20.32}, "route": "hv"}
    body = await bench.ok("connect_pins", **ends_)
    assert [ends(w) for w in body["wires"]] == [
        (10.16, 10.16, 30.48, 10.16),
        (30.48, 10.16, 30.48, 20.32),
    ]
    middle = {"from": {"x": 30.48, "y": 50.8}, "to": {"x": 30.48, "y": 40.64}}
    body = await bench.ok("connect_pins", **middle)
    assert body["route"] == "straight"
    assert body["wires_split"] == 1
    assert body["junctions_added"] == [{"x": 30.48, "y": 40.64}]


def row(bench: Bench) -> None:
    for i in range(4):
        bench.sheet.symbol("R", f"R{i + 1}", (50.8 + 12.7 * i, 50.8))


async def test_scn_sc_sch_079_batch_pairs(bench: Bench) -> None:
    row(bench)
    pairs = [
        {"from": pin("R1", "1"), "to": pin("R2", "1")},
        {"from": pin("R3", "2"), "to": pin("R4", "2")},
    ]
    body = await bench.ok("batch_connect_pins", connections=pairs)
    assert body["connected_count"] == 2
    joined = {frozenset({"R1.1", "R2.1"}), frozenset({"R3.2", "R4.2"})}
    assert await bench.joined() == joined


async def test_scn_sc_sch_079_crossing_pairs(bench: Bench) -> None:
    row(bench)
    pairs = [
        {"from": pin("R1", "1"), "to": {"x": 63.5, "y": 40.64}, "route": "vh"},
        {"from": {"x": 50.8, "y": 35.56}, "to": {"x": 50.8, "y": 43.18}},
    ]
    error = await bench.fail("batch_connect_pins", connections=pairs)
    assert error["kind"] == "plan_blocked"
    assert {r["index"] for r in error["reasons"]} == {1}


async def test_scn_sc_sch_080_passthrough(bench: Bench) -> None:
    bench.sheet.symbol("IC", "J1", (50.8, 50.8))
    bench.sheet.symbol("ASYM", "J2", (101.6, 50.8))
    tool = {"source_reference": "J1", "target_reference": "J2", "net_prefix": "CSI"}
    body = await bench.ok("connect_passthrough", **tool)
    assert body["connected_count"] == 4
    assert body["unmatched_pins"] == ["5", "6", "7"]
    assert body["already_connected"] == []
    expected = {f"/CSI_{i}": {f"J1.{i}", f"J2.{i}"} for i in range(1, 5)}
    assert await bench.nets() == expected
    again = await bench.ok("connect_passthrough", **tool)
    assert again["changed"] is False
    assert again["already_connected"] == ["1", "2", "3", "4"]


async def test_passthrough_offset_and_subset(bench: Bench) -> None:
    bench.sheet.symbol("IC", "J1", (50.8, 50.8))
    bench.sheet.symbol("IC", "J2", (101.6, 50.8))
    both = {"source_reference": "J1", "target_reference": "J2"}
    body = await bench.ok("connect_passthrough", **both, pin_offset=10, pins=["2", "1"])
    assert [(c["pin"], c["net"]) for c in body["connected"]] == [("1", "PIN_11"), ("2", "PIN_12")]
    assert (await bench.fail("connect_passthrough", **{**both, "target_reference": "J9"}))[
        "kind"
    ] == "not_found"
