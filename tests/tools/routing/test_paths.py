# SPDX-License-Identifier: Apache-2.0
"""route_path: whole routes with layer changes, many nets per call, all or nothing."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

Scenario = Callable[[Tools, Path], Awaitable[None]]


def pt(x: float, y: float, layer: str | None = None) -> dict[str, Any]:
    return {"x": x, "y": y} | ({"layer": layer} if layer else {})


async def revision(tools: Tools, board: Path) -> str:
    return (await tools.ok("query_vias", board=str(board)))["revision"]


async def tracks(tools: Tools, board: Path, **filters: Any) -> list[dict[str, Any]]:
    return (await tools.ok("query_traces", board=str(board), **filters))["tracks"]


async def test_one_route_with_corners(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_path",
        board=str(r2),
        routes=[
            {
                "net": "N1",
                "layer": "F.Cu",
                "points": [pt(5, 10), pt(15, 10), pt(15, 15), pt(20, 15)],
                "width": 0.3,
            }
        ],
    )
    (route,) = body["routes"]
    assert (route["net"], route["tracks"], route["vias"]) == ("N1", 3, 0)
    assert route["length"] == pytest.approx(20)
    assert (route["layers"], route["size_source"]) == (["F.Cu"], "explicit")
    if body["source"] == "live":
        assert body["undo"] == {"steps": 1}
    found = await tracks(tools, r2, net="N1")
    assert sorted(t["uuid"] for t in found) == sorted(route["track_uuids"])
    assert {(t["layer"], t["width"]) for t in found} == {("F.Cu", 0.3)}


async def test_layer_change_adds_a_via(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_path",
        board=str(r2),
        routes=[
            {
                "net": "N1",
                "layer": "F.Cu",
                "points": [pt(5, 5), pt(12, 5, "B.Cu"), pt(12, 9), pt(18, 9, "F.Cu"), pt(22, 9)],
            }
        ],
    )
    (route,) = body["routes"]
    assert (route["tracks"], route["vias"], route["layers"]) == (4, 2, ["F.Cu", "B.Cu"])
    vias = (await tools.ok("query_vias", board=str(r2), net="N1"))["vias"]
    assert sorted((v["position"]["x"], v["position"]["y"]) for v in vias) == [(12, 5), (18, 9)]
    layers = {(t["start"]["x"], t["layer"]) for t in await tracks(tools, r2, net="N1")}
    assert layers == {(5, "F.Cu"), (12, "B.Cu"), (18, "F.Cu")}


async def test_several_nets_in_one_edit(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_path",
        board=str(r2),
        routes=[
            {"net": "N1", "layer": "F.Cu", "points": [pt(5, 5), pt(15, 5)]},
            {"net": "GND", "layer": "B.Cu", "points": [pt(5, 8), pt(15, 8), pt(15, 12)]},
        ],
    )
    assert (body["tracks_added"], body["vias_added"]) == (3, 0)
    assert [r["net"] for r in body["routes"]] == ["N1", "GND"]
    assert len(await tracks(tools, r2, net="GND")) == 2


async def test_one_bad_route_refuses_the_call(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    error = await tools.fail(
        "route_path",
        board=str(r2),
        routes=[
            {"net": "N1", "layer": "F.Cu", "points": [pt(5, 5), pt(15, 5)]},
            {"net": "N1", "layer": "F.Cu", "points": [pt(29, 22), pt(27.775, 26)]},
        ],
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "other_net_contact")
    assert await revision(tools, r2) == before
    assert await tracks(tools, r2, net="N1") == []


async def test_refusals_name_the_route_and_point(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    good = {"net": "N1", "layer": "F.Cu"}
    for route, kind, reason, field in (
        ({**good, "points": [pt(5, 5, "B.Cu"), pt(9, 5)]}, "invalid_argument",
         "layer_on_first_point", "routes[0].points[0].layer"),
        ({**good, "points": [pt(5, 5), pt(5, 5), pt(9, 5)]}, "invalid_argument",
         "zero_length", "routes[0].points[1]"),
        ({**good, "points": [pt(5, 5), pt(9, 5, "In7.Cu")]}, "invalid_argument",
         "layer_not_enabled", "routes[0].points[1].layer"),
        ({**good, "layer": "F.SilkS", "points": [pt(5, 5), pt(9, 5)]}, "invalid_argument",
         "not_copper", "routes[0].layer"),
        ({**good, "net": "NOPE", "points": [pt(5, 5), pt(9, 5)]}, "not_found", None, None),
    ):  # fmt: skip
        error = await tools.fail("route_path", board=str(r2), routes=[route])
        assert error["kind"] == kind, route
        assert reason is None or error["reason"] == reason, error
        assert field is None or error["field"] == field, error
    assert await revision(tools, r2) == before


async def test_a_point_that_only_changes_layer(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "route_path",
        board=str(r2),
        routes=[{"net": "N1", "layer": "F.Cu",
                 "points": [pt(5, 5), pt(9, 5), pt(9, 5, "B.Cu"), pt(9, 9)]}],
    )  # fmt: skip
    (route,) = body["routes"]
    assert (route["tracks"], route["vias"]) == (2, 1)


async def test_dry_run_writes_nothing(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    body = await tools.ok(
        "route_path",
        board=str(r2),
        dry_run=True,
        routes=[{"net": "N1", "layer": "F.Cu", "points": [pt(5, 5), pt(9, 5, "B.Cu"), pt(9, 9)]}],
    )
    assert (body["dry_run"], body["tracks_added"], body["vias_added"]) == (True, 2, 1)
    assert await revision(tools, r2) == before


LIVE: list[Scenario] = [
    test_one_route_with_corners,
    test_layer_change_adds_a_via,
    test_several_nets_in_one_edit,
    test_one_bad_route_refuses_the_call,
    test_refusals_name_the_route_and_point,
]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data
