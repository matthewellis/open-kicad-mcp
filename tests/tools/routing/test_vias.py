# SPDX-License-Identifier: Apache-2.0
"""Via tools on closed boards, and the same scenarios on a board that is open in KiCad."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.helpers import Tools

from .boards import f_r2, uid
from .kicad import drc, runner
from .test_tracks import Scenario, at, revision, route, tracks, unchanged


async def add(tools: Tools, board: Path, x: float, y: float, **more: Any) -> dict[str, Any]:
    args = {"net": "GND", "diameter": 0.8, "drill": 0.4, **more}
    return (await tools.ok("add_via", board=str(board), position=at(x, y), **args))["via"]


async def vias(tools: Tools, board: Path, **filters: Any) -> dict[str, dict[str, Any]]:
    body = await tools.ok("query_vias", board=str(board), **filters)
    return {via["uuid"]: via for via in body["vias"]}


async def test_scn_rte_017_add_and_query(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "add_via", board=str(r2), net="GND", position=at(5, 5), diameter=0.8, drill=0.4
    )
    via = body["via"]
    assert (via["position"], via["diameter"], via["drill"]) == (at(5, 5), 0.8, 0.4)
    assert (via["start_layer"], via["end_layer"], via["via_type"]) == ("F.Cu", "B.Cu", "through")
    assert via["locked"] is False
    if body["source"] == "file":
        assert via["free"] is True
        assert "(free yes)" in r2.read_text()
    else:
        assert "free_flag_not_set" in [w["code"] for w in body["warnings"]]
    around = {"x1": 4, "y1": 4, "x2": 6, "y2": 6}
    assert await vias(tools, r2, bbox=around) == {via["uuid"]: via}
    assert await vias(tools, r2, bbox=around, locked=True) == {}
    before = await revision(tools, r2)
    error = await tools.fail("query_vias", board=str(r2), bbox={"x1": 4, "y1": 4, "y2": 6})
    assert error["kind"] == "invalid_argument"
    for change, kind, reason in (
        ({"via_type": "blind"}, "invalid_argument", None),
        ({"drill": 0.8}, "invalid_argument", "drill_too_large"),
        ({"net": "NOPE"}, "not_found", None),
        ({"diameter": 0.2}, "invalid_argument", "drill_too_large"),
        ({"net": "N1", "position": at(5.5, 5)}, "plan_blocked", "other_net_contact"),
        ({"net": "N1", "position": at(2, 23)}, "plan_blocked", "other_net_contact"),
        ({"net": "N1", "position": at(27.775, 24)}, "plan_blocked", "other_net_contact"),
    ):
        args: dict[str, Any] = {
            "net": "GND",
            "position": at(9, 5),
            "diameter": 0.8,
            "drill": 0.4,
            **change,
        }
        error = await tools.fail("add_via", board=str(r2), **args)
        assert error["kind"] == kind, change
        assert reason is None or error["reason"] == reason
    await unchanged(tools, r2, before)


async def test_scn_rte_019_summarize(tools: Tools, r2: Path) -> None:
    for x in (5, 7, 9):
        await add(tools, r2, x, 5, diameter=0.6, drill=0.3)
    await add(tools, r2, 11, 5, net="+3V3")

    async def summary(**filters: Any) -> dict[str, Any]:
        return await tools.ok("summarize_vias", board=str(r2), **filters)

    body = await summary()
    assert (body["via_count"], body["through_all_copper_count"]) == (4, 4)
    assert body["drill_histogram"] == [{"drill": 0.3, "count": 3}, {"drill": 0.4, "count": 1}]
    assert body["layer_spans"] == [
        {"start_layer": "F.Cu", "end_layer": "B.Cu", "count": 4, "through_all_copper": True}
    ]
    assert (await summary(net="GND"))["via_count"] == 3
    assert (await summary(drill_min=0.35))["via_count"] == 1
    assert (await summary(bbox={"x1": 8, "y1": 6, "x2": 4, "y2": 4}))["via_count"] == 2
    assert (await summary(start_layer="F.Cu", end_layer="B.Cu"))["via_count"] == 4
    box: dict[str, Any] = {"x1": "a", "y1": 6, "x2": 4, "y2": 4}
    assert (await tools.fail("summarize_vias", board=str(r2), bbox=box))["kind"] == (
        "invalid_argument"
    )
    error = await tools.fail("summarize_vias", board=str(r2), drill_min=1, drill_max=0.5)
    assert error["reason"] == "empty_range"


async def test_scn_rte_020_move(tools: Tools, r2: Path) -> None:
    via = await add(tools, r2, 5, 5, free=False)
    track = await route(tools, r2, (5, 5), (10, 10))
    args: dict[str, Any] = {
        "board": str(r2),
        "items": [{"uuid": via["uuid"], "position": at(6, 6)}],
    }
    before = await revision(tools, r2)
    tried = await tools.ok("modify_vias", **args, dry_run=True)
    assert (tried["changed"], tried["modified"][0]["after"]["position"]) == (False, at(6, 6))
    await unchanged(tools, r2, before)
    body = await tools.ok("modify_vias", **args, drag_tracks=False)
    assert body["modified"][0]["before"] == via
    assert body["modified"][0]["after"] == {**via, "position": at(6, 6)}
    assert len(body["notes"]) == 1
    assert await tracks(tools, r2) == [track]
    back = [{"uuid": via["uuid"], "position": at(5, 5), "diameter": 1}]
    await tools.ok("modify_vias", board=str(r2), items=back, drag_tracks=False)
    body = await tools.ok("modify_vias", **args)
    assert body["modified"][0]["dragged_track_ends"] == [
        {"track_uuid": track["uuid"], "end": "start", "from": at(5, 5), "to": at(6, 6)}
    ]
    (moved,) = await tracks(tools, r2)
    assert (moved["start"], moved["end"]) == (at(6, 6), at(10, 10))
    (now,) = (await vias(tools, r2)).values()
    assert (now["position"], now["diameter"]) == (at(6, 6), 1)
    if body["source"] == "live":
        assert body["undo"] == {"steps": 1}


async def test_swap_ends(tools: Tools, r2: Path) -> None:
    """Both ends of a track move at once, and each via may take the other's place."""
    one = await add(tools, r2, 5, 5, free=False)
    two = await add(tools, r2, 8, 5, free=False)
    track = await route(tools, r2, (5, 5), (8, 5))
    items = [
        {"uuid": one["uuid"], "position": at(8, 5)},
        {"uuid": two["uuid"], "position": at(5, 5)},
    ]
    await tools.ok("modify_vias", board=str(r2), items=items)
    (now,) = await tracks(tools, r2)
    assert (now["start"], now["end"]) == (track["end"], track["start"])


