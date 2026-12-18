# SPDX-License-Identifier: Apache-2.0
"""``validate_for_manufacturing`` with real kicad-cli runs (A-EXP-14)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import Node, build
from tests.fixtures.generator import write_divider_project, write_empty_project
from tests.helpers import Tools

from .fixtures import edit

pytestmark = pytest.mark.kicad


@pytest.fixture
def tools(kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tools:
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


@pytest.fixture
def major(kicad_install: SandboxInstall) -> int:
    return int(kicad_install.version.split(".")[0])


def _codes(done: dict[str, Any]) -> list[str]:
    return [i["code"] for i in done["issues"]]


async def test_scn_sc_exp_053(tools: Tools, tmp_path: Path, major: int) -> None:
    board = write_empty_project(tmp_path / "e", major=major).board
    done = await tools.ok("validate_for_manufacturing", board=str(board))
    assert (done["verdict"], done["gate"]) == ("NOT_READY", "fail")
    assert {"no_outline", "no_footprints"} <= set(_codes(done))
    assert done["drc"]["ran"] is True
    assert done["board_info"]["board_size_mm"] is None


async def test_scn_sc_exp_054(tools: Tools, tmp_path: Path, major: int) -> None:
    unrouted = write_divider_project(tmp_path / "u", major=major)

    def more_nets(root: Node) -> None:
        for node in list(root.find_all("segment")):
            root.remove(node)

    edit(unrouted.board, more_nets)
    done = await tools.ok("validate_for_manufacturing", board=str(unrouted.board))
    assert done["verdict"] == "NOT_READY"
    assert "drc_unconnected" in _codes(done)
    if done["board_info"]["net_count"] > 3:
        assert "unrouted" in _codes(done)

    narrow = write_divider_project(tmp_path / "n", major=major)

    def thin(root: Node) -> None:
        segment = next(root.find_all("segment"))
        width = segment.find("width")
        assert width is not None
        segment.replace(width, build("width", 0.1))

    edit(narrow.board, thin)
    args = {"board": str(narrow.board)}
    done = await tools.ok("validate_for_manufacturing", **args, fab_house="jlcpcb")
    assert done["verdict"] == "NOT_READY"
    assert "track_below_fab_minimum" in _codes(done)
    assert done["fab_capability"] == {"min_track_width_mm": 0.127}
    done = await tools.ok("validate_for_manufacturing", **args, fab_house="pcbway")
    assert "track_below_fab_minimum" not in _codes(done)


async def test_scn_sc_exp_055(tools: Tools, tmp_path: Path, major: int) -> None:
    board = write_divider_project(tmp_path / "d", major=major).board
    before = board.read_bytes()
    done = await tools.ok("validate_for_manufacturing", board=str(board), refill_zones=True)
    assert (done["verdict"], done["gate"], done["issues"]) == ("READY", "pass", [])
    assert done["drc"] == {
        "ran": True,
        "errors": 0,
        "warnings": 0,
        "unconnected_items": 0,
        "schematic_parity": 0,
        "categories_not_reported": [],
    }
    info = done["board_info"]
    assert info["outline_present"]
    assert info["board_size_mm"] == {"width": 22, "height": 15}
    assert board.read_bytes() == before


async def test_scn_sc_exp_056(tools: Tools, tmp_path: Path, major: int) -> None:
    project = write_divider_project(tmp_path / "d", major=major)
    broken = Tools(tmp_path, kicad_cli=str(tmp_path / "no-kicad-cli"))
    done = await broken.ok("validate_for_manufacturing", board=str(project.board))
    assert (done["verdict"], done["gate"]) == ("INCOMPLETE", "blocked")
    assert "drc_not_run" in _codes(done)
    assert done["drc"] is None
    project.schematic.unlink()
    done = await tools.ok("validate_for_manufacturing", board=str(project.board))
    assert done["verdict"] == "INCOMPLETE"
    assert "drc_category_not_reported" in _codes(done)
    assert "schematic_parity" in done["drc"]["categories_not_reported"]
