# SPDX-License-Identifier: Apache-2.0
"""The board tools with real KiCads: pictures and checks by kicad-cli, and a live board."""

from __future__ import annotations

import base64
import io
import re
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequestParams, ImageContent, TextContent
from PIL import Image

from open_kicad_mcp.kicad.board import BoardEdit, edit_board, facts_of, item_id, read_board
from open_kicad_mcp.kicad.board import render as render_module
from open_kicad_mcp.kicad.board.holes import STOCK_HOLES
from open_kicad_mcp.kicad.board.layers import layer_names, send_layers
from open_kicad_mcp.kicad.board.render import HIGHLIGHT
from open_kicad_mcp.kicad.board.stackup import disable_layers
from open_kicad_mcp.kicad.cli import run_drc
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.sandbox import KiCadSandbox, SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse
from open_kicad_mcp.tools.pcb import board_render
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools, _Request
from tests.kicad.board_fakes import context, live_board

from .test_board_tools import empty_board, library

__all__ = ["live_board"]
pytestmark = pytest.mark.kicad


@pytest.fixture
def tools(kicad_install: SandboxInstall, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tools:
    """Tools whose kicad-cli has a private configuration."""
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    return Tools(tmp_path, kicad_cli=str(kicad_install.cli))


@pytest.fixture
def major(kicad_install: SandboxInstall) -> int:
    return int(kicad_install.version.split(".")[0])


@pytest.fixture
def divider(tmp_path: Path, major: int) -> str:
    return str(write_divider_project(tmp_path / "divider", major=major).board)


async def picture(tools: Tools, **arguments: Any) -> tuple[dict[str, Any], Any]:
    """The structured result and the picture that follows the JSON text."""
    params = CallToolRequestParams(name="render_board", arguments=arguments)
    result = await tools.server.call_tool(_Request(), params)  # pyright: ignore[reportArgumentType]
    assert not result.is_error, result.structured_content
    assert result.structured_content is not None
    block = result.content[-1]
    if isinstance(block, ImageContent):
        return result.structured_content, Image.open(io.BytesIO(base64.b64decode(block.data)))
    assert isinstance(block, TextContent)
    return result.structured_content, block.text


# --- Pictures -----------------------------------------------------------------------------------


async def test_scn_pcb_052_render_2d(tools: Tools, divider: str, tmp_path: Path) -> None:
    body, image = await picture(tools, board=divider, width=50)
    assert (body["width"], image.format) == (100, "PNG")
    assert image.size == (body["width"], body["height"])
    assert body["height"] == pytest.approx(100 * 15 / 22, abs=2)  # the board's shape
    _, image = await picture(tools, board=divider, layers=["F.Cu"], width=660, height=660)
    red = (200, 52, 52)
    assert max(p[:3] == red for p in image.convert("RGB").get_flattened_data())
    body, svg = await picture(tools, board=divider, format="svg")
    assert svg.startswith("<?xml")
    assert body["width"] is None
    out = tmp_path / "board.jpg"
    done = await tools.ok("render_board", board=divider, format="jpg", output=str(out))
    assert done["output"] == str(out.resolve())
    assert Image.open(out).format == "JPEG"
    error = await tools.fail("render_board", board=divider, format="jpg", output=str(out))
    assert error["kind"] == "conflict"


async def test_scn_pcb_052_render_3d(tools: Tools, divider: str) -> None:
    body, image = await picture(tools, board=divider, view="3d_top", width=400, height=300)
    assert (body["width"], body["height"], image.size) == (400, 300, (400, 300))
    assert image.getpixel((0, 0))[3] == 0
    assert image.getpixel((200, 150))[3] == 255
    _, image = await picture(
        tools,
        board=divider,
        view="3d_left",
        width=200,
        height=200,
        background={"top": "#FF0000", "bottom": "blue"},
    )
    top, bottom = image.getpixel((0, 0)), image.getpixel((0, 199))
    assert top[0] > 250
    assert bottom[2] > 250
    assert top[3] == 255


async def test_scn_inv_pcb_039_camera(tools: Tools, divider: str) -> None:
    camera = {"rotate": {"x": -30, "y": 0, "z": 45}, "zoom": 1.2, "perspective": True}
    body, image = await picture(
        tools,
        board=divider,
        view="3d_custom",
        camera=camera,
        quality="high",
        floor=True,
        width=300,
        height=200,
        lights={"top": 0.5, "side_elevation": 30},
        preset="follow_pcb_editor",
        model_filters={"smd": False},
    )
    assert image.size == (300, 200)
    assert body["warnings"] == []
    options = body["render_options"]
    assert options[options.index("--rotate") + 1].strip() == "-30,0,45"
    assert options[options.index("--zoom") + 1] == "1.2"
    assert {"--perspective", "--floor"} <= set(options)
    for wrong in (
        {"camera": camera},
        {"camera": camera, "view": "3d_top"},
        {"view": "3d_top", "layers": ["F.Cu"]},
        {"view": "3d_top", "highlight_nets": ["/OUT"]},
        {"view": "3d_top", "format": "svg"},
        {"background": {"top": "nope", "bottom": "red"}},
        {"layers": ["In7.Cu"]},
        {"output": "x.svg"},
    ):
        error = await tools.fail("render_board", board=divider, **wrong)
        assert error["kind"] == "invalid_argument", wrong


async def test_scn_inv_pcb_040_net_highlight(tools: Tools, divider: str) -> None:
    # Something far outside the outline must not move the picture.
    await tools.ok("add_board_text", board=divider, text="far", x=1, y=1)
    _, svg = await picture(
        tools, board=divider, layers=["F.Cu"], format="svg", highlight_nets=["/OUT"]
    )
    dimmed, _, marked = svg.partition('<g id="highlight">')
    assert 'opacity="0.25"' in dimmed
    assert HIGHLIGHT not in dimmed
    assert HIGHLIGHT in marked
    assert "#C83434" not in marked
    assert 0 < marked.count("<path") + marked.count("<circle") < dimmed.count("<path")
    _, image = await picture(tools, board=divider, highlight_nets=["/OUT"], width=2200)
    pixels = image.convert("RGB")
    pad = round(5.5 * pixels.size[0] / 23), round(8.04 * pixels.size[0] / 23)
    marks = {pixels.getpixel((pad[0] + dx, pad[1])) for dx in (-60, 60)}
    assert marks == {(255, 0, 255)}
    error = await tools.fail("render_board", board=divider, highlight_nets=["OUT"])
    assert (error["reason"], "/OUT" in error["suggestions"]) == ("unknown_net", True)


async def test_variant_needs_kicad_10(tools: Tools, divider: str, major: int) -> None:
    arguments = {"board": divider, "view": "3d_top", "width": 200, "variant": "LITE"}
    if major == 10:
        assert (await picture(tools, **arguments))[0]["width"] == 200
    else:
        error = await tools.fail("render_board", **arguments)
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "cli_variant")


