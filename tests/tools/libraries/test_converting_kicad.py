# SPDX-License-Identifier: Apache-2.0
"""KiCad 9 and 10 load what convert_image writes."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.fixtures.generator import write_divider_project
from tests.helpers import Tools

from .test_authoring_kicad import Cli
from .test_converting import ring

pytestmark = pytest.mark.kicad


@pytest.fixture
def cli(kicad_install: SandboxInstall, tmp_path: Path) -> Cli:
    return Cli(kicad_install, tmp_path)


async def test_kicad_loads_converted_images(tools: Tools, cli: Cli, tmp_path: Path) -> None:
    fixture = write_divider_project(tmp_path / "p", major=cli.major)
    folder = fixture.folder
    image = ring(tmp_path / "ring.png")
    library = folder / "logos.kicad_sym"
    await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="symbol",
        target=str(library),
        name="Ring",
        size={"width": 20},
    )
    cli.loads(library)

    pretty = fixture.footprint_library  # holds a footprint in the project's format already
    before = len(list(pretty.glob("*.kicad_mod")))
    for layer in ("F.SilkS", "B.Cu"):
        await tools.ok(
            "convert_image",
            image=str(image),
            output_kind="footprint",
            target=str(pretty),
            name=layer.replace(".", "_"),
            size={"dpi": 254},
            layer=layer,
        )
    drawn = tmp_path / "fp-svg"
    drawn.mkdir()  # kicad-cli does not create it
    cli("fp", "export", "svg", "-o", str(drawn), str(pretty))
    assert len(list(drawn.glob("*.svg"))) == before + 2

    sheet = folder / "logo.kicad_wks"
    await tools.ok(
        "convert_image",
        image=str(image),
        output_kind="drawing_sheet",
        target=str(sheet),
        size={"width": 40},
        position={"x": 20, "y": 20, "corner": "rb"},
    )
    pdf = tmp_path / "out.pdf"
    cli(
        "sch",
        "export",
        "pdf",
        "--drawing-sheet",
        str(sheet),
        "-o",
        str(pdf),
        str(fixture.schematic),
    )
    assert pdf.stat().st_size > 0
    sips = shutil.which("sips")
    if sips is None:
        return
    png = tmp_path / "out.png"
    subprocess.run(
        [sips, "-s", "format", "png", str(pdf), "--out", str(png)],
        capture_output=True,
        timeout=60,
        check=True,
    )
    page = Image.open(png).convert("L")
    w, h = page.size

    def dark(x_mm: float, y_mm: float) -> bool:
        value = page.getpixel((round(x_mm / 297 * w), round(y_mm / 210 * h)))
        return isinstance(value, int) and value < 128

    # The logo is 40 x 20 mm, 20 mm in from the bottom right corner of the 10 mm margins of an
    # A4 page (297 x 210), and lies inside the page from that corner.
    x, y = 297 - 10 - 20, 210 - 10 - 20
    assert dark(x - 2, y - 2)
    assert dark(x - 38, y - 18)
    assert dark(x - 20, y - 17)
    assert not dark(x - 28, y - 10)  # the hole
    assert not dark(x + 3, y + 3)
    assert not dark(x - 42, y - 10)
