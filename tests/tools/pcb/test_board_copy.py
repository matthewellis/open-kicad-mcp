# SPDX-License-Identifier: Apache-2.0
"""copy_board_items on closed boards."""

from __future__ import annotations

from pathlib import Path

import pytest

from open_kicad_mcp.kicad.board.model import BoardDoc
from tests.helpers import Tools

from .inventory_board import uid, write_inventory_board
from .test_board_layers import apply
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def board_of(path: Path) -> BoardDoc:
    return BoardDoc.parse(path.read_bytes(), lambda d: "r1:x")


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_025_copy_with_a_net_map(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    path = write_inventory_board(tmp_path, major)
    selection = {"uuids": [uid("R1"), uid("R2"), uid("sig1"), uid("sig2")]}
    before = board_of(path)
    sig_before = sorted(
        n.value_of("uuid") or "" for n in before.items() if before.net_of(n) == "SIG"
    )
    done = await apply(
        tools,
        "copy_board_items",
        board=str(path),
        selection=selection,
        offset={"x": 20, "y": 0},
        net_map={"SIG": "SIG2"},
    )
    plan = done["plan"]
    assert plan["counts"] == {"footprint": 2, "track": 2}
    assert plan["reference_renames"] == [{"from": "R1", "to": "R3"}, {"from": "R2", "to": "R4"}]
    assert plan["nets_created"] == ["SIG2"]
    assert set(done["uuid_map"]) == set(selection["uuids"])
    assert "unlinked_copies" in [w["code"] for w in done["warnings"]]
    after = board_of(path)
    sig_after = sorted(n.value_of("uuid") or "" for n in after.items() if after.net_of(n) == "SIG")
    assert sig_after == sig_before
    copies = [after.item(u) for u in done["uuid_map"].values()]
    assert all(c is not None for c in copies)
    track = after.item(done["uuid_map"][uid("sig1")])
    assert track is not None
    assert after.net_of(track) == "SIG2"
    start = track.find("start")
    assert start is not None
    assert start.get_float(0) == pytest.approx(29.2)
    r3 = next(f for f in after.footprints() if f.value_of("uuid") == done["uuid_map"][uid("R1")])
    assert r3.find("path") is None
    pads = {p.get(0): after.net_of(p) for p in r3.find_all("pad")}
    assert pads == {"1": "SIG2", "2": "GND"}


async def test_scn_inv_pcb_026_append_another_board(tools: Tools, tmp_path: Path) -> None:
    target = write_inventory_board(tmp_path / "a")
    other = write_inventory_board(tmp_path / "b")
    before = target.read_bytes()
    common = {"board": str(target), "source_board": str(other)}
    selection = {"references": ["R1"]}
    error = await tools.fail(
        "copy_board_items",
        **common,
        selection=selection,
        references="keep",
        offset={"x": 0, "y": 25},
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "duplicate_reference")
    done = await apply(
        tools, "copy_board_items", **common, selection=selection, offset={"x": 0, "y": 25}
    )
    assert done["plan"]["reference_renames"] == [{"from": "R1", "to": "R3"}]
    target.write_bytes(before)
    # SIG copper copied onto itself as GND would join the two nets.
    error = await tools.fail(
        "copy_board_items",
        board=str(target),
        selection={"uuids": [uid("sig1")]},
        net_map={"SIG": "GND"},
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "net_merge")
    assert target.read_bytes() == before


async def test_turn_and_place(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    done = await apply(
        tools,
        "copy_board_items",
        board=str(path),
        selection={"uuids": [uid("sig1")]},
        reference_point={"x": 9.2, "y": 10},
        place_at={"x": 9.2, "y": 30},
        rotation=90,
        net_map={"SIG": "X"},
    )
    track = board_of(path).item(done["uuid_map"][uid("sig1")])
    assert track is not None
    start, end = track.find("start"), track.find("end")
    assert start is not None
    assert end is not None
    assert (start.get_float(0), start.get_float(1)) == (9.2, 30)
    assert (end.get_float(0), end.get_float(1)) == pytest.approx((14.2, 30))


@pytest.mark.parametrize(
    ("selection", "reason"),
    [
        ({}, "one_of"),
        ({"all": True, "references": ["R1"]}, "one_of"),
        ({"uuids": ["nope"]}, None),
        ({"region": {"x1": 100, "y1": 100, "x2": 110, "y2": 110}}, "empty_selection"),
    ],
)
async def test_copy_refusals(
    tools: Tools, tmp_path: Path, selection: dict[str, object], reason: str | None
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("copy_board_items", board=str(path), selection=selection)
    assert error.get("reason") == reason or (reason is None and error["kind"] == "not_found")
    assert path.read_bytes() == before
