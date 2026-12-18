# SPDX-License-Identifier: Apache-2.0
"""convert_image: symbol, footprint, drawing sheet and PostScript output."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

from .conftest import World
from .test_authoring_footprints import inside

Polygon = list[tuple[float, float]]


def ring(path: Path, fmt: str = "PNG", dpi: int | None = None) -> Path:
    """100 x 50 pixels of ink with a 20 x 20 hole whose centre is 20 px left of the middle."""
    image = Image.new("L", (100, 50), 0)
    image.paste(255, (20, 15, 40, 35))
    options: dict[str, Any] = {"dpi": (dpi, dpi)} if dpi else {}
    image.save(path, fmt, **options)
    return path


def xy(node: Node) -> Polygon:
    pts = node.find("pts")
    assert pts is not None
    return [(p.get_float(0) or 0, p.get_float(1) or 0) for p in pts.find_all("xy")]


def covered(polygons: list[Polygon], x: float, y: float) -> int:
    return sum(inside(p, x, y) for p in polygons)


async def test_scn_sc_inv_lib_017(tools: Tools, world: World, tmp_path: Path) -> None:
    image = ring(tmp_path / "ring.png")
    library = world.project / "logos.kicad_sym"
    made = await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="symbol",
        target=str(library),
        name="Ring",
        size={"width": 20},
    )
    assert (made["width"], made["height"]) == (20, 10)
    root = parse_file(library).root
    symbol = root.find("symbol")
    assert symbol is not None
    props = {p.get(0): p for p in symbol.find_all("property")}
    assert props["Reference"].get(1) == "#LOGO"
    assert symbol.value_of("in_bom") == "no"
    assert symbol.value_of("on_board") == "no"
    body = symbol.find("symbol")
    assert body is not None
    assert body.get(0) == "Ring_0_1"
    polygons = [xy(n) for n in body.find_all("polyline")]
    # Y is up in a symbol: the hole is left of the middle at y = 0.
    assert covered(polygons, -4, 0) == 0
    assert [covered(polygons, x, y) for x, y in ((4, 0), (-4, 3.5), (-4, -3.5), (-8, 0))] == [1] * 4
    info = await tools.ok("get_symbol_info", symbol="Ring", library=str(library))
    assert info["name"] == "Ring"
    error = await tools.fail(
        "convert_image",
        image=str(image),
        output_kind="symbol",
        target=str(library),
        name="Ring",
        size={"width": 20},
    )
    assert error["kind"] == "conflict"

    sheet = world.project / "logo.kicad_wks"
    position = {"x": 10, "y": 10, "corner": "rb"}
    made = await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="drawing_sheet",
        target=str(sheet),
        size={"width": 20},
        position=position,
    )
    root = parse_file(sheet).root
    assert root.head == "kicad_wks"
    polygon = root.find("polygon")
    assert polygon is not None
    pos = polygon.find("pos")
    assert pos is not None
    assert [a.value for a in pos.atoms()] == ["10", "10", "rbcorner"]
    rings = [
        [(p.get_float(0) or 0, p.get_float(1) or 0) for p in pts.find_all("xy")]
        for pts in polygon.find_all("pts")
    ]
    xs = [x for r in rings for x, _ in r]
    ys = [y for r in rings for _, y in r]
    assert (min(xs), max(xs), min(ys), max(ys)) == (-20, 0, -10, 0)
    again = await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="drawing_sheet",
        target=str(sheet),
        size={"width": 5},
        append=True,
    )
    assert len(list(parse_file(sheet).root.find_all("polygon"))) == 2
    assert again["changed"]

    ps = tmp_path / "ring.ps"
    await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="postscript",
        target=str(ps),
        size={"width": 20},
    )
    text = ps.read_text()
    assert text.startswith("%!PS-Adobe")
    assert text.count("showpage") == 1
    assert "%%Pages: 1" in text
    assert "eofill" in text


@pytest.mark.parametrize("fmt", ["PNG", "BMP", "GIF", "TIFF", "JPEG"])
async def test_scn_sc_inv_lib_018(tools: Tools, world: World, tmp_path: Path, fmt: str) -> None:
    image = ring(tmp_path / f"ring.{fmt.lower()}", fmt, dpi=254)
    folder = world.project / "Logos.pretty"
    made = await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="footprint",
        target=str(folder),
        name="Ring",
        size={"dpi": 254},
        layer="F.Cu",
    )
    assert (made["width"], made["height"]) == (10, 5)
    root = parse_file(folder / "Ring.kicad_mod").root
    polys = root.find_all("fp_poly")
    assert polys
    assert all(p.value_of("layer") == "F.Cu" and p.find("net") is None for p in polys)
    error = await tools.fail(
        "convert_image",
        image=str(image),
        output_kind="symbol",
        target=str(world.project / "x.kicad_sym"),
        name="X",
        size={"dpi": 254},
        layer="F.Cu",
    )
    assert (error["kind"], error["field"]) == ("invalid_argument", "layer")


async def test_sizes_and_refusals(tools: Tools, world: World, tmp_path: Path) -> None:
    image = ring(tmp_path / "ring.png")
    common: dict[str, Any] = {"image": str(image), "output_kind": "postscript"}
    target = str(tmp_path / "a.ps")
    error = await tools.fail(
        "convert_image", **common, target=target, size={"width": 4, "height": 4}
    )
    assert error["field"] == "size"
    made = await tools.ok(
        "convert_image", **common, target=target, size={"width": 4, "height": 4}, lock_aspect=False
    )
    assert (made["width"], made["height"]) == (4, 4)
    made = await tools.ok(
        "convert_image", **common, target=target, size={"height": 4}, overwrite=True
    )
    assert (made["width"], made["height"]) == (8, 4)
    error = await tools.fail("convert_image", **common, target=target, size={"height": 4})
    assert error["kind"] == "conflict"
    error = await tools.fail(
        "convert_image", **common, target=str(tmp_path / "a.svg"), size={"height": 4}
    )
    assert error["reason"] == "wrong_suffix"
    (tmp_path / "x.png").write_bytes(b"GIF89a not really")
    error = await tools.fail(
        "convert_image",
        image=str(tmp_path / "x.png"),
        output_kind="postscript",
        target=str(tmp_path / "b.ps"),
        size={"height": 4},
    )
    assert error["reason"] in ("image_damaged", "unsupported_format")
    back = await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="footprint",
        target=str(world.project / "L.pretty"),
        name="B",
        size={"width": 20},
        layer="B.SilkS",
    )
    polygons = [
        [(p.get_float(0) or 0, p.get_float(1) or 0) for p in n.find("pts").find_all("xy")]  # type: ignore[union-attr]
        for n in parse_file(back["path"]).root.find_all("fp_poly")
    ]
    assert covered(polygons, 4, 0) == 0
    assert covered(polygons, -4, 0) == 1
