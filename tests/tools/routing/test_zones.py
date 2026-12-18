# SPDX-License-Identifier: Apache-2.0
"""Zone tools on closed boards, on boards that are open in KiCad, and with kicad-cli."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import read_board
from open_kicad_mcp.kicad.board.zones import simplify
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, sym
from open_kicad_mcp.server import ToolContext
from tests.helpers import Tools

from ..export_manufacturing.conftest import private_tools
from .boards import Maker, f_r2, keepout, uid
from .kicad import drc, shorts
from .test_tracks import Scenario, at, revision, unchanged

SQUARE = [at(5, 5), at(15, 5), at(15, 15), at(5, 15)]
BOW_TIE = [at(5, 5), at(15, 15), at(15, 5), at(5, 12)]
BOARD = [at(0, 0), at(50, 0), at(50, 40), at(0, 40)]


async def listed(tools: Tools, board: Path, **filters: Any) -> list[dict[str, Any]]:
    return (await tools.ok("list_zones", board=str(board), **filters))["zones"]


def codes(body: dict[str, Any]) -> list[str]:
    return [w["code"] for w in body["warnings"]]


def pour(made: Maker, net: str = "GND", layer: str = "B.Cu", locked: bool = False) -> str:
    corners = [build("xy", x, y) for x, y in ((1, 1), (49, 1), (49, 39), (1, 39))]
    return made.add(
        "zone",
        build("locked", True) if locked else None,
        build("layer", layer),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0.5)),
        build("min_thickness", 0.25),
        build("fill", build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", build("pts", *corners)),
        net=net,
    )


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_rte_025_add_zone(tools: Tools, tmp_path: Path, major: int) -> None:
    made = f_r2(major)
    (rect,) = made.root.find_all("gr_rect")
    made.root.remove(rect)
    k = 2**-0.5
    ends = [((1, 0), (49, 0)), ((50, 1), (50, 39)), ((49, 40), (1, 40)), ((0, 39), (0, 1))]
    arcs = [
        ((49, 0), (49 + k, 1 - k), (50, 1)),
        ((50, 39), (49 + k, 39 + k), (49, 40)),
        ((1, 40), (1 - k, 39 + k), (0, 39)),
        ((0, 1), (1 - k, 1 - k), (1, 0)),
    ]
    for points in (*ends, *arcs):
        names = ("start", "end") if len(points) == 2 else ("start", "mid", "end")
        made.add(
            "gr_line" if len(points) == 2 else "gr_arc",
            *(build(n, *p) for n, p in zip(names, points, strict=True)),
            build("stroke", build("width", 0.05), build("type", sym("default"))),
            build("layer", "Edge.Cuts"),
        )
    board = made.write(tmp_path)
    body = await tools.ok("add_zone", board=str(board), net="GND", layer="B.Cu", priority=1)
    (zone,) = await listed(tools, board)
    assert zone == body["zone"]
    assert "zone_unfilled" in codes(body)
    assert body["refilled"] is False
    assert (zone["zone_kind"], zone["net"], zone["layers"]) == ("copper", "GND", ["B.Cu"])
    assert (zone["priority"], zone["is_filled"], zone["filled_area"]) == (1, False, None)
    assert zone["outline_point_count"] > 20
    assert zone["bbox"] == {"x1": 0, "y1": 0, "x2": 50, "y2": 40}


async def test_scn_rte_026_add_zone_refusals(tools: Tools, r2: Path) -> None:
    before = await revision(tools, r2)
    cases: list[tuple[dict[str, Any], str, str | None]] = [
        ({"net": "NOPE"}, "not_found", None),
        ({"pad_connection": "foo"}, "invalid_argument", None),
        ({"outline": SQUARE[:2]}, "invalid_argument", None),
        ({"layer": "F.SilkS"}, "invalid_argument", "not_copper"),
        ({"outline": BOW_TIE}, "invalid_argument", "self_intersecting"),
        ({"layers": ["F.Cu"]}, "invalid_argument", "one_of_layer_layers"),
        ({"island_removal": "below_area"}, "invalid_argument", "min_island_area"),
        ({"corner_smoothing": "fillet"}, "invalid_argument", "corner_radius_required"),
        ({"hatch": {}}, "invalid_argument", "not_hatched"),
        (
            {"fill_mode": "hatch", "hatch": {"width": 0.1}},
            "invalid_argument",
            "hatch_too_thin",
        ),
    ]
    for change, kind, reason in cases:
        args = {"net": "GND", "layer": "B.Cu", "outline": SQUARE, **change}
        error = await tools.fail("add_zone", board=str(r2), **args)
        assert error["kind"] == kind, change
        assert reason is None or error["reason"] == reason, (change, error)
    await unchanged(tools, r2, before)
    assert await listed(tools, r2) == []


async def test_scn_rte_027_add_rule_area(tools: Tools, r2: Path) -> None:
    body = await tools.ok(
        "add_rule_area", board=str(r2), name="KO1", layers=["F.Cu", "B.Cu"], outline=SQUARE
    )
    assert body["verified"] is True
    (zone,) = await listed(tools, r2, zone_kind="rule_area")
    assert (zone["name"], zone["net"], zone["layers"]) == ("KO1", "", ["F.Cu", "B.Cu"])
    assert zone["keepouts"] == {
        "copper_fill": True,
        "tracks": False,
        "vias": False,
        "pads": False,
        "footprints": False,
    }
    assert await listed(tools, r2, zone_kind="copper") == []
    before = await revision(tools, r2)
    for change, reason in (
        ({"outline": BOW_TIE}, "self_intersecting"),
        ({"outline": [SQUARE[0], *SQUARE]}, None),
        ({"layers": ["In5.Cu"]}, "layer_not_enabled"),
        ({"layers": ["F.Cu", "F.Cu"]}, "duplicate_layer"),
        ({"keep_out": {"tracks": False}}, "nothing_kept_out"),
    ):
        args: dict[str, Any] = {"name": "KO2", "layers": ["F.Cu"], "outline": SQUARE, **change}
        error = await tools.fail("add_rule_area", board=str(r2), **args)
        assert error["kind"] == "invalid_argument", change
        assert reason is None or error["reason"] == reason, (change, error)
    await unchanged(tools, r2, before)


async def test_rule_area_mismatch_is_taken_back(
    tools: Tools, r2: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A-RTE-08: a rule area that does not read back as asked is deleted again."""
    from open_kicad_mcp.errors import ErrorKind, OkmError
    from open_kicad_mcp.tools.routing import zones

    real = zones.carry_out

    async def made_but_wrong(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)  # the zone is written, as KiCad would commit it
        raise OkmError(ErrorKind.READBACK_MISMATCH, "The result does not match.", details=["x"])

    before = await revision(tools, r2)
    monkeypatch.setattr(zones, "carry_out", made_but_wrong)
    args = {"name": "KO", "layers": ["F.Cu"], "outline": SQUARE}
    error = await tools.fail("add_rule_area", board=str(r2), **args)
    assert (error["kind"], error["compensated"]) == ("readback_mismatch", True)
    assert "deleted again" in error["message"]
    assert await listed(tools, r2) == []
    assert await revision(tools, r2) == before  # written, then taken back to the same bytes

    # A mismatch found before anything was written leaves nothing to take back.
    async def refused(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **{**kwargs, "dry_run": True})
        raise OkmError(ErrorKind.READBACK_MISMATCH, "The result does not match.")

    monkeypatch.setattr(zones, "carry_out", refused)
    error = await tools.fail("add_rule_area", board=str(r2), **args)
    assert (error["kind"], error["compensated"]) == ("readback_mismatch", False)


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_rte_028_delete_zones(tools: Tools, tmp_path: Path, major: int) -> None:
    made = f_r2(major)
    ground, locked = pour(made), pour(made, "+3V3", "F.Cu", locked=True)
    board = made.write(tmp_path)
    area = await tools.ok(
        "add_rule_area", board=str(board), name="KO", layers=["F.Cu"], outline=SQUARE
    )
    both = [ground, area["zone"]["uuid"]]
    before = await revision(tools, board)
    error = await tools.fail("delete_zones", board=str(board), uuids=[*both, uid("U1")])
    assert (error["kind"], error["reason"]) == ("invalid_argument", "not_a_zone")
    error = await tools.fail("delete_zones", board=str(board), uuids=[ground, locked])
    assert (error["kind"], error["reasons"][0]["code"]) == ("plan_blocked", "locked_item")
    body = await tools.ok("delete_zones", board=str(board), uuids=both, dry_run=True)
    assert (body["deleted_count"], len(body["would_delete"])) == (0, 2)
    await unchanged(tools, board, before)
    body = await tools.ok("delete_zones", board=str(board), uuids=both)
    assert [z["uuid"] for z in body["deleted"]] == both
    assert [z["uuid"] for z in await listed(tools, board)] == [locked]


