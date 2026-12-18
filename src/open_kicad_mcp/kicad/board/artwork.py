# SPDX-License-Identifier: Apache-2.0
"""SVG artwork as board polygons (A-PCB-12)."""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

import pyclipper

from ...errors import ErrorKind, OkmError
from .geometry import Box, Point, polygon_area

_clipper: Any = pyclipper  # it has no type information
_NUMBER = r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
_ELLIPSE_STEPS, _CURVE_STEPS, _ARC_STEPS = 36, 16, 20
#: Never drawn where they stand, so leaving them out loses nothing.
_DEFINITIONS = {
    *("defs", "symbol", "clipPath", "mask", "pattern", "marker", "filter", "style", "script"),
    *("linearGradient", "radialGradient", "title", "desc", "metadata", "namedview"),
}
_SHAPES = {"path", "rect", "circle", "ellipse", "polygon", "polyline", "line"}
_GROUPS = {"svg", "g", "a", "switch"}

Ring = list[tuple[int, int]]


@dataclass(frozen=True)
class Matrix:
    """The SVG transform ``matrix(a b c d e f)``."""

    a: float = 1
    b: float = 0
    c: float = 0
    d: float = 1
    e: float = 0
    f: float = 0

    def __matmul__(self, o: Matrix) -> Matrix:
        return Matrix(
            self.a * o.a + self.c * o.b,
            self.b * o.a + self.d * o.b,
            self.a * o.c + self.c * o.d,
            self.b * o.c + self.d * o.d,
            self.a * o.e + self.c * o.f + self.e,
            self.b * o.e + self.d * o.f + self.f,
        )

    def apply(self, p: Point) -> Point:
        return self.a * p[0] + self.c * p[1] + self.e, self.b * p[0] + self.d * p[1] + self.f


@dataclass
class _Subpath:
    points: list[Point]
    closed: bool


@dataclass
class _Shape:
    subpaths: list[_Subpath]
    filled: bool
    stroked: bool
    even_odd: bool


@dataclass
class Artwork:
    """Polygons in mm. ``strokes_not_drawn`` and ``skipped`` count what is missing from them."""

    polygons: list[list[Point]] = field(default_factory=list[list[Point]])
    holes: int = 0
    strokes_not_drawn: int = 0
    skipped: int = 0
    has_stylesheet: bool = False

    @property
    def box(self) -> Box:
        box = Box.around(p for polygon in self.polygons for p in polygon)
        assert box is not None
        return box


def _bad(reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field="svg", reason=reason)


def import_svg(text: str | bytes, *, at: Point, width: float, filled: bool) -> Artwork:
    """The drawing scaled to ``width`` mm with its top left corner at ``at``.

    With ``filled`` every filled region becomes one polygon; its holes are joined to the edge by
    zero-width cuts. Otherwise every closed outline becomes a polygon of its own.
    """
    art = Artwork()
    shapes = list(_shapes(_parse(text), Matrix(), {}, art))
    drawn = [s for s in shapes if s.filled or (not filled and s.stroked)]
    if filled:
        art.strokes_not_drawn += sum(s.stroked for s in shapes if not s.filled)
    else:
        opened = [s for s in drawn if not s.filled and not any(p.closed for p in s.subpaths)]
        art.strokes_not_drawn += len(opened)
        drawn = [s for s in drawn if s not in opened]
    box = Box.around(p for shape in drawn for sub in shape.subpaths for p in sub.points)
    if box is None:
        raise _bad("no_drawable_shapes", "The SVG has no visible shape that can be drawn.")
    if box.width <= 0:
        raise _bad("svg_zero_size", "The drawing in the SVG has no width.")
    scale = width / box.width

    def place(p: Point) -> tuple[int, int]:  # to nanometres
        x, y = (p[0] - box.x_min) * scale + at[0], (p[1] - box.y_min) * scale + at[1]
        return round(x * 1e6), round(y * 1e6)

    for shape in drawn:
        # A stroke outlines only what is closed; a fill closes every subpath.
        rings = [[place(p) for p in s.points] for s in shape.subpaths if shape.filled or s.closed]
        for outer, holes in _regions([r for r in rings if len(r) > 2], shape.even_odd):
            made = [_fracture(outer, holes)] if filled else [outer, *holes]
            art.holes += len(holes)
            for ring in made:
                points = [(x / 1e6, y / 1e6) for x, y in ring]
                if len(points) > 2 and abs(polygon_area(points)) > 1e-9:
                    art.polygons.append(points)
    if not art.polygons:
        raise _bad(
            "no_valid_polygons_after_scaling",
            "No shape in the SVG encloses an area. Lines drawn with a stroke must be converted to "
            "outlines in the drawing program.",
        )
    return art


