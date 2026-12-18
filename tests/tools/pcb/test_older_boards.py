# SPDX-License-Identifier: Apache-2.0
"""Boards in older formats: KiCad 5 is refused, KiCad 6 to 8 text flags are read.

KiCad 5 names footprints ``module`` and gives items a ``tstamp`` instead of a ``uuid``. Reading
one used to crash list_footprints (no ``module`` kind) and query_traces (a None in the sort key).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sexpr import parse_file
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

KICAD5_BOARD = """(kicad_pcb (version 20171130) (host pcbnew 5.1.6)
  (general (thickness 1.6))
  (page A4)
  (layers
    (0 F.Cu signal)
    (31 B.Cu signal)
    (44 Edge.Cuts user)
  )
  (net 0 "")
  (net 1 N1)
  (module R_0805 (layer F.Cu) (tedit 5F68FEEE) (tstamp 5E000001)
    (at 10 10)
    (fp_text reference R1 (at 0 -1.5) (layer F.SilkS)
      (effects (font (size 1 1) (thickness 0.15)))
    )
    (pad 1 smd rect (at -1 0) (size 1 1.2) (layers F.Cu F.Paste F.Mask) (net 1 N1))
    (pad 2 smd rect (at 1 0) (size 1 1.2) (layers F.Cu F.Paste F.Mask))
  )
  (gr_line (start 0 0) (end 30 0) (layer Edge.Cuts) (width 0.1))
  (segment (start 9 10) (end 5 10) (width 0.25) (layer F.Cu) (net 1) (tstamp 5E000002))
)
"""

READS = [
    "list_footprints",
    "query_traces",
    "get_board_info",
    "list_nets",
    "get_board_statistics",
]


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("tool", READS)
async def test_kicad5_board_is_refused(tmp_path: Path, tool: str) -> None:
    board = tmp_path / "old.kicad_pcb"
    board.write_text(KICAD5_BOARD)
    error = await Tools(tmp_path).fail(tool, board=str(board), board_source="saved")
    assert error["kind"] == "unsupported_capability", error
    assert error["capability"] == "read"
    assert error["required_version"] == "6.0"


async def test_unlocked_text_position_is_read(tmp_path: Path) -> None:
    """KiCad 6 to 8 put an ``unlocked`` flag in a text's (at ...), after or instead of the angle."""
    board = write_divider_project(tmp_path / "project", major=9).board
    document = parse_file(board)
    flagged = 0
    for footprint in document.root.find_all("footprint"):
        for item in footprint.nodes():
            at = item.find("at") if item.head in ("property", "fp_text") else None
            if at is not None:
                # KiCad leaves out an angle of 0, so the flag takes its place.
                angle = at.get(2)
                at.set(2 if angle in (None, "0") else 3, "unlocked")
                flagged += 1
    assert flagged
    board.write_bytes(document.to_bytes())
    tools = Tools(tmp_path)
    listed = await tools.ok("list_footprints", board=str(board), board_source="saved")
    assert [f["reference"] for f in listed["footprints"]] == ["J1", "R1", "R2"]
    for tool in ("get_board_statistics", "get_board_extents"):
        await tools.ok(tool, board=str(board), board_source="saved")
    await tools.ok("audit_manufacturing", board=str(board))
