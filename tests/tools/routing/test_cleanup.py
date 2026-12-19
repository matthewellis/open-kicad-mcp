# SPDX-License-Identifier: Apache-2.0
"""cleanup_tracks on a board with routing debris (SC-INV-RTE-005)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import Maker, f_r2
from .kicad import drc
from .test_tracks import Scenario, at, tracks


def debris(major: int = 10) -> tuple[Maker, dict[str, str]]:
    """F-R2 with an N1 route from R1 to R2 and all kinds of debris."""
    made = f_r2(major)
    ids = {
        "a": made.track("N1", (9.225, 30), (9.225, 33)),
        "b": made.track("N1", (9.225, 33), (11, 33)),
        "c": made.track("N1", (11, 33), (13.225, 33)),
        "d": made.track("N1", (13.225, 33), (13.225, 30)),
        "stub": made.track("N1", (13.225, 31.5), (12, 31.5)),
        "stub2": made.track("N1", (12, 31.5), (12, 32)),
        "zero": made.track("N1", (5, 35), (5, 35)),
        "in_pad": made.track("N1", (9.1, 30), (9.35, 30), width=0.2),
        "one_layer": made.via("N1", 9.225, 33),
        "short": made.track("N1", (13.225, 30), (14.775, 30)),
        "g1": made.track("GND", (45.775, 35), (45.775, 37)),
        "via": made.via("GND", 45.775, 37),
        "twin": made.via("GND", 45.775, 37, size=0.5),
        "g2": made.track("GND", (45.775, 37), (2, 22.54), layer="B.Cu"),
    }
    return made, ids


async def cleanup(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    return await tools.ok("cleanup_tracks", board=str(board), **args)


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    plan = await cleanup(tools, board, **args)
    return await cleanup(
        tools, board, dry_run=False, expected_plan_revision=plan["plan_revision"], **args
    )


def found(body: dict[str, Any]) -> list[tuple[str, list[str], str]]:
    return [(f["check"], f["uuids"], f["action"]) for f in body["plan"]["findings"]]


async def test_sc_inv_rte_005_cleanup(tools: Tools, tmp_path: Path) -> None:
    made, ids = debris()
    board = made.write(tmp_path)
    body = await cleanup(tools, board)
    assert sorted(found(body)) == sorted(
        [
            ("redundant_vias", [ids["one_layer"]], "delete"),
            ("redundant_vias", [ids["twin"]], "delete"),
            ("dangling_tracks", [ids["stub"]], "delete"),
            ("dangling_tracks", [ids["stub2"]], "delete"),
            ("zero_length", [ids["zero"]], "delete"),
            ("track_in_pad", [ids["in_pad"]], "delete"),
            ("merge_collinear", [ids["b"], ids["c"]], "merge"),
        ]
    )
    assert next(f["check"] for f in body["plan"]["findings"]) == "redundant_vias"
    assert body["plan"]["counts"]["dangling_tracks"] == 2
    assert body["changed"] is False
    assert body["deleted"] == []
    done = await cleanup(tools, board, dry_run=False, expected_plan_revision=body["plan_revision"])
    assert done["changed"] is True
    assert len(done["deleted"]) == 6
    (merge,) = done["merged"]
    assert merge["removed_uuids"] == [ids["b"], ids["c"]]
    (new,) = [t for t in await tracks(tools, board) if t["uuid"] == merge["new_uuid"]]
    assert {(p["x"], p["y"]) for p in (new["start"], new["end"])} == {(9.225, 33), (13.225, 33)}
    again = await cleanup(tools, board)
    assert again["plan"]["findings"] == []
    # Only the shorts check finds the track from R2 pad 1 (N1) to pad 2 (+3V3).
    body = await cleanup(tools, board, checks=["shorts"])
    (short,) = body["plan"]["findings"]
    assert short["uuids"] == [ids["short"]]
    assert short["other_nets"] == ["+3V3"]
    await apply(tools, board, checks=["shorts"])
    assert ids["short"] not in {t["uuid"] for t in await tracks(tools, board)}


async def test_filters_and_locks(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    kept = made.track("N1", (20, 35), (22, 35), locked=True)
    loose = made.track("GND", (30, 35), (32, 35))
    board = made.write(tmp_path)
    body = await cleanup(tools, board, nets=["N1"], checks=["dangling_tracks"])
    assert found(body) == [("dangling_tracks", [kept], "keep_locked")]
    body = await apply(tools, board, nets=["N1"], include_locked=True)
    assert [r["uuid"] for r in body["deleted"]] == [kept]
    remaining = {t["uuid"] for t in await tracks(tools, board)}
    assert loose in remaining
    assert kept not in remaining
    error = await tools.fail("cleanup_tracks", board=str(board), nets=["NOPE"])
    assert error["kind"] == "not_found"
    error = await tools.fail("cleanup_tracks", board=str(board), checks=["sweep"])
    assert error["kind"] == "invalid_argument"
    error = await tools.fail("cleanup_tracks", board=str(board), dry_run=False)
    assert error["kind"] == "invalid_argument"


async def test_stale_plan(tools: Tools, tmp_path: Path) -> None:
    made, _ = debris()
    board = made.write(tmp_path)
    plan = await cleanup(tools, board)
    await tools.ok(
        "route_trace", board=str(board), net="GND", layer="F.Cu", start=at(30, 38), end=at(32, 38)
    )
    error = await tools.fail(
        "cleanup_tracks",
        board=str(board),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert error["kind"] == "stale_target"


async def test_joints_that_stay(tools: Tools, tmp_path: Path) -> None:
    made = f_r2(10)
    # Collinear but with a via at the joint, a bend, a different width, and a T.
    a = made.track("N1", (9.225, 30), (9.225, 32))
    made.track("N1", (9.225, 32), (9.225, 34))
    made.via("N1", 9.225, 32)
    made.track("N1", (9.225, 34), (11, 35))
    made.track("N1", (11, 35), (12, 35), width=0.3)
    made.track("N1", (12, 35), (13.225, 35))
    made.track("N1", (13.225, 35), (13.225, 30))
    made.track("N1", (13.225, 35), (14, 35))
    made.track("N1", (14, 35), (14, 35.5))
    board = made.write(tmp_path)
    body = await cleanup(tools, board, checks=["merge_collinear"])
    assert found(body) == []
    assert a


@pytest.mark.kicad
async def test_cleaned_board_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    made, _ = debris(kicad_install.major)
    board = made.write(tmp_path)
    before = await drc(kicad_install, board, tmp_path / "before")
    assert any(v.rule == "track_dangling" for v in before)
    await apply(tools, board)
    after = await drc(kicad_install, board, tmp_path / "after")
    assert not [v for v in after if v.rule in ("track_dangling", "via_dangling")]
    await apply(tools, board, checks=["shorts"])
    after = await drc(kicad_install, board, tmp_path / "shorts")
    assert not [v for v in after if v.rule == "shorting_items"]


async def live_cleanup(tools: Tools, board: Path) -> None:
    name = str(board)
    await tools.ok(
        "route_trace", board=name, net="GND", layer="F.Cu", start=at(30, 35), end=at(32, 35)
    )
    body = await apply(tools, board, nets=["GND"], checks=["dangling_tracks"])
    assert body["source"] == "live"
    assert len(body["deleted"]) == 1


LIVE: list[Scenario] = [live_cleanup]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