ZONE: dict[str, Any] = {
    "name": "pour",
    "clearance": 0.3,
    "min_width": 0.2,
    "priority": 3,
    "pad_connection": "thermal_tht_only",
    "thermal_gap": 0.4,
    "spoke_width": 0.6,
    "island_removal": "below_area",
    "min_island_area": 5,
}
HATCHED = {"width": 0.8, "gap": 1.2, "orientation": 45, "min_hole_area": 0.2, "border": "solid"}


async def test_zone_settings(tools: Tools, r2: Path) -> None:
    """Every setting is written, stored by KiCad and read back."""
    body = await tools.ok(
        "add_zone",
        board=str(r2),
        net="GND",
        layers=["B.Cu", "F.Cu"],
        outline=SQUARE,
        fill_mode="hatched",
        hatch=HATCHED,
        **ZONE,
    )
    (zone,) = await listed(tools, r2)
    for name, value in ZONE.items():
        assert zone[name] == pytest.approx(value) if name != "name" else value, name
    assert zone["layers"] == ["F.Cu", "B.Cu"]
    assert zone["fill_mode"] == "hatch"
    assert zone["hatch"].items() >= HATCHED.items()
    assert zone["bbox"] == {"x1": 5, "y1": 5, "x2": 15, "y2": 15}
    live = body["source"] == "live"
    assert (body["refilled"], zone["is_filled"]) == (live, live)
    assert await listed(tools, r2, net="+3V3") == []
    assert await listed(tools, r2, bbox={"x1": 20, "y1": 20, "x2": 30, "y2": 30}) == []
    assert len(await listed(tools, r2, net="GND", layer="F.Cu")) == 1


