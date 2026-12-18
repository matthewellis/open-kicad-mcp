# SPDX-License-Identifier: Apache-2.0
"""The four label tools."""

from __future__ import annotations

from typing import Any

import pytest

from .conftest import Bench

Json = dict[str, Any]


def codes(body: Json) -> list[str]:
    return [w["code"] for w in body["warnings"]]


async def test_scn_sc_sch_057_labels(bench: Bench) -> None:
    for y in (50.8, 60.96, 71.12):
        bench.sheet.wire((50.8, y), (60.96, y))
    body = await bench.ok("add_schematic_net_label", net="SDA", x=60.96, y=50.8)
    added = body["added"][0]
    assert added["type"] == "net_label"
    assert added["shape"] is None
    assert added["attached_to"]["kind"] == "wire_end"
    assert added["attached_to"]["uuid"]
    items = [{"net": f"G{i}", "x": 60.96, "y": y} for i, y in enumerate((60.96, 71.12))]
    more = {"label_type": "global_label", "shape": "output"}
    body = await bench.ok("add_schematic_net_label", labels=items, **more)
    assert body["added_count"] == 2
    assert bench.path.read_text("utf-8").count("(shape output)") == 2
    at = {"x": 50.8, "y": 50.8, "net": "SDA"}
    for bad in (
        {"shape": "output"},
        {"shape": "weird", "label_type": "global_label"},
        {"shape": "round", "label_type": "global_label"},
        {"rotation": 45},
    ):
        error = await bench.fail("add_schematic_net_label", **at, **bad)
        assert error["kind"] == "invalid_argument"


async def test_scn_sc_sch_058_label_on_a_pin(bench: Bench) -> None:
    bench.sheet.symbol("IC", "U1", (50.8, 50.8))
    bench.sheet.label("VCC", (43.18, 60.96))
    child = bench.design.sheet("child.kicad_sch")
    child.wire((50.8, 50.8), (60.96, 50.8))
    bench.sheet.box("Child", child, (101.6, 50.8))
    body = await bench.ok("add_schematic_net_label", net="LEFT", reference="U1", pin="1")
    added = body["added"][0]
    assert (added["rotation"], added["justify"]) == (180, "right")
    assert added["attached_to"] == {"kind": "pin", "reference": "U1", "pin": "1", "uuid": None}
    body = await bench.ok("add_schematic_net_label", net="vcc", reference="U1", pin="2")
    assert codes(body) == ["case_variant"]
    assert "VCC" in body["warnings"][0]["message"]
    assert await bench.nets() == {"/LEFT": {"U1.1"}, "/vcc": {"U1.2"}, "/VCC": {"U1.5"}}
    body = await bench.ok(
        "add_schematic_net_label",
        sheet=child.path,
        net="SD_CLK",
        x=60.96,
        y=50.8,
        label_type="hierarchical_label",
        shape="input",
    )
    assert body["added"][0]["shape"] == "input"


async def test_scn_sc_sch_059_label_net_merge(bench: Bench) -> None:
    bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    bench.sheet.label("GND", (50.8, 50.8))
    label = {"net": "VCC", "x": 60.96, "y": 50.8}
    error = await bench.fail("add_schematic_net_label", **label)
    assert error["kind"] == "plan_blocked"
    assert error["reasons"][0]["code"] == "net_merge"
    assert set(error["reasons"][0]["nets"]) == {"GND", "VCC"}
    await bench.ok("add_schematic_net_label", **label, allow_net_merge=True)
    shorts = await bench.tools.ok("find_shorted_nets", schematic=str(bench.path))
    assert len(shorts["shorts"]) == 1


async def test_scn_sc_sch_060_label_deletion(bench: Bench) -> None:
    bench.sheet.label("SDA", (50.8, 50.8))
    bench.sheet.label("SDA", (60.96, 50.8))
    error = await bench.fail("delete_schematic_net_label", net="SDA")
    assert error["kind"] == "ambiguous_target"
    assert [(c["x"], c["y"]) for c in error["candidates"]] == [(50.8, 50.8), (60.96, 50.8)]
    body = await bench.ok("delete_schematic_net_label", net="SDA", x=50.8, y=50.8)
    assert body["deleted_count"] == 1
    error = await bench.fail("delete_schematic_net_label", net="SCL")
    assert error["kind"] == "not_found"
    items = [{"net": "SDA"}, {"net": "SCL"}]
    assert (await bench.fail("delete_schematic_net_label", labels=items))["kind"] == "not_found"
    body = await bench.ok("delete_schematic_net_label", labels=items, atomic=False)
    assert body["deleted_count"] == 1
    assert body["not_found"] == [1]


async def test_scn_sc_sch_061_label_edit(bench: Bench) -> None:
    bench.sheet.wire((50.8, 50.8), (60.96, 50.8))
    sda = bench.sheet.label("SDA", (60.96, 50.8))
    bench.sheet.label("SCL", (50.8, 71.12))
    bench.sheet.wire((50.8, 81.28), (60.96, 81.28))
    other = bench.sheet.glabel("SDA", (50.8, 81.28))
    here = {"net": "SDA", "x": 60.96, "y": 50.8}
    body = await bench.ok("edit_schematic_net_label", **here, rotation=180)
    assert (body["uuid"], body["justify"]) == (sda, "right")
    away = {"new_x": 60.96, "new_y": 55.88}
    assert await bench.reasons("edit_schematic_net_label", **here, **away) == ["label_detached"]
    body = await bench.ok("edit_schematic_net_label", **here, **away, allow_detach=True)
    assert (body["from"], body["rotation"]) == ({"x": 60.96, "y": 50.8}, 180)
    assert body["attached_to"]["kind"] == "none"
    target = {"net": "SDA", "label_type": "global_label"}
    body = await bench.ok("edit_schematic_net_label", **target, new_x=60.96, new_y=81.28)
    assert (body["uuid"], body["x"]) == (other, 60.96)
    error = await bench.fail("edit_schematic_net_label", net="SCL", shape="output")
    assert error["kind"] == "invalid_argument"
    assert (await bench.fail("edit_schematic_net_label", net="SCL"))["reason"] == "no_change"


