# SPDX-License-Identifier: Apache-2.0
"""Compares and draws fabrication files (docs/spec/03-algorithms.md, A-GBR-05 and A-GBR-06)."""

from __future__ import annotations

import math
import re
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from html import escape
from itertools import groupby
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError

from .gerber import FabFile
from .gerber_geometry import (
    NM,
    Box,
    FabObject,
    Paths,
    Point,
    clip,
    merge,
    opened,
)
from .raster import MAX_PIXELS

# --- Comparison ------------------------------------------------------------------------------


def _plain_names(files: Sequence[FabFile]) -> dict[str, str]:
    """File path -> name without board name and extension, for pairing two sets."""
    words = {f.path: re.split(r"[-_. ]+", f.name.lower()) for f in files}
    stems = {path: w[:-1] for path, w in words.items()}
    shared = 0
    if len(stems) > 1:
        for column in zip(*stems.values(), strict=False):
            if len(set(column)) > 1:
                break
            shared += 1
    return {p: "_".join(stem[shared:]) or words[p][-1] for p, stem in stems.items()}


def pair_files(
    a: Sequence[FabFile], b: Sequence[FabFile]
) -> list[tuple[FabFile | None, FabFile | None]]:
    """Pair two sets by layer function, then by plain file name (A-GBR-05 step 1)."""
    sides = [(list(a), _plain_names(a)), (list(b), _plain_names(b))]
    partner: dict[str, FabFile] = {}

    def groups(side: int, rule: str) -> dict[tuple[Any, ...], list[FabFile]]:
        found: defaultdict[tuple[Any, ...], list[FabFile]] = defaultdict(list)
        files, names = sides[side]
        for f in files:
            function = f.layer.pairing_key if "function" in rule else ""
            if function is not None:
                name = names[f.path] if "name" in rule else ""
                found[f.is_drill, function, name].append(f)
        return found

    for rule in ("function+name", "function", "name"):
        ours, theirs = groups(0, rule), groups(1, rule)
        for key in ours.keys() & theirs.keys():
            if len(ours[key]) == len(theirs[key]) == 1:
                partner[ours[key][0].path] = theirs[key][0]
                sides[0][0].remove(ours[key][0])
                sides[1][0].remove(theirs[key][0])
    unpaired: list[tuple[FabFile | None, FabFile | None]] = [(None, f) for f in sides[1][0]]
    return [*((f, partner.get(f.path)) for f in a), *unpaired]


def layer_difference(a: Paths, b: Paths, tolerance: float) -> Paths:
    """Where exactly one image is dark, without parts narrower than ``tolerance``."""
    # Both are simple shapes, so paths they share cancel out, and most layers differ little.
    shared = {tuple(p) for p in a} & {tuple(p) for p in b}
    a, b = ([p for p in paths if tuple(p) not in shared] for paths in (a, b))
    result = clip("xor", a, b) if a or b else []
    return opened(result, tolerance) if result and tolerance > 0 else result


def attribute_changes(a: FabFile, b: FabFile) -> dict[str, list[dict[str, Any]]]:
    """Net, component and pin of the objects that only one file has; empty when they agree."""
    counts = [
        Counter(("/".join(o.nets) or None, o.component, o.pin) for o in f.objects) for f in (a, b)
    ]
    extra = {"added": counts[1] - counts[0], "removed": counts[0] - counts[1]}
    if not any(extra.values()):
        return {}
    return {
        name: [
            {"net": net, "component": component, "pin": pin, "objects": count}
            for (net, component, pin), count in sorted(rows.items(), key=lambda row: str(row[0]))
        ]
        for name, rows in extra.items()
    }


#: KiCad writes inch diameters with four decimals, which is up to 0.0013 mm off.
SAME_DIAMETER = 0.0015


@dataclass(frozen=True)
class Hole:
    diameter: float
    #: One point for a round hole, the corners of the stroke for a slot.
    points: tuple[Point, ...]

    def offset(self, other: Hole) -> float:
        if len(self.points) != len(other.points):
            return math.inf
        return min(
            max(math.dist(p, q) for p, q in zip(self.points, points, strict=True))
            for points in (other.points, other.points[::-1])
        )


