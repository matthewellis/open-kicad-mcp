# SPDX-License-Identifier: Apache-2.0
"""Design limits, predefined sizes, check settings and exclusions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.design_rules import DEFAULT_PIN_MAP, DRC_RULES, ERC_RULES, PIN_TYPES
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import add_resistor, edit, edit_project

from .fixtures import settings_of, write_pair_project


async def test_scn_sc_ver_014(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    before, board = settings_of(project), project.board.read_bytes()
    result = await tools.ok(
        "set_design_rules", board=str(project.board), min_via_diameter=0.6, min_clearance=0.15
    )
    assert {c["key"]: c["new"] for c in result["changes"]} == {
        "min_via_diameter": 0.6,
        "min_clearance": 0.15,
    }
    after = settings_of(project)
    assert after["board"]["design_settings"]["rules"]["min_via_diameter"] == 0.6
    after["board"]["design_settings"]["rules"] = before["board"]["design_settings"]["rules"]
    assert after == before
    assert project.board.read_bytes() == board

    got = await tools.ok("get_design_rules", project=str(project.project))
    assert (got["rules"]["min_via_diameter"], got["rules"]["min_clearance"]) == (0.6, 0.15)
    assert got["custom_rules_file"] is None
    assert got["revision"] == result["revision"]
    assert any(value is None for value in got["rules"].values())

    again = await tools.ok("set_design_rules", project=str(project.project), min_clearance=0.15)
    assert not again["changed"]
    assert again["revision"] == result["revision"]
    for bad in ({"min_clearance": -1}, {}, {"min_clearance": "1"}):
        error = await tools.fail("set_design_rules", project=str(project.project), **bad)
        assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "set_design_rules", project=str(project.project), min_clearance=1, expected_revision="r1:x"
    )
    assert error["kind"] == "conflict"


#: KiCad 10's own minimums for these keys, as a new project has them.
MORE_LIMITS = {
    "min_text_height": 0.8,
    "min_text_thickness": 0.08,
    "min_connection": 0.1,
    "min_groove_width": 0.2,
    "solder_mask_to_copper_clearance": 0.05,
    "min_resolved_spokes": 2,
}


async def test_text_mask_and_spoke_limits(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    result = await tools.ok("set_design_rules", project=str(project.project), **MORE_LIMITS)
    assert {c["key"]: c["new"] for c in result["changes"]} == MORE_LIMITS
    stored = settings_of(project)["board"]["design_settings"]["rules"]
    assert {k: stored[k] for k in MORE_LIMITS} == MORE_LIMITS
    got = await tools.ok("get_design_rules", project=str(project.project))
    assert {k: got["rules"][k] for k in MORE_LIMITS} == MORE_LIMITS
    assert isinstance(got["rules"]["min_resolved_spokes"], int)
    for bad in ({"min_resolved_spokes": 1.5}, {"min_resolved_spokes": 5}, {"min_text_height": -1}):
        error = await tools.fail("set_design_rules", project=str(project.project), **bad)
        assert error["kind"] == "invalid_argument"


@pytest.mark.kicad
async def test_text_limits_reach_drc(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    path = str(project.project)
    await tools.ok("set_design_rules", project=path, min_text_height=5, min_text_thickness=0)
    high = await tools.ok("run_drc", board=str(project.board))
    assert high["by_rule"].get("text_height", 0) > 0
    await tools.ok("set_design_rules", project=path, min_text_height=0.1)
    low = await tools.ok("run_drc", board=str(project.board))
    assert low["by_rule"].get("text_height", 0) == 0


@pytest.mark.kicad
async def test_design_rules_reach_drc(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    await tools.ok("set_design_rules", project=str(project.project), min_track_width=0.3)
    result = await tools.ok("run_drc", board=str(project.board))
    assert result["by_rule"]["track_width"] == 5


async def test_scn_sc_ver_015(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    path = str(project.project)
    result = await tools.ok("set_predefined_sizes", project=path, track_widths=[0.3, 0.2, 0.3])
    assert result["track_widths"] == [0, 0.3, 0.2]
    assert result["replaced"] == ["track_widths"]
    error = await tools.fail(
        "set_predefined_sizes", project=path, via_dimensions=[{"diameter": 0.4, "drill": 0.4}]
    )
    assert error["field"] == "via_dimensions[0].drill"
    error = await tools.fail("set_predefined_sizes", project=path, track_widths=[0.2, 0])
    assert error["field"] == "track_widths[1]"
    pair = {"width": 0.2, "gap": 0.1, "via_gap": 0.2}
    await tools.ok("set_predefined_sizes", project=path, diff_pair_dimensions=[pair])
    result = await tools.ok("set_predefined_sizes", project=path, track_widths=[])
    assert result["track_widths"] == [0]
    got = await tools.ok("get_predefined_sizes", project=path)
    assert got["track_widths"] == [0]
    assert got["diff_pair_dimensions"] == [{"width": 0, "gap": 0, "via_gap": 0}, pair]


def write_f_erc(folder: Path, major: int) -> FixtureProject:
    """F-erc: two outputs on one net and an unconnected input."""
    project = write_divider_project(folder, major=major, name="erc")

    def change(root: Any) -> None:
        library = root.find("lib_symbols")
        resistor = next(s for s in library.find_all("symbol") if s.get(0).endswith(":R"))
        for pin in (n for n in resistor.walk() if n.head == "pin"):
            pin.set(0, "output")
        part = add_resistor(root, "erc", "R9", 50.8, 50.8)
        assert part is not None

    edit(project.schematic, change)
    return project


@pytest.mark.kicad
async def test_scn_sc_inv_ver_001(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_f_erc(tmp_path / "p", tools.major)
    path = str(project.project)
    got = await tools.ok("get_check_settings", project=path, kind="erc")
    types = got["pin_map"]["electrical_types"]
    assert len(types) == 12
    assert got["show_all_errors"] is None
    output = types.index("output")
    assert got["pin_map"]["matrix"][output][output] == "error"
    rules = {r["rule"]: r for r in got["severities"]}
    assert rules["pin_not_connected"]["severity"] == "error"
    assert ("stacked_pin_name" in rules) == (tools.major >= 10)

    before = await tools.ok("run_erc", project=path)
    by_rule = {(v["rule"], v["severity"]) for v in before["violations"]}
    assert ("pin_to_pin", "error") in by_rule
    assert ("pin_not_connected", "error") in by_rule

    old = settings_of(project)
    result = await tools.ok(
        "set_check_settings",
        project=path,
        kind="erc",
        pin_map={"output/output": "warning"},
        severities={"pin_not_connected": "ignore"},
    )
    assert {c["target"] for c in result["changes"]} == {
        "pin_map:output/output",
        "severity:pin_not_connected",
    }
    new = settings_of(project)
    assert {k for k in new["erc"] if new["erc"][k] != old.get("erc", {}).get(k)} <= {
        "pin_map",
        "rule_severities",
    }
    assert {**new, "erc": None} == {**old, "erc": None}
    after = await tools.ok("run_erc", project=path)
    by_rule = {(v["rule"], v["severity"]) for v in after["violations"]}
    assert ("pin_to_pin", "warning") in by_rule
    assert ("pin_to_pin", "error") not in by_rule
    assert all(rule != "pin_not_connected" for rule, _ in by_rule)

    await tools.ok("set_check_settings", project=path, kind="erc", reset_pin_map=True)
    got = await tools.ok("get_check_settings", project=path, kind="erc", include_defaults=False)
    assert got["pin_map"]["matrix"][output][output] == "error"
    stored = settings_of(project)["erc"]["rule_severities"]
    assert {r["rule"] for r in got["severities"]} | set(got["unknown_rules"]) == set(stored)


@pytest.mark.kicad
async def test_scn_sc_inv_ver_002(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    path = str(project.project)

    async def clearance() -> set[str]:
        result = await tools.ok("run_drc", board=str(project.board))
        return {v["severity"] for v in result["violations"] if v["rule"] == "clearance"}

    assert await clearance() == {"error"}
    await tools.ok(
        "set_check_settings", project=path, kind="drc", severities={"clearance": "warning"}
    )
    assert await clearance() == {"warning"}
    result = await tools.ok(
        "set_check_settings", project=path, kind="drc", severities={"clearance": None}
    )
    assert result["changes"][0]["after"] == "error"
    assert await clearance() == {"error"}
    error = await tools.fail(
        "set_check_settings", project=path, kind="drc", severities={"no_such": "error"}
    )
    assert error["kind"] == "invalid_argument"
    assert "clearance" in error["known_rules"]
    new = "track_not_centered_on_via"
    if tools.major < 10:
        error = await tools.fail(
            "set_check_settings", project=path, kind="drc", severities={new: "error"}
        )
        assert error["kind"] == "unsupported_capability"
        assert (error["capability"], error["required_version"]) == (f"rule:{new}", "10")


async def test_check_settings_arguments(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    path = str(project.project)
    before = project.project.read_bytes()
    for arguments, kind in (
        ({"kind": "erc"}, "invalid_argument"),
        ({"kind": "drc", "reset_pin_map": True}, "invalid_argument"),
        ({"kind": "erc", "pin_map": {"output/nonsense": "ok"}}, "invalid_argument"),
        ({"kind": "erc", "show_all_errors": True}, "unsupported_capability"),
    ):
        error = await tools.fail("set_check_settings", project=path, **arguments)
        assert error["kind"] == kind
    assert project.project.read_bytes() == before


async def test_retired_rule_names_are_skipped(tmp_path: Path) -> None:
    """Rule names from older projects are left out with a warning, as KiCad ignores them."""
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    path = str(project.project)
    old = {"bus_label_syntax": "error", "conflicting_netclasses": "error"}
    result = await tools.ok(
        "set_check_settings",
        project=path,
        kind="erc",
        severities={**old, "global_label_dangling": "warning", "pin_not_connected": "warning"},
    )
    assert [c["target"] for c in result["changes"]] == ["severity:pin_not_connected"]
    retired = [w for w in result["warnings"] if w["code"] == "retired_rule"]
    assert len(retired) == 3
    stored = settings_of(project)["erc"]["rule_severities"]
    assert stored["pin_not_connected"] == "warning"
    assert not old.keys() & stored.keys()
    assert "global_label_dangling" not in stored

    severities = {"hole_near_hole": "error", "overlapping_pads": "warning"}
    severities |= {"zone_has_empty_net": "error"}
    result = await tools.ok("set_check_settings", project=path, kind="drc", severities=severities)
    assert not result["changed"]
    assert len(result["warnings"]) == 3
    error = await tools.fail(
        "set_check_settings", project=path, kind="drc", severities={"hole_near_hol": "error"}
    )
    assert error["reason"] == "unknown_rule"


async def test_pin_matrix_as_in_project_files(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_divider_project(tmp_path / "p")
    path = str(project.project)
    out, passive = PIN_TYPES.index("output"), PIN_TYPES.index("passive")
    matrix = [list(row) for row in DEFAULT_PIN_MAP]
    matrix[out][out] = 1
    matrix[out][passive] = matrix[passive][out] = 2
    result = await tools.ok("set_check_settings", project=path, kind="erc", pin_matrix=matrix)
    assert {c["target"]: c["after"] for c in result["changes"]} == {
        "pin_map:output/output": "warning",
        "pin_map:output/passive": "error",
    }
    assert settings_of(project)["erc"]["pin_map"] == matrix
    assert not result["warnings"]

    # Level names, with pin_map changes on top; an uneven map is written as given.
    named = [[["ok", "warning", "error"][v] for v in row] for row in DEFAULT_PIN_MAP]
    named[out][passive] = "warning"
    result = await tools.ok(
        "set_check_settings",
        project=path,
        kind="erc",
        pin_matrix=named,
        pin_map={"input/input": "error"},
    )
    stored = settings_of(project)["erc"]["pin_map"]
    assert (stored[out][passive], stored[passive][out], stored[0][0]) == (1, 0, 2)
    assert {w["code"] for w in result["warnings"]} == {"pin_map_not_symmetric"}
    assert "pin_map:passive/output" in {c["target"] for c in result["changes"]}

    before = project.project.read_bytes()
    for bad in (
        {"pin_matrix": matrix[:11]},
        {"pin_matrix": [row[:11] for row in matrix]},
        {"pin_matrix": [[3] * 12] * 12},
        {"pin_matrix": matrix, "reset_pin_map": True},
    ):
        error = await tools.fail("set_check_settings", project=path, kind="erc", **bad)
        assert error["kind"] == "invalid_argument"
    error = await tools.fail("set_check_settings", project=path, kind="drc", pin_matrix=matrix)
    assert error["reason"] == "erc_only"
    assert project.project.read_bytes() == before


@pytest.mark.kicad
async def test_pin_matrix_reaches_erc(tools: KiCadTools, tmp_path: Path) -> None:
    """A whole matrix copied from a project file changes what ERC reports."""
    project = write_f_erc(tmp_path / "p", tools.major)
    path = str(project.project)
    out = PIN_TYPES.index("output")
    matrix = [list(row) for row in DEFAULT_PIN_MAP]
    matrix[out][out] = 0
    await tools.ok(
        "set_check_settings",
        project=path,
        kind="erc",
        pin_matrix=matrix,
        severities={"bus_label_syntax": "error", "conflicting_netclasses": "ignore"},
    )
    after = await tools.ok("run_erc", project=path)
    assert all(v["rule"] != "pin_to_pin" for v in after["violations"])
    matrix[out][out] = 1
    await tools.ok("set_check_settings", project=path, kind="erc", pin_matrix=matrix)
    after = await tools.ok("run_erc", project=path)
    by_rule = {(v["rule"], v["severity"]) for v in after["violations"]}
    assert ("pin_to_pin", "warning") in by_rule


@pytest.mark.kicad
async def test_rule_tables_are_complete(tools: KiCadTools, tmp_path: Path) -> None:
    """KiCad 10 lists the checks that a project ignores, so it can name every one it knows."""
    if tools.major < 10:
        pytest.skip("KiCad 9 does not list its checks")
    project = write_divider_project(tmp_path / "p")

    def ignore_all(data: dict[str, Any]) -> None:
        data["board"]["design_settings"]["rule_severities"] = dict.fromkeys(DRC_RULES, "ignore")
        data["erc"] = {"rule_severities": dict.fromkeys(ERC_RULES, "ignore")}

    edit_project(project, ignore_all)
    result = await tools.ok("run_drc", board=str(project.board))
    assert result["status"] == "incomplete"
    off = {r for r, c in DRC_RULES.items() if c.default(10) not in (None, "ignore")}
    assert set(result["disabled_checks"]) == off


@pytest.mark.kicad
async def test_scn_sc_inv_ver_003(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_f_erc(tmp_path / "p", tools.major)
    path = str(project.project)
    found = await tools.ok("run_erc", project=path)
    conflict = next(v for v in found["violations"] if v["rule"] == "pin_to_pin")

    async def manage(action: str, **more: Any) -> dict[str, Any]:
        return await tools.ok(
            "manage_exclusions",
            project=path,
            kind="erc",
            action=action,
            violations=[conflict],
            **more,
        )

    async def check() -> dict[str, Any]:
        return await tools.ok("run_erc", project=path, include_exclusions=True)

    added = await manage("add", comment="intentional wired-OR")
    assert [e["action"] for e in added["entries"]] == ["added"]
    assert added["exclusion_count"] == 1
    result = await check()
    assert result["total"] == found["total"] - 1
    entry = result["exclusions"]["entries"][0]
    assert entry["comment"] == "intentional wired-OR"
    if tools.major >= 10:
        assert entry["status"] == "accepted"
        assert result["exclusions"]["hidden_violations"][0]["rule"] == "pin_to_pin"
    again = await manage("add", comment="other")
    assert not again["changed"]
    assert again["entries"][0]["action"] == "unchanged"
    updated = await manage("update_comment", comment="agreed")
    assert updated["entries"][0]["action"] == "updated"
    assert (await check())["exclusions"]["entries"][0]["comment"] == "agreed"
    removed = await manage("remove")
    assert removed["entries"][0]["action"] == "removed"
    assert removed["exclusion_count"] == 0
    assert (await check())["total"] == found["total"]
    assert (await manage("remove"))["entries"][0]["action"] == "not_found"


@pytest.mark.kicad
async def test_scn_sc_inv_ver_004(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    path, board = str(project.project), str(project.board)
    found = await tools.ok("run_drc", board=board)
    gap = next(v for v in found["violations"] if v["rule"] == "clearance")
    kept = json.loads(project.project.read_bytes())
    result = await tools.ok(
        "manage_exclusions",
        project=path,
        kind="drc",
        action="add",
        violations=[gap],
        comment="reviewed",
    )
    assert result["entries"][0]["action"] == "added"
    after = await tools.ok("run_drc", board=board, include_exclusions=True)
    assert "clearance" not in after["by_rule"]
    assert after["excluded_count"] == 1
    hidden = after["exclusions"]["hidden_violations"][0]
    assert (hidden["rule"], hidden["exclusion_status"]) == ("clearance", "accepted")
    del (data := json.loads(project.project.read_bytes()))["board"]["design_settings"][
        "drc_exclusions"
    ]
    kept["board"]["design_settings"].pop("drc_exclusions", None)
    assert data == kept

    result = await tools.ok(
        "manage_exclusions", project=path, kind="drc", action="exclude_rule", rule="silk_overlap"
    )
    assert result["changed"]
    got = await tools.ok("get_check_settings", project=path, kind="drc")
    row = next(r for r in got["severities"] if r["rule"] == "silk_overlap")
    assert (row["severity"], row["source"]) == ("ignore", "file")

    gone = {**gap, "items": [{"uuid": "11111111-2222-4333-8444-555555555555"}]}
    error = await tools.fail(
        "manage_exclusions", project=path, kind="drc", action="add", violations=[gone]
    )
    assert error["reason"] == "violation_not_reported"


async def test_locked_project_is_not_written(tmp_path: Path) -> None:
    tools, project = Tools(tmp_path), write_pair_project(tmp_path / "p")
    lock = project.board.with_name(f"~{project.board.name}.lck")
    lock.write_text("{}")
    before = {p: p.read_bytes() for p in project.folder.iterdir() if p.is_file()}
    path, board = str(project.project), str(project.board)
    rule = {"name": "x", "constraints": [{"type": "clearance", "min": 1}]}
    calls: list[tuple[str, dict[str, Any]]] = [
        ("set_design_rules", {"project": path, "min_clearance": 1}),
        ("set_predefined_sizes", {"project": path, "track_widths": [1]}),
        ("set_check_settings", {"project": path, "kind": "erc", "reset_pin_map": True}),
        (
            "manage_exclusions",
            {"project": path, "kind": "drc", "action": "exclude_rule", "rule": "clearance"},
        ),
        ("set_layer_constraints", {"board": board, "layer": "F.Cu", "min_clearance": 1}),
        (
            "set_voltage_clearance_rules",
            {
                "board": board,
                "classes": [{"name": "HV", "voltage": 5}],
                "spacing": [{"up_to": 50, "clearance": 1}],
            },
        ),
        (
            "set_custom_rules",
            {
                "board": board,
                "action": "upsert",
                "rules": [rule],
                "dry_run": False,
                "expected_plan_revision": "p1:x",
            },
        ),
    ]
    for name, arguments in calls:
        error = await tools.fail(name, **arguments)
        assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad"), name
    assert {p: p.read_bytes() for p in project.folder.iterdir() if p.is_file()} == before
