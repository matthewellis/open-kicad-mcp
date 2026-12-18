# SPDX-License-Identifier: Apache-2.0
"""``edit_placed_pad`` on closed boards. The live checks are in test_footprint_kicad.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from tests.helpers import Tools

from .test_footprint_tools import change, divider, footprint, refused, stored


@pytest.fixture(autouse=True)
def _private(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    return divider(tmp_path, request.param)


@pytest.fixture
def board10(tmp_path: Path) -> str:
    return divider(tmp_path, 10)


def unroute(root: Node) -> None:
    for node in [n for n in root.nodes() if n.head in ("segment", "arc", "via", "zone")]:
        root.remove(node)


def add_track(root: Node) -> None:
    """A track on the first pad of J1."""
    place = footprint(root, "J1")
    at = place.find("at")
    pad = next(place.find_all("pad"))
    local = pad.find("at")
    net = pad.find("net")
    assert at is not None
    assert local is not None
    assert net is not None
    x, y = (at.get_float(i, 0) + local.get_float(i, 0) for i in (0, 1))  # type: ignore[operator]
    name = build("net", int(net.get(0) or 0)) if net.get(1) else build("net", net.get(0))
    root.append(
        build(
            "segment",
            build("start", x, y),
            build("end", x - 3, y),
            build("width", 0.2),
            build("layer", "F.Cu"),
            name,
            build("uuid", "aaaaaaaa-0000-4000-8000-000000000001"),
        )
    )


async def test_scn_inv_pcb_029_padstack_and_thermal(tools: Tools, board: str) -> None:
    body = await tools.ok(
        "edit_placed_pad",
        board=board,
        reference="J1",
        pad="1",
        padstack={
            "mode": "front_inner_back",
            "layers": {
                "F.Cu": {"shape": "rect", "size": {"x": 1.7, "y": 1.7}},
                "inner": {"shape": "circle", "size": {"x": 1.2, "y": 1.2}},
            },
        },
        zone_connection="thermal",
        thermal={"gap": 0.3, "spoke_width": 0.4},
    )
    pad = body["pad"]
    assert pad["padstack_mode"] == "front_inner_back"
    shapes = {c["layer"]: (c["shape"], c["size"]["x"]) for c in pad["copper_layers"]}
    assert shapes == {"F.Cu": ("rect", 1.7), "Inner": ("circle", 1.2), "B.Cu": ("rect", 1.7)}
    assert (pad["zone_connection"], pad["thermal"]["gap"]) == ("thermal", 0.3)
    assert "pad_differs_from_library" in [w["code"] for w in body["warnings"]]


async def test_scn_inv_pcb_030_pin_swap(tools: Tools, board: str) -> None:
    change(board, unroute)
    nets = {
        p["number"]: p["net"]
        for p in (await tools.ok("get_footprint_pads", board=board, reference="J1"))["pads"]
    }
    swap = {"board": board, "reference": "J1", "pad": "2", "swap_net_with": "3"}
    body = await tools.ok("edit_placed_pad", **swap)
    assert (body["pad"]["net"], body["swapped_with"]["net"]) == (nets["3"], nets["2"])
    assert not body["warnings"] or "pad_differs_from_library" not in str(body["warnings"])

    change(board, add_track)
    error = await refused(
        tools, board, "edit_placed_pad", reference="J1", pad="1", swap_net_with="2"
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "routed_pad_net_change")
    body = await tools.ok(
        "edit_placed_pad",
        board=board,
        reference="J1",
        pad="1",
        swap_net_with="2",
        allow_routed_change=True,
    )
    assert [c["kind"] for c in body["routed_copper_affected"]] == ["track"]


async def test_scn_inv_pcb_031_post_machining(tools: Tools, tmp_path: Path) -> None:
    wanted = {"front": {"mode": "counterbore", "diameter": 2.0, "depth": 0.5}}
    old, new = (divider(tmp_path / str(major), major) for major in (9, 10))
    error = await refused(
        tools, old, "edit_placed_pad", reference="J1", pad="1", post_machining=wanted
    )
    assert error["kind"] == "unsupported_capability"
    assert error["capability"] == "fmt_via_post_machining"
    edit = {"board": new, "reference": "J1", "pad": "1"}
    body = await tools.ok("edit_placed_pad", **edit, post_machining=wanted, die_delay=12)
    assert body["pad"]["post_machining"]["front"]["depth"] == 0.5
    assert body["pad"]["die_delay"] == 12
    body = await tools.ok("edit_placed_pad", **edit, post_machining={"front": {"mode": "none"}})
    assert body["pad"]["post_machining"] is None


async def test_pad_settings_are_read_back(tools: Tools, board: str) -> None:
    edit = {"board": board, "reference": "R1", "pad": "1"}
    drop = {"enabled": True, "max_width": 1.5, "curve_points": 5}
    body = await tools.ok(
        "edit_placed_pad",
        **edit,
        shape="roundrect",
        roundrect_ratio=0.2,
        size={"x": 1.1, "y": 1.3},
        offset={"x": 0.1, "y": 0},
        rotation=90,
        fabrication_property="fiducial_global",
        die_length=1.5,
        overrides={"clearance": 0.25, "paste_ratio": -0.1},
        teardrop=drop,
    )
    pad = body["pad"]
    assert (pad["shape"], pad["roundrect_ratio"], pad["offset"]) == (
        "roundrect",
        0.2,
        {"x": 0.1, "y": 0},
    )
    assert (pad["rotation"], pad["fabrication_property"]) == (90, "fiducial_global")
    assert pad["overrides"]["clearance"] == 0.25
    assert (pad["teardrop"]["max_width"], pad["teardrop"]["curved"]) == (1.5, True)
    again = await tools.ok("edit_placed_pad", **edit, overrides={"clearance": None})
    assert again["pad"]["overrides"]["clearance"] is None
    assert again["pad"]["overrides"]["paste_ratio"] == -0.1
    same = await tools.ok("edit_placed_pad", **edit, size={"x": 1.1, "y": 1.3})
    assert same["changed"] is False


async def test_hole_types(tools: Tools, board: str) -> None:
    edit = {"board": board, "reference": "J1", "pad": "1"}
    body = await tools.ok(
        "edit_placed_pad",
        **edit,
        hole={"shape": "oval", "size": {"x": 1.2, "y": 0.8}},
        unconnected_layer_removal="remove_except_start_end",
    )
    assert body["pad"]["hole"] == {"shape": "oval", "size": {"x": 1.2, "y": 0.8}, "plated": True}
    assert body["pad"]["unconnected_layer_removal"] == "remove_except_start_end"
    body = await tools.ok("edit_placed_pad", **edit, type="npth")
    assert (body["pad"]["pad_type"], body["pad"]["net"]) == ("npth", "")


async def test_an_smd_pad_on_the_back_gets_back_layers(tools: Tools, board10: str) -> None:
    await tools.ok("flip_footprint", board=board10, reference="J1", layer="B.Cu")
    body = await tools.ok("edit_placed_pad", board=board10, reference="J1", pad="1", type="smd")
    assert set(body["pad"]["layers"]) == {"B.Cu", "B.Mask", "B.Paste"}


@pytest.mark.parametrize(
    ("arguments", "kind", "reason"),
    [
        ({}, "invalid_argument", "no_value"),
        ({"swap_net_with": "1"}, "invalid_argument", "same_pad"),
        ({"net": "nope"}, "not_found", None),
        ({"net": "", "swap_net_with": "2"}, "invalid_argument", "one_of"),
        ({"pad": "9", "net": ""}, "not_found", None),
        ({"shape": "trapezoid"}, "invalid_argument", "missing"),
        ({"hole": {"size": {"x": 3, "y": 3}}}, "invalid_argument", "hole_larger_than_pad"),
        ({"shape": "circle", "size": {"x": 3, "y": 2}}, "invalid_argument", "not_round"),
        ({"reference": "R1", "hole": {"size": {"x": 1, "y": 1}}}, "invalid_argument", None),
    ],
)
async def test_bad_pad_edits(
    tools: Tools, board10: str, arguments: dict[str, Any], kind: str, reason: str | None
) -> None:
    error = await refused(
        tools, board10, "edit_placed_pad", **{"reference": "J1", "pad": "1", **arguments}
    )
    assert error["kind"] == kind
    assert reason is None or error["reason"] == reason


async def test_shared_numbers_and_locks(tools: Tools, board10: str) -> None:
    def same_number(root: Node) -> None:
        list(footprint(root, "J1").find_all("pad"))[1].set(0, "1")
        footprint(root, "J1").insert_before(
            next(footprint(root, "J1").find_all("uuid")), build("locked", sym("yes"))
        )

    change(board10, same_number)
    error = await refused(tools, board10, "edit_placed_pad", reference="J1", pad="1", net="")
    assert error["kind"] == "ambiguous_target"
    assert len(error["candidates"]) == 2
    edit = {"reference": "J1", "pad": "1", "pad_uuid": error["candidates"][1]["pad_uuid"]}
    error = await refused(tools, board10, "edit_placed_pad", **edit, size={"x": 2, "y": 2})
    assert error["reason"] == "locked_item"
    await tools.ok("edit_placed_pad", board=board10, **edit, zone_connection="solid")
    pads = list(stored(board10, "J1").find_all("pad"))
    assert [p.value_of("zone_connect") for p in pads][:2] == [None, "2"]
