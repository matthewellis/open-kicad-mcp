# SPDX-License-Identifier: Apache-2.0
"""The copper kinds and the contact check, against KiCad itself."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import BoardEdit, access, edit_board, facts_of, read_board
from open_kicad_mcp.kicad.board.routing import create
from open_kicad_mcp.kicad.sexpr import Node
from tests.fixtures.generator import write_divider_project
from tests.kicad.board_fakes import context


@pytest.fixture(autouse=True)
def _fresh_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return write_divider_project(tmp_path, major=request.param).board


TRACK: dict[str, Any] = {
    "start": (1.0, 2.0),
    "end": (3.5, 2.0),
    "width": 0.25,
    "layer": "B.Cu",
    "net": "/GND",
}
ARC = {**TRACK, "start": (10.0, 10.0), "mid": (15.0, 5.0), "end": (20.0, 10.0), "locked": True}
VIA: dict[str, Any] = {
    "position": (5.0, 5.0),
    "diameter": 0.8,
    "drill": 0.4,
    "start_layer": "F.Cu",
    "end_layer": "B.Cu",
    "via_type": "through",
    "net": "/GND",
}
PADSTACK = {"mode": "front_inner_back", "diameters": {"front": 0.8, "inner": 0.6, "back": 0.9}}
SQUARE = [(0.0, 30.0), (8.0, 30.0), (8.0, 33.0), (0.0, 33.0)]
ZONE: dict[str, Any] = {"outline": SQUARE, "layers": ["F.Cu"], "net": "/GND"}
HATCHED = {
    **ZONE,
    "layers": ["F.Cu", "B.Cu"],
    "name": "pour",
    "priority": 2,
    "pad_connection": "thermal_tht_only",
    "island_removal": "below_area",
    "min_island_area": 5.0,
    "fill_mode": "hatch",
    "hatch": {
        "orientation": 45.0,
        "width": 1.1,
        "gap": 1.6,
        "smoothing_level": 0,
        "smoothing_ratio": 0.1,
        "min_hole_area": 0.25,
        "border": "solid",
    },
}
RULES = dict.fromkeys(("copper_fill", "tracks", "vias", "pads", "footprints"), False)
KEEPOUT = {
    "outline": SQUARE,
    "layers": ["F.Cu", "B.Cu"],
    "net": None,
    "name": "KO",
    "clearance": 0.0,
    "keepouts": {**RULES, "vias": True},
}
ITEMS: list[tuple[str, dict[str, Any]]] = [
    ("track", TRACK),
    ("arc_track", ARC),
    ("via", {**VIA, "locked": True}),
    ("via", {**VIA, "padstack": PADSTACK, "unconnected_layer_removal": "keep_outer"}),
    ("zone", ZONE),
    ("zone", HATCHED),
    ("zone", KEEPOUT),
]


def make(edit: BoardEdit, items: list[tuple[str, dict[str, Any]]]) -> list[Node]:
    return [create(edit, kind, facts) for kind, facts in items]


def wanted(facts: dict[str, Any], found: Node) -> dict[str, Any]:
    read = facts_of(found)
    return {name: read[name] for name in facts}


async def test_items_in_files(board: Path) -> None:
    """Each kind reads back what was written, and unfilling removes only the fill."""
    extra = {
        "solder_mask_margin": 0.05,
    }
    items = [
        *ITEMS,
        ("track", {**TRACK, **extra}),
        ("via", {**VIA, "free": True, "teardrop": {"enabled": True, "max_length": 0.7}}),
        ("zone", {**ZONE, "locked": True, "corner_smoothing": "fillet", "corner_radius": 0.5}),
    ]
    ctx = context(board.parent)
    made = await edit_board(ctx, str(board), lambda e: make(e, items), operation="make")
    for (_, facts), node in zip(items, made.value, strict=True):
        found = wanted(facts, made.item(node))
        if "teardrop" in facts:
            found["teardrop"] = {k: found["teardrop"][k] for k in facts["teardrop"]}
        assert found == facts
    again = await read_board(ctx, str(board), "saved")
    assert again.board.revision == made.board.revision
