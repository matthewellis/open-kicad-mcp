# SPDX-License-Identifier: Apache-2.0
"""get_drawing_sheet and set_drawing_sheet."""

from __future__ import annotations

import base64
import io
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from open_kicad_mcp.kicad import drawing_sheet as wks
from open_kicad_mcp.kicad.cli import CliRunner, Output
from open_kicad_mcp.kicad.sexpr import parse
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools

Json = dict[str, Any]

FRAME = """(kicad_wks (version 20231118) (generator "pl_editor")
  (setup (textsize 1.5 1.5) (linewidth 0.15) (textlinewidth 0.15)
    (left_margin 10) (right_margin 10) (top_margin 10) (bottom_margin 10))
  (rect (name "border") (start 0 0 ltcorner) (end 0 0) (linewidth 0.3))
  (line (name "tick") (start 50 0 ltcorner) (end 50 2 ltcorner) (repeat 4) (incrx 50))
  (tbtext "${TITLE}" (name "title") (pos 100 10) (font (size 2 2) bold))
)
"""

LEGACY = """( page_layout
  ( setup (textsize 1.5 1.5) (linewidth 0.15) (textlinewidth 0.15) )
  ( tbtext "Title: %T, %C0" (pos 109 10.7) (font bold (size 2 2)) (option page1only) )
)
"""


def frame(folder: Path, name: str = "frame.kicad_wks", text: str = FRAME) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(text)
    return path


def png(folder: Path, size: tuple[int, int] = (40, 20), kind: str = "PNG") -> Path:
    path = folder / f"logo.{kind.lower()}"
    Image.new("RGB", size, (200, 0, 0)).save(path, kind)
    return path


def codes(body: Json) -> list[str]:
    return [w["code"] for w in body["warnings"]]


async def test_scn_sc_inv_sch_032_read(tools: Tools, tmp_path: Path) -> None:
    path = frame(tmp_path)
    body = await tools.ok("get_drawing_sheet", path=str(path))
    assert (body["source"], body["version"]) == ("file", 20231118)
    assert [i["kind"] for i in body["items"]] == ["rect", "line", "text"]
    rect, line, text = body["items"]
    assert rect["start"] == {"x": 0, "y": 0, "corner": "top_left"}
    assert rect["end"]["corner"] == "bottom_right"
    assert rect["line_width"] == 0.3
    assert line["repeat"] == {"count": 4, "incr_x": 50, "incr_y": 0, "incr_label": 1}
    assert text["keywords"] == ["TITLE"]
    assert text["font"]["bold"] is True
    assert body["setup"]["margins"] == {"left": 10, "right": 10, "top": 10, "bottom": 10}
    assert body["preview"] is None


async def test_legacy_codes_are_keywords(tools: Tools, tmp_path: Path) -> None:
    path = frame(tmp_path, text=LEGACY)
    body = await tools.ok("get_drawing_sheet", path=str(path))
    item = body["items"][0]
    assert item["keywords"] == ["TITLE", "COMMENT1"]
    assert item["page_option"] == "first"
    assert item["corner"] == "bottom_right"
    # Any change writes the current format, with keywords for the codes.
    await tools.ok(
        "set_drawing_sheet", path=str(path), action="edit", items=[{"index": 0, "rotation": 0}]
    )
    text = path.read_text()
    assert text.startswith("(kicad_wks")
    assert "Title: ${TITLE}, ${COMMENT1}" in text
    assert "(font bold (size 2 2))" in text


async def test_read_errors(tools: Tools, tmp_path: Path) -> None:
    error = await tools.fail("get_drawing_sheet", path=str(tmp_path / "none.kicad_wks"))
    assert error["kind"] == "not_found"
    bad = frame(tmp_path, "bad.kicad_wks", "(kicad_sch (version 1))")
    error = await tools.fail("get_drawing_sheet", path=str(bad))
    assert (error["kind"], error["reason"]) == ("invalid_argument", "parse_failed")
    error = await tools.fail("get_drawing_sheet")
    assert error["kind"] == "invalid_argument"


