# SPDX-License-Identifier: Apache-2.0
"""export_specctra_dsn: the DSN, its reverse manifest and the profile refusals (A-RTE-15)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.sexpr import build, sym
from open_kicad_mcp.kicad.specctra import parse_specctra
from tests.fixtures.generator import FixtureProject
from tests.helpers import Tools
from tests.tools.export_manufacturing.fixtures import edit_project
from tests.tools.verification.fixtures import edit_board_file, track, zone

from .autoroute_fixtures import footprint, routable, set_copper

CORNERS = [(106.0, 96.0), (126.0, 96.0), (126.0, 109.0), (106.0, 109.0)]


@pytest.fixture(params=[9, 10])
def board(request: pytest.FixtureRequest, tmp_path: Path) -> FixtureProject:
    return routable(tmp_path / "p", request.param)


async def test_scn_sc_rte_040(tools: Tools, board: FixtureProject, tmp_path: Path) -> None:
    out = tmp_path / "out.dsn"
    result = await tools.ok("export_specctra_dsn", board=str(board.board), output=str(out))
    assert result["component_count"] == 3
    assert result["pad_count"] == 7
    assert result["net_count"] == result["routed_net_count"] == 3
    assert result["copper_layers"] == ["F.Cu", "B.Cu"]
    assert result["plane_layers"] == []
    assert result["copper_edge_clearance"]["value"] == 0.5
    assert result["manifest_output"] == str(tmp_path / "out.dsn.okm.json")
    dsn, manifest = out.read_bytes(), (tmp_path / "out.dsn.okm.json").read_bytes()

    again = await tools.fail("export_specctra_dsn", board=str(board.board), output=str(out))
    assert again["kind"] == "conflict"
    assert out.read_bytes() == dsn
    assert (tmp_path / "out.dsn.okm.json").read_bytes() == manifest

    for name in ("a", "b"):
        folder = tmp_path / name
        folder.mkdir()
        await tools.ok(
            "export_specctra_dsn", board=str(board.board), output=str(folder / "out.dsn")
        )
    assert (tmp_path / "a/out.dsn").read_bytes() == (tmp_path / "b/out.dsn").read_bytes() == dsn
    first = json.loads((tmp_path / "a/out.dsn.okm.json").read_bytes())
    second = json.loads((tmp_path / "b/out.dsn.okm.json").read_bytes())
    assert first == second


async def test_the_dsn_and_its_manifest(
    tools: Tools, board: FixtureProject, tmp_path: Path
) -> None:
    out = tmp_path / "route.dsn"
    await tools.ok(
        "export_specctra_dsn",
        board=str(board.board),
        output=str(out),
        manifest_output=str(tmp_path / "route.json"),
    )
    root = parse_specctra(out.read_text())
    assert root.head == "pcb"
    resolution = root.find("resolution")
    assert resolution is not None
    assert resolution.words() == ["um", "10"]
    structure = root.find("structure")
    assert structure is not None
    boundary = structure.find("boundary")
    assert boundary is not None
    path = boundary.find("path")
    assert path is not None
    # The router keeps its own clearance (0.2 mm) from the boundary, so the outline (105..127)
    # moves in by the rest of the edge clearance: 0.5 - 0.2 mm.
    assert path.words()[2:4] == ["105300", "-95300"]
    network = root.find("network")
    assert network is not None
    pins = {n.words()[0]: n.find("pins").words() for n in network.find_all("net")}  # pyright: ignore[reportOptionalMemberAccess]
    assert pins == {
        "/GND": ["J1-3", "R2-2"],
        "/OUT": ["J1-2", "R1-2", "R2-1"],
        "/VIN": ["J1-1", "R1-1"],
    }

    manifest = json.loads((tmp_path / "route.json").read_text())
    assert manifest["schema_version"] == 1
    assert manifest["coordinate_unit"] == "um"
    assert manifest["dsn_file"] == "route.dsn"
    assert manifest["board"] == str(board.board)
    r2 = next(c for c in manifest["components"] if c["reference"] == "R2")
    assert r2["rotation"] == 180.0
    assert r2["dsn_place"] == {
        "x": "120000",
        "y": "-105080",
        "side": "front",
        "rotation": "0",
    }
    assert [p["pad"] for p in r2["pins"]] == ["1", "2"]
    assert all(p["uuid"] for c in manifest["components"] for p in c["pins"])
    vias = [p for p in manifest["padstacks"] if p["purpose"] == "via"]
    assert [(v["name"], v["diameter"], v["drill"]) for v in vias] == [("via_600x300", 0.6, 0.3)]


async def test_net_filters(tools: Tools, board: FixtureProject, tmp_path: Path) -> None:
    result = await tools.ok(
        "export_specctra_dsn",
        board=str(board.board),
        output=str(tmp_path / "out.dsn"),
        exclude_nets=["/GND"],
    )
    assert result["nets_left_out"] == ["/GND"]
    assert result["routed_net_count"] == 2
    result = await tools.ok(
        "export_specctra_dsn",
        board=str(board.board),
        output=str(tmp_path / "only.dsn"),
        route_nets=["/V*"],
    )
    assert result["nets_left_out"] == ["/GND", "/OUT"]


async def test_bad_outputs(tools: Tools, board: FixtureProject, tmp_path: Path) -> None:
    error = await tools.fail(
        "export_specctra_dsn", board=str(board.board), output=str(tmp_path / "out.txt")
    )
    assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "export_specctra_dsn", board=str(board.board), output=str(tmp_path / "none" / "out.dsn")
    )
    assert error["kind"] in ("invalid_argument", "not_found")
    (tmp_path / "taken.json").write_text("{}")
    error = await tools.fail(
        "export_specctra_dsn",
        board=str(board.board),
        output=str(tmp_path / "out.dsn"),
        manifest_output=str(tmp_path / "taken.json"),
    )
    assert error["kind"] == "conflict"
    assert not (tmp_path / "out.dsn").exists()


def _zone(doc: BoardDoc) -> None:
    zone(doc, "/GND", CORNERS, "gnd-pour")


def _unlocked(doc: BoardDoc) -> None:
    track(doc, "/VIN", (110, 100), (119, 100), width=0.2)


def _six(doc: BoardDoc) -> None:
    set_copper(doc, 6)


def _custom(doc: BoardDoc) -> None:
    pad = next(footprint(doc, "R1").find_all("pad"))
    pad.set(2, sym("custom"))


def _near_edge(doc: BoardDoc) -> None:
    at = footprint(doc, "R1").find("at")
    assert at is not None
    at.set(0, 125.3)  # pad 2 ends at 126.8, 0.2 mm from the edge at 127


def _no_edge(project: FixtureProject) -> None:
    edit_project(
        project,
        lambda d: d["board"]["design_settings"]["rules"].pop("min_copper_edge_clearance", None),
    )


VARIANTS: dict[
    str, tuple[Callable[[BoardDoc], None] | None, Callable[[FixtureProject], Any] | None]
] = {
    "zone_present": (_zone, None),
    "unlocked_routing": (_unlocked, None),
    "custom_rules_present": (
        None,
        lambda p: p.board.with_suffix(".kicad_dru").write_text("(version 1)\n"),
    ),
    "layer_count": (_six, None),
    "pad_shape": (_custom, None),
    "missing_copper_edge_clearance": (None, _no_edge),
    "pad_too_close_to_edge": (_near_edge, None),
}


@pytest.mark.parametrize("reason", sorted(VARIANTS))
async def test_scn_sc_rte_042(
    tools: Tools, board: FixtureProject, tmp_path: Path, reason: str
) -> None:
    change, project_change = VARIANTS[reason]
    if change is not None:
        edit_board_file(board.board, change)
    if project_change is not None:
        project_change(board)
    out = tmp_path / "out.dsn"
    error = await tools.fail("export_specctra_dsn", board=str(board.board), output=str(out))
    assert error["kind"] == "plan_blocked"
    assert reason in error["reasons"], error
    assert not out.exists()
    assert not (tmp_path / "out.dsn.okm.json").exists()


async def test_policies_turn_refusals_into_warnings(
    tools: Tools, board: FixtureProject, tmp_path: Path
) -> None:
    edit_board_file(board.board, _zone)
    board.board.with_suffix(".kicad_dru").write_text("(version 1)\n")
    result = await tools.ok(
        "export_specctra_dsn",
        board=str(board.board),
        output=str(tmp_path / "out.dsn"),
        zone_policy="ignore",
        custom_rules_policy="ignore",
    )
    codes = {w["code"] for w in result["warnings"]}
    assert {"zones_ignored", "custom_rules_ignored"} <= codes


async def test_four_layers_with_a_plane_are_accepted(
    tools: Tools, board: FixtureProject, tmp_path: Path
) -> None:
    def planes(doc: BoardDoc) -> None:
        set_copper(doc, 4, power=["In1.Cu"])
        node = zone(doc, "/GND", CORNERS, "gnd-plane")
        layer = node.find("layer")
        assert layer is not None
        layer.set(0, "In1.Cu")

    edit_board_file(board.board, planes)
    out = tmp_path / "out.dsn"
    result = await tools.ok("export_specctra_dsn", board=str(board.board), output=str(out))
    assert result["copper_layers"] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert result["plane_layers"] == ["In1.Cu"]
    structure = parse_specctra(out.read_text()).find("structure")
    assert structure is not None
    kinds = {n.words()[0]: n.find("type").words()[0] for n in structure.find_all("layer")}  # pyright: ignore[reportOptionalMemberAccess]
    assert kinds == {"F.Cu": "signal", "In1.Cu": "power", "In2.Cu": "signal", "B.Cu": "signal"}
    assert any(p.head == "plane" for p in structure.lists())


async def test_locked_routing_is_fixed_wiring(
    tools: Tools, board: FixtureProject, tmp_path: Path
) -> None:
    def locked(doc: BoardDoc) -> None:
        node = track(doc, "/VIN", (110, 100), (119, 100), width=0.2)
        node.append(build("locked", sym("yes")))

    edit_board_file(board.board, locked)
    out = tmp_path / "out.dsn"
    result = await tools.ok("export_specctra_dsn", board=str(board.board), output=str(out))
    assert result["fixed_wiring"] == {"tracks": 1, "vias": 0}
    wiring = parse_specctra(out.read_text()).find("wiring")
    assert wiring is not None
    wire = wiring.find("wire")
    assert wire is not None
    assert wire.find("type").words() == ["protect"]  # pyright: ignore[reportOptionalMemberAccess]
    manifest = json.loads((tmp_path / "out.dsn.okm.json").read_text())
    assert len(manifest["profile"]["locked_tracks"]) == 1