async def test_large_pictures_are_scaled_down(
    tools: Tools, divider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board_render, "INLINE_BYTES", 5000)
    body, image = await picture(tools, board=divider)
    assert [w["code"] for w in body["warnings"]] == ["image_scaled_down"]
    assert image.size == (body["width"], body["height"])
    assert body["width"] < 1000
    error = await tools.fail("render_board", board=divider, format="svg")
    assert error["reason"] == "svg_too_large"


async def test_a_copy_keeps_the_projects_models(
    tools: Tools, divider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Model paths relative to the project must still lead there from the private copy."""
    path = Path(divider)
    document = parse(path.read_bytes())
    footprint = next(document.root.find_all("footprint"))
    footprint.append(build("model", "${KIPRJMOD}/a.step", build("offset", build("xyz", 0, 0, 0))))
    path.write_bytes(document.to_bytes())
    texts: list[str] = []
    write = render_module.write_copy

    def spy(*args: Any) -> Path:
        copy = write(*args)
        texts.append(copy.read_text())
        assert copy.with_suffix(".kicad_pro").exists()
        return copy

    monkeypatch.setattr(render_module, "write_copy", spy)
    for hidden in ({"dnp": False}, {"smd": False, "tht": False, "virtual": False}):
        await picture(tools, board=divider, view="3d_top", width=100, model_filters=hidden)
    assert f"{path.parent}/a.step" in texts[0]
    assert "(model" not in texts[1]


async def test_scn_pcb_052_without_kicad_cli(divider: str, tmp_path: Path) -> None:
    error = await Tools(tmp_path, kicad_cli=str(tmp_path / "none")).fail(
        "render_board", board=divider
    )
    assert (error["kind"], error["tool"]) == ("external_tool_failed", "kicad-cli")


# --- Files that KiCad must load -----------------------------------------------------------------


async def test_kicad_loads_what_the_tools_write(tools: Tools, tmp_path: Path, major: int) -> None:
    board = str(empty_board(tmp_path, major, layers=4))
    await tools.ok("set_board_outline", board=board, width=50, height=30)
    await tools.ok(
        "add_board_outline",
        board=board,
        shape="rounded_rectangle",
        x=5,
        y=5,
        width=5,
        height=5,
        corner_radius=1,
    )
    await tools.ok("add_layer", board=board, layer="In3.Cu", user_name="PWR", type="power")
    await tools.ok("add_layer", board=board, layer="User.12", user_name="Glue")
    await tools.ok("set_stackup_layer", board=board, layer="dielectric 1", sublayer=1, thickness=1)
    await tools.ok("set_board_origin", board=board, type="both", x=1, y=2)
    for options in (
        {"bold": True, "justify": "left", "layer": "B.SilkS"},
        {"knockout": True, "font": "Arial", "italic": True},
    ):
        await tools.ok("add_board_text", board=board, text="A\nB", x=20, y=20, **options)
    corners = {"start": {"x": 20, "y": 5}, "end": {"x": 30, "y": 9}}
    border = {"width": 0.2, "style": "dash_dot"}
    await tools.ok(
        "add_board_text", board=board, text="Box", kind="textbox", border=border, **corners
    )
    svg = tmp_path / "o.svg"
    svg.write_text('<svg><path fill-rule="evenodd" d="M0 0H9V9H0ZM3 3H6V6H3Z"/></svg>')
    await tools.ok("import_svg_logo", board=board, svg=str(svg), width=9, x=35, y=5, layer="F.Cu")
    runner = tools.server.kicad.cli_runner()
    report, _ = await run_drc(runner, Path(board))
    assert not [v for v in report.violations or () if "malformed" in v.description.lower()]
    _, image = await picture(tools, board=board, layers=["F.Cu", "Edge.Cuts"], width=1000)

    def at(x: float, y: float) -> tuple[int, ...]:
        scale = image.size[0] / 51  # half a millimetre around the board
        return image.convert("RGB").getpixel((round((x + 0.5) * scale), round((y + 0.5) * scale)))

    assert at(36, 6) == (200, 52, 52)  # the artwork
    assert at(39.5, 9.5) == (0, 16, 35)  # its hole


async def test_kicad_cli_finds_the_stock_footprints_the_tools_find(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    """Before KiCad's first start both read KiCad's template tables (A-LIB-01)."""
    libraries = await tools.ok("list_footprint_libraries")
    assert libraries["global_table_source"] == "kicad_template"
    board = str(empty_board(tmp_path, major))
    footprint = "Resistor_SMD:R_0805_2012Metric"
    await tools.ok("place_footprint", board=board, footprint=footprint, reference="R1", x=9, y=9)
    report, _ = await run_drc(tools.server.kicad.cli_runner(), Path(board))
    issues = [v for v in report.violations or () if v.rule.startswith("lib_footprint")]
    assert not issues, issues


async def test_scn_pcb_017_every_stock_hole(
    tools: Tools, tmp_path: Path, major: int, kicad_install: SandboxInstall
) -> None:
    path = empty_board(tmp_path, major)
    share = share_of(str(kicad_install.cli))
    path.with_suffix(".kicad_pro").write_text("{}")  # KiCad 9 wants it before it reads the table
    (tmp_path / "fp-lib-table").write_text(
        '(fp_lib_table (version 7)\n  (lib (name "MountingHole")(type "KiCad")'
        f'(uri "{share}/footprints/MountingHole.pretty")(options "")(descr ""))\n)\n'
    )
    board = str(path)
    await tools.ok("set_board_outline", board=board, width=400, height=40)
    body = await tools.ok("add_mounting_hole", board=board, x=5, y=10)
    stock = "MountingHole:MountingHole_3.2mm_M3"
    assert (body["footprint"], body["geometry"], body["reference"]) == (stock, "library", "H1")
    assert (body["geometry_note"], body["plated"], body["drill"]) == (None, False, 3.2)
    for i, drill in enumerate(STOCK_HOLES):
        body = await tools.ok(
            "add_mounting_hole", board=board, x=5 + 20 * i, y=25, drill=drill, geometry="library"
        )
        assert body["drill"] == drill
    await tools.ok("add_mounting_hole", board=board, x=20, y=10, geometry="generated")
    await tools.ok("add_mounting_hole", board=board, x=35, y=10, plated=True, pad_diameter=4.2)
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None
    assert not report.violations  # so the copies match the library, too


async def test_scn_pcb_065_kicad_9_board_round_trip(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    """The placing half; a KiCad 9 board also has to take KiCad 10's stock footprint."""
    path = write_divider_project(tmp_path / "nine", major=9).board
    before = path.read_text()
    await tools.ok("add_mounting_hole", board=str(path), x=40, y=5, geometry="library")
    after = path.read_text()
    assert "(version 20241229)" in after
    added = after.index("(footprint", after.rindex("(footprint", 0, after.index('"H1"')))
    kept = after[:added].rstrip()
    assert before.startswith(kept)
    assert after.endswith(before[len(kept) :].lstrip())
    report, _ = await run_drc(tools.server.kicad.cli_runner(), path)
    assert report.violations is not None


async def test_narrow_glyphs_keep_text_inside_the_board(
    tools: Tools, tmp_path: Path, major: int
) -> None:
    """kicad-cli reads the glyph width: narrow copper text stays clear of the board edge."""
    board = empty_board(tmp_path, major)
    await tools.ok("set_board_outline", board=str(board), width=20, height=10)
    text = {"board": str(board), "text": "WWWWWW", "x": 10, "y": 5, "layer": "F.Cu", "size": 3}
    narrow = await tools.ok("add_board_text", **text, glyph_width=1)

    async def edge_errors() -> int:
        report, _ = await run_drc(tools.server.kicad.cli_runner(), board)
        return sum(v.rule == "copper_edge_clearance" for v in report.violations or ())

    assert await edge_errors() == 0
    await tools.ok("update_board_graphic", board=str(board), uuid=narrow["uuid"], glyph_width=4)
    assert await edge_errors() > 0


# --- A live board -------------------------------------------------------------------------------


@pytest.fixture
async def live(
    kicad_sandbox: KiCadSandbox, live_board: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """Tools on the board that a private KiCad has open. The file must never change."""
    folder = live_board.parent
    for name, value in private_env(tmp_path / "env").items():
        monkeypatch.setenv(name, value)
    for name, value in kicad_sandbox.client_env.items():
        monkeypatch.setenv(name, value)
    before = live_board.read_bytes()
    tools = Tools(
        tmp_path, allowed_roots=(tmp_path, folder), kicad_cli=str(kicad_sandbox.install.cli)
    )
    yield tools
    ctx = context(folder)
    await edit_board(
        ctx, str(live_board), lambda e: e.delete(e.board.graphics()), operation="clean_up"
    )
    await tools.ok("set_board_origin", board=str(live_board), type="both", x=0, y=0)
    assert live_board.read_bytes() == before


async def test_live_outline_and_graphics(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    body = await live.ok(
        "set_board_outline",
        board=board,
        shape="rounded_rectangle",
        width=30,
        height=20,
        corner_radius=3,
    )
    assert (body["source"], body["undo"], body["saved"]) == ("live", {"steps": 1}, False)
    assert body["revision"].startswith("l1:")
    extents = await live.ok("get_board_extents", board=board)
    assert extents["source"] == "live"
    assert (extents["outline"]["width"], extents["outline"]["height"]) == (30, 20)
    body = await live.ok("set_board_outline", board=board, width=40, height=20)
    assert (len(body["removed"]), len(body["created"])) == (8, 4)
    await live.ok("add_board_outline", board=board, shape="circle", x=20, y=10, radius=3)
    corners = [{"x": 5, "y": 5}, {"x": 8, "y": 5}, {"x": 8, "y": 9}]
    made = await live.ok("add_board_outline", board=board, shape="polygon", points=corners)
    uuid = made["created"][0]["uuid"]
    corners[0] = {"x": 4, "y": 4}
    changed = await live.ok("update_board_graphic", board=board, uuid=uuid, points=corners)
    assert changed["graphic"]["points"] == corners
    stale = made["revision"]
    error = await live.fail(
        "update_board_graphic", board=board, uuid=uuid, width=1, expected_revision=stale
    )
    assert error["kind"] == "conflict"
    gone = await live.ok("delete_board_graphics", board=board, uuids=[uuid])
    assert gone["deleted"] == 1
    saved = await live.ok("list_board_graphics", board=board, board_source="saved")
    now = await live.ok("list_board_graphics", board=board)
    assert (saved["count"], now["count"]) == (0, 5)  # the file is as it was


async def test_live_text(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    text = await live.ok(
        "add_board_text",
        board=board,
        text="REV A",
        x=5,
        y=6,
        layer="B.Cu",
        size=1.5,
        thickness=0.2,
        rotation=45,
        bold=True,
        knockout=True,
        justify="right",
    )
    assert (text["mirrored"], text["thickness"], text["rotation"]) == (True, 0.2, 45)
    assert (text["knockout"], text["bold"], text["justify"]) == (True, True, "right")
    narrow = await live.ok(
        "add_board_text",
        board=board,
        text="N",
        x=5,
        y=9,
        layer="F.Cu",
        size=2.032,
        glyph_width=1.524,
    )
    assert (narrow["size"], narrow["glyph_width"]) == (2.032, 1.524)
    body = await live.ok(
        "update_board_graphic", board=board, uuid=narrow["uuid"], size=3, glyph_width=1.524
    )
    assert (body["graphic"]["size"], body["graphic"]["glyph_width"]) == (3, 1.524)
    body = await live.ok("update_board_graphic", board=board, uuid=narrow["uuid"], glyph_width=1)
    assert (body["graphic"]["size"], body["graphic"]["glyph_width"]) == (3, 1)
    corners = {"start": {"x": 1, "y": 1}, "end": {"x": 9, "y": 5}}
    for border in (None, {"width": 0.3, "style": "dash"}):
        error = await live.fail(
            "add_board_text",
            board=board,
            text="Box",
            kind="textbox",
            layer="F.Cu",
            border=border,
            **corners,
        )
        assert (error["kind"], error["reason"]) == ("plan_blocked", "api_unrepresentable_item")
    box = await live.ok(
        "add_board_text",
        board=board,
        text="Box",
        kind="textbox",
        layer="F.Cu",
        border={},
        **corners,
    )
    assert (box["start"], box["end"], box["border"]["enabled"]) == (*corners.values(), True)


async def test_scn_pcb_017_live_holes(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    placed: list[str] = []
    try:
        for arguments, expected in (
            ({}, ("H1", "library", 3.2, 3.2, False)),
            ({"drill": 3.3}, ("H2", "generated", 3.3, 3.3, False)),
            ({"plated": True, "pad_diameter": 4.2}, ("H3", "generated", 3.2, 4.2, True)),
        ):
            x = 60 + 10 * len(placed)
            body = await live.ok("add_mounting_hole", board=board, x=x, y=60, **arguments)
            placed.append(body["uuid"])
            names = ("reference", "geometry", "drill", "pad_diameter", "plated")
            assert tuple(body[n] for n in names) == expected
            assert (body["source"], body["undo"], body["x"]) == ("live", {"steps": 1}, x)
        read = await read_board(context(live_board.parent), board, "live")
        nodes = [read.board.item(uuid) for uuid in placed]
        ids = [node.get(0) for node in nodes if node is not None]
        assert ids == ["MountingHole:MountingHole_3.2mm_M3", "", ""]
        facts = [facts_of(node)["attributes"] for node in nodes if node is not None]
        assert all(f["exclude_from_bom"] and f["exclude_from_pos_files"] for f in facts)
        error = await live.fail("add_mounting_hole", board=board, x=9, y=9, reference="H1")
        assert (error["kind"], error["reason"]) == ("conflict", "reference_exists")
    finally:
        await _remove(live_board, placed)


async def test_live_reannotate_board(live: Tools, live_board: Path) -> None:
    """KiCad renames the footprints live; the board has no schematic, so only board_only works."""
    board = str(live_board)
    placed: list[str] = []
    try:
        for reference, x in (("H1", 80), ("H2", 60)):
            body = await live.ok("add_mounting_hole", board=board, x=x, y=70, reference=reference)
            placed.append(body["uuid"])
        error = await live.fail("reannotate_board", board=board)
        assert error["field"] == "schematic"
        arguments = {"board": board, "board_only": True}
        plan = await live.ok("reannotate_board", **arguments)
        assert {(r["from"], r["to"]) for r in plan["plan"]["renames"]} == {
            ("H1", "H2"),
            ("H2", "H1"),
        }
        done = await live.ok(
            "reannotate_board",
            **arguments,
            dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )
        assert (done["changed"], done["source"]) == (True, "live")
        assert done["updated_files"] == []
        read = await read_board(context(live_board.parent), board, "live")
        nodes = [read.board.item(uuid) for uuid in placed]
        references = [
            next(p.get(1) for p in n.find_all("property") if p.get(0) == "Reference")
            for n in nodes
            if n is not None
        ]
        assert references == ["H2", "H1"]
        again = await live.ok("reannotate_board", **arguments)
        assert again["plan"]["renames"] == []
    finally:
        await _remove(live_board, placed)


async def _remove(board: Path, uuids: list[str]) -> None:
    def plan(edit: BoardEdit) -> None:
        edit.delete([n for n in edit.board.footprints() if item_id(n) in uuids])

    await edit_board(context(board.parent), str(board), plan, operation="clean_up")


async def test_scn_pcb_066_unrepresentable_footprint(
    live: Tools, live_board: Path, major: int, kicad_install: SandboxInstall
) -> None:
    if major < 10:
        pytest.skip("KiCad 9 footprints have no pad-to-unit map")
    library(live_board.parent, '(units (unit (name "A") (pins "1")))')
    before = await live.ok("get_board_info", board=str(live_board))
    if tuple(int(n) for n in kicad_install.version.split(".")) >= (10, 0, 8):
        # The API carries the pad-to-unit map from 10.0.8 on, so the footprint goes through.
        await live.ok("add_mounting_hole", board=str(live_board), x=9, y=9, footprint="Lib:Hole")
        return
    error = await live.fail(
        "add_mounting_hole", board=str(live_board), x=9, y=9, footprint="Lib:Hole"
    )
    assert (error["kind"], error["reason"]) == ("plan_blocked", "api_unrepresentable_item")
    after = await live.ok("get_board_info", board=str(live_board))
    assert after["revision"] == before["revision"]


async def test_live_artwork_and_picture(live: Tools, live_board: Path, tmp_path: Path) -> None:
    board = str(live_board)
    await live.ok("set_board_outline", board=board, width=20, height=20)
    svg = tmp_path / "o.svg"
    svg.write_text('<svg><path fill-rule="evenodd" d="M0 0H9V9H0ZM3 3H6V6H3Z"/></svg>')
    body = await live.ok(
        "import_svg_logo", board=board, svg=str(svg), width=9, x=5, y=5, layer="F.Cu"
    )
    assert (body["polygon_count"], body["hole_count"]) == (1, 1)
    shown, image = await picture(live, board=board, layers=["F.Cu"], width=400, height=400)
    assert shown["source"] == "live"
    assert image.convert("RGB").getpixel((120, 120)) == (200, 52, 52)
    rgb = image.convert("RGB")
    # (10.5, 10.5) mm: inside the artwork's hole, clear of the mounting hole an earlier test
    # may have left at (9, 9) (KiCad 10.0.8 and later take it).
    if rgb.getpixel((210, 210)) != (0, 16, 35):
        row = [rgb.getpixel((x, 210)) for x in range(100, 280, 10)]
        _, svg = await picture(live, board=board, layers=["F.Cu"], format="svg")
        white = re.findall(r"<[^<>]*(?:#FFFFFF|white)[^<>]*>", str(svg), re.IGNORECASE)
        raise AssertionError(("the hole is not background", row, white[:10], str(svg)[:3000]))


async def test_scn_pcb_025_live_origins(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    body = await live.ok("set_board_origin", board=board, x=10, y=20)
    assert (body["drill_origin"], body["grid_origin"]) == ({"x": 10, "y": 20}, {"x": 0, "y": 0})
    body = await live.ok("set_board_origin", board=board, type="both", x=25.4, y=-1)
    assert body["drill_origin"] == body["grid_origin"] == {"x": 25.4, "y": -1}
    read = await live.ok("get_board_origin", board=board, board_source="live")
    assert read["grid_origin"] == {"x": 25.4, "y": -1}


async def test_scn_pcb_022_active_layer(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    await live.ok("set_active_layer", board=board, layer="F.Cu")
    body = await live.ok("set_active_layer", board=board, layer="B.Cu")
    assert (body["layer"], body["previous_layer"]) == ("B.Cu", "F.Cu")
    error = await live.fail("set_active_layer", board=board, layer="In9.Cu")
    assert (error["kind"], error["reason"]) == ("invalid_argument", "layer_not_enabled")


async def test_live_reads_and_file_only_tools(live: Tools, live_board: Path) -> None:
    board = str(live_board)
    info = await live.ok("get_board_info", board=board)
    assert (info["source"], info["format_version"]) == ("live", 20241229)
    assert info["sources"]["format_version"] == "saved_file"
    layers = await live.ok("get_layer_list", board=board)
    ids = {row["name"]: row["id"] for row in layers["layers"]}
    assert (ids["F.Cu"], ids["B.Cu"], ids["Edge.Cuts"]) == (0, 2, 25)
    stackup = await live.ok("get_board_stackup", board=board)
    assert (stackup["source"], stackup["copper_layer_count"]) == ("live", 2)
    copper = [r["thickness"] for r in stackup["layers"] if r["type"] == "copper"]
    assert copper == [0.035, 0.035]
    error = await live.fail("set_stackup_layer", board=board, layer="F.Cu", thickness=0.07)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


async def test_live_layers(live: Tools, live_board: Path) -> None:
    """Layers are added while the board is open; what KiCad's API cannot do is refused."""
    board = str(live_board)
    try:
        body = await live.ok("add_layer", board=board, layer="User.1")
        assert (body["source"], body["changed"], body["stackup_rows_added"]) == ("live", True, 0)
        assert [row["name"] for row in body["added_layers"]] == ["User.1"]
        assert "layer_change_not_undoable" in [w["code"] for w in body["warnings"]]
        again = await live.ok("add_layer", board=board, layer="User.1")
        assert (again["changed"], again["already_enabled"]) == (False, True)
        plan = await live.ok("set_board_layers", board=board, user_layer_count=2)
        assert (plan["source"], plan["plan"]["layers_added"]) == ("live", ["User.2"])
        done = await live.ok(
            "set_board_layers",
            board=board,
            user_layer_count=2,
            dry_run=False,
            expected_plan_revision=plan["plan_revision"],
        )
        assert "User.2" in [row["name"] for row in done["layers"]]
        copper = await live.ok("add_layer", board=board, layer="In1.Cu")  # no stackup section
        assert (copper["copper_layer_count"], copper["stackup_rows_added"]) == (4, 0)
        listed = await live.ok("get_layer_list", board=board, board_source="live")
        assert {"User.1", "User.2", "In2.Cu"} <= {row["name"] for row in listed["layers"]}
        for name, arguments in (
            ("add_layer", {"layer": "User.3", "user_name": "Glue"}),
            ("add_layer", {"layer": "In3.Cu", "type": "power"}),
            ("set_board_layers", {"user_layer_count": 1}),
            ("set_board_layers", {"rename": {"F.Cu": "Top"}}),
        ):
            error = await live.fail(name, board=board, **arguments)
            assert (error["kind"], error["capability"]) == (
                "unsupported_capability",
                "ipc_board_layers",
            ), name
    finally:
        await edit_board(
            context(live_board.parent),
            board,
            _drop_user_layers,
            operation="clean_up",
        )
    listed = await live.ok("get_layer_list", board=board, board_source="live")
    assert not {"User.1", "User.2", "In1.Cu"} & {row["name"] for row in listed["layers"]}


def _drop_user_layers(edit: BoardEdit) -> None:
    edit.set(
        lambda b: disable_layers(b.root, ["In1.Cu", "In2.Cu", "User.1", "User.2"]),
        read=lambda b: layer_names(b.layers),
        send=send_layers(lambda: edit.board.layers),
    )