async def test_smoothing(tools: Tools, r2: Path) -> None:
    """KiCad's API loses the corner smoothing, so a live board refuses it."""
    args: dict[str, Any] = {"net": "GND", "layer": "B.Cu", "outline": SQUARE}
    args |= {"corner_smoothing": "fillet", "corner_radius": 2}
    if (await tools.ok("list_zones", board=str(r2)))["source"] == "live":
        error = await tools.fail("add_zone", board=str(r2), **args)
        assert error["capability"] == "ipc_zone_smoothing"
        return
    zone = (await tools.ok("add_zone", board=str(r2), **args))["zone"]
    assert (zone["corner_smoothing"], zone["corner_radius"]) == ("fillet", 2)


async def test_layer_overrides(tools: Tools, r2: Path) -> None:
    args: dict[str, Any] = {"net": "GND", "layer": "B.Cu", "outline": SQUARE}
    args |= {"fill_mode": "hatch", "layer_overrides": {"B.Cu": {"hatch_offset": at(0.5, 0.25)}}}
    if "(version 2024" in r2.read_text():
        error = await tools.fail("add_zone", board=str(r2), **args)
        assert (error["kind"], error["required_version"]) == ("unsupported_capability", "10")
        return
    zone = (await tools.ok("add_zone", board=str(r2), **args))["zone"]
    assert zone["layer_overrides"] == {"B.Cu": {"hatch_offset": at(0.5, 0.25)}}
    args["layer_overrides"] = {"F.Cu": {"hatch_offset": at(0.5, 0.25)}}
    error = await tools.fail("add_zone", board=str(r2), **args)
    assert error["reason"] == "layer_not_in_zone"


async def test_scn_inv_rte_023_placement(tools: Tools, r2: Path) -> None:
    area: dict[str, Any] = {"name": "PWR", "layers": ["F.Cu"], "outline": SQUARE}
    for source, name in (("sheet", "/nope/"), ("component_class", "X"), ("group", "G")):
        error = await tools.fail(
            "add_rule_area",
            board=str(r2),
            placement={"source_type": source, "source": name},
            **area,
        )
        nine = source == "group" and "(version 2024" in r2.read_text()
        assert error["kind"] == ("unsupported_capability" if nine else "not_found")


