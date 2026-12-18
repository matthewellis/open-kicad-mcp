# SPDX-License-Identifier: Apache-2.0
"""search_board and get_board_statistics on closed boards."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers import Tools

from .inventory_board import uid, write_inventory_board
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_022_find_and_hit_test(tools: Tools, tmp_path: Path, major: int) -> None:
    board = str(write_inventory_board(tmp_path, major))
    found = await tools.ok(
        "search_board", board=board, query=r"^R\d+$", regex=True, **{"in": ["references"]}
    )
    assert [(m["reference"], m["matched_field"]) for m in found["matches"]] == [
        ("R1", "references"),
        ("R2", "references"),
    ]
    assert (found["total"], found["truncated"]) == (2, False)
    hit = await tools.ok("search_board", board=board, at={"x": 9.2, "y": 10, "layer": "F.Cu"})
    first, second = hit["matches"][:2]
    assert (first["kind"], first["reference"], first["distance"]) == ("pad", "R1", 0)
    assert (second["kind"], second["uuid"]) == ("track", uid("sig1"))
    assert hit["matches"][-1]["kind"] == "footprint"


async def test_search_by_text(tools: Tools, tmp_path: Path) -> None:
    board = str(write_inventory_board(tmp_path))
    nets = await tools.ok("search_board", board=board, query="gnd", kinds=["track"])
    assert {m["uuid"] for m in nets["matches"]} == {uid("gnd1")}
    assert nets["matches"][0]["net"] == "GND"
    exact = await tools.ok("search_board", board=board, query="gnd", match_case=True)
    assert exact["total"] == 0
    pads = await tools.ok("search_board", board=board, query="8", **{"in": ["pad_numbers"]})
    assert [(m["kind"], m["reference"], m["text"]) for m in pads["matches"]] == [("pad", "U1", "8")]
    values = await tools.ok("search_board", board=board, query="R_0603", **{"in": ["values"]})
    assert {m["reference"] for m in values["matches"]} == {"R1", "R2"}
    some = await tools.ok("search_board", board=board, query="SIG", limit=2)
    assert (len(some["matches"]), some["truncated"]) == (2, True)
    assert some["total"] > 2


async def test_hit_test_near_and_by_layer(tools: Tools, tmp_path: Path) -> None:
    board = str(write_inventory_board(tmp_path))
    # Between R1's pads: nothing on copper there, but within 0.5 mm of both.
    near = await tools.ok("search_board", board=board, at={"x": 10, "y": 10, "radius": 0.5})
    pads = [m for m in near["matches"] if m["kind"] == "pad"]
    assert [round(m["distance"], 3) for m in pads] == [0.4, 0.4]
    exact = await tools.ok(
        "search_board", board=board, at={"x": 10, "y": 10, "layer": "F.Cu"}, kinds=["pad"]
    )
    assert exact["matches"] == []
    back = await tools.ok("search_board", board=board, at={"x": 30, "y": 35, "layer": "B.Cu"})
    assert [m["kind"] for m in back["matches"]] == ["zone"]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({}, "query_or_at"),
        ({"query": "R1", "at": {"x": 0, "y": 0}}, "query_or_at"),
        ({"query": "(", "regex": True}, "bad_regex"),
        ({"at": {"x": 0, "y": 0}, "regex": True}, "property_not_applicable"),
    ],
)
async def test_search_refusals(
    tools: Tools, tmp_path: Path, arguments: dict[str, object], reason: str
) -> None:
    board = str(write_inventory_board(tmp_path))
    error = await tools.fail("search_board", board=board, **arguments)
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


# get_board_statistics -----------------------------------------------------------------------------


@pytest.mark.parametrize("layers", [2, 4])
async def test_statistics_from_the_file(tools: Tools, tmp_path: Path, layers: int) -> None:
    board = str(write_inventory_board(tmp_path, layers=layers))
    stats = await tools.ok("get_board_statistics", board=board, engine="okm")
    assert stats["engine"] == "okm"
    assert stats["kicad_cli_version"] is None
    assert stats["footprints"] == {
        "front_smd": 4,
        "front_tht": 1,
        "front_unspecified": 0,
        "back_smd": 0,
        "back_tht": 0,
        "back_unspecified": 0,
        "total": 5,
    }
    assert stats["pads"] == {"smd": 14, "tht": 2, "npth": 0, "connector": 0, "total": 16}
    blind = int(layers == 4)
    assert stats["vias"] == {"through": 1, "blind_buried": blind, "micro": 0, "total": 1 + blind}
    assert stats["board"] == {"width": 50, "height": 40, "area": 2000}
    assert list(stats["copper_area"]) == (
        ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"] if layers == 4 else ["F.Cu", "B.Cu"]
    )
    # As KiCad 10 counts: pads, vias and tracks added up, overlaps twice.
    assert stats["copper_area"]["B.Cu"] == pytest.approx(4.699, abs=0.1)
    assert (stats["min_track_width"], stats["min_via_diameter"], stats["min_drill"]) == (
        0.2,
        0.6,
        0.3,
    )
    assert stats["drill_table"][-1] == {
        "diameter": 1.0,
        "length": None,
        "shape": "round",
        "plated": True,
        "count": 2,
        "layers": ["F.Cu", "B.Cu"],
    }
    holes = await tools.ok(
        "get_board_statistics",
        board=board,
        engine="okm",
        subtract_holes_from_board=True,
        subtract_holes_from_copper=True,
    )
    assert holes["board"]["area"] == pytest.approx(
        2000 - 2 * 0.785 - (1 + blind) * 0.0707, abs=0.05
    )
    assert holes["copper_area"]["B.Cu"] < stats["copper_area"]["B.Cu"] - 1.5


async def test_statistics_without_kicad_cli(tmp_path: Path) -> None:
    tools = Tools(tmp_path, kicad_cli=str(tmp_path / "none"))
    board = str(write_inventory_board(tmp_path))
    failed, body = await tools.raw("get_board_statistics", board=board)
    assert not failed, body
    assert body["engine"] == "okm"
    codes = [w["code"] for w in body["warnings"]]
    assert "kicad_cli_stats_unavailable" in codes
    assert "zone_fills_may_be_stale" in codes
    error = await tools.fail("get_board_statistics", board=board, engine="kicad_cli")
    assert error["kind"] in ("not_found", "external_tool_failed")
