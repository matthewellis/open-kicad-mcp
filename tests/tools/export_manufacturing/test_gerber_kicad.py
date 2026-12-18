# SPDX-License-Identifier: Apache-2.0
"""The gerber toolset on files that kicad-cli 9 and 10 export from the fixture board."""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.sexpr import build, parse_file
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools
from tests.png import Png, read_png

pytestmark = pytest.mark.kicad

TOP, BOTTOM, OUTLINE = "board-F_Cu.gtl", "board-B_Cu.gbl", "board-Edge_Cuts.gm1"
VIA = (124.0, 100.0)
TRACK_WIDTH, TRACK_LENGTH = 0.25, 7.0


def export(
    install: SandboxInstall,
    root: Path,
    name: str,
    *,
    via: tuple[float, float] = VIA,
    track_y: float = 97,
    drill: tuple[str, ...] = (),
) -> Path:
    """Export the divider board with one added via and one added track on F.Cu."""
    major = int(install.version.split(".")[0])
    board = write_divider_project(root / f"{name}-project", major=major, name="board").board
    document = parse_file(board)
    tail = document.root.find("embedded_fonts")
    assert tail is not None
    net = build("net", 0) if major == 9 else None
    ids = ("6f0c0a34-3d1b-4a55-9a43-6f0f3d2b0001", "6f0c0a34-3d1b-4a55-9a43-6f0f3d2b0002")
    document.root.insert_before(
        tail,
        build(
            "via", build("at", *via), build("size", 0.6), build("drill", 0.3),
            build("layers", "F.Cu", "B.Cu"), net, build("uuid", ids[0]),
        ),
    )  # fmt: skip
    document.root.insert_before(
        tail,
        build(
            "segment", build("start", 112, track_y), build("end", 112 + TRACK_LENGTH, track_y),
            build("width", TRACK_WIDTH), build("layer", "F.Cu"), net and net.copy(),
            build("uuid", ids[1]),
        ),
    )  # fmt: skip
    board.write_bytes(document.to_bytes())
    target = root / name
    target.mkdir()
    env = private_env(root / "env")
    for command in (["gerbers"], ["drill", *drill]):
        done = subprocess.run(
            [str(install.cli), "pcb", "export", *command, "-o", f"{target}/", str(board)],
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
    return target


@pytest.fixture(scope="module")
def released(kicad_install: SandboxInstall, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return export(kicad_install, tmp_path_factory.mktemp("gerber"), "released")


@pytest.fixture
def tools(tmp_path: Path, released: Path) -> Tools:
    return Tools(tmp_path, allowed_roots=(tmp_path.resolve(), released.parent.resolve()))


def by_name(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {Path(f["path"]).name: f for f in result["files"]}


async def test_scn_sc_inv_gbr_001(tools: Tools, released: Path) -> None:
    result = await tools.ok("inspect_gerbers", directory=str(released), detail="full")
    files = by_name(result)
    types = {n: f["type"] for n, f in files.items()}
    assert types.pop("board-job.gbrjob") == "gerber_job"
    assert types.pop("board.drl") == "excellon"
    assert set(types.values()) == {"gerber_x2"}
    assert result["parse_errors"] == []
    assert not any(f["warnings"] for f in files.values())
    layers = {
        n: (f["layer"]["function"], f["layer"]["kicad_layer_guess"])
        for n, f in files.items()
        if f["layer"]
    }
    assert layers[TOP] == ("Copper,L1,Top", "F.Cu")
    assert layers[BOTTOM] == ("Copper,L2,Bot", "B.Cu")
    assert layers[OUTLINE] == ("Profile,NP", "Edge.Cuts")
    assert layers["board-F_Courtyard.gbr"][1] == "F.CrtYd"

    # The board spans (105, 95) to (127, 110), drawn with a 0.05 mm line.
    box = files[OUTLINE]["bbox"]
    expected = (104.975, -110.025, 127.025, -94.975)
    assert tuple(box.values()) == pytest.approx(expected, abs=0.001)
    job = result["set"]["job_file"]
    assert (job["layer_count"], job["thickness_mm"]) == (2, 1.6)
    assert job["board_size_mm"]["x"] == pytest.approx(box["max_x"] - box["min_x"], abs=0.01)

    drill = files["board.drl"]["drill"]
    assert (drill["total_hits"], drill["total_slots"]) == (4, 0)  # J1 and the via
    sizes = {t["diameter_mm"]: (t["hits"], t["plated"]) for t in drill["tools"]}
    assert sizes == {0.3: (1, True), 1.0: (3, True)}
    attributes = files[TOP]["attributes"]
    assert [c["refdes"] for c in attributes["components"]] == ["J1", "R1", "R2"]
    assert {n["name"] for n in attributes["nets"]} >= {"/VIN", "/OUT", "/GND"}

    listed = await tools.ok("inspect_gerbers", job_file=str(released / "board-job.gbrjob"))
    assert listed["set"]["job_file"] == job
    for name, file in by_name(listed).items():
        assert file["layer"] == files[name]["layer"]
    assert TOP in by_name(listed)
    assert "warnings" in listed


async def test_scn_sc_inv_gbr_004(tools: Tools, released: Path) -> None:
    common = {"directory": str(released)}
    hits: list[dict[str, Any]] = []
    for x in (119, 121):
        result = await tools.ok(
            "inspect_gerbers", **common, source={"file": TOP, "from_line": 1, "to_line": 20},
            query_point={"file": TOP, "x": x, "y": -100},
        )  # fmt: skip
        text = (released / TOP).read_text()
        assert result["source_text"] == "\n".join(text.split("\n")[:20])
        hits.append(next(h for h in result["query_hits"] if h["kind"] == "flash"))
    assert [(h["component"], h["pin"], h["net"]) for h in hits] == [
        ("R1", "1", "/VIN"),
        ("R1", "2", "/OUT"),
    ]
    assert text.split("\n")[hits[0]["line"] - 1] == "X119000000Y-100000000D03*"
    ids = {"from_object": hits[0]["object_id"], "to_object": hits[1]["object_id"]}
    result = await tools.ok("inspect_gerbers", **common, distance=ids)
    assert result["distance"] == {"centre_mm": 2, "edge_mm": 1}


async def test_scn_sc_inv_gbr_006(
    tools: Tools, released: Path, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    again = export(kicad_install, tmp_path, "again")
    sets = {"set_a": {"directory": str(released)}, "set_b": {"directory": str(again)}}
    result = await tools.ok("compare_gerbers", **sets, ignore_attributes=False)
    assert result["identical"] is True
    assert len(result["drills"]) == 1
    assert {(i["status"], i["xor_area_mm2"]) for i in result["layers"]} == {("identical", 0)}


async def test_drill_formats_agree(
    tools: Tools, released: Path, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    """The same holes in inches and with suppressed zeros."""
    for zeros in ("suppressleading", "suppresstrailing", "keep"):
        for units in ("mm", "in"):
            options = ("--excellon-zeros-format", zeros, "--excellon-units", units)
            other = export(kicad_install, tmp_path, f"{zeros}-{units}", drill=options)
            result = await tools.ok(
                "compare_gerbers",
                set_a={"files": [str(released / "board.drl")]},
                set_b={"files": [str(other / "board.drl")]},
            )
            assert result["identical"] is True, (zeros, units, result["drills"])


async def test_scn_sc_inv_gbr_007(
    tools: Tools, released: Path, kicad_install: SandboxInstall, tmp_path: Path
) -> None:
    moved = export(kicad_install, tmp_path, "moved", via=(124, 101), track_y=97.5)
    sets = {"set_a": {"directory": str(released)}, "set_b": {"directory": str(moved)}}
    images = tmp_path / "images"
    result = await tools.ok("compare_gerbers", **sets, diff_images=str(images), dpi=300)
    changed = {Path(i["a_file"]).name: i for i in result["layers"] if i["status"] != "identical"}
    assert result["identical"] is False
    assert {TOP, BOTTOM} <= set(changed)
    copper = TRACK_LENGTH * TRACK_WIDTH + math.pi * TRACK_WIDTH**2 / 4
    ring = math.pi * 0.3**2
    assert changed[TOP]["xor_area_mm2"] == pytest.approx(2 * (copper + ring), rel=0.02)
    assert changed[BOTTOM]["xor_area_mm2"] == pytest.approx(2 * ring, rel=0.02)
    box = changed[BOTTOM]["diff_bbox"]
    assert tuple(box.values()) == pytest.approx((123.7, -101.3, 124.3, -99.7), abs=0.002)
    (hole,) = result["drills"][0]["moved"]
    assert (hole["from"]["y"], hole["to"]["y"]) == (-100, -101)
    assert all(Path(p).read_bytes().startswith(b"\x89PNG") for p in result["images"])
    assert len(result["images"]) == len(changed)


def same(a: Png, b: Png, *, flipped: bool) -> float:
    """Share of equal pixels, allowing for anti-aliasing at the edges."""
    equal = 0
    for y in range(a.height):
        for x in range(a.width):
            other = b.at(b.width - 1 - x if flipped else x, y)
            equal += all(abs(p - q) < 48 for p, q in zip(a.at(x, y), other, strict=True))
    return equal / (a.width * a.height)


async def test_scn_sc_inv_gbr_009(tools: Tools, released: Path, tmp_path: Path) -> None:
    common: dict[str, Any] = {"directory": str(released)}
    plain = await tools.ok("render_gerbers", **common, output=str(tmp_path / "p.png"), dpi=300)
    png, box = read_png((tmp_path / "p.png").read_bytes()), plain["bbox_mm"]
    for pixels, low, high in ((png.width, "min_x", "max_x"), (png.height, "min_y", "max_y")):
        assert pixels == pytest.approx((box[high] - box[low]) * 300 / 25.4, abs=1)
    await tools.ok("render_gerbers", **common, output=str(tmp_path / "m.png"), dpi=300, mirror=True)
    mirrored = read_png((tmp_path / "m.png").read_bytes())
    assert same(png, mirrored, flipped=True) >= 0.99 > same(png, mirrored, flipped=False)

    await tools.ok(
        "render_gerbers", **common, output=str(tmp_path / "s.svg"), format="svg",
        layers=[{"file": TOP}], sketch_mode={"flashes": True},
    )  # fmt: skip
    svg = (tmp_path / "s.svg").read_text()
    assert svg.count('fill="none"') == 1
    assert svg[svg.index('fill="none"') :].count("M") == 8


@pytest.mark.skipif(shutil.which("sips") is None, reason="needs the macOS PDF reader")
async def test_pdf_in_another_reader(tools: Tools, released: Path, tmp_path: Path) -> None:
    """An independent PDF reader draws the same board, mirrored."""
    layers = [{"file": TOP}, {"file": OUTLINE}]
    common: dict[str, Any] = {"directory": str(released), "layers": layers}
    made = await tools.ok(
        "render_gerbers", **common, output=str(tmp_path / "a.pdf"), format="pdf", mirror=True
    )
    command = ["sips", "-s", "format", "png", str(tmp_path / "a.pdf"), "--out"]
    done = subprocess.run(
        [*command, str(tmp_path / "pdf.png")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    page = read_png((tmp_path / "pdf.png").read_bytes())
    box = made["bbox_mm"]

    def pixel(x: float, y: float) -> tuple[int, ...]:
        """The page at a board position: 5 mm margin, 72 pixels per inch, mirrored."""
        left, top = 5 + box["max_x"] - x, 5 + box["max_y"] - y
        return page.at(int(left * 72 / 25.4), int(top * 72 / 25.4))[:3]

    for x, y in ((110, -100), (110, -105.08), (119, -100), (121, -105.08)):
        assert pixel(x, y)[0] > 150
        assert max(pixel(x, y)[1:]) < 90
    for x, y in ((122, -103.5), (107, -97), (126, -108)):
        assert pixel(x, y) == (0, 0, 0)
    assert page.at(2, 2)[3] == 0 or page.at(2, 2)[:3] == (255, 255, 255)


async def test_scn_sc_inv_gbr_010(tools: Tools, released: Path, tmp_path: Path) -> None:
    inspected = await tools.ok("inspect_gerbers", directory=str(released), detail="attributes")
    attributes = [f["attributes"] for f in inspected["files"] if f["attributes"]]
    counts = {
        "/GND": sum(n["objects"] for a in attributes for n in a["nets"] if n["name"] == "/GND"),
        "R1": sum(c["objects"] for a in attributes for c in a["components"] if c["refdes"] == "R1"),
    }
    png = tmp_path / "h.png"
    for highlight, name in (({"net": "/GND"}, "/GND"), ({"component": "R1"}, "R1")):
        result = await tools.ok(
            "render_gerbers", directory=str(released), output=str(png), highlight=highlight, dpi=254
        )
        assert result["highlighted_objects"] == counts[name] > 0
    # R1 sits at (120, 100); its reference is 2.2 mm above it and its value below.
    image, box = read_png(png.read_bytes()), result["bbox_mm"]
    white = [
        (box["min_x"] + x / 10, box["max_y"] - y / 10)
        for y in range(image.height)
        for x in range(image.width)
        if image.at(x, y) == (255, 255, 255, 255)
    ]
    assert white
    assert all(117 < x < 123 and -103.5 < y < -96 for x, y in white)
