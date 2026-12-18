# SPDX-License-Identifier: Apache-2.0
"""Stitching vias, judged by geometry and by KiCad's DRC."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board.contact import point_segment_distance
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build
from open_kicad_mcp.tools.routing import stitching
from tests.helpers import Tools

from ..export_manufacturing.conftest import private_tools
from .boards import Maker, f_r2, keepout
from .kicad import drc, shorts
from .test_shorts import content
from .test_tracks import at, revision, route, unchanged
from .test_zones import BOARD, pour

Spots = list[tuple[float, float]]
BOARD_AREA = ((30, 30), (38, 30), (38, 38), (30, 38))
PART_AREA = ((6, 30), (14, 30), (14, 38), (6, 38))
ARC = ((10, 25), (20, 15), (30, 25))


def f_stitch(major: int) -> Maker:
    """50 x 50 mm with a GND pour on B.Cu and signals on F.Cu, held by plated pads."""
    made = Maker(major, ("GND", "SIG"))
    made.outline(0, 0, 50, 50)
    pour(made)
    made.track("SIG", (5, 11), (45, 11))
    made.track("SIG", ARC[0], ARC[2], mid=ARC[1])
    made.track("SIG", (45, 11), (45, 48))
    nets = ((1, 5, 11, "SIG"), (2, 10, 25, "SIG"), (3, 45, 48, "SIG"), (4, 2.5, 2.5, "GND"))
    for n, x, y, net in nets:
        hole = made.pad("1", 0, 0, 1.6, 1.6, net, shape="circle", kind="thru_hole", drill=0.8)
        made.footprint(f"H{n}", x, y, [hole])
    part = made.footprint("P1", 10, 40, [made.pad("1", 0, 0, 1, 1, "GND")])
    made.board.add(keepout(*BOARD_AREA, vias=True))
    owner = next(f for f in made.board.footprints() if f.value_of("uuid") == part)
    owner.append(keepout(*PART_AREA, vias=True))
    return made


def spots(body: dict[str, Any]) -> Spots:
    return [(p["x"], p["y"]) for p in body["placed"]]


async def plan(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("add_stitching_vias", board=str(board), **args)


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    token = (await plan(tools, board, **args))["plan_revision"]
    return await plan(tools, board, **args, dry_run=False, expected_plan_revision=token)


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return f_stitch(request.param).write(tmp_path)


def check_places(found: Spots, r: float = 0.3, clearance: float = 0.2, edge: float = 0.5) -> None:
    for p in found:
        for a, b in (((5, 11), (45, 11)), ((45, 11), (45, 48))):
            assert point_segment_distance(p, a, b) >= r + 0.125 + clearance
        if p[1] < 25:
            assert abs(math.dist(p, (20, 25)) - 10) >= r + 0.125 + clearance
        assert min(*p, 50 - p[0], 50 - p[1]) >= edge + r
        for x1, y1, x2, y2 in ((30, 30, 38, 38), (6, 30, 14, 38)):
            assert math.hypot(max(x1 - p[0], 0, p[0] - x2), max(y1 - p[1], 0, p[1] - y2)) >= r


async def test_scn_rte_023_plan_and_apply(tools: Tools, board: Path) -> None:
    before = await revision(tools, board)
    body = await plan(tools, board, pitch=1.3)
    assert (body["net"], body["dry_run"], body["changed"]) == ("GND", True, False)
    found, summary = spots(body), body["summary"]
    assert len(found) > 800
    check_places(found)
    skips = sum(summary[f"skipped_{why}"] for why in ("outside_zone", "collision", "keepout"))
    assert summary["candidates_evaluated"] == len(found) + skips
    assert summary["skipped_collision"] > 0 < summary["skipped_keepout"]
    assert body["parameters"]["pitch"] == 1.3
    assert len(spots(await plan(tools, board, max_vias=5))) == 5
    for change, kind, reason in (
        ({"drill": 0.6}, "invalid_argument", "drill_too_large"),
        ({"strategies": ["foo"]}, "invalid_argument", None),
        ({"strategies": ["around_references"]}, "invalid_argument", "references_required"),
        ({"net": "NOPE"}, "not_found", None),
        ({"edge_margin": 30}, "plan_blocked", "edge_margin_too_large"),
        ({"pitch": 0.01}, "invalid_argument", "pitch_too_small"),
        ({"dry_run": False}, "invalid_argument", "missing"),
    ):
        error = await tools.fail("add_stitching_vias", board=str(board), **change)
        assert (error["kind"], error.get("reason") if reason else None) == (kind, reason), change
    await unchanged(tools, board, before)

    body = await plan(tools, board)
    token = body["plan_revision"]
    track = (await tools.ok("query_traces", board=str(board)))["tracks"][0]
    await tools.ok("modify_trace", board=str(board), uuid=track["uuid"], width=0.3)
    error = await tools.fail(
        "add_stitching_vias", board=str(board), dry_run=False, expected_plan_revision=token
    )
    assert error["kind"] == "stale_target"
    body = await plan(tools, board)
    done = await plan(tools, board, dry_run=False, expected_plan_revision=body["plan_revision"])
    assert done["changed"] is True
    assert done["placed"] == body["placed"]
    vias = (await tools.ok("query_vias", board=str(board)))["vias"]
    assert sorted((v["position"]["x"], v["position"]["y"]) for v in vias) == sorted(spots(body))
    assert all(v["free"] and v["net"] == "GND" and v["drill"] == 0.3 for v in vias)
    # The same places are taken now.
    assert not set(spots(await plan(tools, board))) & set(spots(body))


async def test_below_minimum(tools: Tools, board: Path) -> None:
    project = board.with_suffix(".kicad_pro")
    data = json.loads(project.read_text())
    data["board"]["design_settings"]["rules"] |= {
        "min_via_diameter": 0.5,
        "min_via_annular_width": 0.1,
    }
    project.write_text(json.dumps(data))
    error = await tools.fail("add_stitching_vias", board=str(board), diameter=0.45, drill=0.3)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "below_board_minimum")
    assert [r["rule"] for r in error["reasons"]] == ["min_via_diameter", "min_via_annular_width"]


async def test_strategies(tools: Tools, board: Path) -> None:
    around = {"strategies": ["around_references"], "reference_radius": 1, "pitch": 1}
    body = await plan(tools, board, **around, references=["H4", "X9"])
    assert "unknown_reference" in [w["code"] for w in body["warnings"]]
    assert set(spots(body)) <= {(x, y) for x in (1.5, 2.5, 3.5) for y in (1.5, 2.5, 3.5)}
    assert 4 <= len(spots(body)) < 9  # not in the hole of H4
    body = await plan(tools, board, strategies=["in_zones"])
    assert body["summary"]["skipped_outside_zone"] > 0  # the pour ends 11 mm above the bottom
    assert body["summary"]["zone_note"]
    assert max(y for _, y in spots(body)) < 39


async def test_notched_outline(tools: Tools, tmp_path: Path) -> None:
    made = Maker(10, ("GND",))
    corners = ((0, 0), (20, 0), (20, 20), (12, 20), (12, 5), (8, 5), (8, 20), (0, 20))
    made.add(
        "gr_poly",
        build("pts", *(build("xy", *p) for p in corners)),
        build("stroke", build("width", 0.05), build("type", "solid")),
        build("fill", False),
        build("layer", "Edge.Cuts"),
    )
    made.footprint("P1", 4, 4, [made.pad("1", 0, 0, 1, 1, "GND")])
    board = made.write(tmp_path)
    found = spots(await plan(tools, board, pitch=1))
    assert found
    assert not [p for p in found if 7.2 < p[0] < 12.8 and p[1] > 4.2]
    made.root.remove(next(iter(made.root.find_all("gr_poly"))))
    error = await tools.fail("add_stitching_vias", board=str(made.write(tmp_path, "b")))
    assert error["reason"] == "no_board_outline"


# KiCad's verdict --------------------------------------------------------------------------------

RULES = """(version 1)
(rule "no ground vias here"
  (condition "A.Type == 'Via' && A.NetName == 'GND' && A.intersectsArea('quiet')")
  (constraint disallow via))
