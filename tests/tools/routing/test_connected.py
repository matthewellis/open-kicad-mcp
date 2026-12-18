# SPDX-License-Identifier: Apache-2.0
"""get_board_connected_items on closed boards and on boards open in KiCad."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .boards import Maker, f_r2
from .test_tracks import Scenario
from .test_zones import pour


def debris(major: int) -> tuple[Maker, dict[str, str]]:
    """F-R2 with N1 routed from R1 to R2 through B.Cu, a +3V3 track across it and a stray track."""
    made = f_r2(major)
    ids = {
        "a": made.track("N1", (9.225, 30), (9.225, 33)),
        "va": made.via("N1", 9.225, 33),
        "b": made.track("N1", (9.225, 33), (13.225, 33), layer="B.Cu"),
        "vb": made.via("N1", 13.225, 33),
        "c": made.track("N1", (13.225, 33), (13.225, 30)),
        "short": made.track("+3V3", (11, 31), (11, 36), layer="B.Cu"),
        "stray": made.track("N1", (30, 35), (35, 35)),
    }
    return made, ids


def uuids(body: dict[str, Any]) -> set[str]:
    return {row["uuid"] for row in body["items"]}


@pytest.mark.parametrize("major", [9, 10])
async def test_sc_inv_rte_008_connected(tools: Tools, tmp_path: Path, major: int) -> None:
    made, ids = debris(major)
    board = made.write(tmp_path)
    body = await tools.ok(
        "get_board_connected_items", board=str(board), start={"reference": "R1", "pad": "1"}
    )
    assert body["method"] == "okm_graph"
    assert body["net"] == "N1"
    assert body["start"]["kind"] == "pad"
    found = uuids(body)
    assert {ids[k] for k in ("a", "va", "b", "vb", "c", "short")} <= found
    assert ids["stray"] not in found
    pads = {(r["reference"], r["pad"]) for r in body["items"] if r["kind"] == "pad"}
    assert ("R1", "1") in pads
    assert ("R2", "1") in pads
    assert [r["uuid"] for r in body["other_nets_touched"]] == [ids["short"]]
    via = next(r for r in body["items"] if r["uuid"] == ids["va"])
    assert via["layers"] == ["F.Cu", "B.Cu"]
    # The same from the middle of the B.Cu track, and only the vias
    body = await tools.ok(
        "get_board_connected_items",
        board=str(board),
        start={"x": 11, "y": 33, "layer": "B.Cu"},
        kinds=["via"],
    )
    assert uuids(body) == {ids["va"], ids["vb"]}
    assert body["count"] == 2
    body = await tools.ok(
        "get_board_connected_items", board=str(board), start={"uuid": ids["a"]}, limit=2
    )
    assert (len(body["items"]), body["truncated"]) == (2, True)
    for start, kind in (
        ({"x": 20, "y": 35, "layer": "F.Cu"}, "not_found"),
        ({"uuid": "nope"}, "not_found"),
        ({"reference": "R9", "pad": "1"}, "not_found"),
        ({"uuid": ids["a"], "reference": "R1", "pad": "1"}, "invalid_argument"),
        ({"reference": "R1"}, "invalid_argument"),
        ({}, "invalid_argument"),
    ):
        error = await tools.fail("get_board_connected_items", board=str(board), start=start)
        assert error["kind"] == kind, start


async def test_through_zone_fills(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    ground = pour(made)  # GND on B.Cu, without a fill
    near = made.via("GND", 20, 35)
    far = made.via("GND", 40, 10)
    board = made.write(tmp_path)
    start = {"uuid": near}
    body = await tools.ok("get_board_connected_items", board=str(board), start=start)
    assert uuids(body) == {near}
    assert body["fills_stale"] is True
    # Fill it with one island that covers both vias
    zone = next(made.root.find_all("zone"))
    fill = b"(filled_polygon (layer B.Cu) (pts (xy 2 2) (xy 48 2) (xy 48 38) (xy 2 38)))"
    zone.append(parse(fill).root)
    board = made.write(tmp_path)
    body = await tools.ok("get_board_connected_items", board=str(board), start=start)
    assert {near, far, ground} <= uuids(body)
    assert body["fills_stale"] is False
    pads = {(r["reference"], r["pad"]) for r in body["items"] if r["kind"] == "pad"}
    assert ("J1", "2") in pads  # a through-hole GND pad inside the fill
    assert ("R1", "2") not in pads  # an SMD pad on the other side
    body = await tools.ok(
        "get_board_connected_items", board=str(board), start=start, through_zones=False
    )
    assert uuids(body) == {near}
    body = await tools.ok("get_board_connected_items", board=str(board), start={"uuid": ground})
    assert body["start"]["kind"] == "zone"
    assert far in uuids(body)


async def live_connected(tools: Tools, board: Path) -> None:
    body = await tools.ok(
        "get_board_connected_items", board=str(board), start={"reference": "C1", "pad": "1"}
    )
    assert body["source"] == "live"
    assert body["net"] == "+3V3"
    assert body["start"]["kind"] == "pad"


LIVE: list[Scenario] = [live_connected]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