def holes(file: FabFile, dx: float = 0.0, dy: float = 0.0) -> list[Hole]:
    found: list[Hole] = []
    for o in file.objects:
        assert o.aperture is not None
        points = [o.position, *(s.end for s in (o.contours[0] if o.contours else ()))]
        moved = tuple((x + dx, y + dy) for x, y in points)
        found.append(Hole(o.aperture.params[0], moved))
    return found


@dataclass
class DrillDifference:
    added: list[Hole]
    removed: list[Hole]
    moved: list[tuple[Hole, Hole]]
    diameter_changed: list[tuple[Hole, Hole]]


def drill_difference(a: Sequence[Hole], b: Sequence[Hole], tolerance: float) -> DrillDifference:
    """Match holes by position and diameter, then find resized and moved ones."""
    left, right = dict(enumerate(a)), dict(enumerate(b))

    def match(reach: float, *, same_size: bool) -> list[tuple[Hole, Hole]]:
        """Closest pairs first; each hole is used once."""
        cell = max(reach, 1e-3)

        def key(p: Point) -> tuple[int, int]:
            return math.floor(p[0] / cell), math.floor(p[1] / cell)

        grid: defaultdict[tuple[int, int], list[int]] = defaultdict(list)
        for j, hole in right.items():
            for end in {key(hole.points[0]), key(hole.points[-1])}:
                grid[end].append(j)
        candidates: list[tuple[float, int, int]] = []
        for i, hole in left.items():
            cx, cy = key(hole.points[0])
            near = {
                j for x in (-1, 0, 1) for y in (-1, 0, 1) for j in grid.get((cx + x, cy + y), ())
            }
            for j in near:
                offset = hole.offset(right[j])
                equal = abs(hole.diameter - right[j].diameter) <= SAME_DIAMETER
                if offset <= reach + 1e-6 and equal == same_size:
                    candidates.append((offset, i, j))
        pairs: list[tuple[Hole, Hole]] = []
        for _, i, j in sorted(candidates):
            if i in left and j in right:
                pairs.append((left.pop(i), right.pop(j)))
        return pairs

    match(tolerance, same_size=True)
    resized = match(tolerance, same_size=False)
    moved = match(1.0, same_size=True)
    return DrillDifference(list(right.values()), list(left.values()), moved, resized)


# --- Drawing ---------------------------------------------------------------------------------

Colour = tuple[int, int, int]
#: CSS colour names that are accepted besides #rgb, #rrggbb and rgb(r, g, b).
NAMED_COLOURS: dict[str, Colour] = {
    "black": (0, 0, 0), "white": (255, 255, 255), "red": (255, 0, 0), "lime": (0, 255, 0),
    "green": (0, 128, 0), "blue": (0, 0, 255), "yellow": (255, 255, 0), "cyan": (0, 255, 255),
    "aqua": (0, 255, 255), "magenta": (255, 0, 255), "fuchsia": (255, 0, 255),
    "orange": (255, 165, 0), "gold": (255, 215, 0), "gray": (128, 128, 128),
    "grey": (128, 128, 128), "silver": (192, 192, 192), "maroon": (128, 0, 0),
    "navy": (0, 0, 128), "olive": (128, 128, 0), "purple": (128, 0, 128), "teal": (0, 128, 128),
    "brown": (165, 42, 42), "pink": (255, 192, 203),
}  # fmt: skip
#: (layer group, side) from the bottom of the drawing to the top, with the default colour.
PALETTE: dict[tuple[str, str], Colour] = {
    ("profile", "n/a"): (208, 210, 205),
    ("paste", "bottom"): (0, 194, 194),
    ("legend", "bottom"): (232, 178, 167),
    ("soldermask", "bottom"): (2, 120, 110),
    ("copper", "bottom"): (77, 127, 196),
    ("copper", "inner"): (206, 125, 44),
    ("copper", "top"): (200, 52, 52),
    ("soldermask", "top"): (170, 60, 130),
    ("legend", "top"): (242, 237, 161),
    ("paste", "top"): (180, 160, 154),
    ("drill", "n/a"): (227, 183, 46),
    ("other", "n/a"): (140, 140, 140),
}
HIGHLIGHT: Colour = (255, 255, 255)
GHOST: Colour = (90, 90, 90)
DIFF_A: Colour = (200, 52, 52)
DIFF_B: Colour = (77, 127, 196)
DIFF_XOR: Colour = (255, 230, 0)
OUTLINE_WIDTH = 0.05  # mm