"""


@pytest.mark.kicad
async def test_keepout_coordinates(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """The corners of a footprint's rule area are board coordinates."""
    made = f_stitch(int(kicad_install.version.split(".")[0]))
    uuids = {
        made.via("GND", 34, 34): True,
        made.via("GND", 8, 32): True,
        made.via("GND", 8, 42): False,
        made.via("GND", 20, 40): False,
    }
    found = await drc(kicad_install, made.write(tmp_path), tmp_path / "drc")
    hit = {i.uuid for v in found if v.rule == "items_not_allowed" for i in v.items}
    assert {u: u in hit for u in uuids} == uuids


@pytest.mark.kicad
async def test_scn_rte_024_verify_with_drc(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = private_tools(kicad_install, tmp_path, monkeypatch)
    made = f_stitch(tools.major)
    quiet = keepout((18, 40), (28, 40), (28, 48), (18, 48), footprints=True)
    quiet.append(build("name", "quiet"))
    made.board.add(quiet)
    board = made.write(tmp_path / "p")
    board.with_suffix(".kicad_dru").write_text(RULES)
    before = await revision(tools, board)
    plain = await plan(tools, board, pitch=2)
    check_places(spots(plain))
    args = {"pitch": 2, "verify_with_drc": True}
    body = await plan(tools, board, **args)
    await unchanged(tools, board, before)
    summary = body["summary"]
    assert summary["drc_runs"] == 1
    assert (summary["drc_note"] is None) == (tools.major >= 10)
    rejected = {(r["x"], r["y"]): r["rule"] for r in summary["drc_rejected"]}
    forbidden = {(x, y) for x, y in spots(plain) if 18 <= x <= 28 and 40 <= y <= 48}
    assert forbidden
    assert forbidden <= rejected.keys()
    assert {rejected[p] for p in forbidden} == {"items_not_allowed"}
    assert set(spots(body)) == set(spots(plain)) - rejected.keys()

    async def no_drc(*_: Any) -> Any:
        raise AssertionError("DRC must not run again for the same plan")

    monkeypatch.setattr(stitching, "_verify", no_drc)
    token = body["plan_revision"]
    done = await plan(tools, board, **args, dry_run=False, expected_plan_revision=token)
    assert done["placed"] == body["placed"]


DENSE = {"pitch": 1.27, "clearance": 0}


async def check_no_shorts(install: SandboxInstall, board: Path, work: Path) -> None:
    """Dense stitching shorts nothing."""
    tools = Tools(board.parent)
    body = await apply(tools, board, **DENSE)
    assert len(spots(body)) > 300
    assert not await shorts(install, await content(board, work / "good"), work / "drc0")
    vias = (await tools.ok("query_vias", board=str(board), limit=10_000))["vias"]
    assert {v["net"] for v in vias} == {"GND"}


@pytest.mark.kicad
async def test_no_shorts_in_file(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    board = f_r2(int(kicad_install.version.split(".")[0])).write(tmp_path)
    await check_no_shorts(kicad_install, board, tmp_path)
    # Without the collision check it would. A live board is not put through this: KiCad is busy
    # for minutes with hundreds of shorts, and test_shorts.py shows the refusals there.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(stitching._Place, "collides", lambda *_: False)  # pyright: ignore[reportPrivateUsage]
        await apply(Tools(board.parent), board, **DENSE)
    assert await shorts(kicad_install, board, tmp_path / "bad")


@pytest.mark.kicad
async def test_no_shorts_live(kicad_install: SandboxInstall, live_r2: Path, tmp_path: Path) -> None:
    """Also through the fill of a plane on another net."""
    tools = Tools(live_r2.parent)
    plane = {"net": "+3V3", "layer": "In1.Cu", "outline": BOARD}
    await tools.ok("add_zone", board=str(live_r2), **plane)
    await check_no_shorts(kicad_install, live_r2, tmp_path)


@pytest.mark.kicad
async def test_live(live_r2: Path) -> None:
    tools, board = Tools(live_r2.parent), live_r2
    before = await revision(tools, board)
    body = await plan(tools, board)
    await unchanged(tools, board, before)
    token = body["plan_revision"]
    await route(tools, board, (10, 10), (20, 10))
    args = {"dry_run": False, "expected_plan_revision": token}
    error = await tools.fail("add_stitching_vias", board=str(board), **args)
    assert error["kind"] == "stale_target"
    done = await apply(tools, board)
    assert done["source"] == "live"
    vias = (await tools.ok("query_vias", board=str(board)))["vias"]
    assert len(vias) == len(done["placed"]) > 10
    assert at(*spots(done)[0]) in [v["position"] for v in vias]
