# SPDX-License-Identifier: Apache-2.0
"""import_graphics from DXF and SVG into boards, sheets and footprints (A-INV-PCB-02)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from ezdxf.document import Drawing as DxfDrawing

from open_kicad_mcp.kicad import vector_import
from open_kicad_mcp.kicad.cli import Output, run_drc
from open_kicad_mcp.kicad.documents import blank_project, blank_schematic
from open_kicad_mcp.kicad.sexpr import parse
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.kicad.board_fakes import live_board

from .test_board_kicad import live, major
from .test_board_reference_image import kicad_tools
from .test_board_tools import _fresh_latch, empty_board, tools

__all__ = ["_fresh_latch", "kicad_tools", "live", "live_board", "major", "tools"]


def outline_dxf(folder: Path, insunits: int = 1) -> Path:
    """A 2 x 1 inch rectangle of loose lines, and one of everything else."""
    doc = DxfDrawing.new()
    doc.header["$INSUNITS"] = insunits
    doc.layers.add("OUTLINE")
    doc.layers.add("NOTES")
    space = doc.modelspace()
    corners = [(0, 0), (2, 0), (2, 1), (0, 1)]
    for a, b in zip(corners, corners[1:] + corners[:1], strict=True):
        space.add_line(a, b, dxfattribs={"layer": "OUTLINE"})
    space.add_circle((0.5, 0.5), 0.1, dxfattribs={"layer": "NOTES"})
    space.add_arc((1.5, 0.5), 0.2, 0, 90, dxfattribs={"layer": "NOTES"})
    space.add_lwpolyline(
        [(3, 0, 0), (4, 0, 1), (4, 1, 0)], format="xyb", dxfattribs={"layer": "NOTES"}
    )
    space.add_text("HELLO", dxfattribs={"layer": "NOTES"})
    space.add_ellipse((6, 0), major_axis=(1, 0), ratio=0.5, dxfattribs={"layer": "NOTES"})
    block = doc.blocks.new("HOLE")
    block.add_circle((0, 0), 0.05)
    space.add_blockref("HOLE", (1, 0.25), dxfattribs={"layer": "NOTES"})
    path = folder / "outline.dxf"
    doc.saveas(path)
    return path


def svg(folder: Path) -> Path:
    path = folder / "logo.svg"
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" viewBox="0 0 10 10">'
        '<rect x="1" y="1" width="4" height="2" fill="none" stroke="black"/>'
        '<line x1="0" y1="9" x2="10" y2="9" stroke="black"/>'
        '<text x="1" y="8">LOGO</text>'
        "</svg>"
    )
    return path


def items(path: Path, head: str) -> list[Any]:
    return list(parse(path.read_text()).root.find_all(head))


async def test_scn_inv_pcb_012_dxf_outline_on_edge_cuts(tools: Tools, tmp_path: Path) -> None:
    doc = DxfDrawing.new()
    doc.header["$INSUNITS"] = 1
    space = doc.modelspace()
    corners = [(0, 0), (2, 0), (2, 1.5), (0, 1.5)]
    for a, b in zip(corners, corners[1:] + corners[:1], strict=True):
        space.add_line(a, b)
    space.add_circle((0.5, 0.5), 0.125)
    source = tmp_path / "outline.dxf"
    doc.saveas(source)
    board = empty_board(tmp_path)
    body = await tools.ok(
        "import_graphics",
        target=str(board),
        source=str(source),
        layer="Edge.Cuts",
        origin={"x": 100, "y": 100},
    )
    assert body["counts"] == {"lines": 4, "arcs": 0, "circles": 1, "polygons": 0, "beziers": 0}
    # Inches to mm, Y flipped: the rectangle grows upwards from the origin.
    assert body["bbox"] == {"x": 100, "y": 61.9, "width": 50.8, "height": 38.1}
    assert body["source"] == "file"
    assert body["changed"]
    lines = items(board, "gr_line")
    assert len(lines) == 4
    assert {n.value_of("layer") for n in lines} == {"Edge.Cuts"}
    [circle] = items(board, "gr_circle")
    center = circle.find("center")
    end = circle.find("end")
    assert end.get_float(0) - center.get_float(0) == pytest.approx(3.175)
    assert circle.value_of("fill") in (None, "no", "none")
    [group] = items(board, "group")
    assert group.get(0) == "outline"
    assert [a.value for a in group.find("members").atoms()] == body["uuids"]
    assert body["group_uuid"] == group.value_of("uuid")


async def test_every_entity_kind(tools: Tools, tmp_path: Path) -> None:
    board = empty_board(tmp_path)
    body = await tools.ok(
        "import_graphics",
        target=str(board),
        source=str(outline_dxf(tmp_path, insunits=4)),
        layer="Cmts.User",
        group=False,
        line_width=0.2,
    )
    counts = body["counts"]
    # 4 lines, the polyline's 1 line and 1 arc, the flattened ellipse, the arc.
    assert counts["arcs"] == 2
    assert counts["circles"] == 2
    assert counts["lines"] > 5 + 20
    skipped = {(s["entity"], s["reason"]): s["count"] for s in body["skipped"]}
    assert skipped == {
        ("ELLIPSE", "approximated by straight lines"): 1,
        ("TEXT", "text is not imported"): 1,
    }
    assert body["group_uuid"] is None
    assert items(board, "group") == []
    circles = items(board, "gr_circle")
    # The block's circle lands at the insert point, Y flipped.
    assert any(c.find("center").get_float(0) == 1 for c in circles)
    assert {c.find("center").get_float(1) for c in circles} == {-0.25, -0.5}
    arc = items(board, "gr_arc")[0]
    assert arc.find("stroke").value_of("width") == "0.2"


async def test_scn_inv_pcb_013_polygons_and_fit(tools: Tools, tmp_path: Path) -> None:
    board = empty_board(tmp_path)
    body = await tools.ok(
        "import_graphics",
        target=str(board),
        source=str(outline_dxf(tmp_path)),
        layer="F.SilkS",
        dxf_layers=["OUTLINE"],
        **{"as": "polygons"},
        placement="fit_at",
        origin={"x": 10, "y": 20},
        scale=0.5,
    )
    assert body["counts"]["polygons"] == 1
    assert body["counts"]["lines"] == 0
    assert body["bbox"] == {"x": 10, "y": 20, "width": 25.4, "height": 12.7}
    [poly] = items(board, "gr_poly")
    assert poly.value_of("fill") == "yes"
    assert len(list(poly.find("pts").nodes())) == 4


def test_chains_reverse_and_join() -> None:
    line = vector_import.Shape
    drawing = vector_import.Drawing(
        paths=[
            ([line("line", [(0, 0), (1, 0)])], False),
            ([line("line", [(1, 1), (1, 0)])], False),  # backwards
            ([line("arc", [(0, 1), (0.5, 1.2), (1, 1)])], False),
            ([line("line", [(0, 0), (0, 1)])], False),
            ([line("line", [(5, 5), (6, 5)])], False),  # stays open
        ]
    )
    placed = vector_import.place(drawing, scale=1, origin=(0, 0), fit_at=False, polygons=True)
    kinds = sorted(s.kind for s in placed.shapes)
    assert kinds == ["line", "poly"]
    [ring] = [s for s in placed.shapes if s.kind == "poly"]
    assert len(ring.points) > 5  # the arc is flattened into the ring


async def test_svg_into_sheet_and_footprint(tools: Tools, tmp_path: Path) -> None:
    project = write_divider_project(tmp_path / "p", major=10)
    source = str(svg(tmp_path))
    body = await tools.ok(
        "import_graphics", target=str(project.schematic), source=source, origin={"x": 50, "y": 50}
    )
    assert body["counts"]["lines"] == 5
    assert body["bbox"]["x"] == pytest.approx(50)
    assert body["bbox"]["width"] == pytest.approx(10)
    polylines = [
        n for n in items(project.schematic, "polyline") if n.value_of("uuid") in body["uuids"]
    ]
    assert len(polylines) == 5
    [group] = [g for g in items(project.schematic, "group") if g.get(0) == "logo"]
    assert group.value_of("uuid") == body["group_uuid"]

    footprint = next(project.footprint_library.glob("*.kicad_mod"))
    body = await tools.ok(
        "import_graphics",
        target=str(footprint),
        source=source,
        layer="F.SilkS",
        **{"as": "polygons"},
    )
    assert body["counts"]["polygons"] == 1
    assert body["counts"]["lines"] == 1
    assert body["group_uuid"] is None
    assert body["skipped"] == [
        {"entity": "svg element", "reason": "hidden or not a shape", "count": 1}
    ]
    assert {n.value_of("layer") for n in items(footprint, "fp_poly")} == {"F.SilkS"}


@pytest.mark.parametrize(
    ("change", "kind", "reason"),
    [
        ({"layer": None}, "invalid_argument", "missing_layer"),
        ({"source": "BAD"}, "invalid_argument", "dxf_parse_error"),
        ({"source": "NONE"}, "not_found", None),
        ({"source": "TXT"}, "invalid_argument", "unsupported_format"),
        ({"dxf_layers": ["NOPE"]}, "invalid_argument", "unknown_dxf_layer"),
        ({"layer": "In7.Cu"}, "invalid_argument", None),
        ({"scale": 1000}, "invalid_argument", "out_of_range"),
        ({"target": "SCH_LAYER"}, "invalid_argument", "not_applicable"),
    ],
)
async def test_refusals(
    tools: Tools, tmp_path: Path, change: dict[str, Any], kind: str, reason: str | None
) -> None:
    board = empty_board(tmp_path)
    before = board.read_bytes()
    bad = tmp_path / "bad.dxf"
    bad.write_text("this is not a dxf\n")
    text = tmp_path / "a.txt"
    text.write_text("x")
    sources = {"BAD": str(bad), "NONE": str(tmp_path / "no.dxf"), "TXT": str(text)}
    arguments: dict[str, Any] = {
        "target": str(board),
        "source": str(outline_dxf(tmp_path)),
        "layer": "Edge.Cuts",
    }
    arguments.update(change)
    arguments["source"] = sources.get(arguments["source"], arguments["source"])
    if arguments["target"] == "SCH_LAYER":
        arguments["target"] = str(write_divider_project(tmp_path / "p").schematic)
    arguments = {k: v for k, v in arguments.items() if v is not None}
    error = await tools.fail("import_graphics", **arguments)
    assert error["kind"] == kind, error
    if reason is not None:
        assert error["reason"] == reason, error
    assert board.read_bytes() == before


async def test_untrusted_files_are_bounded(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = empty_board(tmp_path)
    doc = DxfDrawing.new()
    nested = doc.blocks.new("LOOP")
    nested.add_blockref("LOOP", (1, 0))  # includes itself
    doc.modelspace().add_blockref("LOOP", (0, 0))
    xref = doc.blocks.new("EXT", dxfattribs={"flags": 4, "xref_path": "/etc/passwd"})
    del xref
    doc.modelspace().add_blockref("EXT", (0, 0))
    doc.modelspace().add_line((0, 0), (1, 1))
    loop = tmp_path / "loop.dxf"
    doc.saveas(loop)
    error = await tools.fail("import_graphics", target=str(board), source=str(loop), layer="F.Fab")
    assert error["reason"] == "dxf_parse_error"
    assert "nested" in error["message"]

    doc = DxfDrawing.new()
    doc.header["$INSUNITS"] = 0
    doc.blocks.new("EXT", dxfattribs={"flags": 4, "xref_path": "/etc/passwd"})
    doc.modelspace().add_blockref("EXT", (0, 0))
    doc.modelspace().add_line((0, 0), (1, 1))
    external = tmp_path / "external.dxf"
    doc.saveas(external)
    body = await tools.ok("import_graphics", target=str(board), source=str(external), layer="F.Fab")
    assert body["skipped"] == [
        {"entity": "INSERT", "reason": "external references are not opened", "count": 1}
    ]
    assert any(w["code"] == "dxf_units_assumed" for w in body["warnings"])

    monkeypatch.setattr(vector_import, "MAX_ENTITIES", 3)
    error = await tools.fail(
        "import_graphics", target=str(board), source=str(outline_dxf(tmp_path)), layer="F.Fab"
    )
    assert error["reason"] == "too_many_entities"


@pytest.mark.kicad
async def test_imports_load_and_plot_in_kicad(
    kicad_tools: Tools, tmp_path: Path, major: int
) -> None:
    project = write_divider_project(tmp_path / "p", major=major)
    dxf, logo = outline_dxf(tmp_path), str(svg(tmp_path))
    (tmp_path / "b").mkdir()
    board = empty_board(tmp_path / "b", major)  # no outline yet
    await kicad_tools.ok(
        "import_graphics",
        target=str(board),
        source=str(dxf),
        layer="Edge.Cuts",
        dxf_layers=["OUTLINE"],
        origin={"x": 90, "y": 130},
        group=major >= 10,
    )
    await kicad_tools.ok(
        "import_graphics", target=str(board), source=str(dxf), layer="Cmts.User", group=False
    )
    report, _ = await run_drc(kicad_tools.server.kicad.cli_runner(), board)
    assert report.violations is not None
    assert not [v for v in report.violations if "outline" in str(v).lower()]
    runner = kicad_tools.server.kicad.cli_runner()
    plotted = Output("board.svg")
    result = await runner.run(
        [
            "pcb",
            "export",
            "svg",
            "--layers",
            "Edge.Cuts,Cmts.User",
            "--mode-single",
            "-o",
            plotted,
            board,
        ]
    )
    assert b"<path" in result.contents[plotted.name] or b"<line" in result.contents[plotted.name]

    await kicad_tools.ok(
        "import_graphics",
        target=str(project.schematic),
        source=logo,
        origin={"x": 20, "y": 20},
        group=major >= 10,
    )
    sheet = Output("svg", kind="directory")
    result = await runner.run(["sch", "export", "svg", "-o", sheet, project.schematic])
    assert any(n.endswith(".svg") for n in result.contents)

    footprint = next(project.footprint_library.glob("*.kicad_mod"))
    await kicad_tools.ok(
        "import_graphics",
        target=str(footprint),
        source=logo,
        layer="F.SilkS",
        **{"as": "polygons"},
    )
    drawn = Output("fp", kind="directory")
    result = await runner.run(
        ["fp", "export", "svg", "--layers", "F.SilkS", "-o", drawn, project.footprint_library]
    )
    assert any(n.endswith(".svg") for n in result.contents)


def _rectangle_dxf(folder: Path, *, hole: bool = True) -> Path:
    """SC-INV-PCB-012: a 2 x 1.5 inch rectangle and a 0.25 inch hole."""
    doc = DxfDrawing.new()
    doc.header["$INSUNITS"] = 1
    space = doc.modelspace()
    corners = [(0, 0), (2, 0), (2, 1.5), (0, 1.5)]
    for a, b in zip(corners, corners[1:] + corners[:1], strict=True):
        space.add_line(a, b)
    if hole:
        space.add_circle((0.5, 0.5), 0.125)
    path = folder / "outline.dxf"
    doc.saveas(path)
    return path


@pytest.mark.parametrize("hole", [False, True])
async def test_scn_inv_pcb_012_readiness_after_import(
    tools: Tools, tmp_path: Path, hole: bool
) -> None:
    """The imported rectangle is the one closed outline readiness looks for; the hole a cut-out."""
    board = empty_board(tmp_path)
    project = board.with_suffix(".kicad_pro")
    project.write_bytes(blank_project(board.stem))
    board.with_suffix(".kicad_sch").write_bytes(blank_schematic().to_bytes())
    before = await tools.ok("check_pcb_readiness", project=str(project), checks=["board_outline"])
    assert _outline(before)["status"] == "fail"
    source = _rectangle_dxf(tmp_path, hole=hole)
    await tools.ok("import_graphics", target=str(board), source=str(source), layer="Edge.Cuts")
    after = await tools.ok("check_pcb_readiness", project=str(project), checks=["board_outline"])
    assert _outline(after)["status"] == "pass"
    counts = {"outer_loops": 1, "cutouts": int(hole)}
    assert _outline(after)["evidence"]["counts"] == counts


def _outline(readiness: dict[str, Any]) -> dict[str, Any]:
    [check] = [c for c in readiness["checks"] if c["id"] == "board_outline"]
    return check


@pytest.mark.kicad
async def test_scn_inv_pcb_012_live_import(
    live: Tools, live_board: Path, tmp_path: Path, major: int
) -> None:
    """Into the board KiCad has open, grouped, and KiCad then sees the rectangular outline."""
    board = str(live_board)
    args: dict[str, Any] = {
        "target": board,
        "source": str(_rectangle_dxf(tmp_path)),
        "layer": "Edge.Cuts",
        "origin": {"x": 100, "y": 100},
    }
    if major < 10:
        # KiCad 9's API cannot make groups; without one the import goes through.
        error = await live.fail("import_graphics", **args)
        assert (error["kind"], error["capability"]) == ("unsupported_capability", "ipc_groups")
        args["group"] = False
    body = await live.ok("import_graphics", **args)
    assert body["source"] == "live"
    assert body["counts"] == {"lines": 4, "arcs": 0, "circles": 1, "polygons": 0, "beziers": 0}
    assert body["bbox"] == {"x": 100, "y": 61.9, "width": 50.8, "height": 38.1}
    assert len(body["uuids"]) == 5
    info = await live.ok("get_board_info", board=board)
    assert info["source"] == "live"
    assert info["outline_shape"] != "missing"
    assert info["outline_bbox"]["width"] == pytest.approx(50.8)
    if major < 10:
        assert body["group_uuid"] is None
        return
    assert body["undo"] == {"steps": 2}
    assert body["group_uuid"]
    await live.ok("edit_board_group", board=board, action="ungroup", group=body["group_uuid"])