async def test_scn_sc_sch_062_batch_label_edits(bench: Bench) -> None:
    for y in (50.8, 60.96):
        bench.sheet.wire((50.8, y), (60.96, y))
        bench.sheet.label("DATA", (60.96, y))
    clk = bench.sheet.label("CLK", (50.8, 71.12))
    items: list[Json] = [
        {"uuid": clk, "rotation": 90},
        {"net": "DATA", "x": 60.96, "y": 50.8, "rotation": 180},
    ]
    body = await bench.ok("batch_edit_schematic_net_labels", items=items)
    assert [(e["rotation"], e["justify"]) for e in body["edited"]] == [(90, "left"), (180, "right")]
    tool = "batch_edit_schematic_net_labels"
    missing = [items[0], {"net": "NOPE", "rotation": 0}]
    assert (await bench.fail(tool, items=missing))["kind"] == "not_found"
    error = await bench.fail(tool, items=[items[0], items[0]])
    assert error["reason"] == "duplicate_item"
    offset = {"net": "DATA", "dx": 2.54, "dy": 0}
    assert await bench.reasons(tool, offset=offset) == ["label_detached", "label_detached"]
    body = await bench.ok(tool, offset=offset, allow_detach=True)
    assert [(e["x"], e["from"]["x"]) for e in body["edited"]] == [(63.5, 60.96)] * 2


async def test_scn_sc_inv_sch_039_fields_and_directive(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    bench.sheet.symbol("R", "R2", (50.8, 58.42))
    bench.sheet.wire((50.8, 46.99), (50.8, 40.64))
    bench.sheet.power("+5V", (50.8, 40.64))
    body = await bench.ok(
        "add_schematic_net_label",
        net="MID",
        reference="R1",
        pin="2",
        label_type="global_label",
        rotation=0,
        fields={"Purpose": "sense"},
    )
    assert body["added"][0]["fields"] == {"Purpose": "sense"}
    body = await bench.ok(
        "add_schematic_net_label",
        label_type="directive",
        x=50.8,
        y=43.18,
        fields={"Net Class": "Power"},
    )
    assert codes(body) == ["undefined_net_class"]
    assert body["added"][0]["fields"] == {"Net Class": "Power"}
    assert body["added"][0]["shape"] == "round"
    assert (await bench.nets())["MID"] == {"R1.2", "R2.1"}
    if bench.runner:
        assert "undefined_netclass" in await bench.erc()


async def test_scn_sc_inv_sch_040_change_type(bench: Bench) -> None:
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("R", ("R1", "R2"), (50.8, 50.8))
    uuid = child.label("SIG", (50.8, 54.61))
    bench.sheet.box("A", child, (101.6, 50.8))
    bench.sheet.box("B", child, (101.6, 101.6), page="3")
    assert await bench.nets() == {"/A/SIG": {"R1.2"}, "/B/SIG": {"R2.2"}}
    tool = "edit_schematic_net_label"
    body = await bench.ok(tool, sheet=child.path, uuid=uuid, change_type="global")
    assert (body["uuid"], body["type"], body["shape"]) == (uuid, "global_label", "input")
    assert await bench.nets() == {"SIG": {"R1.2", "R2.2"}}
    body = await bench.ok(tool, sheet=child.path, uuid=uuid, change_type="text")
    assert (body["uuid"], body["type"]) == (uuid, "text")
    assert codes(body) == ["connection_removed"]
    assert await bench.nets() == {}


@pytest.mark.parametrize("kind", ["local", "global", "hierarchical", "directive", "textbox"])
async def test_every_change_of_type_loads_in_kicad(bench: Bench, kind: str) -> None:
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("R", "R1", (50.8, 50.8))
    uuid = child.label("SIG", (50.8, 54.61), 270, kind="hierarchical_label")
    bench.sheet.box("A", child, (101.6, 50.8), [("SIG", (101.6, 55.88))])
    body = await bench.ok(
        "edit_schematic_net_label", sheet=child.path, uuid=uuid, change_type=kind, rotation=0
    )
    assert body["uuid"] == uuid


async def test_change_to_global_does_not_join_other_nets(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    uuid = bench.sheet.label("SIG", (50.8, 54.61))
    child = bench.design.sheet("child.kicad_sch")
    child.symbol("R", "R2", (50.8, 50.8))
    child.glabel("SIG", (50.8, 54.61))
    child.label("OTHER", (50.8, 54.61))
    bench.sheet.box("A", child, (101.6, 50.8))
    before = await bench.nets()
    assert before["/SIG"] == {"R1.2"}
    body = await bench.ok("edit_schematic_net_label", uuid=uuid, change_type="global")
    assert body["type"] == "global_label"
    assert (await bench.nets())["SIG"] == {"R1.2", "R2.2"}


async def test_slash_in_a_label(bench: Bench) -> None:
    bench.sheet.symbol("R", "R1", (50.8, 50.8))
    body = await bench.ok("add_schematic_net_label", net="R/W", reference="R1", pin="1")
    assert body["added"][0]["net"] == "R/W"
    assert "R{slash}W" in bench.path.read_text("utf-8")
    body = await bench.ok("connect_to_net", net="R/W", reference="R1", pin="1")
    assert body["changed"] is False