@dataclass
class SvgOutlines:
    """Every subpath of every visible shape, filled or stroked, curves flattened."""

    #: Points in SVG user units (96 an inch), transforms and viewport applied, and whether the
    #: subpath is closed.
    paths: list[tuple[list[Point], bool]]
    skipped: int
    has_stylesheet: bool


def svg_outlines(text: str | bytes) -> SvgOutlines:
    """The outlines of an SVG drawing, for importers that place them themselves."""
    art = Artwork()
    shapes = list(_shapes(_parse(text), Matrix(), {}, art))
    paths = [(sub.points, sub.closed) for shape in shapes for sub in shape.subpaths]
    return SvgOutlines(paths, art.skipped, art.has_stylesheet)


# Regions ----------------------------------------------------------------------------------------


def _regions(rings: list[Ring], even_odd: bool) -> Iterator[tuple[Ring, list[Ring]]]:
    """The outer edges and holes of what a fill rule paints."""
    if not rings:
        return
    union = _clipper.Pyclipper()
    try:
        union.AddPaths(rings, _clipper.PT_SUBJECT, True)
    except _clipper.ClipperException:  # no ring has an area
        return
    rule = _clipper.PFT_EVENODD if even_odd else _clipper.PFT_NONZERO
    stack: list[Any] = list(union.Execute2(_clipper.CT_UNION, rule, rule).Childs)
    while stack:
        outer = stack.pop(0)
        holes = list(outer.Childs)
        yield _ring(outer), [_ring(hole) for hole in holes]
        stack += [island for hole in holes for island in hole.Childs]


def _ring(node: Any) -> Ring:
    return [(int(x), int(y)) for x, y in node.Contour]


def _fracture(outer: Ring, holes: list[Ring]) -> Ring:
    """One ring that encloses the same area, as KiCad does for zone fills.

    From the leftmost point of each hole a cut runs left to the nearest edge. Going through the
    holes from left to right, that edge always belongs to the part that is already joined.
    """
    ring = list(outer)
    for hole in sorted(holes, key=min):
        first = hole.index(min(hole))
        x, y = hole[first]
        best: tuple[float, int] | None = None
        for i, (a, b) in enumerate(zip(ring, [*ring[1:], ring[0]], strict=True)):
            if a[1] == b[1]:
                touching = [p[0] for p in (a, b) if a[1] == y and p[0] <= x]
                cut = max(touching, default=None)
            elif min(a[1], b[1]) <= y <= max(a[1], b[1]):
                cut = a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1])
            else:
                continue
            if cut is not None and cut <= x and (best is None or cut > best[0]):
                best = cut, i
        if best is None:  # not possible for a hole inside the ring
            continue
        corner = round(best[0]), y
        walk = [*hole[first:], *hole[:first], hole[first]]
        ring[best[1] + 1 : best[1] + 1] = [corner, *walk, corner]
    return ring


# The SVG tree -----------------------------------------------------------------------------------


def _parse(text: str | bytes) -> ElementTree.Element:
    marker = b"<!ENTITY" if isinstance(text, bytes) else "<!ENTITY"
    if marker in text:  # type: ignore[operator]
        raise _bad("svg_parse_error", "The SVG declares entities, which are not expanded.")
    try:
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, ValueError, LookupError) as exc:
        raise _bad("svg_parse_error", f"The SVG is not valid XML: {exc}") from exc
    if _tag(root) != "svg":
        raise _bad("svg_parse_error", "The file is not an SVG drawing.")
    return root


