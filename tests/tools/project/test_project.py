# SPDX-License-Identifier: Apache-2.0
"""Project toolset scenarios that need no KiCad."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.sexpr import Node, build, parse_file
from open_kicad_mcp.tools.project import status
from tests.fixtures.generator import FixtureProject, write_divider_project, write_empty_project
from tests.helpers import Listener, Tools


@pytest.fixture
def tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tools:
    # The developer may have KiCad open, which these tests must not depend on.
    monkeypatch.setattr(status, "kicad_processes", list[dict[str, Any]])
    return Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))


def tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def codes(result: dict[str, Any]) -> set[str]:
    return {w["code"] for w in result.get("warnings", [])}


def child(node: Node, name: str) -> Node:
    found = node.find(name)
    assert found is not None, name
    return found


def write_hierarchy(folder: Path) -> FixtureProject:
    """A root sheet holding one child sheet."""
    fixture = write_empty_project(folder, name="hier")
    sheet = write_empty_project(folder / "spare", name="spare").schematic
    sheet.rename(folder / "child.kicad_sch")
    root = parse_file(fixture.schematic)
    root.root.append(
        build(
            "sheet",
            build("at", 50, 50),
            build("size", 20, 20),
            build("uuid", "5b0b6c6e-0f0a-4b54-9a39-0d8f6f1f0001"),
            build("property", "Sheetname", "Child", build("at", 50, 49, 0)),
            build("property", "Sheetfile", "child.kicad_sch", build("at", 50, 71, 0)),
        )
    )
    fixture.schematic.write_bytes(root.to_bytes())
    return fixture


async def test_scn_sc_prj_001_and_002(tools: Tools, tmp_path: Path) -> None:
    folder = tmp_path / "demo"
    result = await tools.ok("create_project", directory=str(folder), name="demo")
    assert result["changed"]
    assert result["template"] is None
    assert [f["role"] for f in result["files"]] == ["project_file", "root_schematic", "board"]
    assert all(f["revision"].startswith("r1:") for f in result["files"])
    schematic = parse_file(folder / "demo.kicad_sch").root
    assert schematic.value_of("version") == "20260306"
    assert child(schematic, "title_block").value_of("title") == "demo"
    assert schematic.find("symbol") is None
    assert (folder / ".okm/.gitignore").read_text() == "journal/\nsnapshots/\n"

    before = tree(folder)
    error = await tools.fail("create_project", directory=str(folder), name="demo")
    assert error["kind"] == "conflict"
    assert {Path(p).suffix for p in error["paths"]} == {".kicad_pro", ".kicad_sch", ".kicad_pcb"}
    assert tree(folder) == before


async def test_scn_sc_prj_003(tools: Tools, tmp_path: Path) -> None:
    await tools.ok(
        "create_project", directory=str(tmp_path / "a"), name="a", paper="a3", portrait=True
    )
    assert b'(paper "A3" portrait)' in (tmp_path / "a/a.kicad_sch").read_bytes()
    target = tmp_path / "b"
    base: dict[str, Any] = {"directory": str(target), "name": "b"}
    for field, value in (("paper", "A7"), ("name", "a/b"), ("bogus", 1), ("directory", 5)):
        error = await tools.fail("create_project", **{**base, field: value})
        assert (error["kind"], error["field"]) == ("invalid_argument", field)
    for name in ("", "..", "a\x00b", " a", "x" * 101, ".kicad_pro"):
        error = await tools.fail("create_project", directory=str(target), name=name)
        assert error["kind"] == "invalid_argument", name
    assert not target.exists()


def write_template(folder: Path, major: int) -> Path:
    fixture = write_empty_project(folder, major=major, name="template")
    board = blank_board(major=major, copper_layers=4).to_bytes()
    board = board.replace(b'"In1.Cu" signal', b'"In1.Cu" signal "GND"')
    origin = b"(setup\n\t\t(aux_axis_origin 10 20)"
    fixture.board.write_bytes(board.replace(b"(setup", origin))
    project = json.loads(fixture.project.read_bytes())
    project["board"]["design_settings"] = {
        "rules": {"min_clearance": 0.3},
        "drc_exclusions": ["old"],
    }
    default = project["net_settings"]["classes"]
    project["net_settings"]["classes"] = [*default, {"name": "Power", "clearance": 0.3}]
    project["net_settings"]["netclass_assignments"] = {"VCC": "Power"}
    fixture.project.write_text(json.dumps(project), "utf-8")
    rule = "(version 1)\n(rule r (constraint clearance (min 0.3mm)))\n"
    fixture.board.with_suffix(".kicad_dru").write_text(rule, "utf-8")
    return fixture.board


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_sc_prj_004(tools: Tools, tmp_path: Path, major: int) -> None:
    template = write_template(tmp_path / "template", major)
    result = await tools.ok(
        "create_project", directory=str(tmp_path / "n"), name="n", template_board=str(template)
    )
    board = parse_file(tmp_path / "n/n.kicad_pcb").root
    assert board.value_of("version") == "20260206"
    layers = {n.get(0): n.get(2) for n in child(board, "layers").nodes()}
    assert len([name for name in layers if str(name).endswith(".Cu")]) == 4
    assert layers["In1.Cu"] == "GND"
    assert child(board, "setup").find("aux_axis_origin") is None
    project = json.loads((tmp_path / "n/n.kicad_pro").read_bytes())
    assert project["board"]["design_settings"] == {"rules": {"min_clearance": 0.3}}
    assert "Power" in [c["name"] for c in project["net_settings"]["classes"]]
    assert not project["net_settings"].get("netclass_assignments")
    rules = (tmp_path / "n/n.kicad_dru").read_bytes()
    assert rules == template.with_suffix(".kicad_dru").read_bytes()
    assert {"copper_layer_count", "net_classes", "custom_rules"} <= set(
        result["template"]["copied"]
    )


async def test_scn_sc_prj_005(tools: Tools, tmp_path: Path) -> None:
    error = await tools.fail(
        "create_project",
        directory=str(tmp_path / "n"),
        name="n",
        template_board=str(tmp_path / "gone.kicad_pcb"),
    )
    assert error["kind"] == "not_found"
    assert not (tmp_path / "n").exists()


async def test_scn_sc_prj_006(tools: Tools, tmp_path: Path) -> None:
    fixture = write_hierarchy(tmp_path / "h")
    result = await tools.ok("open_project", project=str(fixture.project))
    files = result["files"]
    for role in ("project_file", "root_schematic", "board"):
        assert files[role]["exists"]
        assert files[role]["revision"].startswith("r1:")
    assert files["root_schematic"]["kicad_major"] == files["board"]["kicad_major"] == 10
    names = [Path(s["path"]).name for s in result["sheets"]]
    assert names == ["hier.kicad_sch", "child.kicad_sch"]
    assert result["live"]["kicad_reachable"] is False
    assert result["live"]["ipc_failure"]["kind"] == "not_configured"
    assert result["pending_transactions"] == []


async def test_scn_sc_prj_007(tools: Tools, tmp_path: Path) -> None:
    fixture = write_empty_project(tmp_path / "demo", name="demo")
    for form in (fixture.folder, fixture.board, fixture.schematic, fixture.project):
        result = await tools.ok("open_project", project=str(form), check_live=False)
        assert result["project"]["project_file"] == str(fixture.project)
    write_empty_project(fixture.folder, name="other")
    error = await tools.fail("open_project", project=str(fixture.folder))
    assert error["kind"] == "ambiguous_target"
    (tmp_path / "empty").mkdir()
    error = await tools.fail("open_project", project=str(tmp_path / "empty"))
    assert error["kind"] == "not_found"


async def test_scn_sc_prj_009(tools: Tools, tmp_path: Path) -> None:
    fixture = write_empty_project(tmp_path / "demo", name="demo")
    old = write_empty_project(tmp_path / "old", name="old", major=9)
    fixture.schematic.write_bytes(old.schematic.read_bytes())
    (fixture.folder / "~demo.kicad_pcb.lck").write_text("{}")
    result = await tools.ok("open_project", project=str(fixture.project))
    assert result["files"]["board"]["lock_present"] is True
    family = result["kicad_version_family"]
    assert (family["min_major"], family["max_major"], family["mixed"]) == (9, 10, True)
    assert "mixed_format_versions" in codes(result)


async def test_scn_sc_prj_010_and_011(tools: Tools, tmp_path: Path) -> None:
    folder = tmp_path / "demo"
    await tools.ok("create_project", directory=str(folder), name="demo")
    info = await tools.ok("get_project_info", project=str(folder))
    assert info["name"] == "demo"
    assert info["schematic_exists"]
    assert info["board_exists"]
    assert info["project_file_version"] is not None
    assert info["kicad_version"] == info["board_generator_version"] is not None
    assert info["title_block"]["schematic"]["title"] == "demo"
    assert info["counts"]["symbols"] == 0
    board = folder / "demo.kicad_pcb"
    board.write_bytes(board.read_bytes().replace(b'(generator_version "', b'(generator_version "x'))
    info = await tools.ok("get_project_info", project=str(folder))
    assert info["kicad_version"] is None

    divider = write_divider_project(tmp_path / "divider")
    info = await tools.ok("get_project_info", project=str(divider.project))
    assert info["counts"]["symbols"] > 0
    assert info["counts"]["footprints"] > 0

    error = await tools.fail("get_project_info", project=str(tmp_path / "gone.kicad_pro"))
    assert error["kind"] == "not_found"
    (folder / "demo.kicad_pro").write_text("{bad")
    error = await tools.fail("get_project_info", project=str(folder))
    assert error["kind"] == "invalid_argument"
    assert error["reason"].startswith("malformed_project_file")


async def test_scn_sc_prj_028(tools: Tools) -> None:
    result = await tools.ok("get_kicad_status")
    assert (result["running"], result["processes"]) == (False, [])
    assert result["ipc"]["responsive"] is False
    assert result["ipc"]["ipc_failure"]["kind"] == "not_configured"


@pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")
async def test_scn_sc_prj_030(
    tools: Tools, short_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(short_dir / "gone"))
    dead = Tools(tmp_path, ipc_endpoint=f"ipc://{short_dir}/gone")
    result = await dead.ok("get_kicad_status")
    assert result["ipc"]["origin"] == "config_file"
    assert result["ipc"]["ipc_failure"]["kind"] == "no_listener"


@pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")
async def test_scn_sc_prj_031(
    tools: Tools, short_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    listener = Listener(short_dir / "mute")
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{listener.path}")
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(listener.path))
    result = await tools.ok("get_kicad_status")
    assert result["ipc"]["timed_out"]
    assert result["ipc"]["ipc_failure"] is None
    board = write_empty_project(tmp_path / "demo").board
    result = await tools.ok("get_kicad_status", board=str(board), timeout_seconds=1)
    assert result["board_check"]["write_route"] == "refused"
    result = await tools.ok("get_kicad_status", timeout_seconds=15)
    assert result["ipc"]["ipc_failure"]["kind"] == "handshake_failed"
    listener.close()


@pytest.mark.skipif(sys.platform == "win32", reason="uses Unix sockets")
async def test_scn_sc_x_008(
    tools: Tools, short_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    foreign = Listener(short_dir / "foreign")
    monkeypatch.setenv("OKM_SANDBOX_SOCKETS", str(short_dir / "mine"))
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{foreign.path}")
    error = await tools.fail("get_kicad_status")
    assert (error["kind"], error["reason"]) == ("not_permitted", "socket_not_in_sandbox")
    project = write_empty_project(tmp_path / "demo").project
    result = await tools.ok("open_project", project=str(project))
    assert result["live"]["ipc_failure"]["kind"] == "access_denied"
    assert foreign.connections == []
    foreign.close()


async def test_status_never_reports_command_lines() -> None:
    assert all(set(p) == {"pid", "name", "executable"} for p in status.kicad_processes())
