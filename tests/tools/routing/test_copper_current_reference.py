# SPDX-License-Identifier: Apache-2.0
"""solve_copper_current against the command-line solver it was ported from, on a real board.

The board is not part of the repository. Set ``OKM_CURRENT_REFERENCE`` to a JSON file::

    {"board": "/abs/path/filled.kicad_pcb", "dielectric_mm": [0.2, 1.1, 0.2],
     "paths": [{"net": "SHUNT_U", "source": "Q2.3", "sink": "R30.1", "grid_mm": 0.1,
                "resistance_mohm": 0.23658}, ...]}

where each ``resistance_mohm`` came from the command-line solver on the same board, whose zones
were refilled first. That solver takes every pad other than a disc or a stadium as its bounding
rectangle, so the comparison feeds the port the same pad geometry and must agree within 0.5 %.
The tool itself, with true pad shapes, must solve every path and leave the board unchanged.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import copper_current as cc
from open_kicad_mcp.kicad.board import current_geometry as cg
from open_kicad_mcp.kicad.board.model import BoardDoc
from tests.helpers import Tools

REFERENCE = os.environ.get("OKM_CURRENT_REFERENCE")
pytestmark = [
    pytest.mark.real_world,
    pytest.mark.skipif(not REFERENCE, reason="OKM_CURRENT_REFERENCE is not set"),
    pytest.mark.skipif(not cc.HAVE_SCIPY, reason="needs the solver extra"),
]


def _reference() -> dict[str, Any]:
    assert REFERENCE is not None
    return json.loads(Path(REFERENCE).read_text(encoding="utf-8"))


def _as_rectangles(copper: cc.NetCopper, kinds: dict[str, str]) -> None:
    """The command-line solver's pads: discs and stadiums kept, everything else a rectangle."""
    pads = []
    for pad in copper.pads:
        shapes = {}
        for layer, polys in pad.shapes.items():
            if kinds[pad.key] in ("circle", "oval"):
                shapes[layer] = polys
                continue
            xs = [p[0] for poly in polys for p in poly]
            ys = [p[1] for poly in polys for p in poly]
            box = [(min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys))]
            shapes[layer] = [box]
        pads.append(cc.Pad(pad.key, shapes))
    copper.pads = pads


def test_the_port_matches_the_command_line_solver() -> None:
    data = _reference()
    path = Path(data["board"])
    board = BoardDoc.parse(path.read_bytes(), lambda _: "", path=str(path))
    copper = cg.copper_layers(board)
    pads = cg.board_pads(board, copper)
    stack = cg.stack_of(
        board,
        copper,
        copper_um=data.get("copper_um"),
        dielectric_mm=data["dielectric_mm"],
        via_plating_um=data.get("via_plating_um", 20.0),
    ).stack
    worst = 0.0
    for row in data["paths"]:
        net, grid = row["net"], row["grid_mm"]
        found = cg.net_geometry(board, net, copper, pads, tracks=False, grid_mm=grid).copper
        kinds = {key: rows[0][1].node.get(2) or "" for key, rows in pads.items()}
        _as_rectangles(found, kinds)
        mesh = cc.build_mesh(
            found, stack, grid, terminals=[row["source"], row["sink"]], max_cells=10**8
        )
        solved = cc.solve(mesh, row["source"], row["sink"])
        mohm = solved.resistance_ohm * 1e3
        worst = max(worst, abs(mohm / row["resistance_mohm"] - 1))
        assert mohm == pytest.approx(row["resistance_mohm"], rel=0.005), row
    assert worst < 0.005


async def test_the_tool_solves_every_path_without_changing_the_board(tmp_path: Path) -> None:
    data = _reference()
    path = Path(data["board"])
    before = path.read_bytes()
    paths = [{k: row[k] for k in ("net", "source", "sink", "grid_mm")} for row in data["paths"]]
    body = await Tools(path.parent).ok(
        "solve_copper_current",
        board=str(path),
        board_source="saved",
        paths=paths,
        dielectric_mm=data["dielectric_mm"],
    )
    assert body["outcome"]["status"] == "complete"
    for row, result in zip(data["paths"], body["paths"], strict=True):
        # True pad shapes take copper out of rounded corners, so allow a few per cent.
        assert result["resistance_mohm"] == pytest.approx(row["resistance_mohm"], rel=0.05)
        assert result["seconds"] < 3
    assert path.read_bytes() == before
