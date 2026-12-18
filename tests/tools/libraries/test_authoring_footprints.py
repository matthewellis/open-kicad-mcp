# SPDX-License-Identifier: Apache-2.0
"""New footprints, picture footprints and 3D model import."""

from __future__ import annotations

import itertools
import os
import zlib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad import tracing
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

from .conftest import World

PADS = [
    {"number": "1", "type": "smd", "x": -0.5, "y": 0, "width": 0.6, "height": 0.5},
    {"number": "2", "type": "smd", "x": 0.5, "y": 0, "width": 0.6, "height": 0.5},
]


def edges(box: dict[str, float]) -> tuple[float, ...]:
    return tuple(box[k] for k in ("x_min", "y_min", "x_max", "y_max"))


def on_layer(root: Node, layer: str) -> list[Node]:
    return [n for n in root.nodes() if n.value_of("layer") == layer and n.head.startswith("fp_")]


def points(node: Node) -> list[tuple[float, float]]:
    pts = node.find("pts")
    assert pts is not None
    return [(p.get_float(0) or 0, p.get_float(1) or 0) for p in pts.find_all("xy")]


async def test_scn_sc_lib_055(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "new/T.pretty"
    made = await tools.ok("create_footprint", library=str(library), name="R_test", pads=PADS)
    assert made["path"] == str(library.resolve() / "R_test.kicad_mod")
    assert (made["pad_count"], made["attributes"], made["pin1_pad"]) == (2, ["smd"], "1")
    assert edges(made["courtyard"]["bbox"]) == (-1.05, -0.5, 1.05, 0.5)
    assert (made["courtyard"]["clearance"], made["courtyard"]["rule"]) == (0.25, "default")
    assert edges(made["silkscreen_bbox"]) == (-0.95, -0.4, 0.95, 0.4)
    assert edges(made["fab_bbox"]) == (-0.8, -0.25, 0.8, 0.25)
    assert made["changed"]
    assert made["pin1_marked"]
    assert made["format_version"] == 20260206

    root = parse_file(made["path"]).root
    (fab,) = on_layer(root, "F.Fab")
    assert points(fab) == [(-0.8, -0.05), (-0.6, -0.25), (0.8, -0.25), (0.8, 0.25), (-0.8, 0.25)]
    _, dot = on_layer(root, "F.SilkS")
    center = dot.find("center")
    assert dot.head == "fp_circle"
    assert center is not None
    assert (center.get_float(0), center.get_float(1)) == (-1.35, 0)
    texts = {p.get(0): (p.get(1), p.value_of("layer")) for p in root.find_all("property")}
    assert texts["Reference"] == ("REF**", "F.SilkS")
    assert texts["Value"] == ("R_test", "F.Fab")
    uuids = [n.get(0) for n in root.walk() if n.head == "uuid"]
    assert len(uuids) == len(set(uuids)) > 6


@pytest.mark.parametrize(
    ("extra", "clearance", "rule"),
    [
        ({"hole": True}, 0.5, "thru_hole"),
        ({"package_type": "bga"}, 1.0, "package_type"),
        ({"body_width": 1.0, "body_height": 0.5}, 0.15, "small_body"),
        ({"courtyard_clearance": 0.3, "package_type": "bga"}, 0.3, "explicit"),
        ({"courtyard_clearance": 0}, 0, "explicit"),
    ],
)
async def test_scn_sc_lib_056(
    tools: Tools, tmp_path: Path, extra: dict[str, Any], clearance: float, rule: str
) -> None:
    pads = PADS
    if extra.pop("hole", False):
        pads = [{**PADS[0], "type": "thru_hole", "drill": 0.3}]
    made = await tools.ok(
        "create_footprint", library=str(tmp_path / "T.pretty"), name="X", pads=pads, **extra
    )
    assert (made["courtyard"]["clearance"], made["courtyard"]["rule"]) == (clearance, rule)


async def test_scn_sc_lib_057(tools: Tools, tmp_path: Path) -> None:
    pad = {"number": "1", "type": "smd", "x": 0, "y": 0, "width": 2, "height": 0.5}
    made = await tools.ok(
        "create_footprint",
        library=str(tmp_path / "T.pretty"),
        name="X",
        pads=[{**pad, "rotation": 450}],
    )
    assert edges(made["courtyard"]["bbox"]) == (-0.5, -1.25, 0.5, 1.25)
    node = parse_file(made["path"]).root.find("pad")
    assert node is not None
    assert (at := node.find("at")) is not None
    assert at.get(2) == "90"


BAD_PADS: list[tuple[str, dict[str, Any]]] = [
    ("pads[0].height", {"height": None}),
    ("pads[0].layers[0]", {"layers": ["In1.Cu"]}),
    ("pads[0].layers", {"layers": []}),
    ("pads[0].roundrect_rratio", {"shape": "roundrect", "roundrect_rratio": 0.7}),
    ("pads[0].roundrect_rratio", {"roundrect_rratio": 0.2}),
    ("pads[0].drill", {"type": "thru_hole"}),
    ("pads[0].drill", {"drill": 0.3}),
    ("pads[0].width", {"width": 0}),
]


@pytest.mark.parametrize(("field", "change"), BAD_PADS)
async def test_scn_sc_lib_058(
    tools: Tools, tmp_path: Path, field: str, change: dict[str, Any]
) -> None:
    pad = {k: v for k, v in {**PADS[0], **change}.items() if v is not None}
    library = tmp_path / "T.pretty"
    arguments = {"library": str(library), "name": "X", "pads": [pad], "overwrite": True}
    error = await tools.fail("create_footprint", **arguments)
    assert (error["kind"], error["field"]) == ("invalid_argument", field)
    assert not library.exists()
    made = await tools.ok("create_footprint", **{**arguments, "pads": PADS})
    before = Path(made["path"]).read_bytes()
    await tools.fail("create_footprint", **arguments)
    assert Path(made["path"]).read_bytes() == before


async def test_scn_sc_lib_059(tools: Tools, tmp_path: Path) -> None:
    arguments = {"library": str(tmp_path / "T.pretty"), "name": "X", "pads": PADS}
    first = await tools.ok("create_footprint", **arguments)
    before = Path(first["path"]).read_bytes()
    error = await tools.fail("create_footprint", **arguments)
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    error = await tools.fail(
        "create_footprint", **arguments, overwrite=True, expected_revision="sha256:0"
    )
    assert (error["kind"], error["reason"]) == ("conflict", "revision_mismatch")
    assert Path(first["path"]).read_bytes() == before
    again = await tools.ok(
        "create_footprint", **arguments, overwrite=True, expected_revision=first["revision"]
    )
    assert again["revision"] != first["revision"]


async def test_scn_sc_lib_060(tools: Tools, tmp_path: Path) -> None:
    made = await tools.ok(
        "create_footprint",
        library=str(tmp_path / "T.pretty"),
        name="X",
        pads=PADS,
        courtyard={"x1": 2, "y1": 2, "x2": -2, "y2": -2},
        silkscreen={"x1": -1.5, "y1": -1, "x2": 1.5, "y2": 1, "stroke_width": 0.2},
        fab="none",
        models=[{"path": "${KICAD10_3DMODEL_DIR}/x.step", "rotate": {"z": 90}}],
    )
    assert edges(made["courtyard"]["bbox"]) == (-2, -2, 2, 2)
    assert made["fab_bbox"] is None
    assert not made["pin1_marked"]
    assert made["model_count"] == 1
    root = parse_file(made["path"]).root
    (silk,) = on_layer(root, "F.SilkS")
    stroke = silk.find("stroke")
    assert stroke is not None
    assert stroke.value_of("width") == "0.2"
    assert not on_layer(root, "F.Fab")
    info = await tools.ok("get_footprint_info", footprint=made["path"], include_pads=True)
    (model,) = info["models"]
    assert model["offset"] == {"x": 0, "y": 0, "z": 0}
    assert model["scale"] == {"x": 1, "y": 1, "z": 1}
    assert model["rotate"] == {"x": 0, "y": 0, "z": 90}
    assert info["pads"][0]["layers"] == ["F.Cu", "F.Paste", "F.Mask"]


async def test_scn_sc_lib_072(tools: Tools, tmp_path: Path) -> None:
    for library in (str(tmp_path / "Lib"), str(tmp_path / "Lib.kicad_sym"), "/Lib"):
        error = await tools.fail("create_footprint", library=library, name="X", pads=PADS)
        assert (error["kind"], error["field"]) == ("invalid_argument", "library")
    assert not list(tmp_path.glob("Lib*"))
    error = await tools.fail("create_footprint", library="/L.pretty", name="X", pads=PADS)
    assert error["kind"] == "path_not_allowed"


async def test_create_footprint_rules(tools: Tools, tmp_path: Path, world: World) -> None:
    library = tmp_path / "T.pretty"

    async def create(name: str, **arguments: Any) -> dict[str, Any]:
        return await tools.ok("create_footprint", library=str(library), name=name, **arguments)

    empty = await create("Empty", pads=[])
    assert empty["attributes"] == []
    assert empty["pin1_pad"] is None
    assert empty["courtyard"] is empty["silkscreen_bbox"] is empty["fab_bbox"] is None

    # Pin 1 on the right at the bottom: the dot and the cut follow it, and the body sets fab.
    hole = {"type": "thru_hole", "width": 1.5, "height": 1.5, "drill": {"w": 0.6, "h": 1}}
    places = enumerate(itertools.product((-2.5, 2.5), (-1, 1)), 1)
    pads = [{**hole, "number": str(5 - n), "x": x, "y": y} for n, (x, y) in places]
    big = await create("Dip", pads=pads, body_width=8, body_height=6, tags=["a", "b"])
    assert big["attributes"] == ["through_hole"]
    assert edges(big["courtyard"]["bbox"]) == (-4.5, -3.5, 4.5, 3.5)
    root = parse_file(big["path"]).root
    (fab,) = on_layer(root, "F.Fab")
    assert (4, 2) in points(fab)
    assert (3, 3) in points(fab)
    assert len(points(fab)) == 5
    center = on_layer(root, "F.SilkS")[1].find("center")
    assert center is not None
    assert (center.get_float(0), center.get_float(1)) == (3.8, 1)
    pad = root.find("pad")
    assert pad is not None
    assert pad.get(2) == "circle"
    assert root.value_of("tags") == "a b"

    for name in ("", "..", "a/b", "a:b", "x\n", "n" * 201):
        error = await tools.fail("create_footprint", library=str(library), name=name, pads=PADS)
        assert error["field"] == "name"
    for field, change in {
        "body_height": {"body_width": 1},
        "attributes": {"attributes": ["smd", "through_hole"]},
        "models[0].path": {"models": [{"path": ""}]},
        "models[0].offset.x": {"models": [{"path": "a", "offset": {"x": float("inf")}}]},
    }.items():
        error = await tools.fail(
            "create_footprint", library=str(library), name="Y", pads=PADS, **change
        )
        assert error["field"] == field

    old = world.root / "Old.pretty"
    world.footprint(old / "a.kicad_mod")
    text = (old / "a.kicad_mod").read_text()
    (old / "a.kicad_mod").write_text(text.replace("20260206", "20241229"))
    made = await tools.ok("create_footprint", library=str(old), name="b", pads=PADS)
    assert made["format_version"] == 20241229
    assert [w["code"] for w in made["warnings"]] == ["kicad9_format"]
    world.footprint(old / "c.kicad_mod")
    made = await tools.ok("create_footprint", library=str(old), name="d", pads=PADS)
    assert made["format_version"] == 20260206
    assert not made["warnings"]


# Pictures


def picture(path: Path, size: tuple[int, int] = (100, 50), hole: bool = True) -> Path:
    """Black with a white square hole, on a white ground with a margin."""
    image = Image.new("L", (size[0] + 20, size[1] + 20), 255)
    image.paste(0, (10, 10, 10 + size[0], 10 + size[1]))
    if hole:
        image.paste(255, (30, 20, 50, 40))
    image.save(path, "PNG")
    return path


def inside(polygon: list[tuple[float, float]], x: float, y: float) -> bool:
    result = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            result = not result
    return result


async def test_scn_sc_lib_071(tools: Tools, tmp_path: Path) -> None:
    image = picture(tmp_path / "logo.dat", (100, 50))
    common: dict[str, Any] = {"library": str(tmp_path / "T.pretty"), "width": 10}
    made = await tools.ok("create_footprint_from_image", image=str(image), name="Logo", **common)
    assert (made["width"], made["height"]) == (10, 5)
    assert (made["polygon_count"], made["vertex_count"]) == (4, 16)
    root = parse_file(made["path"]).root
    polygons = [points(n) for n in on_layer(root, "F.SilkS")]

    def covered(shapes: list[list[tuple[float, float]]], x: float, y: float) -> int:
        return sum(inside(p, x, y) for p in shapes)

    assert covered(polygons, -2, 0) == 0  # the hole
    assert [covered(polygons, x, y) for x, y in ((2, 0), (-4, 0), (-2, 2), (-2, -2))] == [1] * 4
    attributes = root.find("attr")
    assert attributes is not None
    assert [a.value for a in attributes.atoms()] == [
        "board_only",
        "exclude_from_pos_files",
        "exclude_from_bom",
    ]
    info = await tools.ok("get_footprint_info", footprint=made["path"])
    assert info["attributes"]["board_only"]
    assert info["pad_count"] == 0

    back = await tools.ok(
        "create_footprint_from_image", image=str(image), name="Back", layer="B.SilkS", **common
    )
    polygons = [points(n) for n in on_layer(parse_file(back["path"]).root, "B.SilkS")]
    assert covered(polygons, 2, 0) == 0
    assert covered(polygons, -2, 0) == 1

    Image.new("L", (10, 10), 255).save(tmp_path / "white.png")
    error = await tools.fail(
        "create_footprint_from_image", image=str(tmp_path / "white.png"), name="W", **common
    )
    assert (error["kind"], error["reason"]) == ("invalid_argument", "no_ink")
    assert "threshold" in error["hint"]
    assert "invert" in error["hint"]

    clear = Image.new("RGBA", (40, 20), (255, 255, 255, 0))
    clear.paste((255, 255, 255, 255), (0, 0, 20, 20))
    clear.save(tmp_path / "clear.png")
    light = await tools.ok(
        "create_footprint_from_image",
        image=str(tmp_path / "clear.png"),
        name="Light",
        invert=True,
        **common,
    )
    assert (light["width"], light["height"], light["polygon_count"]) == (10, 10, 1)


async def test_image_limits(tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def error(path: Path, **arguments: Any) -> dict[str, Any]:
        arguments = {"width": 10, "name": "X", **arguments}
        library = str(tmp_path / "T.pretty")
        return await tools.fail(
            "create_footprint_from_image", image=str(path), library=library, **arguments
        )

    assert (await error(tmp_path / "none.png"))["kind"] == "not_found"
    for kind in ("gif", "bmp", "tiff"):
        Image.new("L", (4, 4)).save(tmp_path / f"x.{kind}")
        assert (await error(tmp_path / f"x.{kind}"))["reason"] == "unsupported_format"
    whole = picture(tmp_path / "whole.png").read_bytes()
    (tmp_path / "cut.png").write_bytes(whole[: len(whole) // 2])
    assert (await error(tmp_path / "cut.png"))["reason"] == "image_damaged"

    # The header alone is enough to refuse an image: this one has no pixel data.
    header = bytearray(whole)
    header[16:24] = (4001).to_bytes(4, "big") + (4000).to_bytes(4, "big")
    header[29:33] = zlib.crc32(bytes(header[12:29])).to_bytes(4, "big")
    (tmp_path / "huge.png").write_bytes(header)
    assert (await error(tmp_path / "huge.png"))["reason"] == "image_too_large"
    monkeypatch.setattr(tracing, "MAX_FILE_BYTES", 100)
    assert (await error(tmp_path / "whole.png"))["reason"] == "image_too_large"
    monkeypatch.undo()

    assert (await error(tmp_path / "whole.png", width=1e-5))["reason"] == "too_small"
    tall = picture(tmp_path / "tall.png", (1, 50), hole=False)
    assert (await error(tall, width=100))["reason"] == "too_high"
    assert (await error(tall, width=0))["field"] == "width"
    assert (await error(tall, name="a/b"))["field"] == "name"
    monkeypatch.setattr(tracing, "MAX_RUNS", 10)
    assert (await error(tmp_path / "whole.png"))["reason"] == "image_too_complex"


def traced(rows: list[str]) -> list[list[tuple[float, float]]]:
    image = Image.new("L", (len(rows[0]), len(rows)), 255)
    for y, row in enumerate(rows):
        for x, mark in enumerate(row):
            if mark == "#":
                image.putpixel((x, y), 0)
    return tracing.trace(image, len(rows[0]), mirror=False).polygons


def test_tracing_splits_at_branches_and_corners() -> None:
    assert len(traced(["#.", ".#"])) == 2  # pixels that only touch at a corner stay apart
    assert len(traced(["#.#", "###"])) == 3
    assert len(traced(["###", "#.#", "###"])) == 4
    diagonal = traced(["##......", ".##.....", "..##....", "...##...", "....##..", "......##"])
    assert len(diagonal) == 2
    long = traced(["#" * 5] * 1900)
    assert len(long[0]) == 4


def test_ink_is_exact_for_16_bit_grey() -> None:
    image = Image.frombytes("I;16", (3, 1), b"\x00\x00\x01\x00\xff\xff")
    image.info["transparency"] = 1
    assert tracing.ink_mask(image, 128, False).tobytes() == b"\xff\x00\x00"
    with pytest.raises(OkmError):
        tracing.trace(Image.new("RGBA", (4, 4)), 1, mirror=False, invert=True)


# 3D models


async def test_scn_sc_lib_070(tools: Tools, tmp_path: Path) -> None:
    project = tmp_path / "demo"
    project.mkdir()
    (project / "demo.kicad_pro").write_text("{}")
    source = tmp_path / "x/part.STEP"
    source.parent.mkdir()
    source.write_bytes(b"ISO-10303-21;")
    os.utime(source, (1e9, 1e9))
    arguments = {"model": str(source), "project": str(project)}
    made = await tools.ok("import_3d_model", **arguments)
    copy = project.resolve() / "demo.3dshapes/part.STEP"
    assert made["destination"] == str(copy)
    assert made["dest_dir"] == str(copy.parent)
    assert made["model_path"] == "${KIPRJMOD}/demo.3dshapes/part.STEP"
    assert made["copied"]
    assert made["bytes"] == 13
    assert copy.read_bytes() == source.read_bytes()
    assert copy.stat().st_mtime == 1e9

    error = await tools.fail("import_3d_model", **arguments)
    assert (error["kind"], error["reason"]) == ("conflict", "exists")
    source.write_bytes(b"new")
    assert (await tools.ok("import_3d_model", **arguments, overwrite=True))["bytes"] == 3
    again = await tools.ok("import_3d_model", model=str(copy), project=str(project))
    assert not again["copied"]

    (tmp_path / "x/part.obj").write_bytes(b"")
    error = await tools.fail(
        "import_3d_model", model=str(tmp_path / "x/part.obj"), project=str(project)
    )
    assert error["kind"] == "invalid_argument"
    assert ".step" in error["allowed"]

    elsewhere = await tools.ok(
        "import_3d_model", **arguments, dest_dir="3d/new", new_name="renamed"
    )
    assert elsewhere["model_path"] == "${KIPRJMOD}/3d/new/renamed.STEP"
    outside = await tools.ok("import_3d_model", **arguments, dest_dir=str(tmp_path / "shared"))
    assert outside["model_path"] == str(tmp_path.resolve() / "shared/part.STEP")
    for change, expected in (
        ({"model": str(tmp_path / "none.step")}, "not_found"),
        ({"model": str(project / "a.step")}, "not_found"),
        ({"project": str(tmp_path / "x")}, "not_found"),
        ({"project": str(source)}, "invalid_argument"),
        ({"new_name": "a.wrl"}, "invalid_argument"),
        ({"new_name": "../a"}, "invalid_argument"),
        ({"dest_dir": "/elsewhere"}, "path_not_allowed"),
    ):
        assert (await tools.fail("import_3d_model", **{**arguments, **change}))["kind"] == expected