async def test_scn_rte_021_refusals(tools: Tools, r2: Path) -> None:
    good = (await add(tools, r2, 5, 15, free=False))["uuid"]
    vias = {
        name: (await add(tools, r2, x, 5, free=False, locked=name == "locked"))["uuid"]
        for x, name in (
            (5, "locked"),
            (10, "held"),
            (15, "off"),
            (20, "arc"),
            (25, "zero"),
            (30, "near"),
        )
    }
    await route(tools, r2, (10, 5), (10, 8), locked=True)
    await route(tools, r2, (15.1, 5), (15, 8))
    await tools.ok(
        "route_arc_trace",
        board=str(r2),
        net="GND",
        layer="F.Cu",
        start=at(20, 5),
        mid=at(21, 8),
        end=at(20, 9),
    )
    await route(tools, r2, (25, 5), (26, 6))
    before = await revision(tools, r2)
    for name, to, code in (
        ("locked", (6, 6), "locked_item"),
        ("held", (11, 6), "locked_item"),
        ("off", (16, 6), "off_centre_attachment"),
        ("arc", (19, 6), "arc_attached"),
        ("zero", (26, 6), "zero_length_after_drag"),
        ("near", (40, 3), "other_net_contact"),
    ):
        items = [{"uuid": good, "diameter": 1}, {"uuid": vias[name], "position": at(*to)}]
        error = await tools.fail("modify_vias", board=str(r2), items=items)
        assert (error["kind"], error["reason"]) == ("plan_blocked", code), name
    track = (await tracks(tools, r2))[0]["uuid"]
    for items, kind, reason in (
        ([{"uuid": good, "drill": 1}], "invalid_argument", "drill_too_large"),
        ([{"uuid": good}], "invalid_argument", "nothing_to_change"),
        ([{"uuid": good, "drill": 0.2}] * 2, "invalid_argument", "duplicate_uuid"),
        ([{"uuid": track, "drill": 0.2}], "invalid_argument", "not_a_via"),
        ([{"uuid": uid("none"), "drill": 0.2}], "not_found", None),
        ([], "invalid_argument", None),
    ):
        error = await tools.fail("modify_vias", board=str(r2), items=items)
        assert error["kind"] == kind, items
        assert reason is None or error["reason"] == reason
    await unchanged(tools, r2, before)


