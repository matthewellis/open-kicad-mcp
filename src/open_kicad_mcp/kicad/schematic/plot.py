# SPDX-License-Identifier: Apache-2.0
"""Pictures of one sheet, drawn by kicad-cli (A-SCH-66)."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...errors import ErrorKind, OkmError
from ..board.geometry import Box
from ..cli import CliRunner, Output
from ..export import Options, export
from ..raster import RENDERER, svg_to_png
from .connectivity import Label, Pin, Wire, segments
from .geometry import Segment, inside, pin_line
from .hierarchy import Hierarchy, SheetInstance, check_inside
from .pages import match_pages
from .symbols import mm
from .texts import label_box

COMMAND = "sch export svg"
TIMEOUT_S = 120
_DIMMED = 0.25
_LINE, _RING = 0.4, 0.5

_SVG = re.compile(r"<svg\b[^>]*>", re.S)
_SIZE = re.compile(r'\b(width|height)="([\d.]+)mm"')
_VIEW = re.compile(r'\bviewBox="([^"]*)"')
_TEXT = re.compile(r"<text\b([^>]*)>")
_STROKED = re.compile(r'<g class="stroked-text"><desc>(.*?)</desc>.*?</g>', re.S)
_POINT = re.compile(r"[ML]\s*(-?[\d.]+)[ ,](-?[\d.]+)")


@dataclass(frozen=True)
class Plot:
    """A sheet as an SVG with sheet coordinates in mm."""

    svg: str
    width: float
    height: float
    #: The programs that drew it. Equal input and an equal renderer give equal pixels.
    renderer: str
    warnings: tuple[dict[str, Any], ...] = ()
    #: The part of the sheet that is shown.
    region: Box | None = None

    def cropped(self, region: Box) -> Plot:
        view = f"{region.x_min:g} {region.y_min:g} {region.width:g} {region.height:g}"
        head = _SVG.search(self.svg)
        assert head is not None  # found when it was made
        tag = _VIEW.sub(f'viewBox="{view}"', head[0])
        sizes = {"width": region.width, "height": region.height}
        tag = _SIZE.sub(lambda m: f'{m[1]}="{sizes[m[1]]:g}mm"', tag)
        svg = self.svg[: head.start()] + tag + self.svg[head.end() :]
        return replace(self, svg=svg, width=region.width, height=region.height, region=region)

    def png(self, width: int, height: int | None, background: str | None) -> tuple[bytes, int, int]:
        """A picture that fits in the given pixels and keeps the shape of the sheet."""
        scale = width / self.width
        if height is not None:
            scale = min(scale, height / self.height)
        size = max(1, round(self.width * scale)), max(1, round(self.height * scale))
        return svg_to_png(self.svg, *size, background), *size


def choose_use(design: Hierarchy, path: Path, instance_path: str | None) -> SheetInstance:
    """The use of a sheet to draw: the one asked for, else the first."""
    uses = design.uses(path)
    if instance_path is None:
        return uses[0]
    for use in uses:
        if use.uuid_path == instance_path.rstrip("/"):
            return use
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"{path.name} is not used at {instance_path}.",
        what="sheet_instance_path",
        candidates=[u.uuid_path for u in uses],
    )


async def plot_sheet(
    runner: CliRunner,
    design: Hierarchy,
    use: SheetInstance,
    *,
    monochrome: bool = False,
    theme: str | None = None,
    transparent: bool = False,
) -> Plot:
    """Draw one use of a sheet, with the designators it has there."""
    check_inside(design)
    options = (
        Options()
        .switch("--black-and-white", monochrome)
        .value("--theme", theme, field="theme")
        .switch("--no-background-color", transparent)
    )
    warnings: list[dict[str, Any]] = []
    # kicad-cli ignores --pages for SVG, so it draws every sheet of the design.
    pages = await _pages(runner, design.root.path, options)
    try:
        name = next(iter(match_pages(design, [use], {n: Path(n) for n in pages.contents})))
    except OkmError as exc:
        if exc.reason != "page_not_identified" or use.path == design.root.path:
            raise
        warnings.append(
            {
                "code": "rendered_standalone",
                "message": f"The page of {use.sheet_path} was not found in the plot of the design, "
                f"so {use.path.name} was drawn by itself. Its designators may differ.",
            }
        )
        pages = await _pages(runner, use.path, options)
        name = f"{use.path.stem}.svg"
        if name not in pages.contents:
            raise
    warnings += pages.warnings
    return _checked(pages.contents[name].decode(), pages.version, tuple(warnings))


@dataclass(frozen=True)
class _Pages:
    contents: dict[str, bytes]
    warnings: tuple[dict[str, Any], ...]
    version: str


async def _pages(runner: CliRunner, root: Path, options: Options) -> _Pages:
    done = await export(
        runner, COMMAND, root, Output("pages", None, "directory"), options, timeout_s=TIMEOUT_S
    )
    contents = {name.removeprefix("pages/"): data for name, data in done.contents.items()}
    return _Pages(contents, done.warnings, done.kicad_cli["version"])


def _checked(svg: str, version: str, warnings: tuple[dict[str, Any], ...]) -> Plot:
    """Refuse a drawing that we cannot place or that would not look the same everywhere."""
    head = _SVG.search(svg)
    sizes = dict(_SIZE.findall(head[0])) if head is not None else {}
    view = _VIEW.search(head[0]) if head is not None else None
    frame = [float(n) for n in view[1].split()] if view is not None else []
    whole = [0.0, 0.0, float(sizes.get("width", 0)), float(sizes.get("height", 0))]
    if frame != whole or min(whole[2:]) <= 0:
        raise _bad("svg_not_in_mm", "kicad-cli wrote an SVG that does not have the sheet's size.")
    # KiCad draws text as lines and adds invisible text for searching. Visible text would need a
    # font, which differs from computer to computer.
    if any('opacity="0"' not in attributes for attributes in _TEXT.findall(svg)):
        raise _bad("visible_text_in_svg", "kicad-cli wrote text that needs a font to draw.")
    return Plot(svg, whole[2], whole[3], f"{RENDERER}, kicad-cli {version}", warnings)


def _bad(reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.EXTERNAL_TOOL_FAILED, message, reason=reason, tool="kicad-cli")


# Highlighting -----------------------------------------------------------------------------------


def highlight(plot: Plot, items: Iterable[Wire | Label | Pin], colour: str) -> Plot:
    """The sheet dimmed, with some items drawn over it in a colour."""
    parts = [shape for item in items for shape in _shapes(item, plot.svg, colour)]
    head = _SVG.search(plot.svg)
    assert head is not None
    start, end = head.end(), plot.svg.rindex("</svg>")
    style = f"fill:none;stroke:{colour};stroke-linecap:round;stroke-linejoin:round"
    svg = (
        f'{plot.svg[:start]}\n<g opacity="{_DIMMED}">{plot.svg[start:end]}</g>\n'
        f'<g id="highlight" style="{style}">{"".join(parts)}</g>\n{plot.svg[end:]}'
    )
    return replace(plot, svg=svg)


def _shapes(item: Wire | Label | Pin, svg: str, colour: str) -> Iterator[str]:
    if isinstance(item, Label):
        yield from _lettering(item, svg)
        return
    if isinstance(item, Wire):
        lines: list[Segment] = list(segments(item))
    else:
        lines = [pin_line(item.pin)]
        x, y = item.at
        yield f'<circle cx="{mm(x):g}" cy="{mm(y):g}" r="{_RING}" style="fill:{colour}" />\n'
    for (x, y), (x2, y2) in lines:
        yield (
            f'<path d="M{mm(x):g} {mm(y):g} L{mm(x2):g} {mm(y2):g}" '
            f'style="stroke-width:{_LINE}" />\n'
        )


def _lettering(label: Label, svg: str) -> Iterator[str]:
    """The lines KiCad drew for the text of a label."""
    room = label_box(label).grown(10_000)
    for match in _STROKED.finditer(svg):
        points = [(float(x) * 10_000, float(y) * 10_000) for x, y in _POINT.findall(match[0])]
        box = Box.around(points)
        if html.unescape(match[1]) == label.text and box is not None:
            x, y = box.center
            if inside((round(x), round(y)), room):
                yield f'<g style="stroke-width:{_LINE / 2}">{match[0]}</g>\n'
