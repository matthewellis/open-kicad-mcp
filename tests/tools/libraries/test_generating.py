# SPDX-License-Identifier: Apache-2.0
"""generate_footprint: land patterns, grids, through holes and QR codes."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from open_kicad_mcp.kicad.sexpr import Node, parse_file
from tests.helpers import Tools

#: Synthetic fillet goals for the tests. They are not the standard's values: they only prove that
#: the tool computes from whatever checked table the user installs.
OVERRIDE: dict[str, Any] = {
    "source": {"standard": "test table", "table": "synthetic"},
    "levels": ["most", "nominal", "least"],
    "courtyard_excess": [0.6, 0.3, 0.12],
    "families": {
        "chip": {"toe": [0.6, 0.4, 0.2], "heel": [0.1, 0.0, -0.05], "side": [0.05, 0.0, -0.05]},
        "no_lead": {"toe": [0.4, 0.3, 0.2], "heel": [0.0, 0.0, 0.0], "side": [0.05, 0.0, -0.05]},
    },
    "bga_lands": [{"ball": 0.4, "land": 0.35}],
}


def install(tools: Tools, table: dict[str, Any] = OVERRIDE) -> Path:
    folder = tools.data_dir / "standards"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "ipc7351b_land.json"
    path.write_text(json.dumps(table))
    return path


def expected_land(
    span: tuple[float, float],
    terminal: tuple[float, float],
    width: tuple[float, float],
    goals: tuple[float, float, float],
    f: float = 0.05,
    p: float = 0.025,
    grid: float = 0.05,
) -> tuple[float, float, float]:
    """The A-INV-LIB-01 equations, written out again here."""
    toe, heel, side = goals
    s_min, s_max = span[0] - 2 * terminal[1], span[1] - 2 * terminal[0]
    z = span[0] + 2 * toe + math.sqrt((span[1] - span[0]) ** 2 + f * f + p * p)
    g = s_max - 2 * heel - math.sqrt((s_max - s_min) ** 2 + f * f + p * p)
    x = width[0] + 2 * side + math.sqrt((width[1] - width[0]) ** 2 + f * f + p * p)
    return (
        math.ceil(round(z / grid, 6)) * grid,
        math.floor(round(g / grid, 6)) * grid,
        math.ceil(round(x / grid, 6)) * grid,
    )


def nodes(path: Path, head: str) -> list[Node]:
    return list(parse_file(path).root.find_all(head))


CHIP: dict[str, Any] = {
    "body": {"length": 1.6, "width": 0.8, "height": 0.55},
    "lead_length": {"min": 0.2, "max": 0.4},
}


async def test_scn_sc_inv_lib_014(tools: Tools, tmp_path: Path) -> None:
    install(tools)
    library = tmp_path / "Gen.pretty"
    made = await tools.ok("generate_footprint", library=str(library), kind="chip", package=CHIP)
    z, g, x = expected_land((1.6, 1.6), (0.2, 0.4), (0.8, 0.8), (0.4, 0.0, 0.0))
    land = made["land_pattern"]
    assert abs(land["Zmax"] - z) < 0.001
    assert abs(land["Gmin"] - g) < 0.001
    assert abs(land["Xmax"] - x) < 0.001
    one, two = made["pads"]
    assert (one["number"], two["number"]) == ("1", "2")
    assert one["x"] == -two["x"]
    assert one["y"] == two["y"] == 0
    assert abs(one["width"] - (z - g) / 2) < 0.001
    assert abs(two["x"] - (z + g) / 4) < 0.001
    assert abs(one["height"] - x) < 0.001
    # Courtyard: pads and body, grown by the table's nominal excess of 0.3 mm.
    box = made["courtyard"]
    reach_x = max(z / 2, 0.8) + 0.3
    reach_y = max(x / 2, 0.4) + 0.3
    assert box["x2"] >= reach_x - 1e-6
    assert box["x1"] <= -reach_x + 1e-6
    assert box["y2"] >= reach_y - 1e-6
    assert box["y1"] <= -reach_y + 1e-6
    assert box["x2"] < reach_x + 0.011
    assert made["name"] == "CHIP160X80X55N"
    path = Path(made["path"])
    assert path == library / "CHIP160X80X55N.kicad_mod"
    assert [p.get(0) for p in nodes(path, "pad")] == ["1", "2"]
    assert any(n.value_of("layer") == "F.CrtYd" for n in nodes(path, "fp_rect"))
    info = await tools.ok("get_footprint_info", footprint=str(path), include_pads=True)
    assert len(info["pads"]) == 2


async def test_shipped_table_refuses_unchecked_families(tools: Tools, tmp_path: Path) -> None:
    library = str(tmp_path / "Gen.pretty")
    error = await tools.fail("generate_footprint", library=library, kind="chip", package=CHIP)
    assert error["reason"] == "fillet_table_missing"
    assert error["families_available"] == ["gull_wing"]
    # Gull wings above 0.625 mm pitch are in the shipped table.
    soic = {
        "body": {"length": 4.9, "width": 3.9, "height": 1.75},
        "pins": 8,
        "pitch": 1.27,
        "lead_span": {"min": 5.8, "max": 6.2},
        "lead_width": {"min": 0.31, "max": 0.51},
        "lead_length": {"min": 0.4, "max": 1.27},
    }
    made = await tools.ok("generate_footprint", library=library, kind="soic", package=soic)
    z, g, x = expected_land((5.8, 6.2), (0.4, 1.27), (0.31, 0.51), (0.35, 0.35, 0.03))
    land = made["land_pattern"]
    assert (land["Zmax"], land["Gmin"], land["Xmax"]) == pytest.approx((z, g, x), abs=1e-3)
    assert made["name"] == "SOIC127P620X175-8N"
    numbers = [(p["number"], p["x"] < 0, p["y"]) for p in made["pads"]]
    assert numbers[0] == ("1", True, -1.905)
    assert numbers[3] == ("4", True, 1.905)
    assert numbers[4] == ("5", False, 1.905)
    assert numbers[7] == ("8", False, -1.905)


async def test_override_replaces_the_shipped_table(tools: Tools, tmp_path: Path) -> None:
    table = dict(OVERRIDE, families={"gull_wing": {"toe": [1, 1, 1], "heel": [0, 0, 0],
                                                    "side": [0, 0, 0]}})  # fmt: skip
    install(tools, table)
    soic = {
        "body": {"length": 4.9, "width": 3.9},
        "pins": 8,
        "pitch": 1.27,
        "lead_span": {"min": 5.8, "max": 6.2},
        "lead_width": {"min": 0.31, "max": 0.51},
        "lead_length": {"min": 0.4, "max": 1.27},
    }
    made = await tools.ok(
        "generate_footprint", library=str(tmp_path / "G.pretty"), kind="soic", package=soic
    )
    assert made["land_pattern"]["toe"] == 1
    z, _, _ = expected_land((5.8, 6.2), (0.4, 1.27), (0.31, 0.51), (1, 0, 0))
    assert made["land_pattern"]["Zmax"] == pytest.approx(z, abs=1e-3)
    # The override holds no chip row of its own, so the shipped gull wings are not mixed in.
    table = dict(OVERRIDE, families={})
    install(tools, table)
    error = await tools.fail(
        "generate_footprint", library=str(tmp_path / "G.pretty"), kind="soic", package=soic,
        name="other",
    )  # fmt: skip
    assert error["reason"] == "fillet_table_missing"


QFN: dict[str, Any] = {
    "body": {"length": 4, "width": 4, "height": 0.8},
    "pins": 16,
    "pitch": 0.65,
    "lead_width": {"min": 0.25, "max": 0.35},
    "lead_length": {"min": 0.3, "max": 0.5},
    "exposed_pad": {"length": 2.1, "width": 2.1, "paste_grid": {"rows": 3, "cols": 3}},
}


async def test_scn_sc_inv_lib_015(tools: Tools, tmp_path: Path) -> None:
    install(tools)
    library = str(tmp_path / "Gen.pretty")
    qfn = await tools.ok("generate_footprint", library=library, kind="qfn", package=QFN)
    numbered = [p for p in qfn["pads"] if p["number"]]
    assert len(numbered) == 17
    assert numbered[-1]["number"] == "17"
    assert numbered[-1]["width"] == numbered[-1]["height"] == 2.1
    paste = [p for p in qfn["pads"] if p["layers"] == ["F.Paste"]]
    assert len(paste) == 9
    assert sum(p["width"] * p["height"] for p in paste) == pytest.approx(2.1 * 2.1 * 0.5, abs=1e-4)
    assert all(abs(p["x"]) + p["width"] / 2 <= 1.05 + 1e-9 for p in paste)
    assert qfn["name"] == "QFN65P400X400X80-17N"
    # Counter-clockwise from the top of the left side.
    first, fifth = numbered[0], numbered[4]
    assert first["x"] < 0
    assert first["y"] < 0
    assert fifth["y"] > 0
    assert abs(fifth["x"]) < 2

    bga = {
        "body": {"length": 9, "width": 9, "height": 1.2},
        "pins": {"rows": 10, "columns": 10},
        "pitch": 0.8,
        "ball_diameter": 0.4,
        "depopulated": ["A1", "K10"],
    }
    made = await tools.ok("generate_footprint", library=library, kind="bga", package=bga)
    names = [p["number"] for p in made["pads"]]
    assert len(names) == 98
    assert "A1" not in names
    assert "K10" not in names
    assert {n.rstrip("0123456789") for n in names} == set("ABCDEFGHJK")
    assert all(p["width"] == 0.35 and p["shape"] == "circle" for p in made["pads"])

    crowded = dict(QFN, pins=32)
    error = await tools.fail(
        "generate_footprint", library=library, kind="qfn", package=crowded, name="x"
    )
    assert error["kind"] == "invalid_argument"
    assert error["reason"] == "inconsistent"
    narrow = {**bga, "body": {"length": 5, "width": 9}}
    error = await tools.fail("generate_footprint", library=library, kind="bga", package=narrow)
    assert error["kind"] == "invalid_argument"


async def test_bga_without_a_land_table_is_refused(tools: Tools, tmp_path: Path) -> None:
    bga = {
        "body": {"length": 9, "width": 9},
        "pins": {"rows": 10, "columns": 10},
        "pitch": 0.8,
        "ball_diameter": 0.4,
    }
    error = await tools.fail(
        "generate_footprint", library=str(tmp_path / "G.pretty"), kind="bga", package=bga
    )
    assert error["reason"] == "fillet_table_missing"


async def test_through_hole_and_header(tools: Tools, tmp_path: Path) -> None:
    library = str(tmp_path / "Gen.pretty")
    dip = {
        "body": {"length": 9.8, "width": 6.4},
        "pins": 8,
        "pitch": 2.54,
        "row_spacing": 7.62,
        "lead_width": {"min": 0.36, "max": 0.56},
    }
    made = await tools.ok("generate_footprint", library=library, kind="dip", package=dip)
    pads = made["pads"]
    assert pads[0]["shape"] == "rect"
    assert pads[1]["shape"] == "circle"
    assert pads[0]["drill"] == pytest.approx(0.85)  # 0.56 + 0.25, up to 0.05
    assert pads[0]["width"] == pytest.approx(1.35)
    assert (pads[0]["x"], pads[0]["y"]) == (-3.81, -3.81)
    assert (pads[4]["x"], pads[4]["y"]) == (3.81, 3.81)
    header = {"pins": {"rows": 5, "columns": 2}, "drill": 1.0, "pad_diameter": 1.7}
    made = await tools.ok("generate_footprint", library=library, kind="pin_header", package=header)
    assert len(made["pads"]) == 10
    assert made["land_pattern"] is None
    assert made["name"] == "HDR254P2X5N"


async def test_pin1_corner_and_placeholder_model(tools: Tools, tmp_path: Path) -> None:
    install(tools)
    project = tmp_path / "proj"
    project.mkdir()
    (project / "p.kicad_pro").write_text("{}")
    library = project / "Gen.pretty"
    made = await tools.ok(
        "generate_footprint",
        library=str(library),
        kind="qfn",
        package=dict(QFN, pin1="bottom_right"),
        model={"kind": "placeholder_box"},
    )
    first = made["pads"][0]
    assert first["x"] > 0
    assert first["y"] > 0
    assert made["model_path"] == "${KIPRJMOD}/Gen.3dshapes/QFN65P400X400X80-17N.wrl"
    wrl = project / "Gen.3dshapes" / "QFN65P400X400X80-17N.wrl"
    text = wrl.read_text()
    assert text.startswith("#VRML V2.0 utf8")
    assert "Box { size 1.574803 1.574803 0.314961 }" in text
    models = nodes(Path(made["path"]), "model")
    assert [m.get(0) for m in models] == [made["model_path"]]
    error = await tools.fail(
        "generate_footprint", library=str(library), kind="qfn", package=QFN, model={"kind": "none"}
    )
    assert error["kind"] == "conflict"


def rasterise(path: Path, out: Path, scale: int = 8) -> None:
    """Draw the footprint's filled polygons black on white, quiet zone included."""
    polygons = [n for n in nodes(path, "fp_poly") if n.value_of("layer") == "F.SilkS"]
    points = [
        [(p.get_float(0) or 0.0, p.get_float(1) or 0.0) for p in n.find("pts").find_all("xy")]  # type: ignore[union-attr]
        for n in polygons
    ]
    rect = next(n for n in nodes(path, "fp_rect") if n.value_of("layer") == "F.CrtYd")
    start = rect.find("start")
    assert start is not None
    half = -(start.get_float(0) or 0.0)
    size = round(2 * half / 0.5 * scale)
    image = Image.new("L", (size, size), 255)
    draw = ImageDraw.Draw(image)
    for shape in points:
        xs = [(x + half) / 0.5 * scale for x, _ in shape]
        ys = [(y + half) / 0.5 * scale for _, y in shape]
        draw.rectangle((min(xs), min(ys), max(xs) - 1, max(ys) - 1), fill=0)
    image.save(out)


