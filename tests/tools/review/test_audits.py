# SPDX-License-Identifier: Apache-2.0
"""Decoupling, pull-ups, supply rails and BOM data."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.safety import kicad_lock_path
from open_kicad_mcp.kicad.sexpr import build
from tests.helpers import Tools

from .circuits import audited, clean, place, tree
from .conftest import Reviewer, codes

AUDITS = ["audit_decoupling", "audit_connections", "audit_power_rails", "check_bom_health"]


@pytest.mark.parametrize("tool", AUDITS)
async def test_clean_circuit_has_no_findings(review: Reviewer, tool: str) -> None:
    path = clean(review.folder / "p", major=review.major).write()
    body = await review.ok(tool, path, schematic_scope="hierarchy")
    assert (body["findings"], body["diagnostics"], body["status"]) == ([], [], "complete")
    assert body["coverage"]["subject_parts"] == 7
    assert all(entry["reason"] for entry in body["not_checked"])


async def test_scn_sc_rev_001(review: Reviewer) -> None:
    path = audited(review.folder / "p", major=review.major).write()
    body = await review.ok("audit_decoupling", path)
    assert (body["total_power_pins"], body["pass_count"]) == (2, 1)
    assert body["pcb_distance_checked"] is False
    (finding,) = body["findings"]
    assert (finding["code"], finding["severity"]) == ("missing_decoupling", "error")
    assert finding["pin"] == {"reference": "U1", "pin": "2", "pin_name": "VDDA"}
    assert (finding["net"], finding["sheet_path"]) == ("/VDDA", "/")
    assert finding["location"] == {"x": 93.98, "y": 55.88}


async def test_scn_sc_rev_002(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major)
    body = await review.ok("audit_decoupling", design.write())
    assert all(f["references"] == ["U1"] for f in body["findings"])
    unit = design.root.symbols[0].node.find("dnp")
    assert unit is not None
    unit.set(0, "yes")
    body = await review.ok("audit_decoupling", design.write())
    assert (body["total_power_pins"], body["findings"]) == (0, [])


async def test_named_power_pins_are_an_option(review: Reviewer) -> None:
    path = audited(review.folder / "p", major=review.major, J1={"2": "VBUS_IN"}).write()
    body = await review.ok("audit_decoupling", path, include_named_power_pins=True)
    assert {f["pin"]["pin_name"] for f in body["findings"]} == {"VDDA", "VBUS"}


async def test_unfitted_capacitor_does_not_count(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major)
    part = next(s for s in design.root.symbols if s.references == ("C1",))
    flag = part.node.find("dnp")
    assert flag is not None
    flag.set(0, "yes")
    body = await review.ok("audit_decoupling", design.write())
    assert {f["pin"]["pin_name"] for f in body["findings"]} == {"VCC", "VDDA"}


async def test_lone_power_pin_is_declared(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major, R9={"1": "OTHER"})
    body = await review.ok("audit_decoupling", design.write())
    reasons = {e["check"]: e["reason"] for e in body["not_checked"]}
    assert body["total_power_pins"] == 1
    assert "U1.2" in reasons["power_pins_without_connection"]


async def test_scn_sc_rev_003(review: Reviewer) -> None:
    design = tree(review.folder / "p", major=review.major)
    design.write()
    body = await review.ok("audit_decoupling", design.sheets["ch.kicad_sch"].path)
    assert (body["total_power_pins"], body["pass_count"]) == (4, 4)
    assert body["coverage"]["subject_parts"] == 4


async def test_scn_sc_rev_004(review: Reviewer) -> None:
    folder = review.folder
    path = audited(folder / "a", major=review.major).write()
    body = await review.ok("audit_connections", path)
    (finding,) = codes(body, "missing_i2c_pullup")
    assert (finding["pin"]["pin_name"], finding["net"]) == ("SCL", "/SCL")
    assert body["checked_nets"] == {"i2c": 2, "reset": 1}
    for name, net in (("b", "ELSEWHERE"), ("c", "GND")):
        path = audited(folder / name, major=review.major, R1={"1": net}).write()
        body = await review.ok("audit_connections", path)
        found = {f["pin"]["pin_name"] for f in codes(body, "missing_i2c_pullup")}
        assert found == {"SDA", "SCL"}


async def test_scn_sc_rev_005(review: Reviewer) -> None:
    path = audited(review.folder / "p", major=review.major).write()
    (finding,) = codes(await review.ok("audit_connections", path), "missing_reset_pullup")
    assert (finding["net"], finding["pin"]["pin"], finding["severity"]) == ("/NRST", "6", "warning")


async def test_scn_sc_rev_006(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major, U1={"5": ""}, J1={"2": ""})
    design.root.items = [
        i for i in design.root.items if not (i.head == "label" and i.get(0) in ("", None))
    ]
    design.root.wire((93.98, 71.12), (45.72, 104.14))
    body = await review.ok("audit_connections", design.write())
    (finding,) = codes(body, "missing_i2c_pullup")
    assert finding["net"].startswith("Net-(")
    listed = {e["check"] for e in body["not_checked"]}
    assert not {"led_series_resistor", "floating_inputs", "shorted_outputs"} & listed


async def test_resistor_pack_pulls_only_its_own_pair(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major)
    pack = {"1": "SCL", "4": "OTHER", "2": "NRST", "3": "+3V3"}
    place(design.root, "PACK", "RN1", (152.4, 50.8), pack)
    body = await review.ok("audit_connections", design.write())
    assert [f["code"] for f in body["findings"]] == ["missing_i2c_pullup"]


async def test_pull_up_to_an_unnamed_regulator_output(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major, R1={"1": "SENSE"})
    place(design.root, "LDO", "U2", (152.4, 50.8), {"1": "+5V", "2": "GND", "3": "SENSE"})
    body = await review.ok("audit_connections", design.write())
    assert [f["net"] for f in codes(body, "missing_i2c_pullup")] == ["/SCL"]


async def test_scn_sc_rev_007(review: Reviewer) -> None:
    design = audited(review.folder / "p", major=review.major)
    body = await review.ok("audit_power_rails", design.write())
    found = {(f["net"], f["code"]): f["severity"] for f in body["findings"]}
    assert found["+5V", "rail_without_bulk_capacitor"] == "warning"
    assert found["+5V", "rail_without_test_point"] == "info"
    assert all("GND" not in net for net, _ in found)
    assert "GND" not in {r["net"] for r in body["rails"]}
    place(design.root, "C", "C6", (76.2, 50.8), {"1": "+5V", "2": "GND"}, value="10uF")
    body = await review.ok("audit_power_rails", design.write())
    assert ("+5V", "rail_without_bulk_capacitor") not in {
        (f["net"], f["code"]) for f in body["findings"]
    }
    path = audited(review.folder / "q", major=review.major, C5={"1": "OTHER"}).write()
    body = await review.ok("audit_power_rails", path)
    errors = {(f["net"], f["code"]) for f in body["findings"] if f["severity"] == "error"}
    assert ("+5V", "rail_without_capacitor") in errors


async def test_scn_sc_rev_008(review: Reviewer) -> None:
    results: list[tuple[int, float | None, list[str]]] = []
    for value in ("4u7 16V", "22µF", "big"):
        design = audited(review.folder / value[:2], major=review.major, C5={"1": "OTHER"})
        place(design.root, "C", "C6", (76.2, 50.8), {"1": "+5V", "2": "GND"}, value=value)
        body = await review.ok("audit_power_rails", design.write())
        rail = next(r for r in body["rails"] if r["net"] == "+5V")
        unparsed = [f["references"] for f in codes(body, "unparsed_capacitor_value")]
        results.append((rail["bulk_capacitor_count"], rail["max_capacitance_uf"], unparsed))
    assert results == [(0, 4.7, []), (1, 22.0, []), (0, None, [["C6"]])]


async def test_file_scope_reports_only_rails_of_the_sheet(review: Reviewer) -> None:
    design = tree(review.folder / "p", major=review.major)
    pw = design.sheets["pw.kicad_sch"]
    place(pw, "C", "C2", (76.2, 50.8), {"1": "+5V", "2": "GND"}, value="1u")
    place(pw, "TP", "TP1", (101.6, 50.8), {"1": "+5V"})
    root = design.write()
    body = await review.ok("audit_power_rails", design.sheets["ch.kicad_sch"].path)
    assert [r["net"] for r in body["rails"]] == ["+3V3"]
    body = await review.ok("audit_power_rails", root, schematic_scope="hierarchy")
    assert {r["net"]: r["test_points"] for r in body["rails"]} == {"+3V3": [], "+5V": ["TP1"]}


async def test_scn_sc_rev_011(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
    design = audited(tmp_path / "p")
    design.root.symbols.clear()
    root, footprint = design.root, {"Footprint": "lib:X"}
    root.power("GND", (25.4, 25.4))
    place(root, "MCU", "U1", (101.6, 50.8), {}, fields=footprint)
    place(root, "MCU", "U2", (152.4, 50.8), {}, fields={**footprint, "LCSC": "C1"})
    place(root, "R", "R1", (50.8, 50.8), {}, fields={"Footprint": "~"})
    place(root, "C", "C1", (63.5, 50.8), {}, value="~", fields=footprint)
    place(root, "MCU", "U9", (203.2, 50.8), {}, fields=footprint, dnp=True)
    place(root, "R", "H1", (76.2, 50.8), {}, in_bom=False)
    path = str(design.write())
    body = await tools.ok("check_bom_health", schematic=path, require_part_number="ics")
    found = {(f["code"], *f["references"]): f["severity"] for f in body["findings"]}
    assert found == {
        ("missing_part_number", "U1"): "warning",
        ("missing_footprint", "R1"): "error",
        ("missing_value", "C1"): "warning",
    }
    assert body["total_parts"] == 4
    counters = ("missing_value", "missing_footprint", "missing_part_number")
    assert [body[name] for name in counters] == [1, 1, 1]
    body = await tools.ok("check_bom_health", schematic=path)
    missing = {f["references"][0] for f in codes(body, "missing_part_number")}
    assert missing == {"U1", "R1", "C1"}


async def test_scn_sc_rev_012(review: Reviewer) -> None:
    design = tree(review.folder / "p", major=review.major)
    root = design.write()
    for tool in ("audit_decoupling", "check_bom_health"):
        body = await review.ok(tool, root, schematic_scope="hierarchy")
        # The root is an instance too.
        assert body["coverage"]["sheet_instances"] == 4
        assert body["status"] == "complete"
        error = await review.fail(tool, root, schematic_scope="tree")
        assert error["kind"] == "invalid_argument"
        child = design.sheets["ch.kicad_sch"].path
        error = await review.fail(tool, child, schematic_scope="hierarchy")
        assert (error["kind"], error["reason"]) == ("invalid_argument", "not_root_sheet")
    design.sheets["pw.kicad_sch"].path.unlink()
    for tool in ("audit_decoupling", "check_bom_health"):
        body = await review.ok(tool, root, schematic_scope="hierarchy")
        assert body["status"] == "partial"
        assert "sheet_missing" in {d["code"] for d in body["diagnostics"]}


async def test_flags_of_a_sheet_apply_to_its_parts(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
    design = tree(tmp_path / "p")
    for item in design.root.items:
        if item.head == "sheet":
            item.append(build("dnp", True))
    body = await tools.ok(
        "check_bom_health", schematic=str(design.write()), schematic_scope="hierarchy"
    )
    assert body["total_parts"] == 1


async def test_nothing_to_judge_is_a_failed_audit(review: Reviewer) -> None:
    design = clean(review.folder / "p", major=review.major)
    design.root.symbols.clear()
    design.root.items.clear()
    path = design.write()
    for tool in AUDITS:
        body = await review.ok(tool, path)
        assert (body["status"], body["findings"]) == ("failed", []), tool


async def test_open_design_is_mentioned(review: Reviewer) -> None:
    path = clean(review.folder / "p", major=review.major).write()
    kicad_lock_path(path).write_text("{}")
    body = await review.ok("check_bom_health", path)
    assert "open_in_kicad" in {w["code"] for w in body["warnings"]}


async def test_audits_need_kicad_cli(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
    path = clean(tmp_path / "p").write()
    error = await tools.fail("audit_decoupling", schematic=str(path))
    assert error["kind"] == "external_tool_failed"
