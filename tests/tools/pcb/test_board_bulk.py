# SPDX-License-Identifier: Apache-2.0
"""edit_board_group, delete_board_items and batch_edit_board_items on closed boards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import build, parse
from tests.helpers import Tools

from .inventory_board import uid, write_inventory_board
from .test_board_layers import apply, item
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def heads(path: Path) -> list[str | None]:
    return [n.value_of("uuid") for n in parse(path.read_bytes()).root.nodes()]


# Groups -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_027_groups(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major)
    board = str(path)
    made = await tools.ok(
        "edit_board_group",
        board=board,
        action="create",
        name="PWR",
        members=["U1", "C1", uid("sig1")],
    )
    group = made["group"]
    assert (group["name"], group["member_count"], group["locked"]) == ("PWR", 3, False)
    assert {m["reference"] for m in made["members"]} == {"U1", "C1", None}
    before = path.read_bytes()
    error = await tools.fail(
        "edit_board_group", board=board, action="create", name="X", members=["C1"]
    )
    assert (error["kind"], error["reason"]) == ("conflict", "already_grouped")
    assert path.read_bytes() == before
    locked = await tools.ok("edit_board_group", board=board, action="lock", group="PWR")
    assert locked["group"]["locked"] is True
    link = {"action": "set_design_block_link", "group": "PWR", "design_block": "blocks:psu"}
    if major == 10:
        linked = await tools.ok("edit_board_group", board=board, **link)
        assert linked["group"]["design_block"] == "blocks:psu"
    else:
        error = await tools.fail("edit_board_group", board=board, **link)
        assert (error["kind"], error["capability"]) == (
            "unsupported_capability",
            "fmt_design_block_pcb",
        )
    outer = await tools.ok(
        "edit_board_group",
        board=board,
        action="create",
        name="ALL",
        members=[group["uuid"], "R1"],
    )
    error = await tools.fail(
        "edit_board_group",
        board=board,
        action="add",
        group="PWR",
        members=[outer["group"]["uuid"]],
    )
    assert error["reason"] in ("group_cycle", "already_grouped")
    fewer = await tools.ok(
        "edit_board_group", board=board, action="remove", group="PWR", members=["C1"]
    )
    assert fewer["group"]["member_count"] == 2
    renamed = await tools.ok(
        "edit_board_group", board=board, action="rename", group="PWR", name="P"
    )
    assert renamed["group"]["name"] == "P"
    error = await tools.fail("edit_board_group", board=board, action="ungroup", group="P")
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
    await tools.ok("edit_board_group", board=board, action="unlock", group="P")
    gone = await tools.ok("edit_board_group", board=board, action="ungroup", group="P")
    assert gone["group"]["member_count"] == 2
    left = parse(path.read_bytes()).root.find_all("group")
    assert [g.get(0) for g in left] == ["ALL"]
    assert '"P"' not in path.read_text()


@pytest.mark.parametrize(
    ("arguments", "kind", "reason"),
    [
        ({"action": "create", "name": "A"}, "invalid_argument", "wrong_arguments"),
        ({"action": "create", "members": ["R1"]}, "invalid_argument", "wrong_arguments"),
        ({"action": "lock", "group": "A", "name": "B"}, "invalid_argument", "wrong_arguments"),
        ({"action": "create", "name": "A", "members": ["R9"]}, "not_found", None),
        ({"action": "lock", "group": "nothing"}, "not_found", None),
    ],
)
async def test_refused_group_edits(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], kind: str, reason: str | None
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("edit_board_group", board=str(path), **arguments)
    assert error["kind"] == kind
    assert reason is None or error["reason"] == reason
    assert path.read_bytes() == before


async def test_group_names_must_be_unique_to_use(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    board = str(path)
    for members in (["R1"], ["R2"]):
        await tools.ok("edit_board_group", board=board, action="create", name="G", members=members)
    error = await tools.fail("edit_board_group", board=board, action="lock", group="G")
    assert error["kind"] == "ambiguous_target"


# Deleting -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_024_global_deletions(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major)
    board = str(path)
    done = await apply(tools, "delete_board_items", board=board, kinds=["tracks"], nets=["SIG"])
    assert done["plan"]["counts"] == {"tracks": 2}
    assert done["plan"]["skipped_locked"] == [uid("sig3")]
    assert done["deleted"] == {"tracks": 2}
    left = heads(path)
    assert uid("sig3") in left
    assert uid("gnd1") in left
    assert uid("sig1") not in left
    assert uid("sig2") not in left
    await tools.ok(
        "add_board_graphic",
        board=board,
        kind="line",
        layer="User.1",
        start={"x": 1, "y": 1},
        end={"x": 3, "y": 1},
    )
    shapes = await apply(tools, "delete_board_items", board=board, kinds=["graphics"])
    assert shapes["plan"]["counts"] == {"graphics": 1}
    assert shapes["plan"]["skipped_edge_cuts"] == 4
    assert sum(uid(f"edge{i}") in heads(path) for i in range(4)) == 4


async def test_deleting_with_filters(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board = str(path)
    plan = await tools.ok(
        "delete_board_items",
        board=board,
        kinds=["tracks", "vias", "footprints", "zone_fills", "drc_markers"],
        layers=["In1.Cu", "F.Cu"],
        region={"x1": 0, "y1": 0, "x2": 50, "y2": 50},
        footprint_filter={"front": True, "back": False},
    )
    counts = plan["plan"]["counts"]
    assert counts["vias"] == 1  # the blind one; the through via is on B.Cu too
    assert counts["tracks"] == 4
    assert counts["footprints"] == 5
    assert counts["zone_fills"] == 0
    assert plan["unsupported"][0]["kind"] == "drc_markers"
    document = parse(path.read_bytes())
    zone = next(document.root.find_all("zone"))
    zone.append(build("filled_polygon", build("layer", "B.Cu"), build("pts")))
    path.write_bytes(document.to_bytes())
    emptied = await apply(tools, "delete_board_items", board=board, kinds=["zone_fills"])
    assert emptied["plan"]["counts"] == {"zone_fills": 1}
    assert item(path, "zone").find("filled_polygon") is None


async def test_one_locked_item_blocks_a_deletion(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    for arguments in (
        {"kinds": ["tracks"], "include_locked": True},
        {"kinds": ["tracks"], "include_locked": True, "dry_run": False},
    ):
        error = await tools.fail("delete_board_items", board=str(path), **arguments)
        assert (error["reason"], path.read_bytes() == before) in (
            ("locked_item", True),
            ("plan_revision_required", True),
        )
    error = await tools.fail("delete_board_items", board=str(path), kinds=["text"], nets=["GND"])
    assert error["reason"] == "no_copper_kind"
    error = await tools.fail("delete_board_items", board=str(path), kinds=[])
    assert error["kind"] == "invalid_argument"


async def test_deleting_grouped_items_updates_groups(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    board = str(path)
    await tools.ok(
        "edit_board_group",
        board=board,
        action="create",
        name="T",
        members=[uid("sig1"), uid("sig2")],
    )
    await apply(tools, "delete_board_items", board=board, kinds=["tracks"], nets=["SIG"])
    assert not list(parse(path.read_bytes()).root.find_all("group"))


# Bulk changes -------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_028_bulk_track_width(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major)
    board = str(path)
    plan = await tools.ok(
        "batch_edit_board_items",
        board=board,
        filter={"nets": ["SIG"], "locked": False},
        set={"use_netclass_values": True},
    )
    assert plan["plan"]["matched"] == {"track": 2}
    assert plan["changed_count"] is None
    assert plan["plan"]["changed_count"] == 2
    done = await tools.ok(
        "batch_edit_board_items",
        board=board,
        filter={"nets": ["SIG"], "locked": False},
        set={"use_netclass_values": True},
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert done["changed_count"] == 2
    assert [item(path, n).value_of("width") for n in ("sig1", "sig2", "sig3", "gnd1")] == [
        "0.3",
        "0.3",
        "0.2",
        "0.2",
    ]


async def test_locks_in_bulk(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    board, before = str(path), path.read_bytes()
    widen = {"filter": {"nets": ["SIG"]}, "set": {"width": 0.25}}
    error = await tools.fail("batch_edit_board_items", board=board, **widen)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "locked_item")
    assert [r["uuid"] for r in error["reasons"]] == [uid("sig3")]
    assert path.read_bytes() == before
    freed = await apply(
        tools,
        "batch_edit_board_items",
        board=board,
        filter={"nets": ["SIG"]},
        set={"width": 0.25, "locked": False},
    )
    assert freed["plan"]["changed_count"] == 3
    relocked = await apply(
        tools,
        "batch_edit_board_items",
        board=board,
        filter={"kinds": ["footprint"]},
        set={"locked": True},
    )
    assert relocked["plan"]["matched"] == {"footprint": 5}
    assert item(path, "R1").value_of("locked") == "yes"


async def test_moving_tracks_keeps_them_connected(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board = str(path)
    plan = await tools.ok(
        "batch_edit_board_items",
        board=board,
        filter={"uuids": [uid("sig1"), uid("gnd1")]},
        set={"layer": "In2.Cu"},
    )
    reasons = {s["uuid"]: s["reason"] for s in plan["plan"]["skipped"]}
    assert reasons == {uid("sig1"): "would_disconnect", uid("gnd1"): "would_disconnect"}
    assert plan["plan"]["changed_count"] == 0


async def test_vias_in_bulk(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, layers=4)
    board = str(path)
    plan = await tools.ok(
        "batch_edit_board_items",
        board=board,
        filter={"kinds": ["via"]},
        set={"via_diameter": 0.8, "via_drill": 0.4, "via_type": "through"},
    )
    assert plan["plan"]["skipped"] == [
        {"uuid": uid("blind1"), "reason": "span_does_not_fit_via_type"}
    ]
    assert plan["plan"]["changed_count"] == 1
    error = await tools.fail(
        "batch_edit_board_items", board=board, filter={"kinds": ["via"]}, set={"width": 1}
    )
    assert error["reason"] == "property_not_applicable"


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"filter": {}, "set": {"width": 1}}, "missing_filter"),
        ({"filter": {"nets": ["SIG"]}, "set": {}}, "no_value"),
        (
            {"filter": {"nets": ["SIG"]}, "set": {"width": 1, "use_netclass_values": True}},
            "contradiction",
        ),
        ({"filter": {"nets": ["SIG"]}, "set": {"layer": "In7.Cu"}}, "layer_not_enabled"),
    ],
)
async def test_refused_bulk_edits(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], reason: str
) -> None:
    path = write_inventory_board(tmp_path)
    error = await tools.fail("batch_edit_board_items", board=str(path), **arguments)
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


async def test_bulk_edits_refuse_new_shorts(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail(
        "batch_edit_board_items",
        board=str(path),
        filter={"uuids": [uid("gnd1")]},
        set={"width": 3},
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "other_net_contact")
    assert path.read_bytes() == before