DECODER = """
import CoreImage
import Foundation
let url = URL(fileURLWithPath: CommandLine.arguments[1])
guard let image = CIImage(contentsOf: url) else { exit(2) }
let options = [CIDetectorAccuracy: CIDetectorAccuracyHigh]
let detector = CIDetector(ofType: CIDetectorTypeQRCode, context: nil, options: options)!
for feature in detector.features(in: image) {
    if let code = feature as? CIQRCodeFeature, let text = code.messageString { print(text) }
}
"""


def decode(png: Path, folder: Path) -> str | None:
    """Decode with the operating system's QR reader (Core Image), when there is one."""
    swift = shutil.which("swift")
    if swift is None:
        return None
    script = folder / "decode.swift"
    script.write_text(DECODER)
    try:
        done = subprocess.run(
            [swift, str(script), str(png)], capture_output=True, text=True, timeout=180, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip()


async def test_scn_sc_inv_lib_016(tools: Tools, tmp_path: Path) -> None:
    library = tmp_path / "Gen.pretty"
    qr = {"text": "https://example.org", "module_size": 0.5, "error_correction": "M"}
    made = await tools.ok(
        "generate_footprint", library=str(library), kind="qr_code", package={"qr": qr}
    )
    path = Path(made["path"])
    assert made["pads"] == []
    assert made["land_pattern"] is None
    attr = parse_file(path).root.find("attr")
    assert attr is not None
    assert {a.value for a in attr.atoms()} >= {
        "board_only",
        "exclude_from_bom",
    }
    # Version 2 is 25 modules; the courtyard keeps a 4-module quiet zone around it.
    assert made["courtyard"]["x2"] == pytest.approx((25 / 2 + 4) * 0.5)
    png = tmp_path / "qr.png"
    rasterise(path, png)
    text = decode(png, tmp_path)
    if text is None:
        pytest.skip("No QR decoder on this machine")
    assert text == "https://example.org"


async def test_qr_over_capacity(tools: Tools, tmp_path: Path) -> None:
    qr = {"text": "x" * 2400, "error_correction": "M"}
    error = await tools.fail(
        "generate_footprint", library=str(tmp_path / "G.pretty"), kind="qr_code", package={"qr": qr}
    )
    assert error["kind"] == "invalid_argument"
    assert error["capacity"] == 2331


FPC: dict[str, Any] = {
    "pins": 6,
    "pitch": 1.0,
    "lead_width": {"min": 0.3, "max": 0.4},
    "lead_length": {"min": 0.8, "max": 1.0},
    "mount_pads": {"width": 1.8, "height": 2.2, "x": 4.6, "y": 2.0},
}


async def test_fpc_has_contacts_and_mount_pads(tools: Tools, tmp_path: Path) -> None:
    library = str(tmp_path / "G.pretty")
    made = await tools.ok("generate_footprint", library=library, kind="fpc", package=FPC)
    numbers = [p["number"] for p in made["pads"]]
    assert numbers == ["1", "2", "3", "4", "5", "6", "MP", "MP"]
    assert made["pads"][0]["width"] == pytest.approx(0.3 + 2 * 0.03 + 0.05)
    assert made["pads"][-1]["x"] == 4.6
    fine = dict(FPC, pitch=0.5)
    error = await tools.fail("generate_footprint", library=library, kind="fpc", package=fine)
    assert error["reason"] == "fillet_table_missing"


async def test_generated_footprints_pass_the_checker(tools: Tools, tmp_path: Path) -> None:
    install(tools)
    library = str(tmp_path / "G.pretty")
    vias = dict(QFN["exposed_pad"], vias={"rows": 2, "cols": 2, "drill": 0.3})
    qfn = dict(QFN, exposed_pad=vias)
    await tools.ok("generate_footprint", library=library, kind="qfn", package=qfn)
    await tools.ok("generate_footprint", library=library, kind="chip", package=CHIP)
    header = {"pins": {"rows": 3, "columns": 2}, "drill": 1.0}
    await tools.ok("generate_footprint", library=library, kind="pin_header", package=header)
    qr = {"qr": {"text": "OKM"}}
    await tools.ok("generate_footprint", library=library, kind="qr_code", package=qr)
    result = await tools.ok("check_library_item", kind="footprint", library=library)
    assert result["items_checked"] == 4
    assert [f for f in result["findings"] if f["severity"] != "info"] == []
