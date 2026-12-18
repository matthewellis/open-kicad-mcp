# SPDX-License-Identifier: Apache-2.0
"""plan_specctra_ses_import with hand-written sessions (A-RTE-17)."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from tests.helpers import Tools
from tests.tools.verification.fixtures import edit_board_file

from .autoroute_fixtures import DIVIDER_ROUTES, PLACES, exported, footprint, session, via, wire

PLAN = "plan_specctra_ses_import"


@pytest.mark.parametrize("major", [9, 10])
async def test_a_plan_changes_nothing(tools: Tools, tmp_path: Path, major: int) -> None:
    files = await exported(tools, tmp_path, major)
    before = files.project.board.read_bytes()
    plan = await tools.ok(PLAN, **files.args())
    assert plan["mutated"] is False
    assert (plan["track_count"], plan["arc_count"], plan["via_count"]) == (6, 0, 1)
    assert plan["nets_routed"] == ["/GND", "/OUT", "/VIN"]
    assert plan["nets_unrouted"] == []
    assert plan["vias"] == [
        {"position": {"x": 115.0, "y": 105.08}, "diameter": 0.6, "drill": 0.3, "net": "/GND"}
    ]
    gnd = [t for t in plan["tracks"] if t["net"] == "/GND"]
    assert {t["layer"] for t in gnd} == {"F.Cu", "B.Cu"}
    assert plan["copper_edge_check"]["passed"]
    assert plan["copper_edge_check"]["clearance"] == 0.5
    assert plan["plan_revision"].startswith("p1:")
    assert files.project.board.read_bytes() == before
    again = await tools.ok(PLAN, **files.args())
    assert again["plan_revision"] == plan["plan_revision"]


async def test_arcs_and_partial_sessions(tools: Tools, tmp_path: Path) -> None:
    arc = "(wire (qarc F.Cu 2000 1100000 -1000000 1190000 -1000000 1145000 -1045000))"
    files = await exported(tools, tmp_path, ses=session({"/VIN": [arc]}))
    plan = await tools.ok(PLAN, **files.args())
    assert plan["arc_count"] == 1
    assert plan["track_count"] == 0
    [made] = plan["arcs"]
    assert made["mid"] == {"x": 114.5, "y": pytest.approx(104.5 - 4.5 * 2**0.5, abs=1e-6)}
    assert plan["nets_unrouted"] == ["/GND", "/OUT"]


async def test_scn_sc_rte_045(tools: Tools, tmp_path: Path) -> None:
    files = await exported(tools, tmp_path)

    def move(doc: BoardDoc) -> None:
        at = footprint(doc, "R1").find("at")
        assert at is not None
        at.set(0, 121)

    edit_board_file(files.project.board, move)
    error = await tools.fail(PLAN, **files.args())
    assert error["kind"] == "stale_target"


@pytest.mark.parametrize(
    ("routes", "reason"),
    [
        (
            {"/VIN": [wire("F.Cu", [(110, 100), (119, 100)], width=0.1)]},
            "wire_below_netclass_width",
        ),
        ({"/VIN": [wire("F.Cu", [(110, 100), (110, 95.2)])]}, "copper_edge_clearance"),
        ({"/VIN": [wire("F.Cu", [(110, 100), (110, 94)])]}, "copper_off_board"),
        ({"NOPE": [wire("F.Cu", [(110, 100), (119, 100)])]}, "unknown_net"),
        ({"/GND": [via(115, 105.08, "via_999")]}, "via_padstack"),
        ({}, "no_route_primitives"),
    ],
)
async def test_scn_sc_rte_046(
    tools: Tools, tmp_path: Path, routes: dict[str, list[str]], reason: str
) -> None:
    files = await exported(tools, tmp_path, ses=session(routes))
    error = await tools.fail(PLAN, **files.args())
    assert error["kind"] == "plan_blocked"
    assert reason in error["reasons"], error


async def test_every_reason_is_reported(tools: Tools, tmp_path: Path) -> None:
    routes = {
        "/VIN": [wire("F.Cu", [(110, 100), (110, 95.2)], width=0.1)],
        "NOPE": [wire("F.Cu", [(110, 100), (119, 100)])],
    }
    files = await exported(tools, tmp_path, ses=session(routes))
    error = await tools.fail(PLAN, **files.args())
    assert set(error["reasons"]) == {
        "wire_below_netclass_width",
        "copper_edge_clearance",
        "unknown_net",
    }
    assert all("line" in d for d in error["details"] if d["reason"] != "copper_edge_clearance")


async def test_a_moved_part_blocks_the_plan(tools: Tools, tmp_path: Path) -> None:
    files = await exported(tools, tmp_path, ses=session(places={**PLACES, "R1": (121, 100)}))
    error = await tools.fail(PLAN, **files.args())
    assert error["reasons"] == ["placement_changed"]


BROKEN = {
    "not_a_session": "(pcb out)",
    "no_routes": "(session out.ses (base_design out.dsn))",
    "other_design": session().replace("(base_design out.dsn)", "(base_design other.dsn)"),
    "half_coordinate": session({"/VIN": [wire("F.Cu", [(110, 100), (119, 100)])]}).replace(
        "1190000 -1000000", "1190000.5 -1000000"
    ),
    "unknown_layer": session({"/VIN": [wire("In7.Cu", [(110, 100), (119, 100)])]}),
    "odd_path": session().replace("1100000 -1000000 1190000 -1000000", "1100000 -1000000 1190000"),
    "zero_length": session({"/VIN": [wire("F.Cu", [(110, 100), (110, 100)])]}),
    "unbalanced": session()[:-3],
    "twice": session().replace("(was_is)", "(was_is) (was_is)"),
}


@pytest.mark.parametrize("case", sorted(BROKEN))
async def test_a_broken_session_is_invalid(tools: Tools, tmp_path: Path, case: str) -> None:
    files = await exported(tools, tmp_path, ses=BROKEN[case])
    error = await tools.fail(PLAN, **files.args())
    assert error["kind"] == "invalid_argument", error
    assert error["field"] == "ses"
    assert "line" in error


async def test_the_manifest_must_fit(tools: Tools, tmp_path: Path) -> None:
    files = await exported(tools, tmp_path)
    files.manifest.write_text("[]")
    error = await tools.fail(PLAN, **files.args())
    assert error["kind"] == "invalid_argument"
    assert error["field"] == "manifest"
    error = await tools.fail(PLAN, **files.args(manifest=str(tmp_path / "none.json")))
    assert error["kind"] == "not_found"


def test_the_routes_reach_every_pin() -> None:
    assert sorted(DIVIDER_ROUTES) == ["/GND", "/OUT", "/VIN"]
