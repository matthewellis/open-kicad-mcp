# SPDX-License-Identifier: Apache-2.0
"""The board tools on closed boards."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import ipc
from open_kicad_mcp.kicad.board import access
from open_kicad_mcp.kicad.documents import blank_board
from open_kicad_mcp.kicad.libraries import Libraries
from open_kicad_mcp.kicad.sexpr import Node, build, parse, sym
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools


@pytest.fixture(autouse=True)
def _fresh_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access, "SEEN_LIVE", ipc.SeenLiveLatch())


@pytest.fixture
def tools(tmp_path: Path) -> Tools:
    return Tools(tmp_path)


def stackup(*dielectrics: list[Node]) -> Node:
    """A four-layer stackup; the first dielectric has two plies, the first of them locked."""

    def row(name: str, kind: str, *values: Node) -> Node:
        return build("layer", name, build("type", kind), *values)

    def ply(thickness: float, *flags: Any) -> list[Node]:
        return [
            build("thickness", thickness, *flags),
            build("material", "FR4"),
            build("epsilon_r", 4.5),
            build("loss_tangent", 0.02),
        ]

    copper = build("thickness", 0.035)
    double = row("dielectric 1", "prepreg", *ply(0.1, sym("locked")))
    double.insert(len(double.children), sym("addsublayer"))
    for node in ply(0.2):
        double.append(node)
    return build(
        "stackup",
        row("F.SilkS", "Top Silk Screen"),
        row("F.Mask", "Top Solder Mask", build("thickness", 0.01)),
        row("F.Cu", "copper", copper.copy()),
        double,
        row("In1.Cu", "copper", copper.copy()),
        row("dielectric 2", "core", *ply(0.9)),
        row("In2.Cu", "copper", copper.copy()),
        row("dielectric 3", "prepreg", *ply(0.1)),
        row("B.Cu", "copper", copper.copy()),
        row("B.Mask", "Bottom Solder Mask", build("thickness", 0.01)),
        build("copper_finish", "None"),
        build("dielectric_constraints", False),
    )


def empty_board(folder: Path, major: int = 10, layers: int = 2) -> Path:
    document = blank_board(major=major, copper_layers=layers)
    if layers == 4:
        setup = document.root.find("setup")
        assert setup is not None
        setup.insert(1, stackup())
    path = folder / f"board{major}_{layers}.kicad_pcb"
    path.write_bytes(document.to_bytes())
    return path


@pytest.fixture(params=[9, 10])
def empty(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return empty_board(tmp_path, request.param)


@pytest.fixture
async def rect(tools: Tools, empty: Path) -> Path:
    """A board with a 50 x 40 outline."""
    await tools.ok("set_board_outline", board=str(empty), width=50, height=40)
    return empty


def lines(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in body["graphics"] if g["type"] == "line"]


# --- Text ---------------------------------------------------------------------------------------


async def test_scn_pcb_001_cold_start_file_edit(tools: Tools, rect: Path) -> None:
    body = await tools.ok("add_board_text", board=str(rect), text="REV A", x=5, y=5)
    assert body["source"] == "file"
    assert body["fallback_reason"]["kind"] == "transport_unreachable"
    assert [w["code"] for w in body["warnings"]] == ["file_edit_not_in_editor"]
    assert (body["layer"], body["x"], body["y"], body["thickness"]) == ("F.SilkS", 5, 5, 0.15)
    assert (body["undo"], body["saved"]) == (None, None)
    found = await tools.ok("list_board_graphics", board=str(rect), types=["text"])
    assert [g["text"] for g in found["graphics"]] == ["REV A"]


async def test_scn_pcb_002_lock_file_refuses(tools: Tools, rect: Path) -> None:
    rect.with_name(f"~{rect.name}.lck").write_text("{}")
    before = rect.read_bytes()
    error = await tools.fail("add_board_text", board=str(rect), text="REV A", x=5, y=5)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")
    assert rect.read_bytes() == before


async def test_scn_pcb_009_revision_conflict(tools: Tools, rect: Path) -> None:
    revision = (await tools.ok("get_board_info", board=str(rect)))["revision"]
    await tools.ok("add_board_text", board=str(rect), text="other", x=1, y=1)
    before = rect.read_bytes()
    error = await tools.fail(
        "set_board_origin", board=str(rect), x=1, y=1, expected_revision=revision
    )
    assert error["kind"] == "conflict"
    assert rect.read_bytes() == before


@pytest.mark.parametrize(
    ("layer", "reason"),
    [
        ("In5.Cu", "layer_not_enabled"),
        ("MyLayer", "unknown_layer"),
        ("Edge.Cuts", "layer_not_allowed"),
    ],
)
async def test_scn_pcb_010_layer_validation(
    tools: Tools, rect: Path, layer: str, reason: str
) -> None:
    before = rect.read_bytes()
    error = await tools.fail("add_board_text", board=str(rect), text="A", x=1, y=1, layer=layer)
    assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    assert rect.read_bytes() == before


async def test_scn_pcb_026_text_styles(tools: Tools, rect: Path) -> None:
    front = await tools.ok(
        "add_board_text", board=str(rect), text="A", x=1, y=1, size=1.5, bold=True
    )
    assert (front["bold"], front["size"], front["mirrored"]) == (True, 1.5, False)
    back = await tools.ok(
        "add_board_text", board=str(rect), text="A", x=1, y=1, layer="B.SilkS", rotation=-90
    )
    assert (back["mirrored"], back["rotation"]) == (True, 270)
    plain = await tools.ok(
        "add_board_text", board=str(rect), text="A", x=1, y=1, layer="B.SilkS", mirror="false"
    )
    assert plain["mirrored"] is False


async def test_scn_inv_pcb_034_textbox_and_knockout(tools: Tools, rect: Path) -> None:
    box = await tools.ok(
        "add_board_text",
        board=str(rect),
        text="Note",
        kind="textbox",
        start={"x": 25, "y": 10},
        end={"x": 5, "y": 2},
        border={"width": 0.2, "style": "dash"},
        font="Arial",
    )
    assert (box["start"], box["end"]) == ({"x": 5, "y": 2}, {"x": 25, "y": 10})
    assert box["border"] == {"enabled": True, "width": 0.2, "style": "dash"}
    assert (box["x"], box["margins"]["left"], box["font"]) == (None, 1.0025, "Arial")
    cut = await tools.ok("add_board_text", board=str(rect), text="N", x=9, y=9, knockout=True)
    assert cut["knockout"] is True
    for wrong, reason in (
        ({"layer": "F.Fab", "knockout": True, "x": 1, "y": 1}, "layer_not_allowed"),
        ({"kind": "textbox", "start": {"x": 1, "y": 1}}, "missing_position"),
        ({"kind": "textbox", "x": 1, "y": 1}, "property_not_applicable"),
        ({"x": 1}, "missing_position"),
    ):
        error = await tools.fail("add_board_text", board=str(rect), text="N", **wrong)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


async def test_knockout_textbox_needs_kicad_10(tools: Tools, tmp_path: Path) -> None:
    arguments: dict[str, Any] = {
        "text": "N",
        "kind": "textbox",
        "start": {"x": 0, "y": 0},
        "end": {"x": 5, "y": 5},
        "knockout": True,
    }
    nine, ten = empty_board(tmp_path, 9), empty_board(tmp_path, 10)
    error = await tools.fail("add_board_text", board=str(nine), **arguments)
    assert error["kind"] == "unsupported_capability"
    assert (await tools.ok("add_board_text", board=str(ten), **arguments))["knockout"] is True


async def test_scn_pcb_027_svg_import(tools: Tools, rect: Path) -> None:
    svg = rect.with_name("logo.svg")
    svg.write_text(
        '<svg><circle cx="5" cy="5" r="5"/><rect x="10" width="10" height="10"/>'
        '<path d="M0 0L1 1" fill="none" stroke="red"/></svg>'
    )
    arguments: dict[str, Any] = {"board": str(rect), "svg": str(svg), "width": 10}
    body = await tools.ok("import_svg_logo", x=3, y=4, **arguments)
    assert (body["polygon_count"], body["strokes_not_drawn"], body["layer"]) == (2, 1, "F.SilkS")
    assert body["size"] == {"width": 10, "height": 5}
    drawn = await tools.ok("list_board_graphics", board=str(rect), uuids=body["uuids"])
    assert {g["fill"] for g in drawn["graphics"]} == {True}
    assert max(len(g["points"]) for g in drawn["graphics"]) > 16
    for wrong, reason in (
        ({"layer": "Edge.Cuts"}, "layer_not_allowed"),
        ({"filled": False}, "missing_stroke_width"),
        ({"svg": str(rect)}, "svg_parse_error"),
    ):
        error = await tools.fail("import_svg_logo", **{**arguments, **wrong})
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)
    error = await tools.fail("import_svg_logo", **{**arguments, "svg": str(svg) + "x"})
    assert error["kind"] == "not_found"


# --- Outline ------------------------------------------------------------------------------------


async def test_scn_pcb_011_outline_replace(tools: Tools, rect: Path) -> None:
    body = await tools.ok("set_board_outline", board=str(rect), width=80, height=60)
    assert (len(body["removed"]), [c["kind"] for c in body["created"]]) == (4, ["line"] * 4)
    edges = await tools.ok("list_board_graphics", board=str(rect), layer="Edge.Cuts")
    assert edges["count"] == len(lines(edges)) == 4
    ends = {(p["x"], p["y"]) for g in edges["graphics"] for p in (g["start"], g["end"])}
    assert ends == {(0, 0), (80, 0), (80, 60), (0, 60)}
    assert {g["width"] for g in edges["graphics"]} == {0.05}


async def test_scn_pcb_011_outline_on_an_empty_board(tools: Tools, empty: Path) -> None:
    await tools.ok("set_board_outline", board=str(empty), width=50, height=30)
    outline = (await tools.ok("get_board_extents", board=str(empty)))["outline"]
    assert (outline["width"], outline["height"]) == (50, 30)
    assert outline["center"] == {"x": 25, "y": 15}


async def test_scn_pcb_012_outline_refusals(tools: Tools, rect: Path) -> None:
    await tools.ok(
        "add_board_outline", board=str(rect), shape="rectangle", x=5, y=5, width=5, height=5
    )
    before = rect.read_bytes()
    error = await tools.fail("set_board_outline", board=str(rect), width=10, height=10)
    assert (error["kind"], error["reason"]) == ("plan_blocked", "edge_cuts_not_single_outline")
    assert rect.read_bytes() == before
    body = await tools.ok(
        "set_board_outline",
        board=str(rect),
        shape="rounded_rectangle",
        width=10,
        height=10,
        corner_radius=2,
        clear_all_edge_cuts=True,
    )
    assert (len(body["removed"]), len(body["created"])) == (8, 8)
    # A rounded outline is one closed loop, so it is replaced without a refusal.
    body = await tools.ok("set_board_outline", board=str(rect), shape="circle", radius=5)
    assert (len(body["removed"]), [c["kind"] for c in body["created"]]) == (8, ["circle"])
    assert body["bbox"]["x_min"] == -5


async def test_scn_pcb_012_locked_outline(tools: Tools, rect: Path) -> None:
    document = parse(rect.read_bytes())
    next(document.root.find_all("gr_line")).set_child("locked", True)
    rect.write_bytes(document.to_bytes())
    before = rect.read_bytes()
    error = await tools.fail("set_board_outline", board=str(rect), width=10, height=10)
    assert (error["kind"], error["reasons"][0]["code"]) == ("plan_blocked", "locked_item")
    assert rect.read_bytes() == before


async def test_scn_pcb_013_rounded_rectangle(tools: Tools, empty: Path) -> None:
    shape = {"shape": "rounded_rectangle", "width": 30, "height": 20}
    body = await tools.ok("add_board_outline", board=str(empty), corner_radius=3, **shape)
    assert (body["line_count"], body["arc_count"]) == (4, 4)
    arcs = await tools.ok("list_board_graphics", board=str(empty), types=["arc"])
    centres = [(27, 3), (27, 17), (3, 17), (3, 3)]
    for arc, centre in zip(arcs["graphics"], centres, strict=True):
        for point in (arc["start"], arc["mid"], arc["end"]):
            assert math.dist((point["x"], point["y"]), centre) == pytest.approx(3, abs=2e-6)
    info = await tools.ok("get_board_info", board=str(empty))
    assert info["outline_shape"] == "unproven"
    error = await tools.fail("add_board_outline", board=str(empty), corner_radius=11, **shape)
    assert (error["field"], error["reason"]) == ("corner_radius", "corner_radius")


async def test_scn_pcb_014_append_and_other_shapes(tools: Tools, empty: Path) -> None:
    board = str(empty)
    for _ in range(2):
        await tools.ok("add_board_outline", board=board, shape="rectangle", width=5, height=5)
    assert (await tools.ok("list_board_graphics", board=board, layer="Edge.Cuts"))["count"] == 8
    await tools.ok("delete_board_graphics", board=board, layer="Edge.Cuts")
    await tools.ok("add_board_outline", board=board, shape="circle", radius=5)
    outline = (await tools.ok("get_board_extents", board=board))["outline"]
    assert (outline["x_min"], outline["y_max"]) == (-5, 5)
    corners = [{"x": x, "y": y} for x, y in ((0, 0), (9, 0), (9, 5), (5, 9), (0, 5))]
    body = await tools.ok("add_board_outline", board=board, shape="polygon", points=corners)
    assert [c["kind"] for c in body["created"]] == ["poly"]
    for wrong in (
        {"shape": "polygon", "points": corners[:2]},
        {"shape": "polygon"},
        {"shape": "circle", "radius": 5, "width": 3},
        {"shape": "rectangle", "width": 3},
        {"shape": "rectangle", "width": 3, "height": 0},
    ):
        error = await tools.fail("add_board_outline", board=board, **wrong)
        assert error["kind"] == "invalid_argument"


# --- Graphics -----------------------------------------------------------------------------------


async def test_scn_pcb_015_delete_board_graphics(tools: Tools, rect: Path) -> None:
    board, before = str(rect), rect.read_bytes()
    error = await tools.fail("delete_board_graphics", board=board)
    assert (error["kind"], error["field"]) == ("invalid_argument", "filter")
    error = await tools.fail("delete_board_graphics", board=board, types=["spline"])
    assert error["kind"] == "invalid_argument"
    assert "curve" in str(error)
    dry = await tools.ok("delete_board_graphics", board=board, layer="Edge.Cuts", dry_run=True)
    assert (dry["matched"], dry["deleted"], dry["changed"]) == (4, 0, None)
    assert rect.read_bytes() == before
    uuids = [g["uuid"] for g in dry["graphics"]]
    done = await tools.ok("delete_board_graphics", board=board, uuids=[*uuids, "nope"])
    assert (done["deleted"], done["missing_uuids"]) == (4, ["nope"])
    error = await tools.fail("delete_board_graphics", board=board, uuids=uuids)
    assert error["kind"] == "not_found"
    again = await tools.ok("delete_board_graphics", board=board, layer="Edge.Cuts")
    assert (again["matched"], again["changed"]) == (0, False)


async def test_scn_pcb_016_list_and_update(tools: Tools, rect: Path) -> None:
    board = str(rect)
    line = (await tools.ok("list_board_graphics", board=board))["graphics"][0]
    assert line["bbox"] == {"x_min": 0, "y_min": 0, "x_max": 50, "y_max": 0}
    body = await tools.ok(
        "update_board_graphic",
        board=board,
        uuid=line["uuid"],
        end={"x": 5, "y": 5},
        layer="F.SilkS",
    )
    assert body["graphic"]["end"] == {"x": 5, "y": 5}
    assert body["changed_fields"] == ["end", "layer"]
    before = rect.read_bytes()
    error = await tools.fail(
        "update_board_graphic", board=board, uuid=line["uuid"], text="x", end={"x": 1, "y": 1}
    )
    assert (error["reason"], error["properties"]) == ("property_not_applicable", ["text"])
    assert rect.read_bytes() == before
    error = await tools.fail("update_board_graphic", board=board, uuid="none", width=1)
    assert error["kind"] == "not_found"
    error = await tools.fail(
        "update_board_graphic", board=board, uuid=line["uuid"], end=line["start"]
    )
    assert error["reason"] == "zero_size"


async def test_update_text_and_circle(tools: Tools, rect: Path) -> None:
    board = str(rect)
    text = await tools.ok("add_board_text", board=board, text="A", x=1, y=1)
    body = await tools.ok(
        "update_board_graphic",
        board=board,
        uuid=text["uuid"],
        text='B "q"',
        position={"x": 3, "y": 4},
        rotation=-90,
        size=2,
    )
    graphic = body["graphic"]
    assert (graphic["text"], graphic["rotation"], graphic["size"]) == ('B "q"', 270, 2)
    made = await tools.ok("add_board_outline", board=board, shape="circle", x=9, y=9, radius=2)
    body = await tools.ok(
        "update_board_graphic", board=board, uuid=made["created"][0]["uuid"], radius=3
    )
    assert (body["graphic"]["center"], body["graphic"]["radius"]) == ({"x": 9, "y": 9}, 3)


async def test_text_glyph_width(tools: Tools, rect: Path) -> None:
    """Glyphs narrower than they are tall; KiCad writes the height first."""
    board = str(rect)
    text = await tools.ok(
        "add_board_text", board=board, text="Demo", x=5, y=5, size=2.032, glyph_width=1.524
    )
    assert (text["size"], text["glyph_width"]) == (2.032, 1.524)
    assert "(size 2.032 1.524)" in rect.read_text()
    square = await tools.ok("add_board_text", board=board, text="B", x=9, y=9, size=1.5)
    assert square["glyph_width"] == 1.5

    async def update(**changes: Any) -> dict[str, Any]:
        body = await tools.ok("update_board_graphic", board=board, uuid=text["uuid"], **changes)
        return body["graphic"]

    graphic = await update(glyph_width=1)
    assert (graphic["size"], graphic["glyph_width"]) == (2.032, 1)
    graphic = await update(size=3, glyph_width=1)  # the width is already 1
    assert (graphic["size"], graphic["glyph_width"]) == (3, 1)
    graphic = await update(size=2)  # one size is both, as it was before glyph_width
    assert (graphic["size"], graphic["glyph_width"]) == (2, 2)
    listed = await tools.ok("list_board_graphics", board=board, uuids=[text["uuid"]])
    assert listed["graphics"][0]["glyph_width"] == 2
    line = await tools.ok("add_board_outline", board=board, shape="circle", x=9, y=9, radius=2)
    error = await tools.fail(
        "update_board_graphic", board=board, uuid=line["created"][0]["uuid"], glyph_width=1
    )
    assert error["reason"] == "property_not_applicable"
    error = await tools.fail("add_board_text", board=board, text="A", x=1, y=1, glyph_width=0)
    assert error["kind"] == "invalid_argument"


async def test_update_text_mirror_and_justify(tools: Tools, rect: Path) -> None:
    """Back-layer text must read mirrored, or KiCad's DRC reports it."""
    board = str(rect)
    text = await tools.ok(
        "add_board_text", board=board, text="M", x=5, y=5, layer="B.SilkS", mirror=False
    )
    assert text["mirrored"] is False

    async def update(uuid: str, **changes: Any) -> dict[str, Any]:
        return await tools.ok("update_board_graphic", board=board, uuid=uuid, **changes)

    body = await update(text["uuid"], mirrored=True)
    assert (body["graphic"]["mirrored"], body["changed_fields"]) == (True, ["mirrored"])
    assert "(justify mirror)" in rect.read_text()
    body = await update(text["uuid"], justify="left")
    assert (body["graphic"]["mirrored"], body["graphic"]["justify"]) == (True, "left")
    assert "(justify left mirror)" in rect.read_text()
    body = await update(text["uuid"], mirrored=False, justify="center")
    assert (body["graphic"]["mirrored"], body["graphic"]["justify"]) == (False, "center")
    assert "(justify" not in rect.read_text()
    box = await tools.ok(
        "add_board_text",
        board=board,
        kind="textbox",
        text="T",
        start={"x": 10, "y": 10},
        end={"x": 20, "y": 14},
        layer="B.SilkS",
        mirror=False,
    )
    body = await update(box["uuid"], mirrored=True, justify="right")
    assert (body["graphic"]["mirrored"], body["graphic"]["justify"]) == (True, "right")
    line = (await tools.ok("list_board_graphics", board=board, types=["line"]))["graphics"][0]
    before = rect.read_bytes()
    for change in ({"mirrored": True}, {"justify": "left"}):
        error = await tools.fail("update_board_graphic", board=board, uuid=line["uuid"], **change)
        assert (error["reason"], error["properties"]) == ("property_not_applicable", [*change])
    assert rect.read_bytes() == before