async def test_project_sheet(tools: Tools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p").write()
    frame(tmp_path / "p", "mine.kicad_wks")
    project = root.with_suffix(".kicad_pro")
    content = json.loads(project.read_text())
    content.setdefault("schematic", {})["page_layout_descr_file"] = "${KIPRJMOD}/mine.kicad_wks"
    project.write_text(json.dumps(content))
    body = await tools.ok("get_drawing_sheet", project=str(project))
    assert body["source"] == "project"
    assert body["path"].endswith("mine.kicad_wks")
    assert len(body["items"]) == 3


async def test_scn_sc_inv_sch_034_append_and_errors(tools: Tools, tmp_path: Path) -> None:
    first = frame(tmp_path, "a.kicad_wks")
    second = frame(tmp_path, "b.kicad_wks", LEGACY)
    body = await tools.ok(
        "set_drawing_sheet", path=str(first), action="append_sheet", source_sheet=str(second)
    )
    assert len(body["items"]) == 4
    assert body["changed"] is True
    assert body["items"][3]["text"] == "Title: ${TITLE}, ${COMMENT1}"
    error = await tools.fail(
        "set_drawing_sheet", path=str(first), action="edit", items=[{"index": 9, "text": "x"}]
    )
    assert error["kind"] == "not_found"
    before = first.read_bytes()
    error = await tools.fail("set_drawing_sheet", path=str(first), action="create")
    assert (error["kind"], error["reason"]) == ("conflict", "file_exists")
    assert first.read_bytes() == before


async def test_add_edit_delete(tools: Tools, tmp_path: Path) -> None:
    path = tmp_path / "new.kicad_wks"
    body = await tools.ok("set_drawing_sheet", path=str(path), action="create")
    assert body["items"] == []
    assert body["changed"] is True
    revision = body["revision"]
    items = [
        {"kind": "line", "name": "l", "start": {"x": 0, "y": 0}, "end": {"x": 10, "y": 0}},
        {
            "kind": "text",
            "name": "t",
            "text": "Rev ${REVISION} ${DATE}",
            "pos": {"x": 5, "y": 5},
            "corner": "top_left",
            "repeat": {"count": 3, "incr_y": 4, "incr_label": 1},
            "page_option": "not_first",
            "font": {"size_x": 2, "bold": True},
            "justify": ["left"],
        },
        {
            "kind": "polygon",
            "pos": {"x": 30, "y": 30},
            "points": [{"x": 0, "y": 0}, {"x": 5, "y": 0}, {"x": 0, "y": 5}],
        },
        {"kind": "bitmap", "pos": {"x": 60, "y": 20}, "image": str(png(tmp_path)), "scale": 2},
    ]
    body = await tools.ok(
        "set_drawing_sheet", path=str(path), action="add", items=items, expected_revision=revision
    )
    assert codes(body) == ["unknown_keyword"]
    assert "ISSUE_DATE" in body["warnings"][0]["message"]
    line, text, polygon, bitmap = body["items"]
    assert line["end"] == {"x": 10, "y": 0, "corner": "bottom_right"}
    assert text["pos"]["corner"] == "top_left"
    assert text["page_option"] == "not_first"
    assert text["repeat"]["count"] == 3
    assert text["font"]["size_y"] == 2
    assert text["font"]["bold"] is True
    assert text["justify"] == ["left"]
    assert len(polygon["polygon_points"][0]) == 3
    assert bitmap["bitmap"] == {"scale": 2, "pixels": {"width": 40, "height": 20}}

    body = await tools.ok(
        "set_drawing_sheet",
        path=str(path),
        action="edit",
        items=[{"name": "t", "new_name": "rev", "font": {"bold": False}, "corner": "top_right"}],
    )
    text = body["items"][1]
    assert text["name"] == "rev"
    assert text["font"]["bold"] is False
    assert text["pos"] == {"x": 5, "y": 5, "corner": "top_right"}
    body = await tools.ok(
        "set_drawing_sheet", path=str(path), action="delete", items=[{"index": 0}, {"name": "rev"}]
    )
    assert [i["kind"] for i in body["items"]] == ["polygon", "bitmap"]
    body = await tools.ok(
        "set_drawing_sheet",
        path=str(path),
        action="set_setup",
        setup={"text_size": [2, 2], "margins": {"left": 20}},
    )
    assert body["setup"]["margins"]["left"] == 20
    assert body["setup"]["text_size"] == [2, 2]
    error = await tools.fail(
        "set_drawing_sheet", path=str(path), action="add", items=[{"kind": "text"}]
    )
    assert error["kind"] == "invalid_argument"
    error = await tools.fail(
        "set_drawing_sheet", path=str(path), action="set_setup", expected_revision=revision
    )
    assert error["kind"] == "invalid_argument"


async def test_stale_revision_and_lock(tools: Tools, tmp_path: Path) -> None:
    path = frame(tmp_path)
    args = {"path": str(path), "action": "set_setup", "setup": {"line_width": 0.2}}
    error = await tools.fail("set_drawing_sheet", **args, expected_revision="0" * 16)
    assert error["kind"] == "conflict"
    (tmp_path / "~frame.kicad_wks.lck").write_text("{}")
    error = await tools.fail("set_drawing_sheet", **args)
    assert (error["kind"], error["reason"]) == ("not_permitted", "file_open_in_kicad")


def test_bitmap_reads_both_encodings() -> None:
    data = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (3).to_bytes(4, "big") + (2).to_bytes(4, "big")
    hexed = wks.read(f'(kicad_wks (bitmap (pos 0 0) (pngdata (data "{data.hex(" ")}"))))'.encode())
    b64 = wks.read(
        f'(kicad_wks (bitmap (pos 0 0) (data "{base64.b64encode(data).decode()}")))'.encode()
    )
    for document in (hexed, b64):
        item = wks.describe(document.root)["items"][0]
        assert item["bitmap"]["pixels"] == {"width": 3, "height": 2}


# Against kicad-cli ------------------------------------------------------------------------------


def runner(tools: Tools) -> CliRunner:
    return CliRunner(str(tools.server.settings.kicad_cli), timeout_s=90)


async def plot(tools: KiCadTools, root: Path, kind: str = "pdf") -> bytes:
    if kind == "pdf":
        out = Output("p.pdf")
        result = await runner(tools).run(["sch", "export", "pdf", "-o", out, root])
        return result.contents[out.name]
    out = Output("svg", kind="directory")
    result = await runner(tools).run(["sch", "export", "svg", "-o", out, root])
    return next(d for n, d in result.contents.items() if n.endswith(".svg"))


def pdf_text(data: bytes, folder: Path) -> str:
    program = shutil.which("pdftotext")
    if program is None:
        pytest.skip("pdftotext is needed to read the plot's text")
    file = folder / "plot.pdf"
    file.write_bytes(data)
    text = subprocess.run(
        [program, "-layout", str(file), "-"], capture_output=True, check=True, timeout=60
    ).stdout.decode()
    return " ".join(text.split())  # KiCad 9 spaces letters out more than 10


async def use_sheet(tools: KiCadTools, root: Path, sheet: Path, **title: str) -> None:
    await tools.ok(
        "set_schematic_page",
        schematic=str(root),
        drawing_sheet=str(sheet),
        **({"title_block": title} if title else {}),
    )


@pytest.mark.kicad
async def test_scn_sc_inv_sch_033_default_sheet_in_a_plot(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    sheet = tmp_path / "p" / "frame.kicad_wks"
    body = await kicad_tools.ok(
        "set_drawing_sheet", path=str(sheet), action="create", **{"from": "default"}
    )
    count = len(body["items"])
    assert count > 20
    assert not body["warnings"]
    assert any("COMPANY" in (i.get("keywords") or []) for i in body["items"])
    item = {
        "kind": "text",
        "text": "Made by ${COMPANY}",
        "pos": {"x": 50, "y": 10},
        "corner": "bottom_right",
        "page_option": "first",
    }
    body = await kicad_tools.ok("set_drawing_sheet", path=str(sheet), action="add", items=[item])
    assert len(body["items"]) == count + 1
    await use_sheet(kicad_tools, root, sheet, company="Acme Widgets")
    text = pdf_text(await plot(kicad_tools, root), tmp_path)
    assert "Made by Acme Widgets" in text


@pytest.mark.kicad
async def test_every_item_kind_plots(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """A sheet with each kind of item, written by us, loads and plots in this KiCad."""
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    sheet = tmp_path / "p" / "all.kicad_wks"
    items = [
        {"kind": "rect", "start": {"x": 0, "y": 0, "corner": "top_left"}, "end": {"x": 0, "y": 0}},
        {"kind": "line", "start": {"x": 0, "y": 40}, "end": {"x": 100, "y": 40}},
        {
            "kind": "text",
            "text": "Cell 1",
            "pos": {"x": 20, "y": 20},
            "corner": "top_left",
            "repeat": {"count": 3, "incr_x": 30, "incr_label": 1},
            "font": {"bold": True, "size_x": 2, "size_y": 2},
        },
        {
            "kind": "polygon",
            "pos": {"x": 60, "y": 60},
            "points": [{"x": 0, "y": 0}, {"x": 8, "y": 0}, {"x": 4, "y": 6}],
        },
        {"kind": "bitmap", "pos": {"x": 120, "y": 80}, "image": str(png(tmp_path, kind="JPEG"))},
    ]
    await kicad_tools.ok("set_drawing_sheet", path=str(sheet), action="create", items=items)
    await use_sheet(kicad_tools, root, sheet, title="Plot")
    text = pdf_text(await plot(kicad_tools, root), tmp_path)
    assert all(f"Cell {n}" in text for n in (1, 2, 3)), text
    svg = await plot(kicad_tools, root, "svg")
    assert svg.count(b"<image") == 1


@pytest.mark.kicad
async def test_preview(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """SC-INV-SCH-032: a preview with the title filled in."""
    path = frame(tmp_path)
    body = await kicad_tools.ok(
        "get_drawing_sheet", path=str(path), render="png", title_block={"title": "Demo"}
    )
    data = base64.b64decode(body["preview"]["data"])
    with Image.open(io.BytesIO(data)) as picture:
        assert picture.format == "PNG"
        assert picture.width > 100
    out = tmp_path / "out" / "frame.svg"
    body = await kicad_tools.ok(
        "get_drawing_sheet", path=str(path), render="svg", paper="A3", output=str(out)
    )
    assert body["preview"]["path"] == str(out)
    assert b"<svg" in out.read_bytes()


@pytest.mark.kicad
async def test_builtin_sheet(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    body = await kicad_tools.ok("get_drawing_sheet", project=str(root.with_suffix(".kicad_pro")))
    assert body["source"] == "builtin"
    assert len(body["items"]) > 20
    keywords = {k for i in body["items"] for k in i.get("keywords") or []}
    assert {"TITLE", "REVISION", "ISSUE_DATE", "COMMENT1"} <= keywords
    assert not wks.unknown_keywords([i["text"] for i in body["items"] if i["kind"] == "text"], [])


@pytest.mark.kicad
async def test_embedded_sheet(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    root = Design(tmp_path / "p", major=kicad_tools.major).write()
    sheet = frame(tmp_path / "p")
    await kicad_tools.ok(
        "set_schematic_page",
        schematic=str(root),
        drawing_sheet=str(sheet),
        embed_drawing_sheet=True,
    )
    body = await kicad_tools.ok("get_drawing_sheet", project=str(root.with_suffix(".kicad_pro")))
    assert body["source"] == "embedded"
    assert len(body["items"]) == 3
    assert parse(sheet.read_bytes()).root.head == "kicad_wks"
