# SPDX-License-Identifier: Apache-2.0
"""edit_track_geometry on closed KiCad 10 boards, loaded by kicad-cli, and live."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import Maker, f_r2
from .kicad import drc
from .test_tracks import Scenario, at, revision, route, unchanged


def corner(major: int = 10) -> tuple[Maker, str, str]:
    """An L of two 0.25 mm N1 segments meeting at (35, 30) at a right angle."""
    made = f_r2(major)
    a = made.track("N1", (25, 30), (35, 30))
    b = made.track("N1", (35, 30), (35, 36))
    return made, a, b


async def geometry(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("edit_track_geometry", board=str(board), **args)


async def test_sc_inv_rte_006_fillet(tools: Tools, tmp_path: Path) -> None:
    made, a, b = corner()
    board = made.write(tmp_path)
    body = await geometry(tools, board, operation="fillet", uuids=[a, b], radius=1.0)
    (arc,) = body["created"]
    assert arc["kind"] == "arc"
    assert arc["net"] == "N1"
    assert arc["width"] == 0.25
    assert {(p["x"], p["y"]) for p in (arc["start"], arc["end"])} == {(34, 30), (35, 31)}
    assert arc["length"] == pytest.approx(math.pi / 2, abs=0.001)
    ends = {t["uuid"]: t for t in body["modified"]}
    assert (ends[a]["end"], ends[b]["start"]) == (at(34, 30), at(35, 31))
    assert math.dist((arc["mid"]["x"], arc["mid"]["y"]), (34, 31)) == pytest.approx(1)

    made, a, b = corner()
    board = made.write(tmp_path / "chamfer")
    body = await geometry(tools, board, operation="chamfer", uuids=[a, b], distance=0.5)
    (cut,) = body["created"]
    assert cut["kind"] == "segment"
    assert cut["length"] == pytest.approx(0.5 * math.sqrt(2))

    made, a, b = corner()
    board = made.write(tmp_path / "big")
    before = await revision(tools, board)
    body = await geometry(tools, board, operation="fillet", uuids=[a, b], radius=50)
    assert body["skipped"] == [{"uuids": [a, b], "reason": "segment_too_short"}]
    assert body["changed"] is False
    await unchanged(tools, board, before)


async def test_corner_refusals(tools: Tools, tmp_path: Path) -> None:
    made, a, b = corner()
    wide = made.track("N1", (35, 36), (40, 36), width=0.5)
    straight = made.track("N1", (40, 36), (44, 36), width=0.5)
    board = made.write(tmp_path)
    body = await geometry(
        tools, board, operation="chamfer", uuids=[a, b, wide, straight], distance=0.5
    )
    assert body["skipped"] == [{"uuids": [wide, straight], "reason": "angle_too_small"}]
    body = await geometry(tools, board, operation="chamfer", uuids=[b, wide], distance=0.5)
    assert body["skipped"][0]["reason"] == "different_width"
    for args, field in (
        ({"operation": "fillet", "uuids": [a, b]}, "radius"),
        ({"operation": "chamfer", "uuids": [a, b]}, "distance"),
        ({"operation": "break", "uuids": [a]}, "point"),
        ({"operation": "fillet", "uuids": [a], "radius": 1}, "uuids"),
    ):
        error = await tools.fail("edit_track_geometry", board=str(board), **args)
        assert (error["kind"], error["field"]) == ("invalid_argument", field), args
    error = await tools.fail(
        "edit_track_geometry", board=str(board), operation="merge", uuids=["nope"]
    )
    assert error["kind"] == "not_found"


async def test_all_corners(tools: Tools, tmp_path: Path) -> None:
    made, a, b = corner()
    c = made.track("N1", (35, 36), (41, 36))
    board = made.write(tmp_path)
    body = await geometry(
        tools, board, operation="fillet", uuids=[a, b, c], radius=0.5, corners="all_in_selection"
    )
    assert len(body["created"]) == 2
    assert body["skipped"] == []


async def test_sc_inv_rte_007_break_and_merge(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    track = made.track("N1", (10, 35), (20, 35))
    arc = made.track("N1", (30, 35), (40, 35), mid=(35, 30))
    board = made.write(tmp_path)
    body = await geometry(tools, board, operation="break", uuids=[track], point=at(15, 35))
    (second,) = body["created"]
    assert (second["start"], second["end"]) == (at(15, 35), at(20, 35))
    assert body["modified"][0]["end"] == at(15, 35)
    body = await geometry(tools, board, operation="merge", uuids=[track, second["uuid"]])
    (merged,) = body["created"]
    assert (merged["start"], merged["end"]) == (at(10, 35), at(20, 35))
    assert merged["uuid"] not in (track, second["uuid"])
    assert {r["uuid"] for r in body["deleted"]} == {track, second["uuid"]}
    error = await tools.fail(
        "edit_track_geometry",
        board=str(board),
        operation="break",
        uuids=[merged["uuid"]],
        point=at(15, 35.01),
    )
    assert error["reason"] == "point_off_track"
    # An arc breaks into two arcs on the same circle.
    body = await geometry(tools, board, operation="break", uuids=[arc], point=at(35, 30))
    (rest,) = body["created"]
    assert rest["kind"] == "arc"
    assert rest["start"] == at(35, 30)
    assert rest["end"] == at(40, 35)
    first = body["modified"][0]
    assert first["length"] + rest["length"] == pytest.approx(math.pi * 5, abs=0.001)


async def test_merge_needs_a_clean_chain(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    a = made.track("N1", (10, 35), (15, 35))
    b = made.track("N1", (15, 35), (20, 35))
    made.via("N1", 15, 35)
    bent = made.track("N1", (20, 35), (25, 36))
    board = made.write(tmp_path)
    for uuids in ([a, b], [b, bent]):
        error = await tools.fail(
            "edit_track_geometry", board=str(board), operation="merge", uuids=uuids
        )
        assert error["kind"] == "invalid_argument", uuids


@pytest.mark.kicad
async def test_reshaped_board_loads_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    made, a, b = corner(kicad_install.major)
    board = made.write(tmp_path)
    before = await drc(kicad_install, board, tmp_path / "before")
    await geometry(tools, board, operation="fillet", uuids=[a, b], radius=1.0)
    after = await drc(kicad_install, board, tmp_path / "after")

    def faults(found: list[Any]) -> list[str]:
        return sorted(v.rule for v in found if v.rule in ("track_dangling", "shorting_items"))

    # The two free ends of the L stay the only loose ends.
    assert faults(after) == faults(before) == ["track_dangling"] * 2


async def live_fillet(tools: Tools, board: Path) -> None:
    a = await route(tools, board, (25, 30), (35, 30))
    b = await route(tools, board, (35, 30), (35, 36))
    body = await geometry(
        tools, board, operation="fillet", uuids=[a["uuid"], b["uuid"]], radius=1.0
    )
    assert body["source"] == "live"
    assert len(body["created"]) == 1


LIVE: list[Scenario] = [live_fillet]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
