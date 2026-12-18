# SPDX-License-Identifier: Apache-2.0
"""Track tools on closed boards, and the same scenarios on a board that is open in KiCad."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .boards import f_r2, uid

Scenario = Callable[[Tools, Path], Awaitable[None]]


def at(x: float, y: float) -> dict[str, float]:
    return {"x": x, "y": y}


async def route(
    tools: Tools,
    board: Path,
    start: tuple[float, float],
    end: tuple[float, float],
    net: str = "GND",
    layer: str = "F.Cu",
    **more: Any,
) -> dict[str, Any]:
    body = await tools.ok(
        "route_trace",
        board=str(board),
        net=net,
        layer=layer,
        start=at(*start),
        end=at(*end),
        **{"width": 0.25, **more},
    )
    return body["track"]


async def tracks(tools: Tools, board: Path, **filters: Any) -> list[dict[str, Any]]:
    return (await tools.ok("query_traces", board=str(board), **filters))["tracks"]


async def unchanged(tools: Tools, board: Path, before: str) -> None:
    read = await tools.ok("query_vias", board=str(board))
    assert read["revision"] == before


async def revision(tools: Tools, board: Path) -> str:
    return (await tools.ok("query_vias", board=str(board)))["revision"]


# Adding -----------------------------------------------------------------------------------------


async def test_scn_rte_003_list_nets(tools: Tools, r2: Path) -> None:
    await route(tools, r2, (5, 10), (15, 10), "N1")
    body = await tools.ok("list_nets", board=str(r2), include_stats=True)
    rows = {row["name"]: row for row in body["nets"]}
    assert rows.keys() >= {"GND", "+3V3", "N1"}
    assert "" not in rows
    assert rows["N1"]["stats"]["track_length"] == pytest.approx(10, abs=1e-3)
    assert rows["N1"]["stats"]["track_count"] == 1
    assert rows["N1"]["netclass"] == "Default"
    found = await tools.ok("list_nets", board=str(r2), pattern="D_?")
    assert [row["name"] for row in found["nets"]] == ["D_N", "D_P"]


async def test_scn_rte_004_route_trace(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_trace",
        board=str(r2),
        net="GND",
        layer="F.Cu",
        start=at(10, 10),
        end=at(20, 10),
        width=0.25,
    )
    assert body["size_source"] == "explicit"
    if body["source"] == "live":
        assert body["undo"] == {"steps": 1}
    (track,) = await tracks(tools, r2, net="GND")
    assert track == body["track"]
    assert (track["start"], track["end"], track["width"]) == (at(10, 10), at(20, 10), 0.25)
    assert (track["kind"], track["length"], track["locked"]) == ("segment", 10, False)


async def test_scn_rte_005_route_trace_validation(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    good: dict[str, Any] = {"net": "GND", "layer": "F.Cu", "start": at(10, 10), "end": at(20, 10)}
    for change, kind, reason in (
        ({"layer": "In5.Cu"}, "invalid_argument", "layer_not_enabled"),
        ({"layer": "Foo.Cu"}, "invalid_argument", "unknown_layer"),
        ({"layer": "F.SilkS"}, "invalid_argument", "not_copper"),
        ({"end": at(10, 10)}, "invalid_argument", "zero_length"),
        ({"end": at(10.0000001, 10)}, "invalid_argument", "zero_length"),
        ({"width": 0}, "invalid_argument", None),
        ({"net": "NOPE"}, "not_found", None),
        ({"net": ""}, "not_found", None),
    ):
        error = await tools.fail("route_trace", board=str(r2), **{**good, **change})
        assert error["kind"] == kind, change
        assert reason is None or error["reason"] == reason
    await unchanged(tools, r2, before)


async def test_a_track_of_one_nanometre(tools: Tools, r2: Path) -> None:
    """Real boards have 1 nm segments. Only a track of no length is refused (B19)."""
    track = await route(tools, r2, (10, 10), (10.000001, 10))
    assert (track["start"], track["end"]) == (at(10, 10), at(10.000001, 10))
    assert "(end 10.000001 10)" in r2.read_text()
    body = await tools.ok("cleanup_tracks", board=str(r2), checks=["zero_length"])
    assert body["plan"]["findings"] == []


async def test_scn_rte_006_other_net_contact(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    error = await tools.fail(
        "route_trace",
        board=str(r2),
        net="N1",
        layer="F.Cu",
        start=at(29, 22),
        end=at(27.775, 26),
        width=0.25,
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "other_net_contact")
    (reason,) = error["reasons"]
    assert (reason["reference"], reason["pad"], reason["net"]) == ("C1", "2", "GND")
    await unchanged(tools, r2, before)


async def test_scn_rte_007_route_arc(tools: Tools, r2: Path) -> None:
    arc: dict[str, Any] = {"board": str(r2), "net": "GND", "layer": "F.Cu", "width": 0.25}
    body = await tools.ok("route_arc_trace", start=at(10, 10), mid=at(15, 5), end=at(20, 10), **arc)
    track = body["track"]
    assert (track["kind"], track["radius"], track["center"]) == ("arc", 5, at(15, 10))
    assert track["length"] == pytest.approx(5 * math.pi, abs=1e-3)
    (found,) = await tracks(tools, r2, kind="arc")
    assert found["mid"] == at(15, 5)
    for mid in (at(15, 10), at(10, 10), at(15, 10.0000005)):
        error = await tools.fail(
            "route_arc_trace", start=at(10, 10), mid=mid, end=at(20, 10), **arc
        )
        assert error["reason"] == "degenerate_arc"


async def test_sizes_from_class(tmp_path: Path) -> None:
    """Omitted sizes come from the class of the net (A-RTE-03)."""
    board = f_r2().write(
        tmp_path,
        classes=[
            {"name": "Default", "track_width": 0.2, "via_diameter": 0.6, "via_drill": 0.3},
            {"name": "Power", "priority": 0, "track_width": 0.7, "diff_pair_gap": 0.4},
        ],
        netclass_patterns=[{"netclass": "Power", "pattern": "GND"}],
    )
    tools = Tools(tmp_path)
    track = await tools.ok(
        "route_trace", board=str(board), net="GND", layer="F.Cu", start=at(5, 10), end=at(9, 10)
    )
    assert (track["track"]["width"], track["size_source"]) == (0.7, "netclass:Power")
    via = await tools.ok("add_via", board=str(board), net="GND", position=at(5, 5))
    assert (via["via"]["diameter"], via["size_source"]) == (0.6, "netclass:Default")
    board.with_suffix(".kicad_pro").unlink()
    via = await tools.ok("add_via", board=str(board), net="GND", position=at(8, 5))
    assert (via["via"]["diameter"], via["via"]["drill"]) == (0.8, 0.4)
    assert via["size_source"] == "fallback"


# Pads and pairs ---------------------------------------------------------------------------------


def pad(reference: str, pin: str) -> dict[str, str]:
    return {"reference": reference, "pin": pin}


def ends(track: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    (a, b), (c, d) = track["start"].values(), track["end"].values()
    return (a, b), (c, d)


async def test_scn_rte_008_pad_to_pad(tools: Tools, r2: Path) -> None:
    """From U1 to C2: the way from C1 passes pads of U1 that have no net, and is refused."""
    args: dict[str, Any] = {"board": str(r2), "from": pad("U1", "8"), "to": pad("C2", "1")}
    body = await tools.ok("route_pad_to_pad", **args, width=0.25)
    a, b = (27.475, 18.095), (44.225, 35)
    assert [ends(t) for t in body["tracks"]] == [(a, (b[0], a[1])), ((b[0], a[1]), b)]
    assert (body["net"], body["via"], body["via_added"]) == ("+3V3", None, False)
    assert body["from"] == {"reference": "U1", "pin": "8", **at(*a), "side": "front"}
    vertical = await tools.ok(
        "route_pad_to_pad",
        board=str(r2),
        **{"from": pad("C2", "1"), "to": pad("U1", "8")},
        path_style="l_vertical_first",
        width=0.25,
    )
    assert ends(vertical["tracks"][0]) == (b, (b[0], a[1]))
    error = await tools.fail(
        "route_pad_to_pad", board=str(r2), **{"from": pad("C1", "1"), "to": pad("U1", "8")}
    )
    assert error["reason"] == "other_net_contact"
    direct = await tools.ok(
        "route_pad_to_pad",
        board=str(r2),
        **{"from": pad("J1", "1"), "to": pad("R2", "2")},
        path_style="direct",
        layer="F.Cu",
        width=0.25,
    )
    assert [ends(t) for t in direct["tracks"]] == [((2, 20), (14.775, 30))]


async def test_pads_in_line(tmp_path: Path) -> None:
    made = f_r2()
    made.chip("R3", 10, 10, "N1", "GND")
    made.chip("R4", 5, 10.005, "GND", "N1")
    board = made.write(tmp_path)
    body = await Tools(tmp_path).ok(
        "route_pad_to_pad", board=str(board), **{"from": pad("R4", "2"), "to": pad("R3", "1")}
    )
    assert [ends(t) for t in body["tracks"]] == [((5.775, 10.005), (9.225, 10))]


async def test_scn_rte_009_opposite_sides(tmp_path: Path) -> None:
    tools = Tools(tmp_path)
    r1, r2 = (9.225, 30), (13.225, 30)
    made = f_r2(r2_back=True)
    made.chip("R5", 14, 34, "N1", "+3V3", back=True)
    board = made.write(tmp_path)
    route = {"from": pad("R1", "1"), "to": pad("R5", "1")}
    body = await tools.ok("route_pad_to_pad", board=str(board), **route)
    assert body["via_added"] is True
    assert body["via"]["position"] == at(9.225, 32)
    layers = [(t["layer"], ends(t)) for t in body["tracks"]]
    assert layers[0] == ("F.Cu", (r1, (9.225, 32)))
    assert layers[1] == ("B.Cu", ((9.225, 32), (13.225, 32)))
    assert layers[2] == ("B.Cu", ((13.225, 32), (13.225, 34)))
    assert (body["from"]["side"], body["to"]["side"]) == ("front", "back")
    # In line, the via is on the first pad and the way back passes under the other pad.
    both = f_r2(r1_back=True, r2_back=True).write(tmp_path, "both")
    route = {"from": pad("R1", "1"), "to": pad("R2", "1")}
    error = await tools.fail("route_pad_to_pad", board=str(both), **route)
    assert error["reason"] == "other_net_contact"  # the GND pad of R1 is between them
    body = await tools.ok(
        "route_pad_to_pad",
        board=str(f_r2(r2_back=True).write(tmp_path, "line")),
        **route,
    )
    assert [(t["layer"], ends(t)) for t in body["tracks"]] == [("B.Cu", (r1, r2))]
    assert body["via"]["position"] == at(*r1)


async def test_scn_rte_010_pad_refusals(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    for args, kind, code in (
        ({"from": pad("U1", "99"), "to": pad("C1", "1")}, "not_found", None),
        ({"from": pad("Z1", "1"), "to": pad("C1", "1")}, "not_found", None),
        ({"from": pad("C1", "1"), "to": pad("C1", "2")}, "plan_blocked", "pad_net_mismatch"),
        (
            {"from": pad("C1", "1"), "to": pad("C2", "1"), "net": "GND"},
            "plan_blocked",
            "pad_net_mismatch",
        ),
        (
            {"from": pad("C1", "1"), "to": pad("C2", "1"), "layer": "B.Cu"},
            "plan_blocked",
            "pad_no_copper_on_layer",
        ),
        ({"from": pad("U1", "2"), "to": pad("U1", "3")}, "invalid_argument", "net_required"),
        ({"from": pad("C1", "1"), "to": pad("C1", "1")}, "invalid_argument", "pads_coincide"),
    ):
        error = await tools.fail("route_pad_to_pad", board=str(r2), **args)
        assert error["kind"] == kind, args
        assert code is None or error["reason"] == code
        if kind == "not_found":
            assert "U1 has no pad 99" in error["message"] or "Z1" in error["message"]
    await unchanged(tools, r2, before)


async def test_several_pads_with_one_number(tmp_path: Path) -> None:
    made = f_r2()
    pads = [made.pad("1", x, 0, 1, 1, "E1") for x in (-3, 3)]
    made.footprint("J5", 10, 10, pads)
    made.footprint("J6", 30, 10, [made.pad("1", 0, 0, 1, 1, "E1")])
    made.footprint("J7", 10, 14, [made.pad("1", 0, 0, 1, 1, "E1")])
    board = str(made.write(tmp_path))
    tools = Tools(tmp_path)
    body = await tools.ok(
        "route_pad_to_pad", board=board, **{"from": pad("J5", "1"), "to": pad("J6", "1")}
    )
    assert body["from"]["x"] == 13
    assert "several_pads" in [w["code"] for w in body["warnings"]]
    error = await tools.fail(
        "route_pad_to_pad", board=board, **{"from": pad("J5", "1"), "to": pad("J7", "1")}
    )
    assert (error["kind"], len(error["candidates"])) == ("ambiguous_target", 2)


async def test_scn_rte_011_differential_pair(tools: Tools, r2: Path) -> None:
    pair: dict[str, Any] = {"board": str(r2), "positive_net": "D_P", "negative_net": "D_N"}
    sizes = {"width": 0.2, "gap": 0.2}
    body = await tools.ok(
        "route_differential_pair", **pair, **sizes, start=at(5, 10), end=at(15, 10)
    )
    assert ends(body["positive"]) == ((5, 10.2), (15, 10.2))
    assert ends(body["negative"]) == ((5, 9.8), (15, 9.8))
    assert (body["positive"]["net"], body["negative"]["net"]) == ("D_P", "D_N")
    assert (body["centreline_length"], body["size_source"]) == (10, "explicit")
    error = await tools.fail("route_differential_pair", **pair, start=at(5, 10), end=at(5, 10))
    assert error["kind"] == "invalid_argument"
    for change, kind in (
        ({"negative_net": "NOPE"}, "not_found"),
        ({"negative_net": "D_P"}, "invalid_argument"),
        ({"gap": 0}, "invalid_argument"),
        ({"gap": 1e-7}, "plan_blocked"),
    ):
        args = {**pair, **change}
        error = await tools.fail("route_differential_pair", **args, start=at(5, 15), end=at(15, 15))
        assert error["kind"] == kind, change


# Changing and deleting --------------------------------------------------------------------------


async def test_scn_rte_012_modify_trace(tools: Tools, r2: Path) -> None:
    track = await route(tools, r2, (10, 10), (20, 10))
    locked = await route(tools, r2, (10, 14), (20, 14), locked=True)
    via = await tools.ok("add_via", board=str(r2), net="GND", position=at(5, 5))
    args = {"board": str(r2), "uuid": track["uuid"]}
    body = await tools.ok("modify_trace", **args, width=0.5)
    assert (body["before"], body["after"]) == (track, {**track, "width": 0.5})
    assert (body["changed_fields"], body["changed"]) == (["width"], True)
    body = await tools.ok("modify_trace", **args, layer="B.Cu", width=0.5)
    assert (body["after"]["layer"], body["changed_fields"]) == ("B.Cu", ["layer"])
    body = await tools.ok("modify_trace", **args, layer="B.Cu")
    assert (body["changed"], body["changed_fields"]) == (False, [])
    assert (await tracks(tools, r2, layer="B.Cu"))[0]["uuid"] == track["uuid"]
    for change, kind, reason in (
        ({}, "invalid_argument", "nothing_to_change"),
        ({"uuid": via["via"]["uuid"], "width": 1}, "invalid_argument", "not_a_track"),
        ({"mid": at(1, 1)}, "invalid_argument", "not_an_arc"),
        ({"end": at(10, 10)}, "invalid_argument", "zero_length"),
        ({"uuid": uid("none"), "width": 1}, "not_found", None),
        ({"net": "NOPE"}, "not_found", None),
        ({"uuid": locked["uuid"], "width": 1}, "plan_blocked", "locked_item"),
        ({"layer": "F.Cu", "end": at(27.775, 24)}, "plan_blocked", "other_net_contact"),
        ({"net": "N1", "start": at(2, 22.54)}, "plan_blocked", "other_net_contact"),
    ):
        error = await tools.fail("modify_trace", **{**args, **change})
        assert error["kind"] == kind, change
        assert reason is None or error["reason"] == reason


async def test_scn_rte_013_delete_by_uuid(tools: Tools, r2: Path) -> None:
    track = await route(tools, r2, (10, 10), (20, 10))
    via = await tools.ok("add_via", board=str(r2), net="GND", position=at(5, 5))
    before = await revision(tools, r2)
    for uuids in (via["via"]["uuid"], [track["uuid"], via["via"]["uuid"]]):
        error = await tools.fail("delete_trace", board=str(r2), uuids=uuids)
        assert (error["kind"], error["reason"]) == ("invalid_argument", "not_a_track")
    error = await tools.fail("delete_trace", board=str(r2), uuids=[track["uuid"], uid("none")])
    assert error["kind"] == "not_found"
    await unchanged(tools, r2, before)
    body = await tools.ok("delete_trace", board=str(r2), uuids=track["uuid"])
    assert (body["deleted_count"], body["deleted"]) == (1, [track])
    assert await tracks(tools, r2) == []


async def test_scn_rte_014_delete_bulk(tools: Tools, r2: Path) -> None:
    one = await route(tools, r2, (10, 10), (20, 10))
    locked = await route(tools, r2, (10, 14), (20, 14), locked=True)
    back = await route(tools, r2, (10, 12), (20, 12), layer="B.Cu")
    other = await route(tools, r2, (10, 8), (20, 8), net="N1")
    await tools.ok("add_via", board=str(r2), net="GND", position=at(5, 5))
    args: dict[str, Any] = {"board": str(r2), "net": "GND"}
    before = await revision(tools, r2)
    assert (await tools.fail("delete_trace", **args))["reason"] == "confirm_required"
    assert (await tools.fail("delete_trace", board=str(r2)))["reason"] == "one_selector"
    tried = await tools.ok("delete_trace", **args, dry_run=True)
    assert {t["uuid"] for t in tried["would_delete"]} == {one["uuid"], back["uuid"]}
    assert (tried["deleted_count"], tried["changed"]) == (0, False)
    await unchanged(tools, r2, before)
    # By position.
    error = await tools.fail("delete_trace", board=str(r2), position=at(15, 6))
    assert error["kind"] == "not_found"
    error = await tools.fail("delete_trace", board=str(r2), position=at(15, 14.5))
    assert error["reason"] == "locked_item"
    body = await tools.ok("delete_trace", board=str(r2), position=at(15, 7.5))
    assert body["deleted"] == [other]
    # By net and layer, then by net, then everything.
    body = await tools.ok("delete_trace", **args, layer="B.Cu", confirm=True)
    assert body["deleted"] == [back]
    body = await tools.ok("delete_trace", **args, confirm=True)
    assert (body["deleted"], body["skipped_locked"]) == ([one], [locked])
    assert (await tools.ok("query_vias", board=str(r2)))["count"] == 1
    body = await tools.ok(
        "delete_trace",
        board=str(r2),
        net="*",
        include_vias=True,
        include_locked=True,
        confirm=True,
    )
    assert body["deleted_count"] == 2
    assert (await tools.ok("query_vias", board=str(r2)))["count"] == 0


async def test_position_is_ambiguous(tools: Tools, r2: Path) -> None:
    await route(tools, r2, (10, 10), (20, 10))
    await route(tools, r2, (10, 10), (20, 10), layer="B.Cu")
    error = await tools.fail("delete_trace", board=str(r2), position=at(15, 10))
    assert (error["kind"], len(error["candidates"])) == ("ambiguous_target", 2)


# Reading ----------------------------------------------------------------------------------------


async def test_scn_rte_015_bounding_box(tools: Tools, r2: Path) -> None:
    await route(tools, r2, (10, 10), (20, 10))
    start = {"x1": 9, "y1": 9, "x2": 11, "y2": 11}
    middle = {"x1": 16, "y1": 11, "x2": 14, "y2": 9}
    assert len(await tracks(tools, r2, bbox=start)) == 1
    assert len(await tracks(tools, r2, bbox=middle)) == 0
    assert len(await tracks(tools, r2, bbox=middle, bbox_match="intersects")) == 1
    above = {"x1": 14, "y1": 5, "x2": 16, "y2": 9.8}
    assert len(await tracks(tools, r2, bbox=above, bbox_match="intersects")) == 0
    flipped = {"x1": 11, "y1": 11, "x2": 9, "y2": 9}
    assert len(await tracks(tools, r2, bbox=flipped)) == 1
    body = await tools.ok("query_traces", board=str(r2), limit=1, offset=1)
    assert (body["count"], body["returned"], body["truncated"]) == (1, 0, False)


async def test_scn_rte_016_summarize_net_copper(tools: Tools, r2: Path) -> None:
    await tools.ok("add_via", board=str(r2), net="D_P", position=at(5, 5))
    await route(tools, r2, (10, 10), (20, 10), net="N1")
    await tools.ok("add_via", board=str(r2), net="N1", position=at(20, 10), diameter=0.8)
    shapes = {}
    for net in ("D_P", "N1", "E1"):
        shapes[net] = await tools.ok("summarize_net_copper", board=str(r2), net=net)
    assert [s["shape"] for s in shapes.values()] == ["vias_only", "mixed", "empty"]
    assert "1 track, 1 via" in shapes["N1"]["summary"]
    assert shapes["N1"]["layers"] == ["F.Cu", "B.Cu"]
    assert shapes["N1"]["bbox"] == {"x1": 9.875, "y1": 9.6, "x2": 20.4, "y2": 10.4}
    assert shapes["E1"]["bbox"] is None
    error = await tools.fail("summarize_net_copper", board=str(r2), net="NOPE")
    assert error["kind"] == "not_found"


async def test_scn_inv_rte_020_mask_opening(tools: Tools, tmp_path: Path) -> None:
    board = f_r2(copper=4).write(tmp_path, "four")
    track = await route(tools, board, (10, 10), (20, 10), solder_mask_margin=0.05)
    assert track["solder_mask_margin"] == 0.05
    args = {"board": str(board), "uuid": track["uuid"]}
    error = await tools.fail("modify_trace", **args, layer="In1.Cu")
    assert error["reason"] == "mask_on_inner_layer"
    body = await tools.ok("modify_trace", **args, solder_mask_margin=None)
    assert body["after"]["solder_mask_margin"] is None
    error = await tools.fail(
        "route_trace",
        board=str(board),
        net="GND",
        layer="In1.Cu",
        start=at(10, 12),
        end=at(20, 12),
        solder_mask_margin=0,
    )
    assert error["reason"] == "mask_on_inner_layer"


async def test_net_name_without_slash(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_trace",
        board=str(r2),
        net="SDA",
        layer="F.Cu",
        start=at(10, 10),
        end=at(20, 10),
    )
    assert body["track"]["net"] == "/SDA"
    assert "net_resolved" in [w["code"] for w in body["warnings"]]


# In KiCad ---------------------------------------------------------------------------------------

LIVE: list[Scenario] = [
    test_scn_rte_003_list_nets,
    test_scn_rte_004_route_trace,
    test_scn_rte_005_route_trace_validation,
    test_scn_rte_006_other_net_contact,
    test_scn_rte_007_route_arc,
    test_scn_rte_008_pad_to_pad,
    test_scn_rte_010_pad_refusals,
    test_scn_rte_011_differential_pair,
    test_scn_rte_012_modify_trace,
    test_scn_rte_013_delete_by_uuid,
    test_scn_rte_014_delete_bulk,
    test_scn_rte_015_bounding_box,
    test_scn_rte_016_summarize_net_copper,
]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data


@pytest.mark.kicad
async def test_live_mask_opening_is_refused(live_r2: Path) -> None:
    tools = Tools(live_r2.parent)
    error = await tools.fail(
        "route_trace",
        board=str(live_r2),
        net="GND",
        layer="F.Cu",
        start=at(10, 10),
        end=at(20, 10),
        solder_mask_margin=0.05,
    )
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_track_mask")
    track = await route(tools, live_r2, (10, 10), (20, 10))
    error = await tools.fail(
        "modify_trace", board=str(live_r2), uuid=track["uuid"], solder_mask_margin=0.05
    )
    assert error["capability"] == "ipc_track_mask"