# --- Reads --------------------------------------------------------------------------------------


@pytest.mark.parametrize("major", [9, 10])
async def test_scn_pcb_018_board_info(tools: Tools, tmp_path: Path, major: int) -> None:
    board = write_divider_project(tmp_path / str(major), major=major).board
    info = await tools.ok("get_board_info", board=str(board))
    assert (info["copper_layer_count"], info["net_count"], info["footprint_count"]) == (2, 3, 3)
    assert (info["paper"], info["paper_size_mm"], info["portrait"]) == ("A4", None, False)
    assert (info["source"], info["outline_shape"]) == ("saved_file", "rectangular")
    assert info["track_count"] > 0
    assert info["board_thickness"] == 1.6
    assert info["comments"] == [None] * 9
    document = parse(board.read_bytes())
    document.root.set_child("paper", "User", 431.8, 279.4)
    board.write_bytes(document.to_bytes())
    info = await tools.ok("get_board_info", board=str(board))
    assert info["paper_size_mm"] == {"width": 431.8, "height": 279.4}


async def test_scn_pcb_019_extents(tools: Tools, empty: Path, tmp_path: Path) -> None:
    body = await tools.ok("get_board_extents", board=str(empty))
    assert (body["empty"], body["outline"], body["content"]) == (True, None, None)
    board = write_divider_project(tmp_path / "divider").board
    body = await tools.ok("get_board_extents", board=str(board))
    outline, content = body["outline"], body["content"]
    assert body["empty"] is False
    assert content["x_min"] <= outline["x_min"]
    assert content["x_max"] >= outline["x_max"]


