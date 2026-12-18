# SPDX-License-Identifier: Apache-2.0
"""set_stackup_layer on a new board, which has no stackup yet."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.documents import blank_board
from tests.helpers import Tools

from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def new_board(folder: Path, layers: int = 2) -> str:
    path = folder / "new.kicad_pcb"
    path.write_bytes(blank_board(major=10, copper_layers=layers).to_bytes())
    return str(path)


@pytest.mark.parametrize(("layers", "dielectric"), [(2, 1.51), (4, 0.48), (6, 0.274)])
async def test_a_new_board_gets_kicads_default_stackup(
    tools: Tools, tmp_path: Path, layers: int, dielectric: float
) -> None:
    board = new_board(tmp_path, layers)
    error = await tools.fail("set_stackup_layer", board=board, layer="F.Cu", thickness=0.07)
    assert error["kind"] == "not_found"
    done = await tools.ok("set_stackup_layer", board=board, create_stackup=True)
    assert done["changed"] is True
    stackup = await tools.ok("get_board_stackup", board=board, board_source="saved")
    rows = stackup["layers"]
    assert [r["name"] for r in rows[:4]] == ["F.SilkS", "F.Paste", "F.Mask", "F.Cu"]
    assert [r["name"] for r in rows[-4:]] == ["B.Cu", "B.Mask", "B.Paste", "B.SilkS"]
    dielectrics = [r for r in rows if r["type"] == "dielectric"]
    assert len(dielectrics) == layers - 1
    assert {r["thickness"] for r in dielectrics} == {dielectric}
    assert {(r["material"], r["epsilon_r"], r["loss_tangent"]) for r in dielectrics} == {
        ("FR4", 4.5, 0.02)
    }
    assert stackup["board_thickness"] == pytest.approx(1.6)
    again = await tools.ok("set_stackup_layer", board=board, create_stackup=True)
    assert again["changed"] is False


async def test_create_and_set_in_one_call(tools: Tools, tmp_path: Path) -> None:
    board = new_board(tmp_path)
    done = await tools.ok(
        "set_stackup_layer", board=board, layer="dielectric 1", thickness=1.4, create_stackup=True
    )
    assert done["layer"]["thickness"] == 1.4
    assert done["general_thickness"] == pytest.approx(1.49)
