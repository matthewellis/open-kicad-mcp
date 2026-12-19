# SPDX-License-Identifier: Apache-2.0
"""run_erc scenarios."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.cli import parse_erc_report
from open_kicad_mcp.kicad.sexpr import build, parse_file
from tests.helpers import Tools
from tests.tools.export_manufacturing.conftest import KiCadTools
from tests.tools.export_manufacturing.fixtures import (
    add_resistor,
    edit,
    edit_project,
    void,
    write_erc_project,
    write_hierarchy,
)

NO_ITEM = "00000000-0000-0000-0000-000000000000"


def warning_codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


@pytest.mark.kicad
async def test_scn_sc_ver_001(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_erc_project(tmp_path / "p", major=tools.major)

    # A label that touches nothing is a warning in KiCad's default rules.
    def stray_label(root: Any) -> None:
        tail = root.find("sheet_instances")
        root.insert_before(tail, build("global_label", "LONE", build("at", 20.32, 20.32, 0)))

    edit(project.schematic, stray_label)
    report = tmp_path / "erc.json"
    result = await tools.ok("run_erc", project=str(project.project), output=str(report))
    assert result["status"] == "violations"
    assert result["kicad_cli_version"].startswith(str(tools.major))
    assert result["total"] == result["filtered_count"] == result["shown"]
    assert result["total"] == result["error_count"] + result["warning_count"]
    assert result["error_count"] >= 2
    assert json.loads(report.read_bytes()) == result

    pin = next(v for v in result["violations"] if "R9 Pin 1" in v["items"][0]["description"])
    assert pin["pos"] == {"x": 50.8, "y": 46.99}
    release = tuple(int(n) for n in result["kicad_cli_version"].split(".")[:3])
    if release < (10, 0, 7):  # these write ERC positions 100 times too small
        assert result["coordinates"]["status"] == "corrected"
        assert pin["kicad_reported_pos"] == {"x": 0.508, "y": 0.4699}
    else:
        assert result["coordinates"]["status"] == "verbatim"
        assert pin["kicad_reported_pos"] == {"x": 50.8, "y": 46.99}
    assert pin["sheet"] == {"path": "/", "page": "1"}

    errors = await tools.ok("run_erc", schematic=str(project.schematic), severity="error", limit=1)
    assert errors["error_count"] == errors["filtered_count"]
    assert errors["warning_count"] == 0
    assert errors["total"] == result["total"]
    assert errors["shown"] == 1
    assert errors["truncated"]


@pytest.mark.parametrize(
    ("stamp", "status", "pos"),
    [("10.0.7", "verbatim", 1.5), ("10.99.0", "withheld", None), (None, "withheld", None)],
)
def test_scn_sc_ver_002(stamp: str | None, status: str, pos: float | None) -> None:
    item = {"description": "", "uuid": "u", "pos": {"x": 1.5, "y": 2}}
    violation = {"type": "t", "severity": "error", "description": "", "items": [item]}
    report: dict[str, Any] = {"sheets": [{"path": "/", "violations": [violation]}]}
    if stamp:
        report["kicad_version"] = stamp
    parsed = parse_erc_report(json.dumps(report))
    assert parsed.coordinates.status == status
    found = parsed.violations[0]
    assert (found.pos.x if found.pos else None) == pos
    assert found.kicad_reported_pos is not None
    assert found.kicad_reported_pos.x == 1.5
    del report["sheets"]
    with pytest.raises(OkmError) as caught:
        parse_erc_report(json.dumps(report))
    assert caught.value.reason == "unrecognised_report"


@pytest.mark.kicad
async def test_scn_sc_ver_003(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_hierarchy(tmp_path / "p", major=tools.major)
    child = project.folder / "ch.kicad_sch"
    error = await tools.fail("run_erc", schematic=str(child))
    assert error["reason"] == "not_root_sheet"
    assert Path(error["root"]).name == "demo.kicad_sch"
    result = await tools.ok("run_erc", project=str(project.project))
    assert {v["sheet"]["page"] for v in result["violations"]} <= {"1", "2", "3", "4"}
    assert any(v["sheet"]["path"] == "/Power/" for v in result["violations"])

    loose = tmp_path / "loose" / "ch.kicad_sch"
    loose.parent.mkdir()
    loose.write_bytes(child.read_bytes())
    assert (await tools.ok("run_erc", schematic=str(loose)))["schematic"] == str(loose.resolve())
    edit(loose, lambda r: void(r.append(build("hierarchical_label", "A", build("at", 1, 1, 0)))))
    error = await tools.fail("run_erc", schematic=str(loose))
    assert error["reason"] == "loose_sheet_with_hierarchical_labels"


@pytest.mark.kicad
async def test_scn_sc_ver_004(tools: KiCadTools, tmp_path: Path) -> None:
    project = write_erc_project(tmp_path / "p", major=tools.major)
    edit(project.schematic, lambda r: void(add_resistor(r, "demo", "R8", 25.4, 50.8)))
    found = (await tools.ok("run_erc", project=str(project.project)))["violations"]
    assert len(found) == 4
    sheet = "/" + (parse_file(project.schematic).root.value_of("uuid") or "")

    def entry(violation: dict[str, Any], comment: str) -> list[str]:
        item = violation["items"][0]
        x, y = (round(item["pos"][axis] * 10000) for axis in "xy")
        parts = [violation["rule"], x, y, item["uuid"], NO_ITEM, sheet, sheet, ""]
        return ["|".join(map(str, parts)), comment]

    stale = entry(found[0], "old")
    stale[0] = stale[0].replace(
        found[0]["items"][0]["uuid"], "11111111-2222-4333-8444-555555555555"
    )
    stored = [entry(found[0], "on purpose"), entry(found[1], ""), stale, "garbled"]
    edit_project(project, lambda d: d.update(erc={"erc_exclusions": stored}))

    plain = await tools.ok("run_erc", project=str(project.project))
    assert plain["total"] == 2
    assert plain["exclusions"] is None
    result = await tools.ok("run_erc", project=str(project.project), include_exclusions=True)
    assert result["total"] == 2
    assert result["exclusions"]["count"] == 4
    states = [e["status"] for e in result["exclusions"]["entries"]]
    hidden = result["exclusions"]["hidden_violations"]
    # KiCad 9 before 9.0.9 does not report what it excludes, so nothing can be matched.
    reported = states[0] != "unverified"
    assert reported or tools.major == 9
    if not reported:
        assert states == ["unverified"] * 3 + ["unrecognized"]
        assert hidden == []
        assert result["status"] == "incomplete"
        assert warning_codes(result) == ["exclusions_unverified"]
    else:
        assert states == ["accepted", "missing_reason", "stale", "unrecognized"]
        assert [v["exclusion_status"] for v in hidden] == ["accepted", "missing_reason"]
        assert result["status"] == "violations"
        assert result["warnings"] == []


async def test_scn_sc_ver_005(tmp_path: Path) -> None:
    project = write_erc_project(tmp_path / "p")
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    error = await tools.fail("run_erc", project=str(project.project))
    assert (error["kind"], error["tool"]) == ("external_tool_failed", "kicad-cli")
    assert error["reason"] == "kicad_cli_not_found"
    assert "Install KiCad" in error["hint"]
    error = await tools.fail("run_erc", project=str(project.project), severity="fatal")
    assert (error["kind"], error["field"]) == ("invalid_argument", "severity")


async def test_input_and_output_checks_come_first(tmp_path: Path) -> None:
    project = write_erc_project(tmp_path / "p")
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "nowhere"))
    assert (await tools.fail("run_erc"))["reason"] == "one_of"
    missing = await tools.fail("run_erc", schematic=str(tmp_path / "none.kicad_sch"))
    assert missing["kind"] == "not_found"
    before = project.schematic.read_bytes()
    (tmp_path / "notes.txt").write_text("mine")
    for output, reason in (
        (project.schematic, "output_is_design_file"),
        (tmp_path / "notes.txt", "output_is_not_json"),
    ):
        error = await tools.fail("run_erc", project=str(project.project), output=str(output))
        assert error["reason"] == reason
    assert project.schematic.read_bytes() == before


@pytest.mark.kicad
async def test_clean_and_incomplete_designs(tools: KiCadTools, tmp_path: Path) -> None:
    from tests.fixtures.generator import write_divider_project

    clean = write_divider_project(tmp_path / "clean", major=tools.major)
    assert (await tools.ok("run_erc", project=str(clean.project)))["status"] == "clean"

    project = write_hierarchy(tmp_path / "p", major=tools.major)
    (project.folder / "pw.kicad_sch").unlink()
    result = await tools.ok("run_erc", project=str(project.project))
    assert result["status"] == "incomplete"
    assert warning_codes(result) == ["incomplete_design"]
    assert "Power" in result["warnings"][0]["message"]
