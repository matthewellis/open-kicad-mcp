# SPDX-License-Identifier: Apache-2.0
"""edit_zone on closed boards, on boards open in KiCad, and loaded by kicad-cli."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse
from tests.helpers import Tools

from .boards import f_r2
from .kicad import drc
from .test_tracks import Scenario, at, revision, unchanged
from .test_zones import BOARD, SQUARE, codes, listed, pour

INNER = [at(20, 20), at(24, 20), at(24, 24), at(20, 24)]


async def zone_on(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    args = {"net": "GND", "layer": "B.Cu", "outline": BOARD, "refill": False} | args
    return (await tools.ok("add_zone", board=str(board), **args))["zone"]


async def test_sc_inv_rte_001_properties(tools: Tools, r2: Path) -> None:
    zone = await zone_on(tools, r2)
    other = await zone_on(tools, r2, net="+3V3", layer="F.Cu", outline=SQUARE)
    changes = {"priority": 2, "clearance": 0.3, "pad_connection": "thermal_tht_only"}
    changes |= {"thermal_gap": 0.4, "spoke_width": 0.35, "name": "ground"}
    body = await tools.ok("edit_zone", board=str(r2), uuid=zone["uuid"], **changes)
    for name, value in changes.items():
        assert body["zone"][name] == value, name
    (after, untouched) = sorted(await listed(tools, r2), key=lambda z: z["net"] != "GND")
    assert after == body["zone"]
    fill = ("is_filled", "filled_area")  # a live refill fills every zone
    assert {k: v for k, v in untouched.items() if k not in fill} == {
        k: v for k, v in other.items() if k not in fill
    }
    if body["source"] == "file":
        assert "zone_unfilled" in codes(body)
    again = await tools.ok("edit_zone", board=str(r2), uuid=zone["uuid"], **changes)
    assert again["changed"] is False


async def test_sc_inv_rte_002_hatch_smoothing_islands(tools: Tools, r2: Path) -> None:
    zone = await zone_on(tools, r2)
    args: dict[str, Any] = {"fill_mode": "hatch", "hatch": {"orientation": 45, "width": 0.3}}
    args["hatch"]["gap"] = 0.6
    args |= {"island_removal": "below_area", "min_island_area": 2}
    live = (await tools.ok("list_zones", board=str(r2)))["source"] == "live"
    if not live:
        args |= {"corner_smoothing": "fillet", "corner_radius": 1.0}
    body = await tools.ok("edit_zone", board=str(r2), uuid=zone["uuid"], **args)
    got = body["zone"]
    assert got["fill_mode"] == "hatch"
    assert (got["hatch"]["orientation"], got["hatch"]["width"], got["hatch"]["gap"]) == (
        45,
        0.3,
        0.6,
    )
    assert (got["island_removal"], got["min_island_area"]) == ("below_area", 2)
    if not live:
        assert (got["corner_smoothing"], got["corner_radius"]) == ("fillet", 1.0)
    before = await revision(tools, r2)
    error = await tools.fail(
        "edit_zone", board=str(r2), uuid=zone["uuid"], island_removal="always", min_island_area=3
    )
    assert error["field"] == "min_island_area"
    if not live:
        error = await tools.fail("edit_zone", board=str(r2), uuid=zone["uuid"], corner_radius=0)
        assert error["reason"] == "corner_radius_required"
    await unchanged(tools, r2, before)
    # Back to solid, and islands always removed
    body = await tools.ok(
        "edit_zone", board=str(r2), uuid=zone["uuid"], fill_mode="solid", island_removal="always"
    )
    assert (body["zone"]["fill_mode"], body["zone"]["hatch"]) == ("solid", None)
    assert body["zone"]["min_island_area"] is None


async def test_below_area_needs_an_area(tools: Tools, r2: Path) -> None:
    zone = await zone_on(tools, r2)
    before = await revision(tools, r2)
    error = await tools.fail(
        "edit_zone", board=str(r2), uuid=zone["uuid"], island_removal="below_area"
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "min_island_area")
    await unchanged(tools, r2, before)


async def test_sc_inv_rte_003_layer_overrides(tools: Tools, r2: Path) -> None:
    zone = await zone_on(tools, r2, layer=None, layers=["F.Cu", "B.Cu"], fill_mode="hatch")
    before = await revision(tools, r2)
    offset = {"B.Cu": {"hatch_offset": at(0.2, 0)}}
    if "(version 2024" in r2.read_text():
        error = await tools.fail(
            "edit_zone", board=str(r2), uuid=zone["uuid"], layer_overrides=offset
        )
        assert (error["capability"], error["required_version"]) == (
            "fmt_zone_layer_override",
            "10",
        )
        await unchanged(tools, r2, before)
        return
    body = await tools.ok("edit_zone", board=str(r2), uuid=zone["uuid"], layer_overrides=offset)
    assert body["zone"]["layer_overrides"] == offset
    # The zone leaves B.Cu, and its setting for B.Cu goes with it.
    body = await tools.ok("edit_zone", board=str(r2), uuid=zone["uuid"], layers=["F.Cu"])
    assert body["zone"]["layer_overrides"] == {}
    assert "layer_override_dropped" in codes(body)
    error = await tools.fail("edit_zone", board=str(r2), uuid=zone["uuid"], layer_overrides=offset)
    assert error["reason"] == "layer_not_in_zone"


async def test_outline_and_cutouts(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    uuid = pour(made)
    zone = next(made.root.find_all("zone"))
    zone.append(parse(b"(polygon (pts (xy 20 20) (xy 24 20) (xy 24 24) (xy 20 24)))").root)
    board = made.write(tmp_path)
    before = await revision(tools, board)
    error = await tools.fail("edit_zone", board=str(board), uuid=uuid, outline=SQUARE)
    assert error["reason"] == "cutout_outside_outline"
    bow_tie = [at(5, 5), at(45, 35), at(45, 5), at(5, 35)]
    error = await tools.fail("edit_zone", board=str(board), uuid=uuid, outline=bow_tie)
    assert error["field"] == "outline"
    await unchanged(tools, board, before)
    bigger = [at(2, 2), at(48, 2), at(48, 38), at(2, 38)]
    body = await tools.ok("edit_zone", board=str(board), uuid=uuid, outline=bigger)
    assert body["zone"]["bbox"] == {"x1": 2, "y1": 2, "x2": 48, "y2": 38}
    text = board.read_text()
    assert "(xy 20 20)" in text
    assert "(xy 48 38)" in text


async def test_refusals(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    locked = pour(made, locked=True)
    board = made.write(tmp_path)
    area = await tools.ok(
        "add_rule_area", board=str(board), name="K", layers=["F.Cu"], outline=SQUARE
    )
    before = await revision(tools, board)
    for args, reason in (
        ({"uuid": locked}, "nothing_to_change"),
        ({"uuid": area["zone"]["uuid"], "priority": 1}, "is_rule_area"),
        ({"uuid": locked, "layers": ["Edge.Cuts"]}, None),
    ):
        error = await tools.fail("edit_zone", board=str(board), **args)
        assert error["kind"] == "invalid_argument"
        if reason:
            assert error["reason"] == reason
    error = await tools.fail("edit_zone", board=str(board), uuid=locked, net="NOPE")
    assert (error["kind"], error["what"]) == ("not_found", "net")
    error = await tools.fail("edit_zone", board=str(board), uuid="nope", priority=1)
    assert error["kind"] == "not_found"
    error = await tools.fail("edit_zone", board=str(board), uuid=locked, priority=4)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
    await unchanged(tools, board, before)
    body = await tools.ok("edit_zone", board=str(board), uuid=locked, priority=4, locked=False)
    assert (body["zone"]["priority"], body["zone"]["locked"]) == (4, False)
    body = await tools.ok("edit_zone", board=str(board), uuid=locked, net="")
    assert body["zone"]["net"] == ""


async def test_keeps_unknown_tokens(tools: Tools, tmp_path: Path) -> None:
    """Tokens of a later KiCad, in the zone and in its fill, stay where they are."""
    made = f_r2(10)
    uuid = pour(made)
    zone = next(made.root.find_all("zone"))
    zone.append(build("future_token", 7))
    fill = zone.find("fill")
    assert fill is not None
    fill.append(build("future_fill", "x"))
    zone.append(parse(b"(filled_polygon (layer B.Cu) (pts (xy 1 1) (xy 2 1) (xy 2 2)))").root)
    board = made.write(tmp_path)
    body = await tools.ok("edit_zone", board=str(board), uuid=uuid, priority=1)
    assert body["zone"]["is_filled"] is False
    text = board.read_text()
    assert "(future_token 7)" in text
    assert '(future_fill "x")' in text
    assert "filled_polygon" not in text


@pytest.mark.kicad
async def test_edited_zones_load_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    board = f_r2(int(kicad_install.version.split(".")[0])).write(tmp_path)
    zone = await zone_on(tools, board, layer=None, layers=["F.Cu", "B.Cu"])
    args: dict[str, Any] = {"fill_mode": "hatch", "hatch": {"orientation": 45, "width": 0.3}}
    args |= {"corner_smoothing": "fillet", "corner_radius": 1.0, "priority": 2}
    args |= {"island_removal": "below_area", "min_island_area": 2, "outline": SQUARE}
    if not kicad_install.version.startswith("9"):
        args["layer_overrides"] = {"B.Cu": {"hatch_offset": at(0.2, 0)}}
    await tools.ok("edit_zone", board=str(board), uuid=zone["uuid"], **args)
    found = await drc(kicad_install, board, tmp_path / "drc")
    assert not [v for v in found if "zone" in v.rule and "fill" not in v.rule]


async def live_edit(tools: Tools, board: Path) -> None:
    zone = await zone_on(tools, board)
    body = await tools.ok(
        "edit_zone", board=str(board), uuid=zone["uuid"], priority=3, outline=SQUARE
    )
    assert (body["source"], body["refilled"], body["zone"]["is_filled"]) == ("live", True, True)
    assert body["zone"]["bbox"] == {"x1": 5, "y1": 5, "x2": 15, "y2": 15}
    (listed_zone,) = await listed(tools, board)
    assert listed_zone["priority"] == 3


LIVE: list[Scenario] = [
    test_sc_inv_rte_001_properties,
    test_sc_inv_rte_002_hatch_smoothing_islands,
    test_below_area_needs_an_area,
    live_edit,
]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