@pytest.mark.kicad
async def test_scn_inv_rte_023_loads_in_kicad(
    tools: Tools, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    made = f_r2(int(kicad_install.version.split(".")[0]))
    part = next(iter(made.root.find_all("footprint")))
    part.append(build("sheetname", "/power/"))
    part.append(build("sheetfile", "power.kicad_sch"))
    board = made.write(tmp_path)
    body = await tools.ok(
        "add_rule_area",
        board=str(board),
        name="PWR",
        layers=["F.Cu", "B.Cu"],
        outline=SQUARE,
        placement={"source_type": "sheet", "source": "/power/"},
    )
    assert body["zone"]["placement"] == {"source_type": "sheet", "source": "/power/"}
    assert not any(body["zone"]["keepouts"].values())
    await drc(kicad_install, board, tmp_path / "drc")


async def test_footprint_zones(tools: Tools, tmp_path: Path) -> None:
    made = f_r2()
    owned = uid("owned")
    corners = ((24, 19), (26, 19), (26, 21))
    area = keepout(*corners, vias=True)
    area.append(build("uuid", owned))
    next(iter(made.root.find_all("footprint"))).append(area)
    board = made.write(tmp_path)
    (zone,) = await listed(tools, board)
    assert (zone["footprint"], zone["zone_kind"]) == ("U1", "rule_area")
    assert zone["keepouts"]["vias"] is True
    error = await tools.fail("delete_zones", board=str(board), uuids=owned)
    assert error["reason"] == "footprint_owned"


def test_simplify() -> None:
    ring = [(0.0, 0.0), (1, 0.01), (2, 0), (2, 1), (2, 2), (0, 2)]
    assert simplify(ring, 0) == ring
    assert simplify(ring, 0.05) == [(0, 0), (2, 0), (2, 2), (0, 2)]


# Filling ----------------------------------------------------------------------------------------


@pytest.mark.kicad
async def test_scn_rte_029_refill_closed(
    kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = private_tools(kicad_install, tmp_path, monkeypatch)
    made = f_r2(tools.major)
    ground = pour(made, layer="F.Cu")
    board = made.write(tmp_path / "p")
    before = await revision(tools, board)
    if tools.major == 9:
        error = await tools.fail("refill_zones", board=str(board))
        assert error["capability"] == "cli_zone_fill_save"
        await unchanged(tools, board, before)
        return
    error = await tools.fail("refill_zones", board=str(board), expected_revision="sha256:0")
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    error = await tools.fail("refill_zones", board=str(board), zone_uuids=[ground])
    assert error["capability"] == "zone_subset_refill"
    await unchanged(tools, board, before)

    body = await tools.ok("refill_zones", board=str(board))
    assert (body["method"], body["zones_refilled"], body["saved"]) == ("kicad_cli", 1, True)
    (zone,) = await listed(tools, board, include_fill=True)
    assert zone["is_filled"] is True
    assert 1700 < zone["filled_area"] < 48 * 38
    (region,) = zone["fill"]["F.Cu"]
    assert len(region["holes"]) > 10  # around the pads
    found = await drc(kicad_install, board, tmp_path / "drc")
    assert not [v for v in found if "zone" in v.rule]
    # A second fill gives the same copper, so nothing is written.
    again = await tools.ok("refill_zones", board=str(board))
    assert again["changed"] is False

    few = await tools.ok(
        "list_zones", board=str(board), include_fill=True, fill_simplify_tolerance=0.05
    )
    full = sum(len(r) for r in (region["outline"], *region["holes"]))
    (short,) = few["zones"][0]["fill"]["F.Cu"]
    assert sum(len(r) for r in (short["outline"], *short["holes"])) < full
    cut = await tools.ok("list_zones", board=str(board), include_fill=True, max_fill_points=10)
    assert cut["fill_truncated"] is True
    assert cut["zones"][0]["fill"] == {}

    # SC-INV-RTE-022
    body = await tools.ok("refill_zones", board=str(board), action="unfill")
    assert (body["method"], body["zones_refilled"]) == ("file", 1)
    (zone,) = await listed(tools, board, include_fill=True)
    assert (zone["is_filled"], zone["fill"]) == (False, {})
    await unchanged(tools, board, before)


async def live_refill(tools: Tools, board: Path) -> None:
    args = {"net": "GND", "layer": "B.Cu", "outline": BOARD, "refill": False}
    body = await tools.ok("add_zone", board=str(board), **args)
    assert (body["refilled"], body["zone"]["is_filled"]) == (False, False)
    body = await tools.ok("refill_zones", board=str(board))
    assert (body["method"], body["saved"], body["source"]) == ("ipc", False, "live")
    (zone,) = await listed(tools, board, include_fill=True)
    assert zone["is_filled"] is True
    assert zone["fill"]["B.Cu"]
    body = await tools.ok("refill_zones", board=str(board), action="unfill")
    assert (await listed(tools, board))[0]["is_filled"] is False


async def live_hatched_layers(tools: Tools, board: Path) -> None:
    """SC-INV-RTE-021"""
    args = {"net": "GND", "layers": ["F.Cu", "B.Cu"], "fill_mode": "hatch"}
    body = await tools.ok("add_zone", board=str(board), **args)
    assert body["refilled"] is True
    (zone,) = await listed(tools, board, include_fill=True)
    assert set(zone["fill"]) == {"F.Cu", "B.Cu"}
    assert zone["bbox"] == {"x1": 0, "y1": 0, "x2": 50, "y2": 40}


async def live_delete(tools: Tools, board: Path) -> None:
    args = {"net": "GND", "layer": "B.Cu", "outline": SQUARE}
    zone = (await tools.ok("add_zone", board=str(board), **args))["zone"]
    error = await tools.fail("delete_zones", board=str(board), uuids=[zone["uuid"], uid("U1")])
    assert error["reason"] == "not_a_zone"
    body = await tools.ok("delete_zones", board=str(board), uuids=zone["uuid"])
    assert body["deleted"][0]["uuid"] == zone["uuid"]
    assert await listed(tools, board) == []


LIVE: list[Scenario] = [
    test_scn_rte_026_add_zone_refusals,
    test_scn_rte_027_add_rule_area,
    test_zone_settings,
    test_smoothing,
    test_layer_overrides,
    live_refill,
    live_hatched_layers,
    live_delete,
]


@pytest.mark.kicad
@pytest.mark.parametrize("scenario", LIVE, ids=lambda s: s.__name__)
async def test_live(scenario: Scenario, live_r2: Path) -> None:
    data = live_r2.read_bytes()
    await scenario(Tools(live_r2.parent), live_r2)
    assert live_r2.read_bytes() == data


@pytest.mark.kicad
async def test_scn_rte_018_via_in_foreign_zone(
    live_r2: Path, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    tools = Tools(live_r2.parent)
    name = str(live_r2)
    await tools.ok("add_zone", board=name, net="+3V3", layer="B.Cu", outline=BOARD)
    error = await tools.fail("add_via", board=name, net="NOPE", position=at(40, 10))
    assert error["kind"] == "not_found"
    via = (await tools.ok("add_via", board=name, net="GND", position=at(40, 10)))["via"]
    for x in (40, 42):  # KiCad 10 would give both the new and the moved via the net of the fill
        (zone,) = await listed(tools, live_r2)
        assert zone["is_filled"] is True
        (found,) = (await tools.ok("query_vias", board=name))["vias"]
        assert (found["uuid"], found["net"], found["position"]["x"]) == (via["uuid"], "GND", x)
        if x == 40:
            move = {"uuid": via["uuid"], "position": at(42, 10)}
            await tools.ok("modify_vias", board=name, items=[move])
    await tools.ok("refill_zones", board=name)
    saved = tmp_path / "saved" / live_r2.name
    saved.parent.mkdir()
    shutil.copy(live_r2.with_suffix(".kicad_pro"), saved.with_suffix(".kicad_pro"))
    read = await read_board(ToolContext(tools.server, "test", (), "default", False), name)
    saved.write_bytes(read.board.document.to_bytes())
    assert not await shorts(kicad_install, saved, tmp_path / "drc")
