# SPDX-License-Identifier: Apache-2.0
"""The SVG rasteriser: size, background, untrusted input and KiCad's own drawings."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.raster import svg_to_png
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from tests.fixtures.generator import write_divider_project
from tests.png import read_png

RED, WHITE, CLEAR = (255, 0, 0, 255), (255, 255, 255, 255), (0, 0, 0, 0)


def svg(body: str, attributes: str = 'viewBox="0 0 10 10"') -> str:
    space = 'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
    return f"<svg {space} {attributes}>{body}</svg>"


SQUARE = svg('<rect x="5" width="5" height="10" fill="red"/>')


def test_size_and_background() -> None:
    png = read_png(svg_to_png(SQUARE, 20, 10))
    assert (png.width, png.height) == (20, 10)
    assert png.at(12, 5) == RED
    assert png.at(2, 5) == CLEAR == png.at(18, 5)
    assert read_png(svg_to_png(SQUARE, 20, 10, "white")).at(2, 5) == WHITE
    stretched = SQUARE.replace("viewBox", 'preserveAspectRatio="none" viewBox')
    assert read_png(svg_to_png(stretched, 20, 10)).at(18, 5) == RED
    assert svg_to_png(SQUARE, 20, 10) == svg_to_png(SQUARE, 20, 10)


@pytest.mark.parametrize("element", ["image", "feImage"])
@pytest.mark.parametrize("attribute", ["href", "xlink:href"])
def test_files_are_never_loaded(tmp_path: Path, element: str, attribute: str) -> None:
    secret = tmp_path / "secret.png"
    secret.write_bytes(svg_to_png(SQUARE, 10, 10))
    nested = "data:image/svg+xml;utf8,<svg/>"
    for target in (str(secret), f"file://{secret}", "http://localhost/x.png", nested):
        with pytest.raises(OkmError) as caught:
            svg_to_png(svg(f"<{element} {attribute}='{target.replace('<', '&lt;')}'/>"), 10, 10)
        assert caught.value.reason == "svg_external_reference"


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("<svg", "svg_invalid"),
        ("<html/>", "svg_invalid"),
        ('<!DOCTYPE svg [<!ENTITY a SYSTEM "/etc/passwd">]>' + SQUARE, "svg_external_reference"),
    ],
)
def test_bad_svg(text: str, reason: str) -> None:
    with pytest.raises(OkmError) as caught:
        svg_to_png(text, 10, 10)
    assert caught.value.reason == reason


def test_size_limits() -> None:
    for size in ((0, 5), (20_000, 20_000)):
        with pytest.raises(OkmError):
            svg_to_png(SQUARE, *size)


@pytest.mark.kicad
def test_kicad_text_is_drawn(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """KiCad writes text as strokes plus an invisible text element."""
    major = int(kicad_install.version.split(".")[0])
    board = write_divider_project(tmp_path / "p", major=major).board
    target = tmp_path / "silk.svg"
    command = [str(kicad_install.cli), "pcb", "export", "svg", "-l", "F.SilkS"]
    command += ["--exclude-drawing-sheet", "--page-size-mode", "0", "-o", str(target), str(board)]
    done = subprocess.run(
        command, env=private_env(tmp_path / "env"), capture_output=True, timeout=90, check=False
    )
    assert done.returncode == 0, done.stderr
    text = target.read_text("utf-8")
    assert "stroked-text" in text

    def ink(source: str) -> int:
        png = read_png(svg_to_png(source, 2970, 2100, "white"))
        return sum(png.at(x, y) != WHITE for x in range(1180, 1220) for y in range(960, 985))

    # The silkscreen holds only references; R1 sits 2.2 mm above the part at (120, 100).
    assert ink(text) > 50
    assert ink(re.sub(r'<g class="stroked-text">.*?</g>', "", text, flags=re.DOTALL)) == 0