def parse_colour(text: str) -> Colour:
    value = text.strip().lower()
    if value in NAMED_COLOURS:
        return NAMED_COLOURS[value]
    if match := re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", value):
        digits = match[1] if len(match[1]) == 6 else "".join(c * 2 for c in match[1])
        return int(digits[:2], 16), int(digits[2:4], 16), int(digits[4:], 16)
    if match := re.fullmatch(r"rgb\((\d{1,3}),\s*(\d{1,3}),\s*(\d{1,3})\)", value):
        red, green, blue = (min(255, int(v)) for v in match.groups())
        return red, green, blue
    raise ValueError(f"unknown colour {text!r}: use #rrggbb, rgb(r, g, b) or a basic colour name")


def _palette_key(file: FabFile) -> tuple[str, str]:
    key = file.layer.group, file.layer.side
    return ("drill", "n/a") if file.is_drill else key if key in PALETTE else ("other", "n/a")


def default_colour(file: FabFile) -> Colour:
    return PALETTE[_palette_key(file)]


def stack_order(file: FabFile) -> tuple[int, int]:
    """Sort key for drawing, bottom of the stack first."""
    return list(PALETTE).index(_palette_key(file)), -(file.layer.copper_number or 0)


@dataclass
class Shape:
    """Areas of one colour. ``outline`` strokes their edges instead of filling them."""

    layer: str
    colour: Colour
    paths: Paths
    opacity: float = 1.0
    outline: bool = False


def layer_shapes(
    file: FabFile,
    colour: Colour,
    opacity: float = 1.0,
    *,
    sketch: frozenset[str] = frozenset(),
    ghost: bool = False,
    highlighted: Callable[[FabObject], bool] | None = None,
) -> list[Shape]:
    """Drawable shapes of one layer, bottom first. ``sketch`` holds object kinds.

    Clear objects are cut out of the shapes below them, so every output format can draw the
    result, and lower layers show through. With ``ghost`` they are drawn instead.
    """
    faded = opacity if highlighted is None else opacity * 0.25
    base, lines = (Shape(file.name, colour, [], faded, outline) for outline in (False, True))
    marked, marked_lines = (
        Shape(file.name, HIGHLIGHT, [], outline=outline) for outline in (False, True)
    )
    ghosts = Shape(file.name, GHOST, [], faded)
    cutting = not ghost and not all(o.dark for o in file.objects)
    for dark, run in groupby(file.objects, key=lambda o: o.dark):
        added: dict[int, Paths] = defaultdict(list)
        for o in run:
            if dark:
                pair = (marked, marked_lines) if highlighted and highlighted(o) else (base, lines)
                added[id(pair[o.kind in sketch])].extend(o.paths)
            else:
                added[id(ghosts)].extend(o.paths)
        for shape in (base, lines, ghosts, marked, marked_lines):
            if not cutting or shape.outline:
                shape.paths.extend(added[id(shape)])
            elif dark:
                shape.paths = merge("union", shape.paths, added[id(shape)])
            elif shape is not ghosts:
                shape.paths = merge("difference", shape.paths, added[id(ghosts)])
    return [s for s in (base, lines, ghosts, marked, marked_lines) if s.paths]


def _number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def pixel_size(box: Box, dpi: int) -> tuple[int, int]:
    """Pixels of a PNG of ``box``, refused when the image would be too large."""
    width, height = (max(1, round((box[i + 2] - box[i]) * dpi / 25.4)) for i in (0, 1))
    if width * height > MAX_PIXELS:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The image would have {width} x {height} pixels; the limit is {MAX_PIXELS}.",
            reason="image_too_large",
            hint="Lower dpi or give a region.",
        )
    return width, height