def _tag(element: ElementTree.Element) -> str:
    return element.tag.rpartition("}")[2]


_STYLES = ("fill", "stroke", "fill-rule", "display", "visibility")


def _shapes(
    element: ElementTree.Element, matrix: Matrix, style: dict[str, str], art: Artwork
) -> Iterator[_Shape]:
    tag = _tag(element)
    if tag in _DEFINITIONS:
        art.has_stylesheet |= tag == "style"
        for child in element.iter():
            art.has_stylesheet |= _tag(child) == "style"
        return
    own = {name: element.get(name, "") for name in _STYLES if element.get(name)}
    for part in element.get("style", "").split(";"):
        name, _, value = part.partition(":")
        if name.strip() in _STYLES:
            own[name.strip()] = value.replace("!important", "").strip()
    if own.pop("display", "") == "none" or own.get("visibility") in ("hidden", "collapse"):
        art.skipped += 1
        return
    style = style | {k: v for k, v in own.items() if v != "inherit"}
    matrix = matrix @ _transform(element.get("transform", ""))
    if tag in _GROUPS:
        if tag == "svg":
            matrix = matrix @ _viewport(element)
        for child in element:
            yield from _shapes(child, matrix, style, art)
    elif tag in _SHAPES:
        subpaths = [
            _Subpath([matrix.apply(p) for p in sub.points], sub.closed)
            for sub in _subpaths(tag, element)
        ]
        shape = _Shape(
            subpaths,
            filled=tag != "line" and not _is_none(style.get("fill", "black")),
            stroked=not _is_none(style.get("stroke", "none")),
            even_odd=style.get("fill-rule") == "evenodd",
        )
        if subpaths and (shape.filled or shape.stroked):
            yield shape
    elif "}" not in element.tag or "www.w3.org/2000/svg" in element.tag:
        art.skipped += 1


def _is_none(paint: str) -> bool:
    return paint.lower() in ("none", "transparent")


_UNITS = {"": 1, "px": 1, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96, "pt": 96 / 72, "pc": 16}


def _length(element: ElementTree.Element, name: str, default: float = 0) -> float:
    """A length in px. Percentages need a viewport and count as missing."""
    match = re.fullmatch(rf"\s*({_NUMBER})\s*([a-z]*)\s*", element.get(name, ""))
    if match is None or match[2] not in _UNITS:
        return default
    return float(match[1]) * _UNITS[match[2]]


def _numbers(text: str) -> list[float]:
    return [float(n) for n in re.findall(_NUMBER, text)]


def _viewport(element: ElementTree.Element) -> Matrix:
    """What ``viewBox`` does to the coordinates inside an ``svg`` element."""
    moved = Matrix(e=_length(element, "x"), f=_length(element, "y"))
    view = _numbers(element.get("viewBox", ""))
    if len(view) != 4 or view[2] <= 0 or view[3] <= 0:
        return moved
    sx = _length(element, "width", view[2]) / view[2]
    sy = _length(element, "height", view[3]) / view[3]
    if sx <= 0 or sy <= 0:
        return moved
    if element.get("preserveAspectRatio", "").strip() != "none":
        # The drawing's position is decided by the caller, so only the scale matters.
        sx = sy = min(sx, sy)
    return moved @ Matrix(a=sx, d=sy, e=-view[0] * sx, f=-view[1] * sy)


