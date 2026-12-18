# SPDX-License-Identifier: Apache-2.0
"""Scenarios SC-CFG-001 to SC-CFG-012."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path.resolve())


@pytest.fixture
def project(tools: Tools) -> str:
    folder = tools.root / "demo"
    folder.mkdir()
    (folder / "demo.kicad_pro").write_text("{}")
    return str(folder)


def user_file(tools: Tools, text: str) -> Path:
    tools.data_dir.mkdir(exist_ok=True)
    path = tools.data_dir / "config.json"
    path.write_text(text)
    return path


async def test_scn_sc_cfg_001(tools: Tools) -> None:
    body = await tools.ok("get_user_config")
    assert (body["source"], body["revision"]) == ("defaults", None)
    assert body["config"]["fab_constraints"]["layer_count"] == 2
    assert body["config"]["fab_constraints"]["fab_house"] is None
    assert not tools.data_dir.exists()


async def test_scn_sc_cfg_002(tools: Tools) -> None:
    path = user_file(tools, "{not json")
    calls: list[tuple[str, dict[str, Any]]] = [
        ("get_user_config", {}),
        ("set_user_config", {"key_path": "a", "value": 1}),
        ("get_effective_config", {}),
        ("add_design_guideline", {"scope": "user", "text": "x"}),
    ]
    for name, arguments in calls:
        error = await tools.fail(name, **arguments)
        assert (error["kind"], error["path"]) == ("invalid_configuration", str(path))
        assert error["reason"].startswith("malformed_json:")
    assert path.read_text() == "{not json"


async def test_scn_sc_cfg_003(tools: Tools) -> None:
    first = await tools.ok(
        "set_user_config", key_path="fab_constraints.min_clearance_mm", value=0.2
    )
    assert (first["created"], first["changed"], first["value"]) == (True, True, 0.2)
    second = await tools.ok("set_user_config", key_path="custom.deep.key", value=[1, 2])
    assert (second["created"], second["value"]) == (False, [1, 2])
    assert second["config"]["fab_constraints"] == {"min_clearance_mm": 0.2}
    assert "unknown_key" in {w["code"] for w in second["warnings"]}
    assert (tools.data_dir / "config.json").read_text().endswith("}\n")


async def test_scn_sc_cfg_004(tools: Tools) -> None:
    key = "fab_constraints.min_clearance_mm"
    error = await tools.fail("set_user_config", key_path=key, value="wide")
    assert (error["kind"], error["field"]) == ("invalid_argument", key)
    await tools.ok("set_user_config", key_path=key, value=0.2)
    error = await tools.fail("set_user_config", key_path=key + ".deeper", value=1)
    assert error["reason"] == "path_through_non_object"
    user_file(tools, '{"fab_constraints":{"layer_count":"two"}}')
    error = await tools.fail("get_user_config")
    assert error["reason"].startswith("schema_violation:")
    await tools.ok("set_user_config", key_path="fab_constraints.layer_count", value=2)
    assert (await tools.ok("get_user_config"))["source"] == "file"


async def test_scn_sc_cfg_005(tools: Tools) -> None:
    key = "naming_conventions.ground_net"
    first = await tools.ok("set_user_config", key_path=key, value="GND")
    await tools.ok("set_user_config", key_path=key, value="VSS")
    for change in ({"value": "AGND"}, {"value": "VSS"}):
        error = await tools.fail(
            "set_user_config", key_path=key, expected_revision=first["revision"], **change
        )
        assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    removed = await tools.ok("set_user_config", key_path=key, unset=True)
    assert removed["changed"]
    assert "ground_net" not in removed["config"].get("naming_conventions", {})
    assert not (await tools.ok("set_user_config", key_path=key, unset=True))["changed"]
    assert (await tools.fail("set_user_config", key_path=key))["field"] == "value"


async def test_scn_sc_cfg_006(tools: Tools, project: str) -> None:
    assert (await tools.ok("get_project_config", project=project))["source"] == "absent"
    assert not (Path(project) / ".okm").exists()
    body = await tools.ok(
        "set_project_config", project=project, key_path="fab_constraints.layer_count", value=4
    )
    assert body["created"]
    assert Path(body["path"]) == Path(project) / ".okm" / "project.json"
    assert (await tools.ok("get_project_config", project=project))["source"] == "file"


async def test_scn_sc_cfg_007(tools: Tools) -> None:
    error = await tools.fail("get_project_config")
    assert (error["kind"], error["field"], error["reason"]) == (
        "invalid_argument",
        "project",
        "missing",
    )


async def test_scn_sc_cfg_008_and_009(tools: Tools, project: str) -> None:
    await tools.ok("set_user_config", key_path="fab_constraints.min_clearance_mm", value=0.2)
    await tools.ok(
        "set_project_config", project=project, key_path="fab_constraints.layer_count", value=4
    )
    body = await tools.ok("get_effective_config", project=project)
    fab = body["effective_config"]["fab_constraints"]
    assert (fab["layer_count"], fab["min_clearance_mm"]) == (4, 0.2)
    assert body["origins"]["fab_constraints.layer_count"] == "project"
    assert body["origins"]["fab_constraints.min_clearance_mm"] == "user"
    assert body["origins"]["fab_constraints.board_thickness_mm"] == "default"
    assert body["sources"] == {"user": "file", "project": "file"}
    alone = await tools.ok("get_effective_config")
    assert alone["sources"]["project"] == "not_requested"
    path = Path(project) / ".okm" / "project.json"
    path.write_text("[]")
    error = await tools.fail("get_effective_config", project=project)
    assert error["reason"].startswith("not_an_object:")
    assert error["path"] == str(path)


async def test_scn_sc_cfg_010_to_012(tools: Tools, project: str) -> None:
    short = "Keep crystal traces short"
    added = await tools.ok("add_design_guideline", text=short, project=project)
    assert added["guideline"]["id"].startswith("g-")
    await tools.ok("add_design_guideline", text="Prefer 0603", scope="user", tags=["assembly"])
    listed = await tools.ok("list_design_guidelines", project=project)
    assert listed["total"] == 2
    assert [g["text"] for g in listed["project_guidelines"]] == [short]
    assert (await tools.ok("list_design_guidelines", tag="other"))["total"] == 0
    merged = await tools.ok("get_effective_config", project=project)
    assert [(g["text"], g["scope"]) for g in merged["effective_config"]["design_guidelines"]] == [
        ("Prefer 0603", "user"),
        (short, "project"),
    ]
    again = await tools.ok(
        "add_design_guideline", text="  Keep  crystal traces   short ", project=project
    )
    assert (again["changed"], again["guideline"]["id"]) == (False, added["guideline"]["id"])
    assert (await tools.fail("add_design_guideline", text=" ", project=project))["field"] == "text"
    assert (await tools.fail("add_design_guideline", text="x"))["field"] == "project"


async def test_scn_sc_cfg_013(tools: Tools, project: str) -> None:
    for text in ("One", "Two"):
        await tools.ok("add_design_guideline", text=text, project=project)
    await tools.ok("add_design_guideline", text="Two", scope="user")
    first = (await tools.ok("list_design_guidelines", project=project))["project_guidelines"][0]
    body = await tools.ok("remove_design_guideline", id=first["id"], project=project)
    assert (body["removed"], body["remaining"]) == (first, 1)
    body = await tools.ok("remove_design_guideline", text=" Two ", project=project)
    assert (body["removed"]["text"], body["remaining"]) == ("Two", 0)
    listed = await tools.ok("list_design_guidelines", project=project)
    assert (len(listed["user_guidelines"]), listed["project_guidelines"]) == (1, [])
    before = Path(body["path"]).read_bytes()
    error = await tools.fail("remove_design_guideline", text="Two", project=project)
    assert (error["kind"], error["available"]) == ("not_found", [])
    for wrong in ({}, {"id": "g-1", "text": "Two"}):
        error = await tools.fail("remove_design_guideline", project=project, **wrong)
        assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "remove_design_guideline", text="Two", scope="user", expected_revision="f1:0"
    )
    assert error["kind"] == "conflict"
    assert Path(body["path"]).read_bytes() == before
    user_file(tools, '{"design_guidelines": ["Use ENIG", "Use  ENIG"]}')
    error = await tools.fail("remove_design_guideline", text="Use ENIG", scope="user")
    assert error["kind"] == "ambiguous_target"


async def test_bare_string_guidelines_keep_one_id(tools: Tools) -> None:
    user_file(tools, '{"design_guidelines": ["Use ENIG"]}')
    first = (await tools.ok("list_design_guidelines"))["user_guidelines"][0]
    second = (await tools.ok("list_design_guidelines"))["user_guidelines"][0]
    assert first == second


async def test_project_paths_stay_inside_the_allowed_roots(tools: Tools, project: str) -> None:
    error = await tools.fail("get_project_config", project="/etc")
    assert error["kind"] == "path_not_allowed"
    outside = tools.root.parent / "outside"
    outside.mkdir(exist_ok=True)
    (Path(project) / ".okm").symlink_to(outside)
    error = await tools.fail("set_project_config", project=project, key_path="a", value=1)
    assert error["kind"] == "path_not_allowed"
