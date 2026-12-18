# SPDX-License-Identifier: Apache-2.0
"""run_drc and get_drc_violations scenarios."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.drc import check_board
from open_kicad_mcp.kicad.sexpr import build, sym
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import edit_project

from .fixtures import edit_board_file, track, uid, write_pair_project, zone

pytestmark = pytest.mark.kicad


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


async def test_clean_board(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    before = project.board.read_bytes()
    result = await tools.ok("run_drc", board=str(project.board))
    assert (result["status"], result["total_violations"]) == ("clean", 0), result
    assert result["unconnected_items"] == result["schematic_parity"] == 0
    assert result["categories_not_reported"] == []
    assert result["checked_source"] == "saved_file"
    assert result["kicad_cli_version"].startswith(f"{tools.major}.")
    assert project.board.read_bytes() == before


async def test_scn_sc_ver_006(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def unroute(doc: BoardDoc) -> None:
        for node in list(doc.root.find_all("segment")):
            doc.root.remove(node)

    edit_board_file(project.board, unroute)
    result = await tools.ok("run_drc", board=str(project.board))
    assert result["status"] == "violations"
    assert result["unconnected_items"] > 0
    for violation in result["violations"]:
        assert violation["rule"]
        assert all(i["ownership_status"] == "resolved" for i in violation["items"])
    first = result["violations"][0]
    assert first["category"] == "unconnected_items"
    assert first["items"][0]["owner"]["kind"] == "footprint"
    assert first["items"][0]["item_kind"] == "pad"


async def test_scn_sc_ver_007(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    project.schematic.unlink()
    result = await tools.ok("run_drc", board=str(project.board))
    assert result["schematic_parity"] is None
    assert result["status"] == "incomplete"
    assert result["categories_not_reported"] == ["schematic_parity"]
    diagnostic = result["schematic_parity_diagnostic"]
    assert diagnostic == {"expected_schematic": str(project.schematic), "exists": False}
    # Without parity there is nothing left to miss.
    result = await tools.ok("run_drc", board=str(project.board), schematic_parity=False)
    assert result["schematic_parity"] is None
    assert result["status"] == "clean"


async def test_scn_sc_ver_008(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def crowd(doc: BoardDoc) -> None:
        for i in range(21):
            track(doc, f"N{i}", (112, 106 + i * 0.15), (118, 106 + i * 0.15), width=0.1)

    edit_board_file(project.board, crowd)
    everything = await tools.ok("run_drc", board=str(project.board), limit=1000)
    assert everything["by_rule"]["clearance"] == 20
    assert everything["warning_count"] > 0
    result = await tools.ok("run_drc", board=str(project.board), limit=5)
    assert (result["shown"], result["truncated"]) == (5, True)
    assert result["filtered_count"] == everything["filtered_count"]
    errors = await tools.ok("run_drc", board=str(project.board), severity="error", limit=1000)
    assert errors["warning_count"] == 0
    assert {v["severity"] for v in errors["violations"]} == {"error"}
    assert errors["total_violations"] == everything["total_violations"]


async def test_scn_sc_ver_009(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def cut(doc: BoardDoc) -> None:
        part = next(f for f in doc.footprints() if reference_of(f) == "R1")
        stroke = build("stroke", build("width", 0.05), build("type", sym("solid")))
        slot = build(
            "fp_circle",
            build("center", -1, 1.6),
            build("end", -1, 2),
            stroke,
            build("fill", False),
            build("layer", "Edge.Cuts"),
            build("uuid", uid("slot")),
        )
        part.append(slot)
        track(doc, "X", (118, 101.2), (120, 101.2), name="near slot")
        track(doc, "Y", (112, 109.8), (118, 109.8), name="near outline")

    edit_board_file(project.board, cut)
    result = await tools.ok("run_drc", board=str(project.board), limit=1000)
    edges = [v for v in result["violations"] if v["rule"] == "copper_edge_clearance"]
    owners = [i["owner"] for v in edges for i in v["items"] if i["layer"] == "Edge.Cuts"]
    assert {(o["kind"], o["reference"]) for o in owners} == {("board", None), ("footprint", "R1")}


async def test_scn_sc_ver_011(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    corners = [(106.0, 106.5), (126.0, 106.5), (126.0, 109.0), (106.0, 109.0)]
    edit_board_file(project.board, lambda doc: void(zone(doc, "/GND", corners, "pour")))
    before = project.board.read_bytes()
    result = await tools.ok("run_drc", board=str(project.board))
    if tools.major >= 10:
        assert result["zones_refilled"]
        assert "Nothing was saved" in result["zone_refill_note"]
        assert "zones_unfilled" not in codes(result)
    else:
        # KiCad 9 cannot refill, and an unfilled zone has no copper to check.
        assert not result["zones_refilled"]
        assert result["status"] == "incomplete"
        assert "zones_unfilled" in codes(result)
    saved = await tools.ok("run_drc", board=str(project.board), refill_zones=False)
    assert saved["status"] == "incomplete"
    assert not saved["zones_refilled"]
    assert project.board.read_bytes() == before
    assert not list(project.board.parent.glob("*drc*"))


def void(_: object) -> None:
    return None


async def test_scn_sc_ver_012(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    report = tmp_path / "new" / "drc.json"
    result = await tools.ok("run_drc", board=str(project.board), limit=0, output=str(report))
    stored = json.loads(report.read_bytes())
    assert result["shown"] == 0
    assert len(stored["violations"]) == stored["total_violations"] > 0
    assert stored["board_revision"] == result["board_revision"]
    before = project.board.read_bytes()
    error = await tools.fail("run_drc", board=str(project.board), output=str(project.board))
    assert error["kind"] == "invalid_argument"
    assert project.board.read_bytes() == before


async def test_scn_sc_ver_013(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)

    def crowd(doc: BoardDoc) -> None:
        for i in range(71):
            x = round(106 + 0.2 * i, 3)
            track(doc, f"N{i}", (x, 107), (x, 108.5), width=0.1)

    edit_board_file(project.board, crowd)
    board, report = str(project.board), tmp_path / "r.json"
    fresh = await tools.ok("get_drc_violations", board=board, rules=["clearance"])
    assert fresh["shown"] == fresh["filtered_count"] == 70
    assert fresh["report_source"] == "fresh_run"
    errors = await tools.ok("get_drc_violations", board=board, severity="error")
    assert {v["severity"] for v in errors["violations"]} == {"error"}
    # The file holds everything, also when only errors were asked for.
    await tools.ok("run_drc", board=board, severity="error", limit=1, output=str(report))
    again = await tools.ok("get_drc_violations", board=board, from_report=str(report))
    assert again["report_source"] == "report_file"
    assert again["warning_count"] > 0
    assert again["shown"] == again["total_violations"] == fresh["total_violations"]
    page = await tools.ok(
        "get_drc_violations", board=board, from_report=str(report), offset=10, limit=5
    )
    assert page["violations"] == again["violations"][10:15]
    assert page["truncated"]

    edit_project(project, lambda d: d["board"]["design_settings"].update(okm=1))
    error = await tools.fail("get_drc_violations", board=board, from_report=str(report))
    assert error["kind"] == "stale_target"
    assert error["changed"] == ["project"]
    old = await tools.ok(
        "get_drc_violations", board=board, from_report=str(report), allow_stale_report=True
    )
    assert old["status"] == "incomplete"
    assert "stale_report" in codes(old)
    error = await tools.fail("get_drc_violations", board=board, from_report=str(project.project))
    assert error["kind"] == "invalid_argument"
    junk = tmp_path / "junk.json"
    junk.write_text("{}")
    error = await tools.fail("get_drc_violations", board=board, from_report=str(junk))
    assert error["reason"] == "not_a_drc_report"


@pytest.mark.parametrize(
    "rules",
    [
        "(version 1)\n(rule x (constraint clearance (min 5mm))\n",
        "(version 1)\n(rule x (constraint no_such_thing (min 5mm)))\n",
        "(version 1)\n(rule x (condition \"A.noSuch('x')\") (constraint clearance (min 5mm)))\n",
    ],
)
async def test_skipped_rules_are_not_clean(tools: KiCadTools, tmp_path: Path, rules: str) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    project.board.with_suffix(".kicad_dru").write_text(rules)
    result = await tools.ok("run_drc", board=str(project.board))
    assert result["status"] == "incomplete"
    assert "custom_rules_ignored" in codes(result)


async def test_other_gaps(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    board = str(project.board)

    def switch_off(data: dict[str, Any]) -> None:
        rules = data["board"]["design_settings"].setdefault("rule_severities", {})
        rules["unconnected_items"] = "ignore"

    good = project.project.read_bytes()
    edit_project(project, switch_off)
    result = await tools.ok("run_drc", board=board)
    assert result["unconnected_items"] is None
    assert result["status"] == "incomplete"
    assert "unconnected_items" in result["disabled_checks"]
    project.project.write_text("{ broken")
    result = await tools.ok("run_drc", board=board)
    assert result["status"] == "incomplete"
    assert "project_unreadable" in codes(result)
    project.project.write_bytes(good)
    # A lock file without an answering KiCad: there may be work that the file does not hold.
    lock = project.board.with_name(f"~{project.board.name}.lck")
    lock.write_text("{}")
    result = await tools.ok("run_drc", board=board)
    assert result["status"] == "incomplete"
    assert "unsaved_editor_changes_not_checked" in codes(result)


async def test_readonly_mode_never_saves(tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p")
    tools = Tools(tmp_path, mode="readonly")
    error = await tools.fail("run_drc", board=str(project.board), sync_live_board=True)
    assert error["kind"] == "not_permitted"


async def test_the_check_keeps_the_end_of_kicads_errors(tools: KiCadTools, tmp_path: Path) -> None:
    """A parity that could not run can say why: the board has no schematic."""
    project = write_divider_project(tmp_path / "p", major=tools.major)
    project.schematic.unlink()
    runner = CliRunner(str(tools.server.settings.kicad_cli), timeout_s=120)
    found = await check_board(runner, project.board, parity=True, refill=False)
    assert found.parity_failed
    assert found.stderr_tail
    assert "schematic" in found.stderr_tail.lower()
    clean = write_divider_project(tmp_path / "q", major=tools.major)
    found = await check_board(runner, clean.board, parity=True, refill=False)
    assert not found.parity_failed