def _transform(text: str) -> Matrix:
    matrix = Matrix()
    for name, arguments in re.findall(r"(\w+)\s*\(([^)]*)\)", text):
        v = _numbers(arguments)
        if name == "matrix" and len(v) == 6:
            step = Matrix(*v)
        elif name == "translate" and v:
            step = Matrix(e=v[0], f=v[1] if len(v) > 1 else 0)
        elif name == "scale" and v:
            step = Matrix(a=v[0], d=v[1] if len(v) > 1 else v[0])
        elif name == "rotate" and v:
            c, s = math.cos(math.radians(v[0])), math.sin(math.radians(v[0]))
            step = Matrix(c, s, -s, c)
            if len(v) == 3:
                step = Matrix(e=v[1], f=v[2]) @ step @ Matrix(e=-v[1], f=-v[2])
        elif name == "skewX" and v:
            step = Matrix(c=math.tan(math.radians(v[0])))
        elif name == "skewY" and v:
            step = Matrix(b=math.tan(math.radians(v[0])))
        else:
            raise _bad("svg_parse_error", f"The SVG has a transform {name}({arguments}).")
        matrix = matrix @ step
    return matrix


# Shapes -----------------------------------------------------------------------------------------


def _subpaths(tag: str, element: ElementTree.Element) -> list[_Subpath]:
    def get(name: str) -> float:
        return _length(element, name)

    if tag == "path":
        return _path(element.get("d", ""))
    if tag == "line":
        return [_Subpath([(get("x1"), get("y1")), (get("x2"), get("y2"))], False)]
    if tag in ("polygon", "polyline"):
        v = _numbers(element.get("points", ""))
        points = list(zip(v[::2], v[1::2], strict=False))
        return [_Subpath(points, tag == "polygon")] if points else []
    if tag == "rect":
        x, y, w, h = get("x"), get("y"), get("width"), get("height")
        rx, ry = _length(element, "rx", -1), _length(element, "ry", -1)
        rx, ry = (rx if rx >= 0 else max(ry, 0)), (ry if ry >= 0 else max(rx, 0))
        if w <= 0 or h <= 0:
            return []
        return [_Subpath(_rounded(x, y, w, h, min(rx, w / 2), min(ry, h / 2)), True)]
    rx, ry = (get("r"), get("r")) if tag == "circle" else (get("rx"), get("ry"))
    if rx <= 0 or ry <= 0:
        return []
    turns = (math.tau * i / _ELLIPSE_STEPS for i in range(_ELLIPSE_STEPS))
    cx, cy = get("cx"), get("cy")
    return [_Subpath([(cx + rx * math.cos(t), cy + ry * math.sin(t)) for t in turns], True)]


def _rounded(x: float, y: float, w: float, h: float, rx: float, ry: float) -> list[Point]:
    if rx <= 0 or ry <= 0:
        return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
    points: list[Point] = []
    quarter = _ELLIPSE_STEPS // 4
    corners = (
        (x + w - rx, y + ry),
        (x + w - rx, y + h - ry),
        (x + rx, y + h - ry),
        (x + rx, y + ry),
    )
    for i, (cx, cy) in enumerate(corners):
        for step in range(quarter + 1):
            t = math.pi / 2 * (i - 1 + step / quarter)
            points.append((cx + rx * math.cos(t), cy + ry * math.sin(t)))
    return points


_ARGUMENTS = {"M": 2, "L": 2, "H": 1, "V": 1, "C": 6, "S": 4, "Q": 4, "T": 2, "A": 7, "Z": 0}


def _path_commands(data: str) -> Iterator[tuple[str, list[float]]]:
    """Commands with their arguments, up to the first error, as the SVG standard asks."""
    number, flag = re.compile(rf"[\s,]*({_NUMBER})"), re.compile(r"[\s,]*([01])")
    letter = re.compile(r"[\s,]*([MLHVCSQTAZmlhvcsqtaz])")
    at = 0
    while match := letter.match(data, at):
        command, at = match[1], match.end()
        count = _ARGUMENTS[command.upper()]
        if count == 0:
            yield command, []
            continue
        first = True
        while first or number.match(data, at):
            values: list[float] = []
            for i in range(count):
                # Arc flags may be written without a space after them.
                found = (flag if command in "Aa" and i in (3, 4) else number).match(data, at)
                if found is None:
                    return
                values.append(float(found[1]))
                at = found.end()
            yield command, values
            first = False
            if command in "Mm":  # more points after a move are lines
                command = "L" if command == "M" else "l"