def to_svg(
    shapes: Sequence[Shape],
    box: Box,
    size: tuple[int, int] | None = None,
    *,
    background: Colour | None = None,
    mirror: bool = False,
) -> str:
    """An SVG in millimetres with Y up, or one that fills ``size`` pixels."""
    x1, y1, x2, y2 = box
    width, height = _number(x2 - x1), _number(y2 - y1)
    size_text = (
        f'width="{size[0]}" height="{size[1]}" preserveAspectRatio="none"'
        if size
        else f'width="{width}mm" height="{height}mm"'
    )
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" {size_text} viewBox="0 0 {width} {height}">']
    if background is not None:
        parts.append(f'<rect width="{width}" height="{height}" fill="{_css(background)}"/>')
    if mirror:
        parts.append(f'<g transform="matrix(-1 0 0 1 {width} 0)">')
    for shape in shapes:
        paint = (
            f'fill="none" stroke="{_css(shape.colour)}" stroke-width="{OUTLINE_WIDTH}"'
            if shape.outline
            else f'fill="{_css(shape.colour)}"'
        )
        data = "".join(
            "M" + "L".join(f"{_number(x / NM - x1)} {_number(y2 - y / NM)}" for x, y in path) + "Z"
            for path in shape.paths
        )
        parts.append(
            f'<g data-layer="{escape(shape.layer)}" opacity="{_number(shape.opacity)}" {paint}>'
            f'<path d="{data}"/></g>'
        )
    if mirror:
        parts.append("</g>")
    return "\n".join([*parts, "</svg>\n"])


def _css(colour: Colour) -> str:
    return "#" + "".join(f"{c:02x}" for c in colour)


def to_pdf(
    shapes: Sequence[Shape], box: Box, *, background: Colour | None = None, mirror: bool = False
) -> bytes:
    """A one-page PDF at true scale with a 5 mm margin."""
    x1, y1, x2, y2 = box
    margin, scale = 5.0, 72 / 25.4
    frame = f"0 0 {_number(x2 - x1)} {_number(y2 - y1)} re"

    def rgb(colour: Colour) -> str:
        return " ".join(_number(c / 255) for c in colour)

    inset = _number(margin * scale)
    content = [f"{_number(scale)} 0 0 {_number(scale)} {inset} {inset} cm", f"{frame} W n"]
    if background is not None:
        content.append(f"{rgb(background)} rg {frame} f")
    if mirror:
        content.append(f"-1 0 0 1 {_number(x2 - x1)} 0 cm")
    opacities = list(dict.fromkeys(_number(s.opacity) for s in shapes))
    for shape in shapes:
        content.append(f"/G{opacities.index(_number(shape.opacity))} gs")
        line = f"RG {OUTLINE_WIDTH} w" if shape.outline else "rg"
        content.append(f"{rgb(shape.colour)} {line}")
        for path in shape.paths:
            corners = [f"{_number(x / NM - x1)} {_number(y / NM - y1)}" for x, y in path]
            content.append(f"{corners[0]} m " + "".join(f"{c} l " for c in corners[1:]) + "h")
        content.append("S" if shape.outline else "f")
    stream = zlib.compress("\n".join(content).encode("ascii"))
    states = " ".join(f"/G{i} << /ca {o} /CA {o} >>" for i, o in enumerate(opacities))
    page = " ".join(_number((v + 2 * margin) * scale) for v in (x2 - x1, y2 - y1))
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page}] /Contents 4 0 R "
        f"/Resources << /ExtGState << {states} >> >> >>".encode("ascii"),
        f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"), list[int]()
    for number, body in enumerate(bodies, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    start, count = len(out), len(bodies) + 1
    out += f"xref\n0 {count}\n0000000000 65535 f \n".encode("ascii")
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode("ascii")
    out += f"trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode("ascii")
    return bytes(out)
