# SPDX-License-Identifier: Apache-2.0
"""set_teardrops on closed boards of both formats, loaded by kicad-cli, and live."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import Maker, f_r2
from .kicad import drc
from .test_tracks import Scenario, revision, unchanged


def routed(major: int) -> tuple[Maker, dict[str, str]]:
    """N1 from R1.1 through two vias to R2.1; GND tracks of two widths with a via; a lone via."""
    made = f_r2(major)
    ids = {
        "a": made.track("N1", (9.225, 30), (9.225, 33)),
        "va": made.via("N1", 9.225, 33),
        "b": made.track("N1", (9.225, 33), (13.225, 33), layer="B.Cu", width=0.4),
        "vb": made.via("N1", 13.225, 33, locked=True),
        "c": made.track("N1", (13.225, 33), (13.225, 30)),
        "g": made.track("GND", (40, 20), (40, 25)),
        "vg": made.via("GND", 40, 25),
        "wide": made.track("GND", (40, 20), (44, 20), width=0.6),
        "lone": made.via("GND", 45, 10),
    }
    return made, ids


async def plan(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("set_teardrops", board=str(board), **args)


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    first = await plan(tools, board, **args)
    return await plan(
        tools, board, dry_run=False, expected_plan_revision=first["plan_revision"], **args
    )


@pytest.mark.parametrize("major", [9, 10])
async def test_sc_inv_rte_004_bulk(tools: Tools, tmp_path: Path, major: int) -> None:
    made, ids = routed(major)
    board = made.write(tmp_path)
    before = await revision(tools, board)
    scope: dict[str, Any] = {"vias": True, "pads": False, "nets": ["N1"]}
    body = await plan(tools, board, action="add", scope=scope)
    assert [(t["kind"], t["uuid"], t["after"]) for t in body["plan"]["targets"]] == [
        ("via", ids["va"], "on")
    ]  # the other via is locked
    await unchanged(tools, board, before)
    body = await apply(tools, board, action="add", scope=scope, params={"curve_points": 5})
    assert body["changed_count"] == 1
    assert "refill_needed" in [w["code"] for w in body["warnings"]]
    text = board.read_text()
    assert "(curved_edges yes)" in text
    assert "(enabled yes)" in text
    again = await plan(tools, board, action="add", scope=scope)
    assert [t["current"] for t in again["plan"]["targets"]] == ["on"]
    error = await tools.fail(
        "set_teardrops",
        board=str(board),
        action="remove",
        scope=scope,
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "plan_revision_mismatch")
    body = await apply(tools, board, action="remove", scope=scope | {"include_locked": True})
    assert {t["uuid"] for t in body["plan"]["targets"]} == {ids["va"], ids["vb"]}
    assert body["changed_count"] == 1  # the locked via was already off
    assert "(enabled yes)" not in board.read_text()
    assert "(curved_edges yes)" in board.read_text()  # remove keeps the stored shape


async def test_pads_and_junctions(tools: Tools, tmp_path: Path) -> None:
    made, ids = routed(10)
    board = made.write(tmp_path)
    body = await plan(
        tools,
        board,
        action="add",
        scope={"vias": False, "references": ["R1", "R2"], "track_to_track": True},
    )
    pads = {(t["reference"], t["pad"]) for t in body["plan"]["targets"] if t["kind"] == "pad"}
    assert pads == {("R1", "1"), ("R2", "1")}  # the GND pads have no track
    junctions = [t for t in body["plan"]["targets"] if t["kind"] == "track_junction"]
    assert {t["uuid"] for t in junctions} == {ids["g"]}
    assert "track_to_track_board_setting" in [w["code"] for w in body["warnings"]]
    body = await apply(tools, board, action="add", scope={"vias": False, "rect_shapes": True})
    assert body["changed_count"] == 2
    assert board.read_text().count("(enabled yes)") == 2
    body = await plan(tools, board, action="add", scope={"vias": False, "round_shapes": True})
    assert body["plan"]["targets"] == []
    for args, kind in (
        ({"scope": {"pads": False, "vias": False}}, "invalid_argument"),
        ({"scope": {"nets": ["NOPE"]}}, "not_found"),
        ({"scope": {"netclasses": ["NOPE"]}}, "not_found"),
        ({"scope": {"references": ["R9"]}}, "not_found"),
        ({"params": {"length_ratio": 2}}, "invalid_argument"),
    ):
        error = await tools.fail("set_teardrops", board=str(board), action="add", **args)
        assert error["kind"] == kind, args


@pytest.mark.kicad
async def test_teardrops_load_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    made, _ = routed(int(kicad_install.version.split(".")[0]))
    board = made.write(tmp_path)
    await apply(tools, board, action="add", params={"max_length": 1.5, "curve_points": 3})
    found = await drc(kicad_install, board, tmp_path / "drc")
    assert not [v for v in found if "teardrop" in v.rule]


async def live_teardrops(tools: Tools, board: Path) -> None:
    track = {"net": "GND", "layer": "F.Cu", "start": {"x": 40, "y": 20}, "end": {"x": 40, "y": 25}}
    await tools.ok("route_trace", board=str(board), **track)
    await tools.ok("add_via", board=str(board), net="GND", position={"x": 40, "y": 25})
    body = await plan(tools, board, action="add", scope={"pads": False})
    assert body["plan"]["counts"] == {"via": 1}
    error = await tools.fail(
        "set_teardrops",
        board=str(board),
        action="add",
        scope={"pads": False},
        dry_run=False,
        expected_plan_revision=body["plan_revision"],
    )
    assert error["reason"] == "file_open_in_kicad"


LIVE: list[Scenario] = [live_teardrops]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
