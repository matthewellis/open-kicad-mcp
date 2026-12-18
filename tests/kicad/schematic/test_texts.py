# SPDX-License-Identifier: Apache-2.0
"""Our idea of where things are drawn, compared with what kicad-cli draws."""

from __future__ import annotations

import os
import re
import subprocess
from io import BytesIO
from itertools import product
from pathlib import Path

import pytest
from PIL import Image

from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.discovery import private_env
from open_kicad_mcp.kicad.libraries import share_of
from open_kicad_mcp.kicad.raster import svg_to_png
from open_kicad_mcp.kicad.sandbox import SandboxInstall
from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.fields import justify_of
from open_kicad_mcp.kicad.schematic.geometry import meet, overlap, read_bodies
from open_kicad_mcp.kicad.schematic.symbols import read_symbols, to_units
from open_kicad_mcp.kicad.schematic.texts import label_box, read_field
from open_kicad_mcp.kicad.sexpr import Node, parse
from tests.tools.schematic.builder import Design

pytestmark = pytest.mark.kicad

_NUMBERS = re.compile(r"[ML]\s*(-?[\d.]+)[ ,](-?[\d.]+)")
_STROKED = re.compile(r'<g class="stroked-text"><desc>(.*?)</desc>.*?</g>', re.S)


def major(install: SandboxInstall) -> int:
    return int(install.version.split(".")[0])


def plot(install: SandboxInstall, root: Path, width: int, height: int) -> str:
    """The sheet on paper of this size in mm, without a frame or a background."""
    root.write_text(root.read_text().replace('(paper "A4")', f'(paper "User" {width} {height})'))
    out = root.parent / "out"
    options = ["--exclude-drawing-sheet", "--no-background-color", "-o", out]
    subprocess.run(
        [install.cli, "sch", "export", "svg", *options, root],
        env={**os.environ, **private_env(root.parent / "env")},
        check=True,
        capture_output=True,
        timeout=90,
    )
    return (out / f"{root.stem}.svg").read_text()


def extent(drawing: str) -> Box:
    box = Box.around((to_units(x), to_units(y)) for x, y in _NUMBERS.findall(drawing))
    assert box is not None
    return box


def close(ours: Box, drawn: Box, within: float) -> bool:
    pairs = zip(ours.corners(), drawn.corners(), strict=True)
    limit = to_units(within)
    return all(abs(a[i] - b[i]) <= limit for a, b in pairs for i in (0, 1))


