# SPDX-License-Identifier: Apache-2.0
"""Text items, shapes and images."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from open_kicad_mcp.kicad.schematic.images import load_picture, stored_picture
from open_kicad_mcp.kicad.schematic.items import find_item, item_box
from tests.helpers import Tools

from .builder import Design
from .conftest import KiCadTools
from .edit_support import blank, exported, read, refused

TEXT = "set_schematic_text_item"
SHAPE = "set_schematic_shape"
IMAGE = "set_schematic_image"
RED = {"r": 255, "g": 0, "b": 0, "a": 1}


def at(x: float, y: float) -> dict[str, float]:
    return {"x": x, "y": y}


async def _text_steps(tools: Tools, path: Path) -> None:
    made = await tools.ok(
        TEXT, schematic=str(path), text="Rev ${REVISION}", size=2, href="#2", **at(50, 50)
    )
    assert (made["kind"], made["size"], made["href"]) == ("text", 2, "#2")
    assert (made["font"], made["color"], made["justify"]) == (None, None, "left")
    changed = await tools.ok(
        TEXT, schematic=str(path), uuid=made["uuid"], font="DejaVu Sans", rotation=90
    )
    assert (changed["rotation"], changed["font"], changed["href"]) == (90, "DejaVu Sans", "#2")
    assert (changed["text"], changed["x"], changed["y"]) == ("Rev ${REVISION}", 50, 50)
    again = await tools.ok(TEXT, schematic=str(path), uuid=made["uuid"], rotation=90)
    assert not again["changed"]
    await tools.ok(
        "add_schematic_text",
        schematic=str(path),
        text="more",
        href="https://example.org",
        **at(50, 60),
    )
    for wrong in (
        {"href": "javascript:x"},
        {"text": ""},
        {"margins": {"left": 1, "top": 1, "right": 1, "bottom": 1}},
        {"delete": True, "text": "x"},
        {},
    ):
        error = await refused(tools, path, TEXT, uuid=made["uuid"], **wrong)
        assert error["kind"] == "invalid_argument"
    for wrong in ({"text": "x"}, {"kind": "textbox", "text": "x", "start": at(1, 1)}):
        error = await refused(tools, path, TEXT, **wrong)
        assert error["reason"] == "missing_argument"
    error = await refused(tools, path, TEXT, uuid="nope", text="x")
    assert error["kind"] == "not_found"


async def test_scn_inv_sch_001(tools: Tools, tmp_path: Path) -> None:
    await _text_steps(tools, blank(tmp_path))


async def _box_steps(tools: Tools, path: Path) -> str:
    made = await tools.ok(
        TEXT,
        schematic=str(path),
        kind="textbox",
        text="Wrapped text",
        start=at(20, 20),
        end=at(10, 40),
        border={"style": "dash", "width": 0.3},
        fill={"color": RED},
    )
    assert (made["start"], made["end"]) == (at(10, 20), at(20, 40))
    assert made["border"] == {"width": 0.3, "style": "dash", "color": None}
    assert (made["fill"], made["margins"]["left"]) == ({"color": RED}, 0.9525)
    uuid: str = made["uuid"]
    error = await refused(tools, path, TEXT, uuid=uuid, kind="text", text="x")
    assert error["reason"] == "kind_mismatch"
    error = await refused(tools, path, TEXT, uuid=uuid, rotation=45)
    assert error["kind"] == "invalid_argument"
    error = await refused(tools, path, TEXT, uuid=uuid, end=at(10, 50))
    assert error["reason"] == "empty_box"
    return uuid


async def test_scn_inv_sch_002(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    uuid = await _box_steps(tools, path)
    gone = await tools.ok(TEXT, schematic=str(path), uuid=uuid, delete=True)
    assert (gone["deleted"], gone["text"]) == (True, "Wrapped text")
    assert read(path).find("text_box") is None
    assert (await refused(tools, path, TEXT, uuid=uuid, delete=True))["kind"] == "not_found"


async def test_a_text_box_turns_around_its_centre(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    uuid = await _box_steps(tools, path)
    turned = await tools.ok(TEXT, schematic=str(path), uuid=uuid, rotation=90)
    assert (turned["start"], turned["end"]) == (at(5, 25), at(25, 35))
    plain = await tools.ok(
        TEXT,
        schematic=str(path),
        uuid=uuid,
        border=None,
        fill=None,
        justify="center",
        bold=True,
        color=RED,
        margins={"left": 1, "top": 2, "right": 3, "bottom": 4},
    )
    assert (plain["border"], plain["fill"], plain["justify"]) == (None, None, "center")
    assert (plain["bold"], plain["color"], plain["margins"]["bottom"]) == (True, RED, 4)
    back = await tools.ok(
        TEXT, schematic=str(path), uuid=uuid, border={"color": RED}, color=None, bold=False
    )
    assert back["border"] == {"width": 0, "style": "dash", "color": RED}
    assert (back["bold"], back["color"], back["rotation"]) == (False, None, 90)


async def _shape_steps(tools: Tools, path: Path) -> None:
    line = await tools.ok(
        SHAPE,
        schematic=str(path),
        kind="polyline",
        points=[at(10, 10), at(20, 10), at(20, 20)],
        closed=True,
        fill="color",
        fill_color=RED,
        stroke={"width": 0.5, "style": "dot", "color": RED},
    )
    assert line["points"] == [at(10, 10), at(20, 10), at(20, 20), at(10, 10)]
    assert (line["closed"], line["stroke"]["color"], line["fill"]["color"]) == (True, RED, RED)
    circle = await tools.ok(
        SHAPE, schematic=str(path), kind="circle", center=at(50, 50), radius=5, fill="background"
    )
    assert (circle["center"], circle["radius"]) == (at(50, 50), 5)
    three = {"start": at(60, 50), "mid": at(65, 45), "end": at(70, 50)}
    arc = await tools.ok(SHAPE, schematic=str(path), kind="arc", **three)
    assert {k: arc[k] for k in three} == three
    four = [at(80, 50), at(85, 40), at(90, 60), at(95, 50)]
    curve = await tools.ok(SHAPE, schematic=str(path), kind="bezier", control_points=four)
    assert curve["control_points"] == four
    flat = three | {"mid": at(65, 50)}
    error = await refused(tools, path, SHAPE, kind="arc", **flat)
    assert error["reason"] == "collinear_points"
    for uuid, change, reason in (
        (arc["uuid"], {"mid": at(62, 50)}, "collinear_points"),
        (arc["uuid"], {"kind": "circle", "radius": 2}, "kind_mismatch"),
        (circle["uuid"], {"closed": True}, "not_applicable"),
        (circle["uuid"], {"rule_area": {"dnp": True}}, "not_applicable"),
        (circle["uuid"], {"fill": "color"}, "missing_argument"),
        (circle["uuid"], {"fill_color": RED}, "colour_unused"),
        (line["uuid"], {"points": [at(1, 1), at(1, 1)]}, "too_few_points"),
    ):
        error = await refused(tools, path, SHAPE, uuid=uuid, **change)
        assert error["reason"] == reason


async def test_scn_inv_sch_003(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    await _shape_steps(tools, path)
    (line,) = read(path).find_all("polyline")
    uuid = line.value_of("uuid")
    opened = await tools.ok(
        SHAPE, schematic=str(path), uuid=uuid, closed=False, fill="none", stroke={"color": None}
    )
    assert (len(opened["points"]), opened["closed"]) == (3, False)
    assert opened["stroke"] == {"width": 0.5, "style": "dot", "color": None}
    assert opened["fill"] == {"type": "none", "color": None}
    gone = await tools.ok(SHAPE, schematic=str(path), uuid=uuid, delete=True)
    assert gone["deleted"]
    assert read(path).find("polyline") is None


def _divider(folder: Path, major: int = 10) -> Path:
    design = Design(folder, major=major)
    design.root.symbol("R", "R1", (50.8, 50.8), value="10k")
    design.root.symbol("R", "R2", (50.8, 76.2), value="10k")
    design.root.symbol("R", "R3", (101.6, 50.8), value="10k")
    design.root.wire((50.8, 54.61), (50.8, 72.39))
    design.root.label("MID", (50.8, 63.5))
    return design.write()


async def _area(tools: Tools, path: Path, **more: Any) -> dict[str, Any]:
    """An area around R1 and R2 whose outline has a directive label for the class HV."""
    corners = [at(40.64, 40.64), at(60.96, 40.64), at(60.96, 88.9), at(40.64, 88.9)]
    made = await tools.ok(SHAPE, schematic=str(path), kind="rule_area", points=corners, **more)
    assert made["points"] == corners
    await tools.ok(
        "add_schematic_net_label",
        schematic=str(path),
        label_type="directive",
        fields={"Net Class": "HV"},
        **at(40.64, 63.5),
    )
    found = await tools.ok(SHAPE, schematic=str(path), uuid=made["uuid"], stroke={"width": 0.2})
    assert found["rule_area"]["contained_references"] == ["R1", "R2"]
    assert found["rule_area"]["directives"] == ["Net Class = HV"]
    return found


async def test_scn_inv_sch_004(tools: Tools, tmp_path: Path) -> None:
    path = _divider(tmp_path)
    found = await _area(tools, path, rule_area={"in_bom": False})
    flags = ("exclude_from_sim", "in_bom", "on_board", "dnp")
    assert [found["rule_area"][f] for f in flags] == [False, False, True, False]
    few = [at(1, 1), at(2, 2), at(1, 1)]
    error = await refused(tools, path, SHAPE, kind="rule_area", points=few)
    assert error["reason"] == "too_few_points"
    await tools.ok("delete_schematic_items", schematic=str(path), uuids=[found["uuid"]])
    assert read(path).find("rule_area") is None


async def test_rule_area_attributes_need_kicad_10(tools: Tools, tmp_path: Path) -> None:
    path = _divider(tmp_path, major=9)
    corners = [at(1, 1), at(2, 1), at(2, 2)]
    error = await refused(
        tools, path, SHAPE, kind="rule_area", points=corners, rule_area={"dnp": True}
    )
    assert (error["kind"], error["capability"]) == (
        "unsupported_capability",
        "fmt_rule_area_flags",
    )
    assert error["required_version"] == "10.0"
    found = await _area(tools, path)
    assert found["rule_area"]["in_bom"]
    assert found["rule_area"]["on_board"]


def _png(path: Path, size: tuple[int, int] = (300, 150), dpi: int | None = 300) -> Path:
    image = Image.new("RGB", size, (200, 30, 30))
    image.save(path, "PNG", **({"dpi": (dpi, dpi)} if dpi else {}))
    return path


async def _image_steps(tools: Tools, path: Path) -> str:
    picture = _png(path.parent / "logo.png")
    made = await tools.ok(IMAGE, schematic=str(path), image=str(picture), width=50, **at(100, 100))
    assert made["size_mm"] == {
        "width": pytest.approx(50, abs=1e-3),
        "height": pytest.approx(25, abs=1e-3),
    }
    assert (made["scale"], made["pixels"]) == (
        pytest.approx(1.9685, abs=0.003),
        {"width": 300, "height": 150},
    )
    (path.parent / "bad.png").write_bytes(b"\x89PNG\r\n\x1a\nnope")
    error = await refused(tools, path, IMAGE, image=str(path.parent / "bad.png"), **at(1, 1))
    assert error["reason"] == "image_decode_failed"
    error = await refused(tools, path, IMAGE, image=str(path.parent / "no.png"), **at(1, 1))
    assert error["kind"] == "not_found"
    uuid: str = made["uuid"]
    return uuid


async def test_scn_inv_sch_005(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    uuid = await _image_steps(tools, path)
    node = find_item(read(path), uuid)
    stored = stored_picture(node)
    assert stored is not None
    with Image.open(tmp_path / "logo.png") as old, Image.open(io.BytesIO(stored.png)) as new:
        assert old.tobytes() == new.tobytes()
    box = item_box(read(path), node, {})
    assert (box.x_min, box.y_max) == (pytest.approx(75, abs=1e-3), pytest.approx(112.5, abs=1e-3))
    error = await refused(tools, path, IMAGE, uuid=uuid, scale=2, width=3)
    assert error["reason"] == "conflicting_arguments"
    moved = await tools.ok(IMAGE, schematic=str(path), uuid=uuid, x=20, scale=0.5, greyscale=True)
    assert (moved["x"], moved["y"], moved["scale"]) == (20, 100, 0.5)
    grey = stored_picture(find_item(read(path), uuid))
    assert grey is not None
    with Image.open(io.BytesIO(grey.png)) as image:
        assert image.mode == "L"
    assert (await tools.ok(IMAGE, schematic=str(path), uuid=uuid, delete=True))["deleted"]
    assert read(path).find("image") is None


async def test_image_without_a_resolution(tools: Tools, tmp_path: Path) -> None:
    path = blank(tmp_path)
    picture = _png(tmp_path / "plain.png", dpi=None)
    made = await tools.ok(IMAGE, schematic=str(path), image=str(picture), **at(50, 50))
    assert made["size_mm"]["width"] == pytest.approx(25.4, abs=0.1)
    assert made["warnings"][0]["code"] == "dpi_assumed"


def test_images_of_every_format() -> None:
    image = Image.new("RGBA", (4, 3), (10, 20, 30, 40))
    for name in ("PNG", "GIF", "TIFF", "BMP", "JPEG"):
        out = io.BytesIO()
        (image if name in ("PNG", "GIF", "TIFF") else image.convert("RGB")).save(out, name)
        assert (load_picture(out.getvalue(), grey=True).width) == 4


@pytest.mark.kicad
async def test_kicad_draws_texts_shapes_and_images(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = blank(tmp_path, major=kicad_tools.major)
    await _text_steps(kicad_tools, path)
    uuid = await _box_steps(kicad_tools, path)
    with_border = await exported(kicad_tools, path, "svg")
    await kicad_tools.ok(TEXT, schematic=str(path), uuid=uuid, border=None, fill=None)
    without = await exported(kicad_tools, path, "svg")
    assert "Wrapped" in without.replace("\n", "") or "text" in without
    assert without.count("stroke-dasharray") < with_border.count("stroke-dasharray")
    await _shape_steps(kicad_tools, path)
    await _image_steps(kicad_tools, path)
    svg = await exported(kicad_tools, path, "svg")
    found = re.search(r'<image x="([\d.]+)" y="([\d.]+)" .*? width="([\d.]+)"', svg, re.DOTALL)
    assert found is not None
    assert [float(v) for v in found.groups()] == pytest.approx([75, 87.5, 50], abs=0.01)


@pytest.mark.kicad
async def test_kicad_applies_a_rule_area(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = _divider(tmp_path, major=kicad_tools.major)
    file = path.with_suffix(".kicad_pro")
    project = json.loads(file.read_text())
    classes = project.setdefault("net_settings", {}).setdefault("classes", [])
    classes.append({**(classes[0] if classes else {}), "name": "HV", "priority": 0})
    file.write_text(json.dumps(project))
    ten = kicad_tools.major == 10
    await _area(kicad_tools, path, **({"rule_area": {"in_bom": False}} if ten else {}))
    netlist = await exported(kicad_tools, path, "netlist")
    assert re.search(r'\(name "/MID"\)\s*\(class "HV', netlist)
    bom = await exported(kicad_tools, path, "bom")
    assert ("R1" in bom, "R3" in bom) == (not ten, True)
