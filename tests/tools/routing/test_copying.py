# SPDX-License-Identifier: Apache-2.0
"""Copying routing, on closed boards and on a board that is open in KiCad."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import contact
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import f_blk, f_r2
from .kicad import shorts
from .test_shorts import content
from .test_tracks import at, revision, route, unchanged

REGION = {"x1": 8, "y1": 8, "x2": 18, "y2": 13}
BY_REGION: dict[str, Any] = {
    "source_region": REGION,
    "destination": at(28, 8),
    "net_map": {"A1": "A2", "B1": "B2"},
}
BY_GROUP: dict[str, Any] = {
    "source_references": ["U1", "R1"],
    "target_references": ["U2", "R2"],
    "margin": 2.5,
}


async def copy(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("copy_routing_pattern", board=str(board), **args)


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    token = (await copy(tools, board, **args))["plan_revision"]
    return await copy(tools, board, **args, dry_run=False, expected_plan_revision=token)


async def copper(tools: Tools, board: Path) -> dict[str, dict[str, Any]]:
    tracks = (await tools.ok("query_traces", board=str(board)))["tracks"]
    vias = (await tools.ok("query_vias", board=str(board)))["vias"]
    return {item["uuid"]: item for item in (*tracks, *vias)}


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_rte_036_region(tools: Tools, tmp_path: Path, major: int) -> None:
    made = f_blk(major)
    made.track("A1", (16.775, 10), (16.775, 20))
    board = made.write(tmp_path)
    before, old = await revision(tools, board), await copper(tools, board)
    error = await tools.fail(
        "copy_routing_pattern", board=str(board), **{**BY_REGION, "destination": {"y": 8}}
    )
    assert error["kind"] == "invalid_argument"
    body = await copy(tools, board, **BY_REGION)
    assert (body["mode"], body["offset"]) == ("region", at(20, 0))
    assert (body["copied_tracks"], body["copied_vias"], body["created"]) == (2, 1, [])
    assert body["partly_inside_not_copied"] == 1
    assert body["net_map_used"] == {"A1": "A2", "B1": "B2"}
    assert sorted(row["net"] for row in body["planned"]) == ["A2", "A2", "B2"]
    assert not {row["uuid"] for row in body["planned"]} & old.keys()
    await unchanged(tools, board, before)
    token = body["plan_revision"]
    done = await copy(tools, board, **BY_REGION, dry_run=False, expected_plan_revision=token)
    assert done["created"] == body["planned"]
    new = await copper(tools, board)
    assert {u: r for u, r in new.items() if u not in old} == {r["uuid"]: r for r in done["created"]}
    assert not any(r["locked"] for r in done["created"])
    via = next(r for r in done["created"] if "drill" in r)
    assert (via["position"], via["diameter"], via["drill"]) == (at(29.225, 12), 0.7, 0.35)
    error = await tools.fail(
        "copy_routing_pattern",
        board=str(board),
        **BY_REGION,
        dry_run=False,
        expected_plan_revision=token,
    )
    assert error["kind"] == "plan_blocked"  # nothing is left to copy
    again = await copy(tools, board, **BY_REGION)
    assert (again["planned"], again["skipped_duplicates"]) == ([], 3)
    error = await tools.fail("copy_routing_pattern", board=str(board), **BY_REGION, dry_run=False)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "missing")


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_rte_037_groups(tools: Tools, tmp_path: Path, major: int) -> None:
    made = f_blk(major)
    made.track("GND", (12, 11.5), (14, 11.5))
    board = made.write(tmp_path)
    body = await copy(tools, board, **BY_GROUP, track_width=0.2)
    assert (body["mode"], body["offset"]) == ("groups", at(20, 0))
    assert body["net_map_used"] == {"A1": "A2", "B1": "B2"}
    assert (body["copied_tracks"], body["copied_vias"]) == (2, 1)
    assert body["skipped_net_filter"] == 1
    assert {r["width"] for r in body["planned"] if "width" in r} == {0.2}
    assert (await copy(tools, board, **BY_GROUP, include_vias=False))["copied_vias"] == 0
    before = await revision(tools, board)
    for change, kind, reason in (
        ({"target_references": ["U2"]}, "invalid_argument", "length_mismatch"),
        ({"target_references": ["U2", "U2"]}, "invalid_argument", "duplicate_reference"),
        ({"target_references": ["U2", "X9"]}, "not_found", None),
        ({"target_references": ["R2", "U2"]}, "plan_blocked", "inconsistent_target_offset"),
        ({"net_map": {"A1": "NOPE"}}, "not_found", None),
        ({"source_region": REGION}, "invalid_argument", "one_mode"),
        ({"target_references": None}, "invalid_argument", "one_mode"),
    ):
        args = {**BY_GROUP, **change}
        error = await tools.fail("copy_routing_pattern", board=str(board), **args)
        assert (error["kind"], error.get("reason") if reason else None) == (kind, reason), change
    await unchanged(tools, board, before)
    turned = f_blk(major, turn=90).write(tmp_path, "turned")
    error = await tools.fail("copy_routing_pattern", board=str(turned), **BY_GROUP)
    assert error["reason"] == "inconsistent_target_offset"


async def test_net_map_conflict(tools: Tools, tmp_path: Path) -> None:
    made = f_blk()
    made.chip("R3", 16, 20, "A1", "B1")
    made.chip("R4", 36, 20, "A2", "GND")
    board = made.write(tmp_path)
    args = {
        "source_references": ["U1", "R3"],
        "target_references": ["U2", "R4"],
        "margin": 2.5,
    }
    error = await tools.fail("copy_routing_pattern", board=str(board), **args)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "net_map_conflict")
    body = await copy(tools, board, **args, net_map={"B1": "B2"})
    assert body["net_map_used"]["B1"] == "B2"


async def test_nothing_to_copy(tools: Tools, r2: Path) -> None:
    args = {"source_region": {"x1": 1, "y1": 1, "x2": 2, "y2": 2}, "destination": at(5, 5)}
    body = await copy(tools, r2, **args)
    assert body["planned"] == []
    error = await tools.fail(
        "copy_routing_pattern",
        board=str(r2),
        **args,
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert error["reason"] == "nothing_to_copy"


# On F-R2, so that the same runs on files and live-----------------------------------------------


async def chips(tools: Tools, board: Path) -> None:
    """C1 is routed, C2 gets the same."""
    await route(tools, board, (26.225, 24), (26.225, 27), "+3V3")
    via = {"net": "+3V3", "position": at(26.225, 27), "diameter": 0.8, "drill": 0.4}
    await tools.ok("add_via", board=str(board), **via)
    args = {"source_references": ["C1"], "target_references": ["C2"], "margin": 4}
    body = await apply(tools, board, **args)
    assert body["offset"] == at(18, 11)
    assert (body["copied_tracks"], body["copied_vias"]) == (1, 1)
    items = await copper(tools, board)
    assert len(items) == 4
    (track,) = [r for r in body["created"] if "width" in r]
    assert items[track["uuid"]] == track
    assert (track["start"], track["end"]) == (at(44.225, 35), at(44.225, 38))


async def test_file(tools: Tools, r2: Path) -> None:
    await chips(tools, r2)


# KiCad's verdict --------------------------------------------------------------------------------


async def check_shorts(install: SandboxInstall, board: Path, work: Path) -> None:
    """A good copy shorts nothing; a refused copy would."""
    tools = Tools(board.parent)
    await chips(tools, board)
    assert not await shorts(install, await content(board, work / "good"), work / "drc0")
    # A track that would reach from R1.1 (N1) to R1.2 (GND)
    await route(tools, board, (20, 5), (21.8, 5))
    args: dict[str, Any] = {
        "source_region": {"x1": 19.9, "y1": 4.9, "x2": 21.9, "y2": 5.1},
        "destination": at(9.125, 29.9),
        "net_map": {"GND": "N1"},
    }
    error = await tools.fail("copy_routing_pattern", board=str(board), **args)
    assert error["reason"] == "other_net_contact"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(contact, "contacts", lambda *_: [])
        await apply(tools, board, **args)
    assert await shorts(install, await content(board, work / "bad"), work / "drc1")


@pytest.mark.kicad
async def test_shorts_in_file(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    board = f_r2(int(kicad_install.version.split(".")[0])).write(tmp_path)
    await check_shorts(kicad_install, board, tmp_path)


@pytest.mark.kicad
async def test_shorts_live(kicad_install: SandboxInstall, live_r2: Path, tmp_path: Path) -> None:
    await check_shorts(kicad_install, live_r2, tmp_path)