def test_fields_are_where_kicad_draws_them(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    """Every rotation, mirror, stored angle and justification."""
    design = Design(tmp_path / "p", major=major(kicad_install))
    cases = product(
        (0, 90, 180, 270),
        (None, "x", "y"),
        (0, 90, 180, 270),
        ("left", "", "right"),
        ("top", "", "bottom"),
    )
    for i, (rotation, mirror, angle, side, level) in enumerate(cases):
        place = (10 + 20 * (i % 36), 10 + 20 * (i // 36))
        design.root.symbol("R", f"R{i}", place, rotation, mirror, value=f"HHHH{i:03}")
        design.root.field("Value", place, angle, f"{side} {level}".strip())
    path = design.write()
    svg = plot(kicad_install, path, 740, 260)
    drawn = {m[1]: extent(m[0]) for m in _STROKED.finditer(svg)}
    sheet = parse(path.read_bytes()).root
    wrong: list[str] = []
    for symbol in read_symbols(sheet):
        node = list(symbol.node.find_all("property"))[1]
        ours = read_field(sheet, symbol, node, "")
        assert ours is not None
        if not close(ours.box, drawn[ours.text], 0.45):
            wrong.append(f"{ours.text} {symbol.rotation} {symbol.mirror}")
    assert wrong == []


def test_labels_are_where_kicad_draws_them(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    design = Design(tmp_path / "p", major=major(kicad_install))
    kinds = ("label", "global_label", "hierarchical_label")
    justified = ("left", "right", "left bottom", "right bottom", "")
    for i, (kind, angle, justify) in enumerate(product(kinds, (0, 90, 180, 270), justified)):
        place = (20 + 30 * (i % 10), 20 + 30 * (i // 10))
        design.root.label(f"HHHH{i:03}", place, angle, justify, kind=kind)
    path = design.write()
    svg = plot(kicad_install, path, 330, 210)
    drawn = {m[1]: extent(m[0]) for m in _STROKED.finditer(svg)}
    for label in SheetGraph(parse(path.read_bytes()).root).labels:
        text, ours = drawn[label.text], label_box(label)
        case = label.type, label.rotation, justify_of(label.node)
        if label.type == "local":
            assert close(ours, text, 0.55), (case, ours, text)
        elif "bottom" not in case[2]:  # KiCad never writes that for a label with a flag
            # The flag of the others lies between the anchor and the text.
            assert meet(ours.grown(to_units(0.2)), text), case
            assert overlap(ours, text)[0] >= text.width - to_units(0.6), (case, ours, text)
            assert overlap(ours, text)[1] >= text.height - to_units(0.6), (case, ours, text)


def stock_symbols(install: SandboxInstall) -> dict[str, Node]:
    """Symbols with arcs, circles, several units and alternate bodies."""
    folder = share_of(str(install.cli)) / "symbols"
    found: dict[str, Node] = {}
    for library, names in {
        "Device": ("L", "C_Polarized", "Q_NPN", "Speaker", "D_Photo"),
        "74xx": ("74LS00",),
    }.items():
        root = parse((folder / f"{library}.kicad_sym").read_bytes()).root
        found |= {s.get(0) or "": s for s in root.find_all("symbol") if s.get(0) in names}
    return found


def test_envelopes_are_what_kicad_draws(kicad_install: SandboxInstall, tmp_path: Path) -> None:
    definitions = stock_symbols(kicad_install)
    assert len(definitions) > 3
    design = Design(tmp_path / "p", major=major(kicad_install))
    turns = ((0, None), (90, None), (180, "x"), (270, "y"))
    cell, columns = 40, 8
    for i, (name, (rotation, mirror)) in enumerate(product(definitions, turns)):
        place = (cell / 2 + cell * (i % columns), cell / 2 + cell * (i // columns))
        design.root.symbol("R", f"U{i}", place, rotation, mirror)
        design.root.symbols[-1].node.set_child("lib_id", f"lib:{name}")
    path = design.write()
    document = parse(path.read_bytes())
    library = document.root.find("lib_symbols")
    assert library is not None
    for name, definition in definitions.items():
        library.append(definition.copy()).set(0, f"lib:{name}")
    path.write_bytes(document.to_bytes())
    width, height = cell * columns, cell * 4
    svg = _STROKED.sub("", plot(kicad_install, path, width, height))
    scale = 10
    picture = Image.open(BytesIO(svg_to_png(svg, width * scale, height * scale)))
    sheet = parse(path.read_bytes()).root
    for body in read_bodies(sheet, read_symbols(sheet)):
        x, y = (v / 10_000 for v in body.symbol.at)
        left, top = round((x - cell / 2) * scale), round((y - cell / 2) * scale)
        tile = picture.crop((left, top, left + cell * scale, top + cell * scale))
        seen = tile.getchannel("A").point([0] * 128 + [255] * 128).getbbox()
        assert seen is not None
        assert body.box is not None
        x1, y1, x2, y2 = (to_units(v / scale) for v in seen)
        dx, dy = to_units(left / scale), to_units(top / scale)
        drawn = Box(x1 + dx, y1 + dy, x2 + dx, y2 + dy)
        case = body.symbol.lib_id, body.symbol.rotation, body.symbol.mirror
        assert close(body.box, drawn, 0.35), (case, body.box, drawn)