async def test_scn_rte_022_delete(tools: Tools, r2: Path) -> None:
    via = await add(tools, r2, 5, 5)
    locked = await add(tools, r2, 8, 5, locked=True)
    track = await route(tools, r2, (5, 5), (5, 10))
    before = await revision(tools, r2)
    error = await tools.fail("delete_vias", board=str(r2), uuids=[via["uuid"], locked["uuid"]])
    assert error["reason"] == "locked_item"
    assert (await tools.fail("delete_vias", board=str(r2), uuids=track["uuid"]))["reason"] == (
        "not_a_via"
    )
    left = [{"via_uuid": via["uuid"], "track_uuids": [track["uuid"]]}]
    tried = await tools.ok("delete_vias", board=str(r2), uuids=[via["uuid"]], dry_run=True)
    assert (tried["would_delete"], tried["left_attached"]) == ([via], left)
    await unchanged(tools, r2, before)
    body = await tools.ok("delete_vias", board=str(r2), uuids=via["uuid"])
    assert (body["deleted"], body["left_attached"]) == ([via], left)
    assert list(await vias(tools, r2)) == [locked["uuid"]]
    assert await tracks(tools, r2) == [track]


# Blind vias, padstacks and machining ------------------------------------------------------------


@pytest.fixture(params=[9, 10])
def four(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return f_r2(request.param, copper=4).write(tmp_path, "four")


def pair(start: str, end: str) -> dict[str, str]:
    return {"start": start, "end": end}


async def test_scn_inv_rte_016_blind_buried_micro(tools: Tools, four: Path) -> None:
    for x, kind, ends, want in (
        (5, "blind_buried", pair("F.Cu", "In1.Cu"), ("F.Cu", "In1.Cu")),
        (7, "blind_buried", pair("In2.Cu", "In1.Cu"), ("In1.Cu", "In2.Cu")),
        (9, "micro", pair("F.Cu", "In1.Cu"), ("F.Cu", "In1.Cu")),
        (11, "micro", pair("B.Cu", "In2.Cu"), ("In2.Cu", "B.Cu")),
    ):
        via = await add(tools, four, x, 5, via_type=kind, layer_pair=ends, free=False)
        assert (via["via_type"], via["start_layer"], via["end_layer"]) == (kind, *want)
    body = await tools.ok("summarize_vias", board=str(four))
    assert (body["via_count"], body["through_all_copper_count"]) == (4, 0)
    assert body["layer_spans"][0] == {
        "start_layer": "F.Cu",
        "end_layer": "In1.Cu",
        "count": 2,
        "through_all_copper": False,
    }
    for kind, ends, reason in (
        ("micro", pair("F.Cu", "In2.Cu"), "microvia_span"),
        ("micro", pair("In1.Cu", "In2.Cu"), "microvia_span"),
        ("blind_buried", None, "layer_pair_required"),
        ("blind_buried", pair("F.Cu", "F.Cu"), "same_layer"),
        ("blind_buried", pair("F.Cu", "In7.Cu"), "layer_not_enabled"),
    ):
        error = await tools.fail(
            "add_via",
            board=str(four),
            net="GND",
            position=at(13, 5),
            via_type=kind,
            layer_pair=ends,
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


async def test_contact_only_on_spanned_layers(tools: Tools, four: Path) -> None:
    await route(tools, four, (5, 10), (15, 10), "N1", "B.Cu")
    blind = {"via_type": "blind_buried", "layer_pair": pair("F.Cu", "In2.Cu"), "free": False}
    via = await add(tools, four, 10, 10, **blind)
    error = await tools.fail(
        "modify_vias", board=str(four), items=[{"uuid": via["uuid"], "via_type": "through"}]
    )
    assert error["reason"] == "other_net_contact"


PLUGGED = {"plugging": {"front": True, "back": True}, "filling": True, "capping": True}
CUT = {"side": "bottom", "must_cut_layer_bottom": "In2.Cu", "diameter": 0.6}
SUNK = {"front": {"mode": "countersink", "diameter": 1.2, "angle": 90}}


async def test_scn_inv_rte_017_machining(tmp_path: Path) -> None:
    board = f_r2(copper=4).write(tmp_path)
    tools = Tools(tmp_path)
    one = await add(tools, board, 5, 5, drill=0.3, protection=PLUGGED)
    blank = {"front": "default", "back": "default"}
    assert one["protection"] == {**PLUGGED, "tenting": blank, "covering": blank}
    two = await add(tools, board, 8, 5, drill=0.3, backdrill=CUT)
    assert two["backdrill"] == {**CUT, "must_cut_layer": None}
    three = await add(tools, board, 11, 5, drill=0.3, post_machining=SUNK)
    assert three["post_machining"] == SUNK
    for options, reason in (
        ({"backdrill": {**CUT, "diameter": 0.2}}, "backdrill_too_small"),
        ({"backdrill": {**CUT, "side": "both"}}, "must_cut_layer_required"),
        ({"backdrill": {**CUT, "must_cut_layer_bottom": "F.Cu"}}, "layer_outside_span"),
        ({"backdrill": {**CUT, "side": "both", "must_cut_layer": "In2.Cu"}}, "drills_meet"),
        ({"post_machining": {"front": {"mode": "counterbore", "diameter": 1}}}, "depth_required"),
        (
            {"post_machining": {"front": {"mode": "counterbore", "diameter": 1, "depth": 2}}},
            "too_deep",
        ),
    ):
        error = await tools.fail(
            "add_via",
            board=str(board),
            net="GND",
            position=at(14, 5),
            diameter=0.8,
            drill=0.3,
            **options,
        )
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason), options


async def test_scn_inv_rte_018_not_on_kicad_9(tmp_path: Path) -> None:
    board = f_r2(9).write(tmp_path)
    tools, before = Tools(tmp_path), board.read_bytes()
    for options, capability in (
        ({"protection": PLUGGED}, "fmt_via_protection"),
        ({"backdrill": CUT}, "fmt_backdrill"),
        ({"post_machining": SUNK}, "fmt_via_post_machining"),
    ):
        error = await tools.fail(
            "add_via", board=str(board), net="GND", position=at(5, 5), **options
        )
        assert error["kind"] == "unsupported_capability"
        assert (error["capability"], error["required_version"]) == (capability, "10")
        assert board.read_bytes() == before
    await add(tools, board, 5, 5)
    assert b"(version 20241229)" in board.read_bytes()


async def test_scn_inv_rte_019_padstack(tools: Tools, four: Path) -> None:
    via = await add(tools, four, 5, 5, free=False)
    other = await add(tools, four, 10, 5, net="N1", free=False)
    await route(tools, four, (10, 5), (15, 5), "N1", "In1.Cu")
    stack = {"mode": "front_inner_back", "diameters": {"front": 0.8, "inner": 0.6, "back": 0.8}}
    item: dict[str, Any] = {
        "uuid": via["uuid"],
        "padstack": stack,
        "unconnected_layer_removal": "remove_unconnected",
    }
    body = await tools.ok("modify_vias", board=str(four), items=[item])
    after = body["modified"][0]["after"]
    assert (after["padstack"], after["unconnected_layer_removal"]) == (stack, "remove_unconnected")
    assert (await tools.ok("modify_vias", board=str(four), items=[item]))["changed"] is False
    error = await tools.fail(
        "modify_vias", board=str(four), items=[{"uuid": via["uuid"], "diameter": 1}]
    )
    assert error["capability"] == "resize_custom_padstack"
    before = await revision(tools, four)
    error = await tools.fail(
        "modify_vias",
        board=str(four),
        items=[
            {
                "uuid": other["uuid"],
                "via_type": "blind_buried",
                "layer_pair": pair("In2.Cu", "B.Cu"),
            }
        ],
    )
    assert error["reason"] == "orphaned_track_end"
    await unchanged(tools, four, before)
    body = await tools.ok(
        "modify_vias", board=str(four), items=[{"uuid": via["uuid"], "padstack": None}]
    )
    assert body["modified"][0]["after"]["padstack"] is None


async def test_teardrop(tools: Tools, r2: Path) -> None:
    drop = {"enabled": True, "length_ratio": 0.4, "curve_points": 5}
    via = await add(tools, r2, 5, 5, teardrop=drop)
    assert via["teardrop"]["length_ratio"] == 0.4
    assert via["teardrop"]["curved_edges"] is True
    item = {"uuid": via["uuid"], "teardrop": {"enabled": False}}
    body = await tools.ok("modify_vias", board=str(r2), items=[item])
    assert body["modified"][0]["after"]["teardrop"] == {**via["teardrop"], "enabled": False}


# In KiCad ---------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_kicad_keeps_via_features(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """KiCad loads every feature and writes it back unchanged (A-INV-RTE-08)."""
    major = int(kicad_install.version.split(".")[0])
    board = f_r2(major, copper=4).write(tmp_path)
    tools = Tools(tmp_path)
    options: list[dict[str, Any]] = [
        {"via_type": "blind_buried", "layer_pair": pair("F.Cu", "In1.Cu")},
        {"via_type": "blind_buried", "layer_pair": pair("In1.Cu", "In2.Cu")},
        {"via_type": "micro", "layer_pair": pair("F.Cu", "In1.Cu")},
        {
            "padstack": {"mode": "custom", "diameters": {"In1.Cu": 0.7, "B.Cu": 1.0}},
            "unconnected_layer_removal": "keep_outer",
        },
        {"teardrop": {"enabled": True, "max_length": 0.8, "curve_points": 3}},
    ]
    if major >= 10:
        both = {**CUT, "side": "both", "must_cut_layer": "In1.Cu"}
        bore = {"back": {"mode": "counterbore", "diameter": 1.5, "depth": 0.5}}
        options += [
            {"protection": {**PLUGGED, "tenting": {"front": False}}},
            {"backdrill": CUT},
            {"backdrill": both},
            {"post_machining": {**SUNK, **bore}},
        ]
    made = [
        await add(tools, board, 5 + 3 * i, 5, drill=0.3, **extra) for i, extra in enumerate(options)
    ]
    # kicad-cli 9 cannot rewrite a board, so there DRC only has to load it.
    found = await drc(kicad_install, board, tmp_path / "drc")
    assert not [v for v in found if v.rule in ("padstack_invalid", "drill_out_of_range")]
    if major >= 10:
        cli = runner(kicad_install, tmp_path / "home")
        await cli.run(["pcb", "upgrade", "--force", str(board)])
        after = await vias(tools, board)
        assert [after[via["uuid"]] for via in made] == made


LIVE: list[Scenario] = [
    test_scn_rte_017_add_and_query,
    test_scn_rte_019_summarize,
    test_scn_rte_020_move,
    test_swap_ends,
    test_scn_rte_021_refusals,
    test_scn_rte_022_delete,
    test_scn_inv_rte_016_blind_buried_micro,
    test_contact_only_on_spanned_layers,
    test_scn_inv_rte_019_padstack,
]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data


@pytest.mark.kicad
async def test_live_features(live_r2: Path, kicad_install: SandboxInstall) -> None:
    """KiCad 10 takes protection, backdrills and post-machining live; 9 has none of them."""
    tools = Tools(live_r2.parent)
    options: list[dict[str, Any]] = [
        {"protection": PLUGGED},
        {"backdrill": CUT},
        {"post_machining": SUNK},
    ]
    for i, extra in enumerate(options):
        if kicad_install.version.startswith("9"):
            error = await tools.fail(
                "add_via", board=str(live_r2), net="GND", position=at(5, 5), **extra
            )
            assert error["required_version"] == "10"
        else:
            via = await add(tools, live_r2, 5 + 3 * i, 5, drill=0.3, **extra)
            (name,) = extra
            assert via[name].items() >= extra[name].items()
    error = await tools.fail(
        "add_via", board=str(live_r2), net="GND", position=at(5, 8), teardrop={"enabled": True}
    )
    assert error["capability"] == "ipc_pad_teardrop"
