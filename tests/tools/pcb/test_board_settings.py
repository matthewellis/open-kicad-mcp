# SPDX-License-Identifier: Apache-2.0
"""get_board_setup and set_board_setup on closed boards."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .test_board_tools import _fresh_latch, empty, empty_board, tools

__all__ = ["_fresh_latch", "empty", "tools"]


def flat(node: Node) -> list[str]:
    return [a for n in node.walk() for a in ("(", n.head, *(x.raw for x in n.atoms()))]


async def setup_of(tools: Tools, board: str, section: str) -> dict[str, Any]:
    body = await tools.ok("get_board_setup", board=board, sections=[section])
    return body["sections"][section]


async def test_scn_inv_pcb_001_round_trip(tools: Tools, empty: Path) -> None:
    board = str(empty)
    before, text = await tools.ok("get_board_setup", board=board), empty.read_text()
    assert len(before["sections"]) == 11 - len(before["unavailable"])
    new = {"solder_mask_expansion": 0.05, "solder_mask_min_web": 0.1}
    body = await tools.ok("set_board_setup", board=board, section="mask_paste", values=new)
    after = await tools.ok("get_board_setup", board=board)
    assert after["sections"] == before["sections"] | {
        "mask_paste": before["sections"]["mask_paste"] | new
    }
    assert body["values"] == after["sections"]["mask_paste"]
    assert (body["stored_in"], body["source"], body["changed"]) == ("board_setup", "file", True)
    old, now = (parse(t.encode()).root for t in (text, empty.read_text()))
    assert [flat(n) for n in old.nodes() if n.head != "setup"] == [
        flat(n) for n in now.nodes() if n.head != "setup"
    ]
    again = await tools.ok("set_board_setup", board=board, section="mask_paste", values=new)
    assert again["changed"] is False


async def test_scn_inv_pcb_002_hatch_offsets_need_kicad_10(tools: Tools, tmp_path: Path) -> None:
    values = {"F.Cu": {"x": 0.2, "y": 0}}
    nine, ten = empty_board(tmp_path, 9), empty_board(tmp_path, 10)
    before = nine.read_bytes()
    arguments = {"section": "zone_hatch_offsets", "values": values}
    error = await tools.fail("set_board_setup", board=str(nine), **arguments)
    assert (error["kind"], error["capability"]) == (
        "unsupported_capability",
        "fmt_zone_hatch_offsets",
    )
    assert error["required_version"] == "10.0"
    assert nine.read_bytes() == before
    read = await tools.ok("get_board_setup", board=str(nine), sections=["zone_hatch_offsets"])
    assert read["unavailable"] == [{"section": "zone_hatch_offsets", "required_version": "10.0"}]
    body = await tools.ok("set_board_setup", board=str(ten), **arguments)
    assert body["values"] == values
    assert "dropped_by_kicad" in [w["code"] for w in body["warnings"]]


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_003_board_sections(tools: Tools, tmp_path: Path, major: int) -> None:
    board = str(empty_board(tmp_path, major, layers=4))
    for section, values in (
        ("finish", {"copper_finish": "ENIG", "castellated_pads": True}),
        ("finish", {"edge_connector": "bevelled", "dielectric_constraints": True}),
        ("finish", {"edge_connector": "none", "castellated_pads": False}),
        ("title_block", {"title": "T", "revision": "B", "comments": ["", "two"]}),
        ("title_block", {"title": ""}),
        ("page", {"paper": "A3", "portrait": True}),
        ("page", {"paper": "User", "portrait": False, "width": 100, "height": 80.5}),
        ("via_tenting", {"front": False}),
        ("via_tenting", {"back": False}),
        ("plot_settings", {"subtract_mask_from_silk": True, "layers": ["F.Cu", "Edge.Cuts"]}),
        ("plot_settings", {"use_gerber_x2": False, "dxf_units": "mm", "gerber_precision": 5}),
        ("mask_paste", {"paste_ratio": -0.1, "allow_mask_bridges_in_footprints": True}),
    ):
        before = await setup_of(tools, board, section)
        body = await tools.ok("set_board_setup", board=board, section=section, values=values)
        assert body["values"] == await setup_of(tools, board, section)
        again = await tools.ok("set_board_setup", board=board, section=section, values=values)
        assert again["changed"] is False, values
        assert values.items() <= body["values"].items()
        kept = before.keys() - values.keys() - {"impedance_controlled", "use_gerber_attributes"}
        assert all(before[k] == body["values"][k] for k in kept - {"width", "height"})
    assert (await setup_of(tools, board, "finish"))["impedance_controlled"] is True
    assert (await setup_of(tools, board, "title_block"))["comments"] == ["", "two"]


async def test_scn_inv_pcb_003_project_sections(tools: Tools, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "p")
    board, before = str(fixture.board), fixture.board.read_bytes()
    for section, values in (
        ("teardrop_defaults", {"round_shapes": {"enabled": True, "curve_points": 3}}),
        ("teardrop_defaults", {"track_to_track": {"prefer_zone_connection": False}}),
        ("text_defaults", {"silkscreen": {"line_width": 0.2, "italic": True}}),
        ("dimension_defaults", {"units": "mm", "precision": 2, "arrow_length": 1.5}),
        ("arc_approximation", {"max_error": 0.01, "stackup_height_in_lengths": False}),
        ("mask_paste", {"solder_mask_to_copper_clearance": 0.02}),
    ):
        read = await tools.ok("get_board_setup", board=board, sections=[section])
        body = await tools.ok(
            "set_board_setup",
            board=board,
            section=section,
            values=values,
            expected_revision=read["project_revision"],
        )
        assert body["stored_in"] == "project_file"
        assert body["changed"]
        now = await setup_of(tools, board, section)
        assert body["values"] == now
        for name, value in values.items():
            same = (
                value.items() <= now[name].items()
                if isinstance(value, dict)
                else now[name] == value
            )
            assert same
    assert fixture.board.read_bytes() == before
    drops = await setup_of(tools, board, "teardrop_defaults")
    assert drops["round_shapes"]["curve_points"] == 3
    assert drops["track_to_track"]["on_pads_in_zones"] is True
    stored = json.loads(fixture.project.read_text())["board"]["design_settings"]
    assert stored["defaults"]["dimensions"]["arrow_length"] == 1_500_000


@pytest.mark.parametrize(
    ("section", "values", "reason"),
    [
        ("mask_paste", {}, "no_value"),
        ("mask_paste", {"typo": 1}, "schema"),
        ("mask_paste", {"paste_ratio": 2}, "schema"),
        (
            "mask_paste",
            {"solder_mask_to_copper_clearance": 0.1, "solder_mask_min_web": 0.1},
            "two_files",
        ),
        ("page", {"paper": "User"}, "missing"),
        ("page", {"paper": "A9"}, "unknown_paper"),
        ("page", {"paper": "A4", "width": 3}, "not_applicable"),
        (
            "finish",
            {"impedance_controlled": True, "dielectric_constraints": False},
            "contradiction",
        ),
        ("plot_settings", {"layers": ["In4.Cu"]}, "layer_not_enabled"),
    ],
)
async def test_refused_values(
    tools: Tools, tmp_path: Path, section: str, values: dict[str, Any], reason: str
) -> None:
    board = empty_board(tmp_path, 10, layers=4)
    before = board.read_bytes()
    error = await tools.fail("set_board_setup", board=str(board), section=section, values=values)
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    assert board.read_bytes() == before


async def test_missing_places_and_conflicts(tools: Tools, tmp_path: Path) -> None:
    board = empty_board(tmp_path, 10)
    error = await tools.fail(
        "set_board_setup", board=str(board), section="finish", values={"copper_finish": "ENIG"}
    )
    assert error["kind"] == "not_found"
    arcs = {"section": "arc_approximation", "values": {"max_error": 0.01}}
    error = await tools.fail("set_board_setup", board=str(board), **arcs)
    assert (error["kind"], error["what"]) == ("not_found", "project_file")
    fixture = write_divider_project(tmp_path / "p")
    before = fixture.project.read_bytes()
    error = await tools.fail(
        "set_board_setup", board=str(fixture.board), expected_revision="r1:0", **arcs
    )
    assert error["kind"] == "conflict"
    fixture.project.with_name(f"~{fixture.project.name}.lck").write_text("{}")
    error = await tools.fail("set_board_setup", board=str(fixture.board), **arcs)
    assert error["reason"] == "file_open_in_kicad"
    assert fixture.project.read_bytes() == before
