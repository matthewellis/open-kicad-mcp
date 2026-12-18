# SPDX-License-Identifier: Apache-2.0
"""The three tools that write .kicad_dru, with KiCad's DRC as the judge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from tests.fixtures.generator import FixtureProject, write_divider_project
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import edit_project

from .fixtures import RULES, edit_board_file, via, write_pair_project


def rules_of(project: FixtureProject) -> Path:
    return project.board.with_suffix(".kicad_dru")


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


async def found(tools: Tools, project: FixtureProject, rule: str) -> list[dict[str, Any]]:
    result = await tools.ok("run_drc", board=str(project.board), limit=1000)
    assert result["status"] != "incomplete", result["warnings"]
    return [v for v in result["violations"] if v["rule"] == rule]


@pytest.mark.kicad
async def test_scn_sc_ver_016(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)  # its tracks are 0.25 wide
    board, path = str(project.board), rules_of(project)

    async def limit(**values: Any) -> dict[str, Any]:
        return await tools.ok("set_layer_constraints", board=board, layer="F.Cu", **values)

    first = await limit(min_track_width=0.3)
    assert path.read_text().startswith("(version 1)\n")
    assert path.read_text().count("(rule") == 1
    name = first["rules"][0]["name"]
    assert first["rules"][0]["action"] == "inserted"
    assert name.startswith("okm_layer_")
    wide = await found(tools, project, "track_width")
    assert len(wide) == 5
    assert tools.major < 10 or name in wide[0]["description"]

    second = await limit(min_track_width=0.4)
    assert second["rules"][0]["action"] == "replaced"
    assert path.read_text().count("(rule") == 1
    assert "0.4mm" in path.read_text()
    hand = '\n# mine\n(rule "hand" (constraint track_width (min 0.1mm)))\n'
    path.write_text(path.read_text() + hand)
    third = await limit(min_track_width=0.5)
    assert third["later_rules"] == ["hand"]
    assert hand.strip() in path.read_text()
    assert await found(tools, project, "track_width") == []  # KiCad prefers the later rule

    fourth = await limit(min_clearance=9)
    assert fourth["rules"][0]["action"] == "inserted"
    assert "0.5mm" in path.read_text()
    assert await found(tools, project, "clearance")
    again = await limit(min_clearance=9)
    assert not again["changed"]
    assert again["revision"] == fourth["revision"]
    gone = await limit(min_clearance=None, min_track_width=None)
    assert [r["action"] for r in gone["rules"]] == ["removed", "removed"]
    assert path.read_text() == "(version 1)\n" + hand

    for layer in ('F.Cu"', "In5.Cu", "F.SilkS"):
        error = await tools.fail("set_layer_constraints", board=board, layer=layer, min_clearance=1)
        assert error["kind"] == "invalid_argument"
    broken = "(version 1)\n(rule x (constraint clearance (min 1mm))\n"
    path.write_text(broken)
    error = await tools.fail("set_layer_constraints", board=board, layer="F.Cu", min_clearance=1)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "rules_file_unparseable")
    assert path.read_text() == broken


@pytest.mark.kicad
async def test_layer_limits_for_vias(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=tools.major)
    edit_board_file(project.board, lambda d: void(via(d, "/VIN", (115, 100), "v")))
    assert await found(tools, project, "via_diameter") == []
    await tools.ok(
        "set_layer_constraints",
        board=str(project.board),
        layer="B.Cu",
        min_via_diameter=0.8,
        min_hole_size=0.5,
    )
    result = await tools.ok("run_drc", board=str(project.board), limit=1000)
    rules = sorted(v["rule"] for v in result["violations"])
    if rules.count("via_diameter") != 1:
        written = rules_of(project).read_text()
        tried = {}
        for name, rule in {
            "no layer": "(rule v (constraint via_diameter (min 0.8mm)))",
            "outer": "(rule v (layer outer) (constraint via_diameter (min 0.8mm)))",
            "condition": "(rule v (condition \"A.Type == 'Via'\")"
            " (constraint via_diameter (min 0.8mm)))",
        }.items():
            rules_of(project).write_text(f"(version 1)\n{rule}\n")
            again = await tools.ok("run_drc", board=str(project.board), limit=1000)
            tried[name] = sorted(v["rule"] for v in again["violations"])
        raise AssertionError((rules, written, tried))
    assert rules.count("drill_out_of_range") == 1, rules


def void(_: object) -> None:
    return None


VOLTAGES: dict[str, Any] = {
    "classes": [{"name": "HV", "voltage": [0, 800]}, {"name": "LV", "voltage": 5}],
    "spacing": [
        {"up_to": 1000, "clearance": 6, "creepage": 8},
        {"up_to": 50, "clearance": 0.5, "creepage": 0.8},
    ],
}


def add_class(project: FixtureProject, name: str, pattern: str) -> None:
    def change(data: dict[str, Any]) -> None:
        net = data["net_settings"]
        net["classes"].append({**net["classes"][0], "name": name, "priority": 1})
        net["netclass_patterns"].append({"netclass": name, "pattern": pattern})

    edit_project(project, change)


@pytest.mark.kicad
async def test_scn_sc_ver_017(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major, gap=1)
    add_class(project, "LV", "A")
    board, path = str(project.board), rules_of(project)
    assert await found(tools, project, "clearance") == []
    plan = await tools.ok("set_voltage_clearance_rules", board=board, dry_run=True, **VOLTAGES)
    assert path.read_text() == RULES
    assert not plan["changed"]
    got = {(r["a"], r["b"]): (r["voltage"], r["clearance"], r["creepage"]) for r in plan["rules"]}
    assert got == {
        ("HV", "LV"): (795, 6, 8),
        ("HV", "(other nets)"): (800, 6, 8),
        ("LV", "(other nets)"): (5, 0.5, 0.8),
    }
    await tools.ok("set_voltage_clearance_rules", board=board, **VOLTAGES)
    assert path.read_text() == plan["rules_text"]
    near = await found(tools, project, "clearance")
    pairs = {frozenset(i["uuid"] for i in v["items"]) for v in near}
    assert near
    assert any(len(p) == 2 for p in pairs)
    assert any("6.0000 mm" in v["description"] for v in near)
    assert await found(tools, project, "creepage")

    spacing = [{"up_to": 1000, "clearance": 0.4}]
    await tools.ok("set_voltage_clearance_rules", board=board, **{**VOLTAGES, "spacing": spacing})
    text = path.read_text()
    assert text.startswith(RULES)
    assert text.count("voltage clearance rules: begin") == 1
    assert "creepage" not in text
    assert text.rstrip().endswith("end ---")
    assert await found(tools, project, "clearance") == []


def voltage_case(**changes: Any) -> dict[str, Any]:
    return {**VOLTAGES, **changes}


async def test_scn_sc_ver_018(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    project = write_pair_project(tmp_path / "p")
    board, path = str(project.board), rules_of(project)
    low = {"up_to": 50, "clearance": 0.5, "creepage": 0.8}
    cases: dict[str, dict[str, Any]] = {
        "spacing_falls": {"spacing": [low, {"up_to": 1000, "clearance": 0.4, "creepage": 8}]},
        "creepage_dropped": {"spacing": [low, {"up_to": 1000, "clearance": 6}]},
        "voltage_above_table": {"spacing": [low]},
        "duplicate_up_to": {"spacing": [low, low]},
        "duplicate_class": {"classes": [*VOLTAGES["classes"], {"name": "HV", "voltage": 1}]},
        "range_reversed": {"classes": [{"name": "HV", "voltage": [800, 0]}]},
        "bad_pair": {"pairs": [{"a": "HV", "b": "XX", "voltage": 5}]},
        "bad_name": {"classes": [{"name": "H'V", "voltage": 1}]},
    }
    for reason, change in cases.items():
        error = await tools.fail(
            "set_voltage_clearance_rules", board=board, **voltage_case(**change)
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    assert path.read_text() == RULES

    broken = "(version 1)\n(rule x (constraint clearance (min 1mm))\n"
    path.write_text(broken)
    error = await tools.fail("set_voltage_clearance_rules", board=board, **VOLTAGES)
    assert error["reason"] == "rules_file_unparseable"
    assert path.read_text() == broken
    path.write_text(RULES)

    def no_outline(doc: BoardDoc) -> None:
        for node in list(doc.root.find_all("gr_rect")):
            doc.root.remove(node)

    edit_board_file(project.board, no_outline)
    result = await tools.ok("set_voltage_clearance_rules", board=board, dry_run=True, **VOLTAGES)
    assert {"netclass_not_defined", "creepage_needs_outline"} <= set(codes(result))

    old = tmp_path / "kicad-cli"
    old.write_text("#!/bin/sh\necho 8.0.9\n")
    old.chmod(0o755)
    error = await Tools(tmp_path, kicad_cli=str(old)).fail(
        "set_voltage_clearance_rules", board=board, **VOLTAGES
    )
    assert error["kind"] == "unsupported_capability"
    assert error["capability"] == "creepage_rules"


@pytest.mark.kicad
async def test_scn_sc_inv_ver_005(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    result = await tools.ok("get_custom_rules", board=str(project.board), validate=True)
    assert [r["name"] for r in result["rules"]] == ["wide"]
    assert result["comments_preserved"] == 1
    assert result["kicad_validation"] == {"ran": True, "accepted": True, "messages": []}
    rule = result["rules"][0]
    assert rule["span"] == {"line_start": 3, "line_end": 5}
    assert (rule["constraints"][0]["min"], rule["constraints"][0]["unit"]) == (0.1, "mm")

    broken = tmp_path / "broken.kicad_dru"
    broken.write_text(RULES + "\n(rule late (constraint clearance (min 1mm))\n")
    result = await tools.ok("get_custom_rules", rules_file=str(broken))
    assert [(e["line"], e["column"]) for e in result["syntax_errors"]] == [(7, 1)]
    assert [r["name"] for r in result["rules"]] == ["wide"]
    rules_of(project).write_bytes(broken.read_bytes())
    result = await tools.ok("get_custom_rules", board=str(project.board), validate=True)
    assert result["kicad_validation"]["accepted"] is False
    assert result["kicad_validation"]["messages"]
    await tools.fail("get_custom_rules", rules_file=str(broken), validate=True)


async def apply(tools: Tools, **arguments: Any) -> dict[str, Any]:
    plan = await tools.ok("set_custom_rules", **arguments)
    return await tools.ok(
        "set_custom_rules",
        **arguments,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )


HV_CLEAR = {
    "name": "hv_clear",
    "condition": "A.NetClass == 'HV'",
    "constraints": [{"type": "clearance", "min": 0.5}],
}


@pytest.mark.kicad
async def test_scn_sc_inv_ver_006(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major, gap=0.3)
    board, path = str(project.board), rules_of(project)
    await tools.ok("set_layer_constraints", board=board, layer="F.Cu", min_track_width=0.15)
    before = path.read_text()
    assert await found(tools, project, "clearance") == []
    plan = await tools.ok("set_custom_rules", board=board, action="upsert", rules=[HV_CLEAR])
    assert path.read_text() == before
    assert not plan["changed"]
    assert plan["validation"]["kicad"]["accepted"]
    assert plan["validation"]["okm_parse"] == "ok"
    assert "+(rule " in plan["plan"]["diff"]
    done = await apply(tools, board=board, action="upsert", rules=[HV_CLEAR])
    assert done["changed"]
    assert path.read_text() == plan["plan"]["text"]
    assert path.read_text().startswith(before.rstrip())
    near = await found(tools, project, "clearance")
    assert near
    assert all("0.5000 mm" in v["description"] for v in near)
    assert "hv_clear" in near[0]["description"]

    other = {"name": "other", "constraints": [{"type": "track_width", "min": 0.1}]}
    await apply(tools, board=board, action="replace_all", rules=[HV_CLEAR, other])
    names = [r["name"] for r in (await tools.ok("get_custom_rules", board=board))["rules"]]
    assert names == ["okm_layer_F.Cu_track_width", "hv_clear", "other"]
    assert "# keep this comment" in path.read_text()
    text = path.read_text()
    result = await apply(tools, board=board, action="delete", names=["hv_clear", "absent"])
    actions = {r["name"]: r["action"] for r in result["plan"]["rules"]}
    assert actions == {"hv_clear": "deleted", "absent": "unchanged"}
    start, end = text.index('(rule "hv_clear"'), text.index('(rule "other"')
    assert path.read_text() == text[:start] + text[end:]
    assert await found(tools, project, "clearance") == []

    error = await tools.fail(
        "set_custom_rules", board=board, action="delete", names=["okm_layer_F.Cu_track_width"]
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "managed_rule")


@pytest.mark.kicad
async def test_scn_sc_inv_ver_007(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_pair_project(tmp_path / "p", major=tools.major)
    board, path = str(project.board), rules_of(project)
    delay = {"name": "late", "constraints": [{"type": "length", "max": 100, "unit": "ps"}]}
    if tools.major < 10:
        error = await tools.fail("set_custom_rules", board=board, action="upsert", rules=[delay])
        assert error["kind"] == "unsupported_capability"
        assert error["capability"] == "fmt_drc_delay_constraints"
        raw = "(rule late (constraint length (max 100ps)))"
        error = await tools.fail("set_custom_rules", board=board, action="upsert", raw=raw)
        assert error["capability"] == "fmt_drc_delay_constraints"
    else:
        plan = await tools.ok("set_custom_rules", board=board, action="upsert", rules=[delay])
        assert plan["validation"]["kicad"]["accepted"]
    limits = [{"type": "track_width", "min": 2, "max": 1}]
    turned = {"name": "x", "constraints": limits}
    error = await tools.fail("set_custom_rules", board=board, action="upsert", rules=[turned])
    assert error["reason"] == "limits_reversed"

    # KiCad 10 skips the file and KiCad 9 skips the rule; both say nothing.
    strange = {**HV_CLEAR, "condition": "A.noSuchThing('x')"}
    arguments = {"board": board, "action": "upsert", "rules": [strange]}
    plan = await tools.ok("set_custom_rules", **arguments)
    assert "unknown_function" in codes(plan)
    assert plan["validation"]["kicad"]["accepted"] is False
    error = await tools.fail(
        "set_custom_rules",
        **arguments,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "kicad_rejected")
    assert path.read_text() == RULES


async def test_custom_rule_arguments(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    project = write_pair_project(tmp_path / "p")
    board = str(project.board)
    limit = {"type": "clearance", "min": 1}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"name": 'a"b', "constraints": [limit]}, "bad_name"),
        ({"name": "a", "constraints": [{"type": "nope", "min": 1}]}, "unknown_constraint_type"),
        ({"name": "a", "constraints": [{"type": "clearance"}]}, "wrong_limits"),
        ({"name": "a", "constraints": [{"type": "clearance", "max": 1}]}, "wrong_limits"),
        ({"name": "a", "constraints": [{"type": "disallow", "value": "cars"}]}, "wrong_value"),
        ({"name": "a", "constraints": [{"type": "track_width", "min": -1}]}, "negative_limit"),
        ({"name": "a", "constraints": [limit], "layer": "X.Cu"}, "unknown_layer"),
        (
            {"name": "a", "constraints": [limit], "condition": "(A.Type"},
            "unbalanced_parentheses",
        ),
        ({"name": "a", "constraints": [limit], "condition": 'A.Type == "x"'}, "double_quote"),
    ]
    for rule, reason in cases:
        error = await tools.fail("set_custom_rules", board=board, action="upsert", rules=[rule])
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    error = await tools.fail(
        "set_custom_rules", board=board, action="upsert", raw="(rule a\n  (bogus 1))"
    )
    assert (error["line"], error["column"]) == (2, 3)
    error = await tools.fail(
        "set_custom_rules", board=board, action="delete", names=["wide"], dry_run=False
    )
    assert error["reason"] == "plan_revision_required"
    assert rules_of(project).read_text() == RULES


async def test_raw_rules_bring_their_comments(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    project = write_pair_project(tmp_path / "p")
    raw = "# why\n(rule a\n  # inside\n  (constraint clearance (min 1mm)))\n# after"
    arguments = {"board": str(project.board), "action": "upsert", "raw": raw}
    result = await apply(tools, **arguments, position={"before": "wide"})
    text = rules_of(project).read_text()
    assert raw in text
    assert text.index("(rule a") < text.index('(rule "wide"')
    assert "# keep this comment" in text
    assert "rules_unconfirmed" in codes(result)
    again = await apply(tools, **arguments)
    assert not again["changed"]
    assert "raw_comments_dropped" in codes(again)
