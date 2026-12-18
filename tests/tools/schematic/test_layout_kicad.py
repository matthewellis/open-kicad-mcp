# SPDX-License-Identifier: Apache-2.0
"""The sch_layout tools with a real kicad-cli."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from tests.helpers import _Request

from .builder import Design
from .conftest import KiCadTools
from .edit_support import broken_rules, netlist, nets
from .test_layout import off_grid_sheet, read, resistor

pytestmark = pytest.mark.kicad

Json = dict[str, Any]


async def call(tools: KiCadTools, name: str, /, **arguments: Any) -> tuple[Json, list[Any]]:
    """The result with the pictures or texts that follow the JSON."""
    from mcp.types import CallToolRequestParams

    params = CallToolRequestParams(name=name, arguments=arguments)
    result = await tools.server.call_tool(_Request(), params)  # pyright: ignore[reportArgumentType]
    assert not result.is_error, result.structured_content
    assert result.structured_content is not None
    return result.structured_content, list(result.content[1:])


def picture(block: Any) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(block.data))).convert("RGB")


def one_sheet(folder: Path, major: int) -> str:
    design = Design(folder, name="sheet", project=False, major=major)
    resistor(design.root, "R1", (100, 100))
    return str(design.write())


async def test_scn_sc_sch_529_render(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    path = one_sheet(tmp_path / "d", kicad_tools.major)
    body, content = await call(kicad_tools, "render_schematic", schematic=path, width_px=800)
    assert (body["width_px"], body["height_px"]) == (800, 566)
    assert body["page"] == {"width": 297.0, "height": 210.01}
    assert body["path"] is None
    assert picture(content[0]).size == (800, 566)
    assert "resvg" in body["renderer"]
    assert "kicad-cli" in body["renderer"]

    error = await kicad_tools.fail("render_schematic", schematic=path, width_px=5000)
    assert error["kind"] == "invalid_argument"
    body = await kicad_tools.ok("render_schematic", schematic=path, width_px=800, height_px=300)
    assert body["height_px"] == 300
    assert body["width_px"] == 424

    body, content = await call(
        kicad_tools, "render_schematic", schematic=path, format="svg", inline=False
    )
    assert content == []
    assert body["width_px"] is None
    svg = Path(body["path"]).read_text()
    assert svg.rstrip().endswith("</svg>")
    assert len(svg.encode()) == body["bytes"]

    target = tmp_path / "pictures" / "sheet.png"
    target.parent.mkdir()
    body = await kicad_tools.ok(
        "render_schematic", schematic=path, width_px=400, output=str(target), monochrome=True
    )
    assert body["path"] == str(target)
    with Image.open(target) as image:
        assert image.size == (400, 283)
        colours = image.convert("RGB").getcolors(400 * 283) or []
    assert all(max(c) - min(c) <= 2 for _, c in colours if isinstance(c, tuple))  # greys only
    assert sorted(p.name for p in Path(path).parent.iterdir()) == ["sheet.kicad_sch"]
    error = await kicad_tools.fail(
        "render_schematic", schematic=path, output=str(tmp_path / "a.svg")
    )
    assert error["kind"] == "invalid_argument"


async def test_transparent_pictures_have_no_background(
    kicad_tools: KiCadTools, tmp_path: Path
) -> None:
    path = one_sheet(tmp_path / "d", kicad_tools.major)
    _, content = await call(
        kicad_tools, "render_schematic", schematic=path, width_px=200, background="transparent"
    )
    image = Image.open(io.BytesIO(base64.b64decode(content[0].data)))
    assert image.mode == "RGBA"
    assert image.getpixel((1, 1)) == (0, 0, 0, 0)


async def test_scn_sc_sch_530_region_and_instances(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    root, child = design.root, design.sheet("child.kicad_sch")
    resistor(root, "R1", (100, 100))
    child.symbol("RES", ("R21", "R34"), (100, 100))
    child.field("Reference", (104, 100), 0, "left")
    child.field("Value", (104, 103), 0, "left")
    boxes = [
        root.box("A", child, (150, 50), page="2"),
        root.box("B/C", child, (150, 90), page="3"),
    ]
    path = str(design.write())

    region = {"x1": 110, "y1": 110, "x2": 90, "y2": 90}
    body, content = await call(
        kicad_tools, "render_schematic", schematic=path, region=region, width_px=400
    )
    assert (body["width_px"], body["height_px"]) == (400, 400)
    crop = picture(content[0])
    paper = crop.getpixel((5, 5))
    # The body of the resistor is from 98.98 to 101.02 mm, and nothing else is near the edge.
    assert crop.getpixel((200, 200)) == paper
    row = [x for x in range(400) if crop.getpixel((x, 200)) != paper]
    assert 175 <= min(row) <= 185
    assert 215 <= max(row) <= 225
    assert all(crop.getpixel((x, 395)) == paper for x in range(400))

    flat = {"x1": 90, "y1": 90, "x2": 90, "y2": 100}
    error = await kicad_tools.fail("render_schematic", schematic=path, region=flat)
    assert error["reason"] == "region_empty"
    off = {"x1": 400, "y1": 400, "x2": 500, "y2": 500}
    error = await kicad_tools.fail("render_schematic", schematic=path, region=off)
    assert error["reason"] == "region_off_page"

    seen: list[str] = []
    for key, name in zip(boxes, ("R21", "R34"), strict=True):
        body, content = await call(
            kicad_tools,
            "render_schematic",
            schematic=str(tmp_path / "p/child.kicad_sch"),
            sheet_instance_path=f"/{root.uuid}/{key}",
            format="svg",
        )
        assert f"<desc>{name}</desc>" in content[0].text
        assert not body["warnings"]
        seen.append(content[0].text)
    assert "<desc>R34</desc>" not in seen[0]
    error = await kicad_tools.fail(
        "render_schematic", schematic=path, sheet_instance_path="/nowhere"
    )
    assert error["kind"] == "not_found"


async def test_scn_sc_inv_sch_046_highlighted_nets(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    root = design.root
    resistor(root, "R1", (100, 100))
    resistor(root, "R2", (100, 120))
    wire = root.wire((100, 103.81), (100, 116.19))
    label = root.label("MID", (100, 110), 0, "left bottom")
    path = str(design.write())
    body, content = await call(
        kicad_tools,
        "render_schematic",
        schematic=path,
        format="svg",
        highlight_nets=["MID", "NOPE"],
    )
    assert body["unknown_nets"] == ["NOPE"]
    [net] = body["highlighted"]
    assert net["net"] == "MID"
    assert {i["uuid"] for i in net["items"] if i["type"] != "pin"} == {wire, label}
    assert {(i["reference"], i["pin"]) for i in net["items"] if i["type"] == "pin"} == {
        ("R1", "2"),
        ("R2", "1"),
    }
    marked = content[0].text.split('<g id="highlight"')[1]
    assert "#ff7f00" in marked
    assert "<desc>MID</desc>" in marked
    region = {"x1": 90, "y1": 90, "x2": 110, "y2": 130}
    _, content = await call(
        kicad_tools,
        "render_schematic",
        schematic=path,
        highlight_nets=["MID"],
        region=region,
        width_px=200,
    )
    red, green, blue = picture(content[0]).getpixel((100, 190))  # type: ignore[misc]
    assert (red, green, blue) == (255, 127, 0)


async def test_scn_sc_sch_531_visual_baseline(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=kicad_tools.major)
    resistor(design.root, "R1", (100, 100))
    path = str(design.write())
    assert (await kicad_tools.ok("compare_visual_baseline", schematic=path))[
        "status"
    ] == "no_baseline"

    saved = await kicad_tools.ok("set_visual_baseline", schematic=path, width_px=800)
    folder = tmp_path / "p/.okm/baselines"
    assert saved["baseline_png"] == str(folder / "p.png")
    assert not saved["replaced"]
    assert (saved["width_px"], saved["height_px"]) == (800, 566)
    facts = json.loads((folder / "p.json").read_bytes())
    assert (facts["width"], facts["sheet"]) == (800, "p.kicad_sch")

    body = await kicad_tools.ok("compare_visual_baseline", schematic=path)
    assert (body["status"], body["changed_pixels"]) == ("PASS", 0)
    assert body["changed_bbox_px"] is None
    assert not body["source_changed_since_baseline"]
    assert body["total_pixels"] == 800 * 566
    assert body["content_pixels"] > 0

    edit = (
        '(text "CHANGED" (exclude_from_sim no) (at 60 60 0) (effects (font (size 12 12) '
        '(thickness 2)) (justify left bottom)) (uuid "5f0b6c1e-0000-4a0c-9d55-0000000000aa"))'
    )
    text = Path(path).read_text()
    end = text.rindex(")")
    Path(path).write_text(f"{text[:end]}\t{edit}\n)\n")
    diff = tmp_path / "diff.png"
    body, content = await call(
        kicad_tools,
        "compare_visual_baseline",
        schematic=path,
        inline_current=True,
        diff_output=str(diff),
    )
    assert body["status"] == "DRIFT"
    assert body["changed_pct_of_content"] > 2
    assert body["source_changed_since_baseline"]
    assert body["warnings"] == []
    box, scale = body["changed_bbox_px"], 800 / 297
    assert abs(box["x0"] - 60 * scale) < 8
    assert abs(box["y1"] - 60 * scale) < 12
    assert picture(content[0]).size == (800, 566)
    with Image.open(diff) as image:
        assert any(c == (255, 0, 0, 255) for _, c in image.getcolors(800 * 566) or [])
    loose = await kicad_tools.ok("compare_visual_baseline", schematic=path, threshold_pct=100)
    assert loose["status"] == "PASS"

    (folder / "p.json").write_text("{}")
    error = await kicad_tools.fail("compare_visual_baseline", schematic=path)
    assert (error["kind"], error["reason"]) == ("invalid_argument", "baseline_metadata_incomplete")
    assert (await kicad_tools.ok("set_visual_baseline", schematic=path))["replaced"]


async def test_tidying_keeps_the_netlist(kicad_tools: KiCadTools, tmp_path: Path) -> None:
    """Each tool that writes, judged by KiCad's own netlist."""
    design, root = off_grid_sheet(tmp_path / "d")
    design.major = kicad_tools.major
    resistor(root, "R2", (101.6, 50.8), rotation=90)
    resistor(root, "R3", (101.6, 53.34), rotation=90)
    for text, x, y in (("AAAA", 97.79, 50.8), ("BBBB", 97.79, 53.34), ("CCCC", 105.41, 50.8)):
        root.label(
            text, (x, y), 0 if x < 100 else 180, "left bottom" if x < 100 else "right bottom"
        )
    root.label("AAAA", (51, 38.1), 0, "left bottom")
    path = str(design.write())
    before = nets(await netlist(kicad_tools, Path(path)))

    body = await kicad_tools.ok("lint_schematic_offgrid", schematic=path, fix=True)
    assert body["fixed"] == 6
    assert nets(await netlist(kicad_tools, Path(path))) == before
    body = await kicad_tools.ok("lint_schematic_cosmetic", schematic=path)
    assert body["counts"] == {"hide_pin_names": 1, "orient_labels": 3}
    plan = await kicad_tools.ok("suggest_schematic_declutter", schematic=path)
    await kicad_tools.ok(
        "suggest_schematic_declutter",
        schematic=path,
        dry_run=False,
        expected_plan_revision=plan["plan_revision"],
    )
    assert (await kicad_tools.ok("autoplace_schematic_fields", schematic=path))["moved_count"] > 0
    assert nets(await netlist(kicad_tools, Path(path))) == before
    assert "endpoint_off_grid" not in await broken_rules(kicad_tools, Path(path))
    _, content = await call(kicad_tools, "render_schematic", schematic=path, format="svg")
    labels = {n.value_of("uuid"): n.get(0) for n in read(path).find_all("label")}
    assert all(f"<desc>{text}</desc>" in content[0].text for text in labels.values())