def _path(data: str) -> list[_Subpath]:
    subpaths: list[_Subpath] = []
    current: Point = (0, 0)
    control: Point | None = None  # the last control point, for S and T
    previous = ""
    for command, values in _path_commands(data):
        kind = command.upper()
        if kind == "Z":
            if subpaths:
                subpaths[-1].closed = True
                current = subpaths[-1].points[0]
            previous = kind
            continue
        ox, oy = current if command.islower() else (0, 0)
        if kind == "M":
            current = values[0] + ox, values[1] + oy
            subpaths.append(_Subpath([current], False))
            previous = kind
            continue
        if not subpaths:
            return []
        if subpaths[-1].closed:  # drawing goes on from where Z returned to
            subpaths.append(_Subpath([current], False))
        points = subpaths[-1].points
        if kind == "H":
            end = values[0] + ox, current[1]
        elif kind == "V":
            end = current[0], values[0] + oy
        else:
            end = values[-2] + ox, values[-1] + oy
        mirrored = (
            (2 * current[0] - control[0], 2 * current[1] - control[1]) if control else current
        )
        pairs = [(values[i] + ox, values[i + 1] + oy) for i in range(0, len(values) - 1, 2)]
        if kind in ("C", "S"):
            if kind == "S":
                pairs.insert(0, mirrored if previous in ("C", "S") else current)
            control = pairs[1]
            points += _bezier([current, *pairs])
        elif kind in ("Q", "T"):
            if kind == "T":
                pairs.insert(0, mirrored if previous in ("Q", "T") else current)
            control = pairs[0]
            points += _bezier([current, *pairs])
        elif kind == "A":
            points += _arc(current, end, *values[:5])
        else:
            points.append(end)
        current, previous = end, kind
    return [s for s in subpaths if len(s.points) > 1]


def _bezier(control: list[Point]) -> list[Point]:
    degree = len(control) - 1
    weights = [math.comb(degree, i) for i in range(degree + 1)]
    points: list[Point] = []
    for step in range(1, _CURVE_STEPS + 1):
        t = step / _CURVE_STEPS
        blend = [w * t**i * (1 - t) ** (degree - i) for i, w in enumerate(weights)]
        points.append(
            (
                sum(b * p[0] for b, p in zip(blend, control, strict=True)),
                sum(b * p[1] for b, p in zip(blend, control, strict=True)),
            )
        )
    return points


def _arc(
    start: Point, end: Point, rx: float, ry: float, turn: float, large: float, sweep: float
) -> list[Point]:
    """An elliptical arc from its end points (SVG 2, appendix B.2.4)."""
    rx, ry = abs(rx), abs(ry)
    if start == end:
        return []
    if rx == 0 or ry == 0:
        return [end]
    c, s = math.cos(math.radians(turn)), math.sin(math.radians(turn))
    dx, dy = (start[0] - end[0]) / 2, (start[1] - end[1]) / 2
    x, y = c * dx + s * dy, -s * dx + c * dy
    size = (x / rx) ** 2 + (y / ry) ** 2
    if size > 1:  # too small to reach: grow it until it does
        rx, ry = rx * math.sqrt(size), ry * math.sqrt(size)
    below = (rx * y) ** 2 + (ry * x) ** 2
    factor = math.sqrt(max(0.0, (rx * ry) ** 2 / below - 1)) * (-1 if large == sweep else 1)
    ux, uy = factor * rx * y / ry, -factor * ry * x / rx
    cx = c * ux - s * uy + (start[0] + end[0]) / 2
    cy = s * ux + c * uy + (start[1] + end[1]) / 2
    first = math.atan2((y - uy) / ry, (x - ux) / rx)
    last = math.atan2((-y - uy) / ry, (-x - ux) / rx)
    angle = (last - first) % math.tau
    if not sweep:
        angle -= math.tau
    points: list[Point] = []
    for step in range(1, _ARC_STEPS):
        t = first + angle * step / _ARC_STEPS
        px, py = rx * math.cos(t), ry * math.sin(t)
        points.append((cx + c * px - s * py, cy + s * px + c * py))
    return [*points, end]
