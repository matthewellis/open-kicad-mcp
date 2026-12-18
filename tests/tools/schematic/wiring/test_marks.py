# SPDX-License-Identifier: Apache-2.0
"""Power symbols, no-connect flags and junctions."""

from __future__ import annotations

import pytest

from .conftest import Bench


async def test_scn_sc_sch_063_power_symbols(bench: Bench) -> None:
    body = await bench.ok("add_power_symbol", net="GND", x=50.1, y=50)
    gnd = body["added"][0]
    assert (gnd["reference"], gnd["x"], gnd["y"]) == ("#PWR01", 49.53, 49.53)
    items = [{"net": "+3V3", "x": 60.96, "y": 50.8}, {"net": "WEIRD_NET", "x": 71.12, "y": 50.8}]
    error = await bench.fail("add_power_symbol", symbols=items)
    assert error["kind"] == "not_found"
    assert "suggestions" in error
    assert error["failed_items"][0]["index"] == 1
    body = await bench.ok("add_power_symbol", symbols=items[:1])
    assert (body["added"][0]["reference"], body["added"][0]["value"]) == ("#PWR02", "+3V3")
    assert body["outcome"]["status"] == "complete"


async def test_scn_sc_sch_064_power_symbol_on_a_pin(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    body = await bench.ok("add_power_symbol", net="GND", reference="R1", pin="2")
    assert (body["added"][0]["x"], body["added"][0]["y"]) == (50.8, 54.61)
    assert await bench.nets() == {"GND": {"R1.2"}}


async def test_scn_sc_sch_007_power_numbers_for_the_project(bench: Bench) -> None:
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("GND", "#PWR01", (50.8, 50.8))
    bench.sheet.box("A", child, (101.6, 50.8))
    for y, (net, number) in enumerate(
        (("GND", "#PWR02"), ("GND", "#PWR03"), ("PWR_FLAG", "#FLG01"))
    ):
        body = await bench.ok("add_power_symbol", net=net, x=50.8, y=50.8 + 10.16 * y)
        assert body["added"][0]["reference"] == number


async def test_power_symbol_keeps_its_designator_and_mirror(bench: Bench) -> None:
    """A rebuilt design keeps its #PWR numbers; mirror is written like a component's."""
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    body = await bench.ok(
        "add_power_symbol", net="GND", reference="R1", pin="2", designator="#PWR07", mirror="y"
    )
    kept = body["added"][0]
    assert (kept["reference"], kept["mirror"], kept["x"], kept["y"]) == ("#PWR07", "y", 50.8, 54.61)
    assert "(mirror y)" in bench.path.read_text("utf-8")
    assert await bench.nets() == {"GND": {"R1.2"}}
    items = [
        {"net": "+3V3", "x": 60.96, "y": 50.8, "designator": "#PWR03", "mirror": "x"},
        {"net": "+3V3", "x": 71.12, "y": 50.8},
        {"net": "PWR_FLAG", "x": 81.28, "y": 50.8, "designator": "#FLG05"},
    ]
    body = await bench.ok("add_power_symbol", symbols=items)
    got = [(a["reference"], a["mirror"]) for a in body["added"]]
    assert got == [("#PWR03", "x"), ("#PWR01", "none"), ("#FLG05", "none")]

    error = await bench.fail("add_power_symbol", net="GND", x=91.44, y=50.8, designator="#PWR07")
    assert (error["kind"], error["reason"]) == ("conflict", "reference_in_use")
    twice = [
        {"net": "GND", "x": 91.44, "y": 50.8 + 10.16 * i, "designator": "#PWR09"} for i in (0, 1)
    ]
    error = await bench.fail("add_power_symbol", symbols=twice)
    assert error["reason"] == "reference_in_use"
    error = await bench.fail("add_power_symbol", net="GND", x=91.44, y=50.8, designator="R5")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "bad_reference")
    error = await bench.fail("add_power_symbol", symbols=items[1:2], mirror="x")
    assert error["reason"] == "one_form_required"


async def test_scn_sc_sch_010_ownership(bench: Bench) -> None:
    bench.write()
    stray = bench.folder / "stray.kicad_sch"
    stray.write_bytes(bench.path.read_bytes())
    error = await bench.fail("add_power_symbol", sheet=stray, net="GND", x=50.8, y=50.8)
    assert (error["kind"], error["reason"]) == ("conflict", "no_unique_project_owner")
    stray.unlink()
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.write()
    text = bench.path.read_text("utf-8").replace(
        f'(path "/{bench.sheet.uuid}"', '(path "/00000000-0000-4000-8000-000000000000"'
    )
    bench.path.write_text(text, "utf-8")
    error = await bench.fail("add_power_symbol", net="GND", x=60.96, y=50.8)
    assert (error["kind"], error["reason"]) == ("stale_target", "stale_instance_metadata")


async def test_scn_sc_inv_sch_035_local_power(bench: Bench) -> None:
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (50.8, 50.8))
    bench.sheet.box("A", child, (101.6, 50.8))
    bench.write("local:LOC") if bench.major >= 10 else bench.write()
    local = {"net": "+3V3", "reference": "R1", "pin": "1", "power_scope": "local"}
    if bench.major < 10:
        error = await bench.fail("add_power_symbol", sheet=child.path, **local, lib_id="lib:LOC")
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_local_power")
        return
    body = await bench.ok("add_power_symbol", sheet=child.path, **local, lib_id="lib:LOC")
    assert body["added"][0]["power_scope"] == "local"
    await bench.ok("add_power_symbol", net="+3V3", reference="R2", pin="1")
    assert await bench.nets() == {"/A/+3V3": {"R1.1"}, "+3V3": {"R2.1"}}
    error = await bench.fail("add_power_symbol", sheet=child.path, **local)
    assert error["kind"] == "not_found"
    assert "lib_id" in error["hint"]