async def test_scn_pcb_020_layer_list(tools: Tools, rect: Path) -> None:
    body = await tools.ok("get_layer_list", board=str(rect), board_source="saved")
    layers = {row["name"]: row for row in body["layers"]}
    assert (layers["F.Cu"]["id"], layers["B.Cu"]["id"]) == (0, 2)
    assert layers["F.Cu"]["copper"]
    assert not layers["Edge.Cuts"]["copper"]
    assert body["copper_layer_count"] == 2
    assert {"F.SilkS", "B.SilkS"} <= layers.keys()
    assert body["source_evidence"]["reason"] == "explicitly_requested"


async def test_scn_pcb_006_live_without_kicad(tools: Tools, rect: Path) -> None:
    for name, arguments in (
        ("get_layer_list", {"board_source": "live"}),
        ("set_active_layer", {"layer": "B.Cu"}),
    ):
        error = await tools.fail(name, board=str(rect), **arguments)
        assert error["kind"] == "kicad_unavailable"
        assert error["ipc_failure"]["kind"] == "not_configured"


# --- Mounting holes -----------------------------------------------------------------------------


def library(folder: Path, body: str = "") -> None:
    """A project library ``Lib`` with one footprint ``Hole``."""
    (folder / "Lib.pretty").mkdir()
    (folder / "Lib.pretty/Hole.kicad_mod").write_text(
        '(footprint "Hole" (version 20241229) (generator "pcbnew") (layer "F.Cu")\n'
        '  (property "Reference" "REF**" (at 0 -2 0) (layer "F.SilkS"))\n'
        f'  (property "Value" "Hole" (at 0 2 0) (layer "F.Fab"))\n  {body}\n'
        '  (pad "" np_thru_hole circle (at 0 0) (size 2 2) (drill 1.5) (layers "*.Cu" "*.Mask"))\n'
        ")\n"
    )
    (folder / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n  (lib (name "Lib")(type "KiCad")'
        '(uri "${KIPRJMOD}/Lib.pretty")(options "")(descr ""))\n)\n'
    )


async def test_scn_pcb_017_generated_holes(tools: Tools, rect: Path) -> None:
    board = str(rect)
    before = rect.read_text()
    body = await tools.ok("add_mounting_hole", board=board, x=3, y=3, drill=3.3)
    assert (body["reference"], body["geometry"], body["footprint"]) == ("H1", "generated", None)
    assert (body["drill"], body["pad_diameter"], body["plated"]) == (3.3, 3.3, False)
    assert "3.3 mm" in body["geometry_note"]
    body = await tools.ok("add_mounting_hole", board=board, x=9, y=3, plated=True, pad_diameter=4.2)
    assert (body["reference"], body["x"], body["y"]) == ("H2", 9, 3)
    assert (body["drill"], body["pad_diameter"], body["plated"]) == (3.2, 4.2, True)
    body = await tools.ok("add_mounting_hole", board=board, x=15, y=3, plated=True, drill=1)
    assert body["pad_diameter"] == 2
    root = parse(rect.read_bytes()).root
    first, second, _ = root.find_all("footprint")
    assert first.get(0) == ""  # no library link
    attributes = first.find("attr")
    assert attributes is not None
    assert {a.value for a in attributes.atoms()} == {"exclude_from_pos_files", "exclude_from_bom"}
    pads = [p for f in (first, second) for p in f.find_all("pad")]
    assert [(p.get(0), p.get(1)) for p in pads] == [("", "np_thru_hole"), ("1", "thru_hole")]
    after = rect.read_text()
    start = after.index("(footprint")
    kept = after[:start].rstrip()
    assert before.startswith(kept)  # what was there has not moved
    assert after.endswith(before[len(kept) :].lstrip())


async def test_scn_pcb_017_hole_refusals(tools: Tools, rect: Path) -> None:
    board = str(rect)
    await tools.ok("add_mounting_hole", board=board, x=3, y=3, reference="H2", geometry="generated")
    before = rect.read_bytes()
    for arguments, expected in (
        ({"reference": "H2"}, ("conflict", "reference_exists")),
        ({"drill": 3.3, "geometry": "library"}, ("invalid_argument", "no_stock_footprint")),
        ({"plated": True, "geometry": "library"}, ("invalid_argument", "no_stock_footprint")),
        ({"pad_diameter": 3}, ("invalid_argument", "pad_below_drill")),
        ({"drill": 1e-7}, ("invalid_argument", "too_small")),
        (
            {"footprint": "Lib:Hole", "geometry": "generated"},
            ("invalid_argument", "conflicting_arguments"),
        ),
    ):
        error = await tools.fail("add_mounting_hole", board=board, x=9, y=3, **arguments)
        assert (error["kind"], error["reason"]) == expected
        if arguments.get("drill") == 3.3:
            assert 3.2 in error["supported_drills"]
    error = await tools.fail("add_mounting_hole", board=board, x=9, y=3, footprint="None:Hole")
    assert error["kind"] == "not_found"
    assert rect.read_bytes() == before
    body = await tools.ok("add_mounting_hole", board=board, x=9, y=3, geometry="generated")
    assert (body["reference"], body["geometry_note"]) == ("H1", None)


async def test_a_named_footprint_is_placed(tools: Tools, rect: Path) -> None:
    library(rect.parent)
    body = await tools.ok("add_mounting_hole", board=str(rect), x=9, y=3, footprint="Lib:Hole")
    assert (body["footprint"], body["geometry"]) == ("Lib:Hole", "library")
    assert (body["drill"], body["pad_diameter"], body["plated"]) == (1.5, 2, False)


async def test_scn_pcb_017_without_the_stock_library(
    tools: Tools, rect: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def gone(self: Libraries, lib_id: str) -> Path:
        raise OkmError(ErrorKind.NOT_FOUND, "No footprint library is called MountingHole.")

    monkeypatch.setattr(Libraries, "footprint_file", gone)
    board = str(rect)
    body = await tools.ok("add_mounting_hole", board=board, x=3, y=3)
    assert body["geometry"] == "generated"
    assert "MountingHole" in body["geometry_note"]
    error = await tools.fail("add_mounting_hole", board=board, x=3, y=3, geometry="library")
    assert error["kind"] == "not_found"


# --- Layers, stackup and origins ----------------------------------------------------------------


async def test_scn_pcb_021_add_layer(tools: Tools, rect: Path) -> None:
    board = str(rect)
    body = await tools.ok("add_layer", board=board, layer="In1.Cu", user_name="PWR", type="power")
    assert [(r["name"], r["id"], r["type"], r["user_name"]) for r in body["added_layers"]] == [
        ("In1.Cu", 4, "power", "PWR"),
        ("In2.Cu", 6, "signal", None),
    ]
    assert (body["copper_layer_count"], body["stackup_rows_added"]) == (4, 0)
    listed = await tools.ok("get_layer_list", board=board)
    assert [r["name"] for r in listed["layers"]][:4] == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    again = await tools.ok("add_layer", board=board, layer="In1.Cu", user_name="PWR", type="power")
    assert (again["already_enabled"], again["changed"]) == (True, False)
    # The user name works as a layer argument.
    text = await tools.ok("add_board_text", board=board, text="A", x=1, y=1, layer="PWR")
    assert text["layer"] == "In1.Cu"
    user = await tools.ok("add_layer", board=board, layer="User.7", user_name="Glue")
    assert [(r["id"], r["user_name"]) for r in user["added_layers"]] == [(51, "Glue")]
    for wrong, reason in (
        ({"layer": "MyLayer"}, "non_canonical_layer"),
        ({"layer": "In31.Cu"}, "non_canonical_layer"),
        ({"layer": "User.1", "type": "power"}, "not_a_copper_layer"),
        ({"layer": "User.1", "user_name": "PWR"}, "duplicate_name"),
        ({"layer": "User.1", "user_name": "F.Cu"}, "duplicate_name"),
    ):
        error = await tools.fail("add_layer", board=board, **wrong)
        assert (error["kind"], error["reason"]) == ("invalid_argument", reason)


@pytest.fixture(params=[9, 10])
def four(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return empty_board(tmp_path, request.param, layers=4)


async def test_scn_pcb_021_add_layer_to_a_stackup(tools: Tools, four: Path) -> None:
    body = await tools.ok("add_layer", board=str(four), layer="In3.Cu")
    assert (body["copper_layer_count"], body["stackup_rows_added"]) == (6, 4)
    assert "stackup_defaults_inserted" in [w["code"] for w in body["warnings"]]
    rows = (await tools.ok("get_board_stackup", board=str(four)))["layers"]
    inner = [r["name"] for r in rows if r["type"] in ("copper", "dielectric")]
    assert inner[-6:] == [
        "dielectric 3",
        "In3.Cu",
        "dielectric 4",
        "In4.Cu",
        "dielectric 5",
        "B.Cu",
    ]


async def test_scn_pcb_023_stackup_read(tools: Tools, four: Path, rect: Path) -> None:
    async def read(**expected: Any) -> dict[str, Any]:
        return await tools.ok("get_board_stackup", board=str(four), expected=expected)

    body = await read(layers=[{"layer": "F.Cu", "thickness": 0.035}])
    assert (body["copper_layer_count"], body["ok"], body["findings"]) == (4, True, [])
    assert body["board_thickness"] == 1.46
    first = body["layers"][3]
    assert (first["thickness"], first["epsilon_r"], len(first["sublayers"])) == (0.3, 4.5, 2)
    assert [s["thickness_locked"] for s in first["sublayers"]] == [True, False]
    body = await read(layers=[{"layer": "F.Cu", "thickness": 0.07}])
    assert body["ok"] is False
    assert [(f["kind"], f["delta"]) for f in body["findings"]] == [("mismatch", -0.035)]
    body = await read(finish="ENIG", layers=[{"layer": "nope"}])
    assert [(f["kind"], f["field"]) for f in body["findings"]] == [
        ("mismatch", "finish"),
        ("not_found", "layer"),
    ]
    for wrong in ([{}], [{"index": 0, "layer": "F.Cu"}]):
        error = await tools.fail("get_board_stackup", board=str(four), expected={"layers": wrong})
        assert error["kind"] == "invalid_argument"
    error = await tools.fail("get_board_stackup", board=str(rect), board_source="saved")
    assert error["kind"] == "not_found"


async def test_scn_pcb_024_stackup_write(tools: Tools, four: Path) -> None:
    board = str(four)
    four.write_bytes(four.read_bytes().replace(b"\n", b"\r\n"))
    before = four.read_text()
    body = await tools.ok(
        "set_stackup_layer", board=board, layer="dielectric 1", thickness=0.2, epsilon_r=4.2
    )
    assert body["layer"]["sublayers"][0]["thickness_locked"] is True
    assert (body["layer"]["thickness"], body["general_thickness"]) == (0.4, 1.56)
    assert four.read_text() == (
        before.replace("(thickness 1.6)", "(thickness 1.56)")
        .replace("(thickness 0.1 locked)", "(thickness 0.2 locked)")
        .replace("(epsilon_r 4.5)", "(epsilon_r 4.2)", 1)
    )
    assert four.read_bytes().count(b"\r\n") == four.read_bytes().count(b"\n")
    assert [p.name for p in four.parent.iterdir() if p.name != "data"] == [four.name]
    for wrong in (
        {"layer": "F.Cu", "epsilon_r": 4},
        {"layer": "F.Cu"},
        {"thickness": 0.1},
        {"layer": "dielectric 1", "sublayer": 2, "thickness": 0.1},
        {"layer": "F.SilkS", "thickness": 0.1},
    ):
        error = await tools.fail("set_stackup_layer", board=board, **wrong)
        assert error["kind"] == "invalid_argument"
    error = await tools.fail("set_stackup_layer", board=board, index=99, thickness=1)
    assert error["kind"] == "not_found"


async def test_scn_pcb_025_origins(tools: Tools, rect: Path) -> None:
    board, before = str(rect), rect.read_bytes()
    body = await tools.ok("set_board_origin", board=board, x=10, y=20)
    assert (body["drill_origin"], body["grid_origin"]) == ({"x": 10, "y": 20}, {"x": 0, "y": 0})
    body = await tools.ok("set_board_origin", board=board, type="both", x=25.4, y=1)
    assert body["drill_origin"] == body["grid_origin"] == {"x": 25.4, "y": 1}
    read = await tools.ok("get_board_origin", board=board)
    assert read["grid_origin"] == {"x": 25.4, "y": 1}
    error = await tools.fail("set_board_origin", board=board, type="foo", x=1, y=1)
    assert error["kind"] == "invalid_argument"
    await tools.ok("set_board_origin", board=board, type="both", x=0, y=0)
    assert rect.read_bytes() == before
