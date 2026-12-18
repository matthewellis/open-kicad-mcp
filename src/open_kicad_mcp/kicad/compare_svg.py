# SPDX-License-Identifier: Apache-2.0
"""Pictures of two versions of a library item, and one that shows them on top of each other."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Sequence
from pathlib import Path

from .cli import CliRunner, Output
from .documents import blank_symbol_library
from .formats import BASELINE_MAJOR, FormatInfo
from .libraries import is_hidden
from .schematic.embedding import relaid
from .sexpr import Document, Node, build, sym
from .symbol_edit import SymbolBody

Frame = tuple[float, float, float, float]
_POINTS = frozenset({"at", "start", "mid", "end", "center", "xy"})
#: Marks our own files, which a later comparison may replace.
MARKER = "<!-- open-kicad-mcp library comparison -->"


def frame_around(items: Sequence[Node]) -> Frame:
    """A box that holds both items with their texts, so that both pictures have the same size."""
    spots: list[tuple[float, float, float]] = []
    for item in items:
        for child in item.walk():
            if child.head in ("symbol", item.head) or is_hidden(child):
                continue
            reach = 1.0
            for part in child.nodes():
                if part.head in ("length", "radius"):
                    reach += part.get_float(0) or 0
                elif part.head == "size":
                    reach += max(part.get_float(0) or 0, abs(part.get_float(1) or 0))
            if child.find("effects") is not None:
                reach += max((len(a.value) for a in child.atoms()), default=0)
            spots += [
                (p.get_float(0) or 0, p.get_float(1) or 0, reach)
                for p in child.nodes()
                if p.head in _POINTS
            ]
    spots = spots or [(0, 0, 1)]
    return (
        min(x - r for x, _, r in spots),
        min(y - r for _, y, r in spots),
        max(x + r for x, _, r in spots),
        max(y + r for _, y, r in spots),
    )


def _corners(frame: Frame) -> list[tuple[float, float]]:
    left, low, right, high = (round(v, 2) for v in frame)
    return [(left, low), (right, high)]


def symbol_picture(symbol: Node, unit: int, style: int, info: FormatInfo, frame: Frame) -> Document:
    """A library with one unit in one body style of the symbol, so that KiCad draws one picture."""
    document = blank_symbol_library(major=info.major or BASELINE_MAJOR)
    copy = relaid(symbol)
    copy.set(0, "item")
    for node in [n for n in copy.nodes() if n.head in ("symbol", "body_styles")]:
        copy.remove(node)
    for u, s, holder in SymbolBody(symbol, info).holders():
        if holder is symbol or u not in (0, unit) or s not in (0, style):
            continue
        part = relaid(holder)
        part.set(0, f"item_{min(u, 1)}_{min(s, 1)}")
        copy.append(part)
    marks = build("symbol", "item_1_1")
    body = next((n for n in copy.find_all("symbol") if n.get(0) == "item_1_1"), None)
    for x, y in _corners(frame):
        (body or marks).append(
            build(
                "polyline",
                build("pts", build("xy", x, y), build("xy", x + 0.01, y)),
                build("stroke", build("width", 0.01), build("type", sym("default"))),
                build("fill", build("type", sym("none"))),
            )
        )
    if body is None:
        copy.append(marks)
    document.root.append(copy)
    return document


def footprint_picture(document: Document, frame: Frame) -> Document:
    """The footprint with two invisibly small marks that fix the size of the picture."""
    for x, y in _corners(frame):
        document.root.append(
            build(
                "fp_line",
                build("start", x, y),
                build("end", x + 0.01, y),
                build("stroke", build("width", 0.01), build("type", sym("solid"))),
                build("layer", "F.Fab"),
            )
        )
    return document


async def draw(runner: CliRunner, document: Document) -> str:
    """The SVG of a library with a single item."""
    with tempfile.TemporaryDirectory(prefix="okm-compare-") as folder:
        if document.root.head == "footprint":
            command = "fp"
            library = Path(folder) / "item.pretty"
            library.mkdir()
            path = library / "item.kicad_mod"
            document.root.set(0, "item")
        else:
            command, path = "sym", Path(folder) / "item.kicad_sym"
            library = path
        path.write_bytes(document.to_bytes())
        result = await runner.run(
            [command, "export", "svg", "--output", Output("svg", kind="directory"), library]
        )
    picture = next(data for name, data in sorted(result.contents.items()) if name.endswith(".svg"))
    # The date would make every picture a new one.
    text = re.sub(r"(<title>)[^<]*(</title>)", r"\1Library comparison\2", picture.decode())
    return text.replace("<svg", f"{MARKER}\n<svg", 1)


def overlay(placed: str, library: str) -> str:
    """Both pictures in one: only in the placed copy red, only in the library blue, both dark."""

    def layer(text: str, colour: str) -> str:
        start = text.index(">", text.index("<svg")) + 1
        inner = text[start : text.rindex("</svg>")]
        inner = re.sub(r"<(title|desc)>[^<]*</\1>", "", inner)
        inner = re.sub(r"#[0-9A-Fa-f]{6}", colour, inner)
        return f'<g style="mix-blend-mode:multiply" opacity="0.7">{inner}</g>\n'

    start = placed.index("<svg")
    head = placed[: placed.index(">", start) + 1]
    return f"{head}\n{layer(placed, '#E02020')}{layer(library, '#2060E0')}</svg>\n"