async def test_power_symbol_refusals(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.label("SIG", (50.8, 54.61))
    error = await bench.fail("add_power_symbol", net="X", lib_id="lib:R", x=50.8, y=71.12)
    assert error["reason"] == "not_a_power_symbol"
    on_pin = {"net": "GND", "reference": "R1", "pin": "2"}
    assert await bench.reasons("add_power_symbol", **on_pin) == ["net_merge"]


async def test_scn_sc_sch_065_no_connects(bench: Bench) -> None:
    bench.sheet.symbol("IC", "U1", (50.8, 50.8))
    bench.sheet.symbol("R", "R1", (71.12, 50.8))
    bench.sheet.wire((71.12, 46.99), (81.28, 46.99))
    bench.sheet.power("GND", (91.44, 50.8))
    bench.write()
    open_pins = (await bench.erc()).count("pin_not_connected") if bench.runner else 0
    pin = {"reference": "U1", "pin": "3"}
    body = await bench.ok("add_no_connect", **pin)
    assert (body["x"], body["y"], body["pin"]) == (43.18, 55.88, pin)
    if bench.runner:
        assert (await bench.erc()).count("pin_not_connected") == open_pins - 1
    again = await bench.ok("add_no_connect", **pin)
    assert again["changed"] is False
    assert again["uuid"] == body["uuid"]
    for target, code in (
        ({"x": 101.6, "y": 101.6}, "not_a_pin"),
        ({"reference": "R1", "pin": "1"}, "pin_connected"),
        ({"x": 91.44, "y": 50.8}, "power_symbol_pin"),
    ):
        assert await bench.reasons("add_no_connect", **target) == [code]
    assert (await bench.fail("delete_no_connect", x=101.6, y=101.6))["kind"] == "not_found"
    body = await bench.ok("delete_no_connect", **pin)
    assert body["deleted_count"] == 1
    assert body["not_found"] == []


async def test_scn_sc_sch_066_batch_no_connects(bench: Bench) -> None:
    bench.sheet.symbol("IC", "U1", (50.8, 50.8))
    bench.write()
    before = await bench.erc() if bench.runner else []
    items = [{"reference": "U1", "pin": p} for p in ("1", "2", "C", "99")]
    body = await bench.ok("batch_add_no_connects", items=items)
    assert [(f["pin"], f["x"], f["y"]) for f in body["added"]] == [
        ("1", 43.18, 50.8),
        ("2", 43.18, 53.34),
        ("3", 43.18, 55.88),
    ]
    failed = body["outcome"]["failed_items"]
    assert [f["index"] for f in failed] == [3]
    assert len(failed[0]["available_pins"]) == 7
    if bench.runner:
        after = await bench.erc()
        assert before.count("pin_not_connected") - after.count("pin_not_connected") == 3
    body = await bench.ok("batch_add_no_connects", items=items[:2])
    assert body["already_present"] == [0, 1]
    assert body["changed"] is False


async def test_scn_sc_x_010_partial_success(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    items = [{"x": 50.8, "y": 46.99}, {"x": 50.8, "y": 54.61}, {"x": 101.6, "y": 101.6}]
    body = await bench.ok("batch_add_no_connects", items=items)
    outcome = body["outcome"]
    assert (outcome["status"], outcome["completed"]) == ("partial", 2)
    assert [(f["index"], f["kind"]) for f in outcome["failed_items"]] == [(2, "not_found")]
    assert outcome["retry"]["scope"] == "failed_items"


async def test_scn_sc_sch_067_junctions(bench: Bench) -> None:
    bench.sheet.wire((40.64, 50.8), (60.96, 50.8))
    bench.sheet.wire((50.8, 50.8), (50.8, 60.96))
    bench.sheet.wire((40.64, 81.28), (60.96, 81.28))
    bench.sheet.wire((50.8, 71.12), (50.8, 91.44))
    bench.sheet.label("A", (40.64, 81.28))
    bench.sheet.label("B", (50.8, 71.12))
    body = await bench.ok("add_junction", x=50.8, y=50.8)
    assert len(body["added"]) == 1
    assert body["wires_split"] == 1
    assert body["warnings"] == []
    again = await bench.ok("add_junction", x=50.8, y=50.8)
    assert again["already_present"] == [{"x": 50.8, "y": 50.8}]
    assert again["changed"] is False
    error = await bench.fail("add_junction", positions=[{"x": 50.8, "y": 81.28}, {"x": 1}])
    assert error["kind"] == "invalid_argument"
    assert await bench.reasons("add_junction", x=50.8, y=81.28) == ["net_merge"]


async def test_junction_that_is_not_needed(bench: Bench) -> None:
    bench.sheet.wire((40.64, 50.8), (60.96, 50.8))
    body = await bench.ok("add_junction", x=50.8, y=50.8)
    assert [w["code"] for w in body["warnings"]] == ["junction_not_required"]


@pytest.mark.parametrize("form", [{}, {"x": 1}, {"x": 1, "y": 1, "reference": "R1", "pin": "1"}])
async def test_one_way_to_name_a_pin(bench: Bench, form: dict[str, object]) -> None:
    error = await bench.fail("add_no_connect", **form)
    assert error["kind"] == "invalid_argument"
