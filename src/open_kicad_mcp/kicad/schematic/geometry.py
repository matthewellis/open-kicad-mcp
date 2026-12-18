# SPDX-License-Identifier: Apache-2.0
"""What is drawn where on a sheet: symbol envelopes and the page (A-SCH-58, A-SCH-59).

An envelope holds the drawing and the pin lines of a placed unit, without texts. It differs from
``bodies.body_box``, which answers "how much room to keep" when placing: that one always gives a
box in mm, with a margin when a symbol has no drawing. Here a symbol without a definition has no
envelope, nothing is padded, and the lines themselves are kept for crossing tests.

All values are sheet units (0.0001 mm), also in boxes.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import TypeAlias, TypeVar

from ..board.geometry import Box, arc_points, bezier_points
from ..sexpr import Node
from .connectivity import Pin, SheetGraph, Wire, distance, segments
from .embedding import embedded, parts_of
from .symbols import PlacedPin, PlacedSymbol, Point, node_point, to_units, transform

T = TypeVar("T")
Segment: TypeAlias = tuple[Point, Point]

_STEPS = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}
#: How far the box of a symbol shrinks before a wire counts as running through it.
_SKIN = to_units(0.5)
_TRIM = to_units(0.2)


def direction(angle: int) -> Point:
    """The unit step on screen for 0 right, 90 up, 180 left and 270 down."""
    return _STEPS[angle % 360]


# Boxes ------------------------------------------------------------------------------------------


def overlap(a: Box, b: Box) -> tuple[float, float]:
    """The depth of the overlap on each axis; negative when the boxes are apart."""
    return (
        min(a.x_max, b.x_max) - max(a.x_min, b.x_min),
        min(a.y_max, b.y_max) - max(a.y_min, b.y_min),
    )


def meet(a: Box, b: Box, margin: float = 0) -> bool:
    """Whether the boxes overlap, or come closer than ``margin``. Touching is not enough."""
    return min(overlap(a, b)) > -margin


def shared(a: Box, b: Box) -> Box:
    """The part that two boxes have in common, or the gap between them."""
    xs = sorted((max(a.x_min, b.x_min), min(a.x_max, b.x_max)))
    ys = sorted((max(a.y_min, b.y_min), min(a.y_max, b.y_max)))
    return Box(xs[0], ys[0], xs[1], ys[1])


def inside(point: Point, box: Box) -> bool:
    return box.x_min <= point[0] <= box.x_max and box.y_min <= point[1] <= box.y_max


def crosses(line: Segment, box: Box, *, closed: bool = False) -> bool:
    """Whether part of a line is in the interior of a box; with ``closed``, on its edge too."""
    (x, y), (x2, y2) = line
    if box.x_max < box.x_min or box.y_max < box.y_min:
        return False
    start, end = 0.0, 1.0
    for at, step, low, high in (
        (x, x2 - x, box.x_min, box.x_max),
        (y, y2 - y, box.y_min, box.y_max),
    ):
        if step == 0:
            if not (low <= at <= high if closed else low < at < high):
                return False
            continue
        near, far = sorted(((low - at) / step, (high - at) / step))
        start, end = max(start, near), min(end, far)
    return start <= end if closed else start < end


def cross(a: Segment, b: Segment) -> bool:
    """Whether two lines cross. Touching at an end and lying on each other do not count."""

    def side(line: Segment, point: Point) -> int:
        (x, y), (x2, y2) = line
        turn = (x2 - x) * (point[1] - y) - (y2 - y) * (point[0] - x)
        return (turn > 0) - (turn < 0)

    return side(a, b[0]) * side(a, b[1]) < 0 and side(b, a[0]) * side(b, a[1]) < 0


def pairs(items: Sequence[T], box: Callable[[T], Box], margin: float = 0) -> Iterator[tuple[T, T]]:
    """Every pair of items whose boxes meet, each in the order of ``items``."""
    order = sorted(range(len(items)), key=lambda i: box(items[i]).x_min)
    found: list[tuple[int, int]] = []
    for place, i in enumerate(order):
        mine = box(items[i])
        for j in order[place + 1 :]:
            if box(items[j]).x_min >= mine.x_max + margin:
                break
            if meet(mine, box(items[j]), margin):
                found.append((min(i, j), max(i, j)))
    for i, j in sorted(found):
        yield items[i], items[j]


# Symbols ----------------------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class Body:
    """The drawing of one placed unit."""

    symbol: PlacedSymbol
    #: Outlines, without pin lines and texts.
    lines: tuple[Segment, ...]
    pin_lines: tuple[Segment, ...]

    @cached_property
    def core(self) -> Box | None:
        """The box around the outlines only."""
        return Box.around(p for line in self.lines for p in line)

    @cached_property
    def box(self) -> Box | None:
        """The envelope. None when the sheet has no definition of the symbol, or an empty one."""
        return Box.around(p for line in (*self.lines, *self.pin_lines) for p in line)


def read_bodies(sheet: Node, symbols: Iterable[PlacedSymbol]) -> list[Body]:
    drawn: dict[tuple[str, int, int], list[list[Point]]] = {}
    found: list[Body] = []
    for symbol in symbols:
        name = symbol.node.value_of("lib_name") or symbol.lib_id
        key = (name, symbol.unit, symbol.style)
        if key not in drawn:
            definition = embedded(sheet, name)
            drawn[key] = list(_chains(definition, symbol)) if definition is not None else []
        x, y = symbol.at
        lines: list[Segment] = []
        for chain in drawn[key]:
            moved = [transform(p, symbol.rotation, symbol.mirror) for p in chain]
            points = [(x + dx, y + dy) for dx, dy in moved]
            lines += itertools.pairwise(points)
        found.append(Body(symbol, tuple(lines), tuple(map(pin_line, symbol.pins))))
    return found


def pin_line(pin: PlacedPin) -> Segment:
    (x, y), (dx, dy) = pin.at, direction(pin.outward)
    return pin.at, (x - dx * pin.length, y - dy * pin.length)


def _chains(definition: Node, symbol: PlacedSymbol) -> Iterator[list[Point]]:
    """The outlines of a unit as offsets from its origin, with +Y down."""
    for unit, style, part in parts_of(definition):
        if unit in (0, symbol.unit) and style in (0, symbol.style):
            for shape in part.nodes():
                if points := _outline(shape):
                    yield [(round(px), -round(py)) for px, py in points]


def _outline(shape: Node) -> Sequence[tuple[float, float]]:
    def at(head: str) -> Point:
        return node_point(shape.find(head))

    match shape.head:
        case "rectangle":
            (x, y), (x2, y2) = at("start"), at("end")
            return [(x, y), (x2, y), (x2, y2), (x, y2), (x, y)]
        case "circle":
            (x, y), r = at("center"), to_units(shape.value_of("radius") or "0")
            east, west = (x + r, y), (x - r, y)
            return [*arc_points(east, (x, y + r), west), *arc_points(west, (x, y - r), east)]
        case "arc":
            return arc_points(at("start"), at("mid"), at("end"))
        case "polyline" | "bezier":
            pts = shape.find("pts")
            points = [node_point(xy) for xy in pts.find_all("xy")] if pts is not None else []
            if shape.head == "bezier" and len(points) == 4:
                a, b, c, d = points
                return bezier_points((a, b, c, d))
            return points
        case _:
            return []


# Wires ------------------------------------------------------------------------------------------


def crosses_body(wire: Wire, body: Body) -> bool:
    """Whether a wire runs through a symbol instead of only reaching one of its pins."""
    if body.box is None:
        return False
    core = body.box.grown(-_SKIN)
    if not any(crosses(s, core) for s in segments(wire)):
        return False
    start, end = wire.ends
    pins = {p.at: p for p in body.symbol.pins}
    if (start in pins) == (end in pins):
        return True
    points = wire.points if start in pins else wire.points[::-1]
    (x, y), (nx, ny) = points[0], points[1]
    length = distance(points[0], points[1])
    if length == 0:
        return True
    dx, dy = direction(pins[points[0]].outward)
    if ((nx - x) * dx + (ny - y) * dy) / length > 0.999:
        return False
    cut = min(_TRIM, length / 2) / length
    first = ((round(x + (nx - x) * cut), round(y + (ny - y) * cut)), (nx, ny))
    rest = itertools.pairwise(points[1:])
    return any(crosses(s, core) for s in (first, *rest))


def pins_on_wires(graph: SheetGraph, pins: Iterable[Pin]) -> Iterator[tuple[Pin, Wire]]:
    """Pins that a wire passes without a junction, so that they are not connected to it."""
    for pin in pins:
        if not graph.junction_at(pin.at):
            for wire in graph.wires_through(pin.at):
                yield pin, wire


@dataclass(frozen=True)
class WireOverlap:
    a: Wire
    b: Wire
    start: Point
    end: Point


def wire_overlaps(wires: Sequence[Wire], tolerance: float) -> list[WireOverlap]:
    """Wires that run on top of each other for some length."""
    lines = [(wire, s) for wire in wires for s in segments(wire) if s[0] != s[1]]

    def box(item: tuple[Wire, Segment]) -> Box:
        (x, y), (x2, y2) = item[1]
        return Box(min(x, x2), min(y, y2), max(x, x2), max(y, y2))

    found: list[WireOverlap] = []
    # The margin makes boxes without any width or height meet.
    for (a, first), (b, second) in pairs(lines, box, tolerance + 1):
        if a is not b and (span := _common(first, second, tolerance)) is not None:
            found.append(WireOverlap(a, b, *span))
    return found


def _common(a: Segment, b: Segment, tolerance: float) -> Segment | None:
    """The stretch of ``a`` that ``b`` covers."""
    (ax, ay), (bx, by) = a[0], b[0]
    ux, uy = a[1][0] - ax, a[1][1] - ay
    vx, vy = b[1][0] - bx, b[1][1] - by
    length = distance(*a)
    if abs(ux * vy - uy * vx) > tolerance * max(length, distance(*b)):
        return None
    if abs(ux * (by - ay) - uy * (bx - ax)) > tolerance * length:
        return None
    along = sorted(((x - ax) * ux + (y - ay) * uy) / length for x, y in b)
    start, end = max(0.0, along[0]), min(length, along[1])
    if end - start < 1:
        return None
    return (
        (round(ax + ux * start / length), round(ay + uy * start / length)),
        (round(ax + ux * end / length), round(ay + uy * end / length)),
    )


# Page -------------------------------------------------------------------------------------------

#: Width and height in mm, landscape. Keys are in lower case.
_PAPERS: Mapping[str, tuple[float, float]] = {
    "a5": (210, 148),
    "a4": (297, 210),
    "a3": (420, 297),
    "a2": (594, 420),
    "a1": (841, 594),
    "a0": (1189, 841),
    "a": (279.4, 215.9),
    "b": (431.8, 279.4),
    "c": (558.8, 431.8),
    "d": (863.6, 558.8),
    "e": (1117.6, 863.6),
    "gerber": (812.8, 812.8),
    "usletter": (279.4, 215.9),
    "uslegal": (355.6, 215.9),
    "usledger": (431.8, 279.4),
}


@dataclass(frozen=True)
class Page:
    """The paper of a sheet, with its size in mm as it is turned."""

    paper: str
    width: float
    height: float

    @property
    def frame(self) -> Box:
        """The border of KiCad's default drawing sheet, in sheet units."""
        return Box(*map(to_units, (10, 10, self.width - 10, self.height - 10)))

    @property
    def title_block(self) -> Box:
        w, h = self.width, self.height
        return Box(*map(to_units, (w - 120, h - 44, w - 10, h - 10)))


def page_of(sheet: Node) -> Page:
    node = sheet.find("paper")
    name = (node.get(0) if node is not None else None) or "A4"
    if node is not None and name.lower() == "user":
        return Page(name, node.get_float(1, 0) or 0, node.get_float(2, 0) or 0)
    width, height = _PAPERS.get(name.lower(), _PAPERS["a4"])
    if node is not None and any(a.value == "portrait" for a in node.atoms()):
        width, height = height, width
    return Page(name, width, height)
