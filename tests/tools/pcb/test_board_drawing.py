# SPDX-License-Identifier: Apache-2.0
"""add_board_graphic, add_board_dimension and add_board_barcode on closed boards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Tools

from .inventory_board import write_inventory_board
from .test_board_tools import _fresh_latch, tools

__all__ = ["_fresh_latch", "tools"]


def at(x: float, y: float) -> dict[str, float]:
    return {"x": x, "y": y}


SHAPES: list[dict[str, Any]] = [
    {"kind": "line", "start": at(2, 2), "end": at(5, 2), "stroke_style": "dash"},
    {"kind": "arc", "start": at(2, 5), "mid": at(3, 4), "end": at(4, 5)},
    {"kind": "circle", "center": at(8, 5), "radius": 1.5},
    {"kind": "polygon", "points": [at(2, 8), at(4, 8), at(3, 9)], "fill": "solid", "width": 0},
    {"kind": "bezier", "points": [at(2, 30), at(3, 28), at(4, 32), at(5, 30)]},
    {"kind": "rectangle", "start": at(20, 30), "end": at(25, 33)},
]
NEW_SHAPES: list[tuple[str, dict[str, Any]]] = [
    (
        "fmt_rounded_rect",
        {"kind": "rectangle", "start": at(30, 30), "end": at(35, 33), "corner_radius": 1},
    ),
    (
        "fmt_hatched_shape",
        {"kind": "rectangle", "start": at(40, 30), "end": at(45, 33), "fill": "hatch"},
    ),
    ("fmt_point", {"kind": "point", "position": at(22, 22), "size": 2}),
]


async def test_scn_inv_pcb_007_graphic_kinds(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    for shape in [*SHAPES, *(s for _, s in NEW_SHAPES)]:
        body = await tools.ok("add_board_graphic", board=str(path), layer="User.1", **shape)
        for name in shape.keys() & body["geometry"].keys():
            assert body["geometry"][name] == shape[name], name
        assert (body["layer"], body["locked"], body["net"]) == ("User.1", False, None)
        if shape["kind"] != "point":
            assert body["width"] == shape.get("width", 0.1)
        if "fill" in shape:
            assert body["fill"] == shape["fill"]
    listed = await tools.ok("list_board_graphics", board=str(path), layer="User.1")
    assert listed["count"] == len(SHAPES) + 2  # points are not graphics
    text = path.read_text()
    assert "(radius 1)" in text
    assert "(fill hatch)" in text
    assert "(point" in text


async def test_scn_inv_pcb_008_kicad_10_graphics_on_9(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 9)
    before = path.read_bytes()
    for capability, shape in NEW_SHAPES:
        error = await tools.fail("add_board_graphic", board=str(path), layer="User.1", **shape)
        assert (error["kind"], error["capability"]) == ("unsupported_capability", capability)
        assert error["required_version"] == "10.0"
        assert path.read_bytes() == before
    plain = {"start": at(40, 30), "end": at(45, 33), "fill": "solid"}
    await tools.ok("add_board_graphic", board=str(path), layer="User.1", kind="rectangle", **plain)
    assert "(version 20241229)" in path.read_text()


@pytest.mark.parametrize(
    ("shape", "reason"),
    [
        ({"kind": "arc", "start": at(1, 1), "mid": at(2, 1), "end": at(3, 1)}, "not_an_arc"),
        ({"kind": "line", "start": at(1, 1)}, "missing_geometry"),
        ({"kind": "line", "start": at(1, 1), "end": at(1, 1)}, "zero_size"),
        ({"kind": "line", "start": at(1, 1), "end": at(2, 1), "width": 0}, "invisible"),
        (
            {"kind": "line", "start": at(1, 1), "end": at(2, 1), "radius": 1},
            "property_not_applicable",
        ),
        (
            {"kind": "line", "start": at(1, 1), "end": at(2, 1), "fill": "solid"},
            "property_not_applicable",
        ),
        ({"kind": "line", "start": at(1, 1), "end": at(2, 1), "net": "GND"}, "not_copper"),
        (
            {"kind": "line", "start": at(1, 1), "end": at(2, 1), "solder_mask_margin": 0.1},
            "not_outer_copper",
        ),
        (
            {"kind": "line", "start": at(1, 1), "end": at(2, 1), "layer": "Edge.Cuts"},
            "layer_not_allowed",
        ),
        (
            {"kind": "rectangle", "start": at(1, 1), "end": at(3, 3), "corner_radius": 2},
            "corner_radius",
        ),
        ({"kind": "polygon", "points": [at(1, 1), at(2, 1)]}, "too_few_points"),
        ({"kind": "polygon", "points": [at(1, 1), at(2, 1), at(3, 1)]}, "zero_area"),
        ({"kind": "bezier", "points": [at(1, 1), at(2, 1), at(3, 1)]}, "wrong_point_count"),
        ({"kind": "point", "position": at(1, 1), "locked": True}, "property_not_applicable"),
    ],
)
async def test_refused_graphics(
    tools: Tools, tmp_path: Path, shape: dict[str, Any], reason: str
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("add_board_graphic", board=str(path), **{"layer": "User.1", **shape})
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "shape",
    [
        {"kind": "line", "start": at(1, 1), "end": at(2, 1), "fill": "none"},
        {"kind": "arc", "start": at(1, 1), "mid": at(2, 2), "end": at(3, 1), "corner_radius": 0},
        {"kind": "point", "position": at(1, 1), "locked": False},
    ],
)
async def test_arguments_at_their_default_pass(
    tools: Tools, tmp_path: Path, shape: dict[str, Any]
) -> None:
    path = write_inventory_board(tmp_path)
    await tools.ok("add_board_graphic", board=str(path), **{"layer": "User.1", **shape})


@pytest.mark.parametrize("major", [9, 10])
async def test_copper_graphics(tools: Tools, tmp_path: Path, major: int) -> None:
    path = write_inventory_board(tmp_path, major)
    line = {"kind": "line", "layer": "F.Cu", "start": at(10.8, 10), "end": at(10.8, 12)}
    body = await tools.ok(
        "add_board_graphic",
        board=str(path),
        net="GND",
        solder_mask_margin=0.05,
        locked=True,
        **line,
    )
    assert (body["net"], body["width"], body["locked"]) == ("GND", 0.2, True)
    before = path.read_bytes()
    assert b'(layers "F.Cu" "F.Mask")' in before
    error = await tools.fail("add_board_graphic", board=str(path), net="SIG", **line)
    assert error["reason"] == "other_net_contact"
    assert path.read_bytes() == before
    edge = {"kind": "circle", "layer": "Edge.Cuts", "center": at(30, 30), "radius": 2}
    body = await tools.ok("add_board_graphic", board=str(path), allow_edge_cuts=True, **edge)
    assert body["width"] == 0.05


# Dimensions ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_inv_pcb_014_dimensions(tools: Tools, tmp_path: Path, major: int) -> None:
    board = str(write_inventory_board(tmp_path, major))
    width = await tools.ok(
        "add_board_dimension",
        board=board,
        kind="aligned",
        start=at(0, 0),
        end=at(50, 0),
        height=-5,
        format={"units": "mm", "precision": 2, "suffix": " mm"},
    )
    assert (width["measured_value"], width["display_text"]) == (50, "50.00 mm")
    assert width["text_at"] == at(25, -6.15)
    assert width["layer"] == "Dwgs.User"
    radius = await tools.ok(
        "add_board_dimension", board=board, kind="radial", start=at(30, 30), end=at(32, 30)
    )
    assert (radius["measured_value"], radius["display_text"]) == (2, "2")
    tall = await tools.ok(
        "add_board_dimension",
        board=board,
        kind="orthogonal",
        orientation="vertical",
        start=at(0, 0),
        end=at(50, 40),
        format={"units": "inches", "units_format": "wrap_suffix", "precision": 3, "prefix": "H"},
    )
    assert (tall["measured_value"], tall["display_text"]) == (40, "H1.575 (in)")
    note = await tools.ok(
        "add_board_dimension",
        board=board,
        kind="leader",
        start=at(5, 5),
        end=at(12, 2),
        format={"override_text": "Note"},
        leader_frame="rect",
    )
    assert (note["measured_value"], note["display_text"]) == (None, "Note")
    mark = await tools.ok(
        "add_board_dimension", board=board, kind="center", start=at(30, 30), end=at(33, 30)
    )
    assert (mark["display_text"], mark["text_at"]) == ("", None)
    manual = await tools.ok(
        "add_board_dimension",
        board=board,
        kind="aligned",
        start=at(0, 0),
        end=at(3, 4),
        text_position="manual",
        text_at=at(9, 9),
    )
    assert (manual["measured_value"], manual["text_at"]) == (5, at(9, 9))
    listed = await tools.ok("list_board_graphics", board=board, types=["dimension"])
    assert listed["count"] == 6


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ({"kind": "aligned", "start": at(1, 1), "end": at(1, 1)}, "coincident_points"),
        ({"kind": "orthogonal", "start": at(1, 1), "end": at(1, 5)}, "zero_size"),
        ({"kind": "leader", "start": at(1, 1), "end": at(1, 5)}, "missing_text"),
        ({"kind": "radial", "start": at(1, 1), "end": at(1, 5), "height": 2}, None),
        ({"kind": "center", "start": at(1, 1), "end": at(1, 5), "text_size": 2}, None),
        (
            {"kind": "aligned", "start": at(1, 1), "end": at(1, 5), "text_position": "manual"},
            "missing_text_at",
        ),
        (
            {"kind": "aligned", "start": at(1, 1), "end": at(1, 5), "layer": "In9.Cu"},
            "layer_not_enabled",
        ),
    ],
)
async def test_refused_dimensions(
    tools: Tools, tmp_path: Path, arguments: dict[str, Any], reason: str | None
) -> None:
    path = write_inventory_board(tmp_path)
    before = path.read_bytes()
    error = await tools.fail("add_board_dimension", board=str(path), **arguments)
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == (reason or "property_not_applicable")
    assert path.read_bytes() == before


# Barcodes -----------------------------------------------------------------------------------------


async def test_scn_inv_pcb_015_barcodes(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    place = {"board": str(path), "x": 25, "y": 30}
    body = await tools.ok(
        "add_board_barcode",
        kind="qr",
        text="${TITLE}-REV",
        width=8,
        height=3,
        knockout=True,
        **place,
    )
    assert (body["kind"], body["text"], body["width"], body["height"]) == (
        "qr",
        "${TITLE}-REV",
        8,
        8,
    )
    assert (body["layer"], body["knockout"], body["error_correction"]) == ("F.SilkS", True, "M")
    code = await tools.ok(
        "add_board_barcode",
        kind="code39",
        text="AB-12",
        show_text=True,
        rotation=-90,
        locked=True,
        **place,
    )
    assert (code["show_text"], code["rotation"], code["locked"]) == (True, 270, True)
    assert code["error_correction"] is None
    before = path.read_bytes()
    for arguments in (
        {"kind": "code39", "text": "abc"},
        {"kind": "code128", "text": "é"},
        {"kind": "micro_qr", "text": "x" * 14},
        {"kind": "micro_qr", "text": "1", "error_correction": "H"},
        {"kind": "qr", "text": "x" * 2332},
        {"kind": "datamatrix", "text": "x" * 1556},
    ):
        error = await tools.fail("add_board_barcode", **arguments, **place)
        assert (error["kind"], error["reason"]) == ("invalid_argument", "text_not_encodable")
    error = await tools.fail("add_board_barcode", kind="qr", text="A", show_text=True, **place)
    assert error["reason"] == "property_not_applicable"
    assert path.read_bytes() == before


async def test_scn_inv_pcb_016_barcode_refused_on_9(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path, 9)
    before = path.read_bytes()
    error = await tools.fail("add_board_barcode", board=str(path), kind="qr", text="A", x=5, y=5)
    assert (error["kind"], error["capability"]) == ("unsupported_capability", "fmt_barcode")
    assert error["required_version"] == "10.0"
    assert "generate_footprint" in error["hint"]
    assert "qr_code" in error["hint"]
    assert path.read_bytes() == before


async def test_default_stroke_is_reported_and_kept(tools: Tools, tmp_path: Path) -> None:
    path = write_inventory_board(tmp_path)
    listed = await tools.ok("list_board_graphics", board=str(path))
    edges = [g for g in listed["graphics"] if g["layer"] == "Edge.Cuts"]
    assert {g["stroke_style"] for g in edges} == {"default"}
    await tools.ok("update_board_graphic", board=str(path), uuid=edges[0]["uuid"], width=0.1)
    assert path.read_text().count("(type default)") >= 4
    again = await tools.ok("list_board_graphics", board=str(path))
    assert {g["stroke_style"] for g in again["graphics"] if g["layer"] == "Edge.Cuts"} == {
        "default"
    }
