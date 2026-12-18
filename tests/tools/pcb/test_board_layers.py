# SPDX-License-Identifier: Apache-2.0
"""set_board_layers and swap_board_layers on closed boards."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import Node, build, parse, sym
from tests.helpers import Tools

from .inventory_board import uid, write_inventory_board
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


async def apply(tools: Tools, name: str, **arguments: Any) -> dict[str, Any]:
    """Plan, then apply the same plan."""
    plan = await tools.ok(name, **arguments)
    assert plan["dry_run"] is True
    assert plan["changed"] is False
    done = await tools.ok(
        name, **arguments, dry_run=False, expected_plan_revision=plan["plan_revision"]
    )
    assert done["plan"] == plan["plan"]
    assert done["plan_revision"] == plan["plan_revision"]
    return done


def edit(path: Path, *nodes: Node) -> None:
    document = parse(path.read_bytes())
    tail = document.root.find("embedded_fonts")
    assert tail is not None
    for node in nodes:
        document.root.insert_before(tail, node)
    path.write_bytes(document.to_bytes())


def item(path: Path, name: str) -> Node:
    root = parse(path.read_bytes()).root
    return next(n for n in root.walk() if n.value_of("uuid") == uid(name))


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_004_copper_count(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major)
    board, before = str(path), path.read_bytes()
    plan = await tools.ok("set_board_layers", board=board, copper_count=4)
    assert path.read_bytes() == before
    assert plan["layers"] is None
    assert plan["plan"]["layers_added"] == ["In1.Cu", "In2.Cu"]
    assert plan["plan"]["stackup_rows_added"] == []  # this board has no stackup section
    four = write_inventory_board(tmp_path / "4", major, layers=4)
    done = await apply(tools, "set_board_layers", board=str(four), copper_count=6)
    assert done["plan"]["stackup_rows_added"] == [
        "In3.Cu",
        "dielectric 4",
        "In4.Cu",
        "dielectric 5",
    ]
    copper = [x["name"] for x in done["layers"] if x["name"].endswith(".Cu")]
    assert copper == ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]
    stack = await tools.ok("get_board_stackup", board=str(four))
    assert stack["board_thickness"] == done["plan"]["stackup_thickness"]
    kinds = [n.value_of("type") for n in parse(four.read_bytes()).root.walk() if n.head == "layer"]
    assert [k for k in kinds if k in ("core", "prepreg")][-2:] == ["core", "prepreg"]
    back = await apply(tools, "set_board_layers", board=str(four), copper_count=4)
    assert back["plan"]["stackup_rows_removed"] == done["plan"]["stackup_rows_added"]


async def test_scn_inv_pcb_005_layer_with_items(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board, before = str(path), path.read_bytes()
    error = await tools.fail("set_board_layers", board=board, copper_count=2)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "layer_has_items")
    assert error["counts"] == {"In1.Cu": 2, "In2.Cu": 1}  # a track and a blind via, and a track
    assert path.read_bytes() == before
    done = await apply(tools, "set_board_layers", board=board, copper_count=2, delete_items=True)
    assert done["plan"]["items_to_delete"] == {"In1.Cu": 2, "In2.Cu": 1}
    assert done["plan"]["layers_removed"] == ["In1.Cu", "In2.Cu"]
    root = parse(path.read_bytes()).root
    left = {n.value_of("uuid") for n in root.nodes()}
    assert not left & {uid("gnd2"), uid("vcc1"), uid("blind1")}
    assert uid("via1") in left
    assert '"In1.Cu"' not in path.read_text()


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_005_types(tools: Tools, tmp_path: Path, major: int) -> None:
    """KiCad 9.0.6 keeps jumper, front and back layers, so they are not refused there."""
    board = str(write_inventory_board(tmp_path, major))
    done = await apply(
        tools,
        "set_board_layers",
        board=board,
        copper_count=4,
        types={"In1.Cu": "jumper", "In2.Cu": "power"},
        rename={"In2.Cu": "PWR", "F.Cu": "Top"},
        paired_user_layers=[{"front": "User.1", "back": "User.2"}],
        off_board_user_layers=[{"layer": "User.5", "side": "back"}],
    )
    rows = {x["name"]: (x["type"], x["user_name"]) for x in done["layers"]}
    assert rows["In1.Cu"] == ("jumper", None)
    assert rows["In2.Cu"] == ("power", "PWR")
    assert [rows[n][0] for n in ("User.1", "User.2", "User.5")] == ["front", "back", "back"]
    assert {"layer": "F.Cu", "before": None, "after": "Top"} in done["plan"]["renamed"]
    cleared = await apply(tools, "set_board_layers", board=board, rename={"F.Cu": ""})
    assert cleared["plan"]["renamed"] == [{"layer": "F.Cu", "before": "Top", "after": None}]
    counted = await apply(tools, "set_board_layers", board=board, user_layer_count=3)
    users = [x["name"] for x in counted["layers"] if x["name"].startswith("User.")]
    assert users == ["User.1", "User.2", "User.3"]


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({}, "no_value"),
        ({"copper_count": 3}, "odd_copper_count"),
        ({"copper_count": 34}, None),
        ({"enable": ["In1.Cu"]}, "copper_layer"),
        ({"enable": ["Nope"]}, "unknown_layer"),
        ({"disable": ["Edge.Cuts"]}, "layer_required"),
        ({"enable": ["User.1"], "disable": ["User.1"]}, "contradiction"),
        ({"types": {"F.Cu": "jumper"}}, "outer_jumper"),
        ({"types": {"F.SilkS": "power"}}, "not_a_copper_layer"),
        ({"types": {"In1.Cu": "power"}}, "layer_not_enabled"),
        ({"rename": {"F.Cu": "B.Cu"}}, "duplicate_name"),
        ({"rename": {"F.Cu": "X", "B.Cu": "X"}}, "duplicate_name"),
        ({"paired_user_layers": [{"front": "User.1", "back": "User.1"}]}, "layer_used_twice"),
        ({"paired_user_layers": [{"front": "F.Fab", "back": "User.1"}]}, "not_a_user_layer"),
    ],
)
async def test_refused_layer_sets(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], reason: str | None
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("set_board_layers", board=str(path), **arguments)
    assert error["kind"] == "invalid_argument"
    assert reason is None or error["reason"] == reason
    assert path.read_bytes() == before


async def test_clearing_layers_with_locks_fields_and_zones(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board = str(path)
    error = await tools.fail("set_board_layers", board=board, disable=["F.Fab"], delete_items=True)
    assert error["reason"] == "layer_has_fields"
    document = parse(path.read_bytes())
    zone = next(document.root.find_all("zone"))
    old = zone.find("layer")
    assert old is not None
    zone.replace(old, build("layers", "In1.Cu", "B.Cu"))
    path.write_bytes(document.to_bytes())
    await apply(tools, "set_board_layers", board=board, copper_count=2, delete_items=True)
    assert [a.value for a in item(path, "zone").find("layer").atoms()] == ["B.Cu"]  # pyright: ignore[reportOptionalMemberAccess]
    line = build(
        "gr_line",
        build("start", 1, 1),
        build("end", 2, 2),
        build("stroke", build("width", 0.1), build("type", sym("solid"))),
        build("locked", True),
        build("layer", "Dwgs.User"),
        build("uuid", uid("locked line")),
    )
    edit(path, line)
    before = path.read_bytes()
    error = await tools.fail(
        "set_board_layers", board=board, disable=["Dwgs.User", "F.SilkS"], delete_items=True
    )
    assert error["reason"] in ("locked_item", "layer_has_fields")
    error = await tools.fail(
        "set_board_layers", board=board, disable=["Dwgs.User"], delete_items=True
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
    assert path.read_bytes() == before


# swap_board_layers --------------------------------------------------------------------------------

INNER = {"In1.Cu": "In2.Cu", "In2.Cu": "In1.Cu"}


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_006_swap(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major, layers=4)
    done = await apply(tools, "swap_board_layers", board=str(path), map=INNER)
    assert done["plan"]["moves"] == {
        "In1.Cu→In2.Cu": {"tracks": 1, "vias": 1},
        "In2.Cu→In1.Cu": {"tracks": 1},
    }
    assert done["plan"]["blind_vias_affected"] == [uid("blind1")]
    assert item(path, "gnd2").value_of("layer") == "In2.Cu"
    assert item(path, "vcc1").value_of("layer") == "In1.Cu"
    ends = item(path, "blind1").find("layers")
    assert ends is not None
    assert [a.value for a in ends.atoms()] == ["F.Cu", "In2.Cu"]


async def test_swap_turns_footprints_over(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    faces = {"F.Cu": "B.Cu", "B.Cu": "F.Cu", "F.SilkS": "B.SilkS", "B.SilkS": "F.SilkS"}
    done = await apply(tools, "swap_board_layers", board=str(path), map=faces)
    assert done["plan"]["moves"]["F.Cu→B.Cu"] == {"footprints": 5, "tracks": 3}
    assert done["plan"]["moves"]["B.Cu→F.Cu"] == {"zones": 1}
    assert done["plan"]["skipped_locked"] == [uid("sig3")]
    assert "zones_need_refill" in [w["code"] for w in done["warnings"]]
    assert item(path, "R1").value_of("layer") == "B.Cu"
    assert item(path, "R1line").value_of("layer") == "B.SilkS"
    only = await apply(
        tools,
        "swap_board_layers",
        board=str(path),
        map={"B.SilkS": "F.SilkS"},
        kinds=["footprint_items"],
    )
    assert only["plan"]["moves"] == {"B.SilkS→F.SilkS": {"footprint_items": 10}}


async def test_refused_swaps_change_nothing(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board, before = str(path), path.read_bytes()
    for where, kind, reason in (
        ({"In1.Cu": "F.SilkS"}, "invalid_argument", "class_mismatch"),
        ({"In1.Cu": "B.Cu", "In2.Cu": "B.Cu"}, "invalid_argument", "layer_used_twice"),
        ({"In5.Cu": "B.Cu"}, "invalid_argument", "layer_not_enabled"),
        ({"In1.Cu": "F.Cu"}, "plan_blocked", "invalid_via_span"),
        ({"In1.Cu": "B.Cu"}, "plan_blocked", "invalid_via_span"),
    ):
        error = await tools.fail("swap_board_layers", board=board, map=where)
        assert (error["kind"], error["reason"]) == (kind, reason), where
    # A locked track that may not move blocks everything, and so does a new short.
    error = await tools.fail(
        "swap_board_layers", board=board, map={"F.Cu": "In2.Cu"}, include_locked=True
    )
    assert error["reason"] in ("locked_item", "invalid_via_span")
    error = await tools.fail(
        "swap_board_layers",
        board=board,
        map={"F.Cu": "In2.Cu"},
        include_locked=True,
        kinds=["tracks"],
    )
    assert error["reason"] == "locked_item"
    crossing = build(
        "segment",
        build("start", 15, 20),
        build("end", 17, 20),
        build("width", 0.2),
        build("layer", "F.Cu"),
        build("net", "SIG"),
        build("uuid", uid("crossing")),
    )
    edit(path, crossing)
    changed = path.read_bytes()
    assert changed != before
    error = await tools.fail(
        "swap_board_layers", board=board, map={"F.Cu": "In2.Cu"}, kinds=["tracks"]
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "other_net_contact")
    assert path.read_bytes() == changed


async def test_plan_must_still_hold(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board = str(path)
    error = await tools.fail("swap_board_layers", board=board, map=INNER, dry_run=False)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "plan_revision_required")
    plan = await tools.ok("swap_board_layers", board=board, map=INNER)
    await tools.ok("set_board_origin", board=board, x=1, y=1)
    before = path.read_bytes()
    error = await tools.fail(
        "swap_board_layers",
        board=board,
        map=INNER,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (error["kind"], error["reason"]) == ("stale_target", "plan_revision_mismatch")
    assert path.read_bytes() == before
    assert Counter(n.head for n in parse(before).root.nodes())["segment"] == 6
