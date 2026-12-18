# SPDX-License-Identifier: Apache-2.0
"""edit_board_net on closed boards of both formats, loaded by kicad-cli, and live."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import f_r2
from .kicad import drc
from .test_tracks import Scenario, revision, unchanged
from .test_zones import listed, pour


async def nets(tools: Tools, board: Path) -> set[str]:
    body = await tools.ok("list_nets", board=str(board))
    return {row["name"] for row in body["nets"]}


async def apply(tools: Tools, board: Path, **args: Any) -> dict[str, Any]:
    plan = await tools.ok("edit_board_net", board=str(board), **args)
    assert plan["dry_run"] is True
    assert plan["changed"] is False
    return await tools.ok(
        "edit_board_net",
        board=str(board),
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
        **args,
    )


async def pad_nets(tools: Tools, board: Path, reference: str) -> list[str | None]:
    body = await tools.ok(
        "get_board_connected_items", board=str(board), start={"reference": reference, "pad": "1"}
    )
    return [body["net"]]


@pytest.mark.parametrize("major", [9, 10])
async def test_sc_inv_rte_009_rename_merge_delete(tools: Tools, tmp_path: Path, major: int) -> None:
    made = f_r2(major)
    track = made.track("N1", (9.225, 30), (13.225, 30))
    zone = pour(made, net="N1")
    board = made.write(tmp_path)
    board.with_suffix(".kicad_sch").write_text("(kicad_sch)\n")
    before = await revision(tools, board)

    plan = await tools.ok(
        "edit_board_net", board=str(board), action="rename", net="N1", new_name="DATA"
    )
    assert plan["plan"]["affected"] == {"track": 1, "zone": 1, "pad": 2}
    assert {(p["reference"], p["pad"]) for p in plan["plan"]["pads"]} == {("R1", "1"), ("R2", "1")}
    assert plan["plan"]["schematic_mismatch"] is True
    await unchanged(tools, board, before)
    error = await tools.fail(
        "edit_board_net", board=str(board), action="rename", net="N1", new_name="GND"
    )
    assert (error["kind"], error["reason"]) == ("conflict", "net_exists")
    error = await tools.fail(
        "edit_board_net",
        board=str(board),
        action="rename",
        net="N1",
        new_name="DATA",
        dry_run=False,
        expected_plan_revision="nope",
    )
    assert error["kind"] == "stale_target"
    await unchanged(tools, board, before)

    body = await apply(tools, board, action="rename", net="N1", new_name="DATA")
    assert "schematic_parity" in [w["code"] for w in body["warnings"]]
    assert "N1" not in await nets(tools, board)
    assert "DATA" in await nets(tools, board)
    assert await pad_nets(tools, board, "R2") == ["DATA"]
    (zone_row,) = await listed(tools, board)
    assert (zone_row["uuid"], zone_row["net"]) == (zone, "DATA")
    traces = (await tools.ok("query_traces", board=str(board), net="DATA"))["tracks"]
    assert [t["uuid"] for t in traces] == [track]

    body = await apply(tools, board, action="merge", net="DATA", new_name="GND")
    assert "DATA" not in await nets(tools, board)
    assert await pad_nets(tools, board, "R2") == ["GND"]
    assert (await listed(tools, board))[0]["net"] == "GND"

    error = await tools.fail("edit_board_net", board=str(board), action="delete", net="GND")
    assert (error["kind"], error["reason"]) == ("plan_blocked", "net_has_copper")
    body = await apply(tools, board, action="delete", net="GND", delete_copper=True)
    assert "GND" not in await nets(tools, board)
    assert await listed(tools, board) == []
    assert await pad_nets(tools, board, "R2") == [None]


async def test_refusals(tools: Tools, r2: Path) -> None:
    for args, kind in (
        ({"action": "rename", "net": "NOPE", "new_name": "X"}, "not_found"),
        ({"action": "merge", "net": "N1", "new_name": "NOPE"}, "not_found"),
        ({"action": "merge", "net": "N1", "new_name": "N1"}, "invalid_argument"),
        ({"action": "rename", "net": "N1"}, "invalid_argument"),
        ({"action": "delete", "net": "N1", "new_name": "X"}, "invalid_argument"),
    ):
        error = await tools.fail("edit_board_net", board=str(r2), **args)
        assert error["kind"] == kind, args
    error = await tools.fail(
        "edit_board_net", board=str(r2), action="rename", net="N1", new_name="X", dry_run=False
    )
    assert error["reason"] == "missing"


@pytest.mark.kicad
async def test_renamed_board_loads_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    made = f_r2(int(kicad_install.version.split(".")[0]))
    made.track("N1", (9.225, 30), (13.225, 30))
    pour(made, net="N1")
    board = made.write(tmp_path)
    await apply(tools, board, action="rename", net="N1", new_name="DATA")
    await apply(tools, board, action="merge", net="DATA", new_name="GND")
    found = await drc(kicad_install, board, tmp_path / "drc")
    assert not [v for v in found if v.rule in ("shorting_items", "net_conflict")]


async def live_refusal(tools: Tools, board: Path) -> None:
    error = await tools.fail(
        "edit_board_net", board=str(board), action="rename", net="N1", new_name="DATA"
    )
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


LIVE: list[Scenario] = [live_refusal]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
