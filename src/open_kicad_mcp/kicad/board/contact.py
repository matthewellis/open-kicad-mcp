# SPDX-License-Identifier: Apache-2.0
"""The copper of a board as exact shapes, and whether two pieces of it touch (A-RTE-02).

Every shape is a set of strokes: a point, a path or a filled polygon, swept by a disc. Distances
between strokes are exact. Curves become chords on a slightly larger disc, so a curve is never
smaller than the real one: a contact cannot be missed, only reported ``FLAT_MM`` too early.

Zone fills are left out, because KiCad fills around new copper. Text on copper is left out too.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from ...errors import ErrorKind, OkmError
from ..sexpr import Node
from .geometry import Box, Point, arc_center, bezier_points, rotate, segments_touch
from .items import item_id, point_of, points_of
from .layers import LAYER_ORDER, is_back, is_copper
from .model import BoardDoc

#: Largest distance between a curve and the chords that stand for it.
FLAT_MM = 1e-4
#: KiCad's own rounding. Copper this close touches.
TOUCH_MM = 1e-6
_CELL_MM = 5.0


@dataclass(frozen=True)
class Stroke:
    points: tuple[Point, ...]
    radius: float
    filled: bool = False

    @cached_property
    def sides(self) -> list[tuple[Point, Point]]:
        points = self.points
        if len(points) == 1:
            return [(points[0], points[0])]
        sides = list(itertools.pairwise(points))
        return [*sides, (points[-1], points[0])] if self.filled else sides

    @cached_property
    def box(self) -> Box:
        box = Box.around(self.points)
        assert box is not None
        return box.grown(self.radius)

    def moved(self, move: Callable[[Point], Point]) -> Stroke:
        return Stroke(tuple(map(move, self.points)), self.radius, self.filled)

    def contains(self, p: Point) -> bool:
        """Whether ``p`` is inside this filled polygon, as ``inside`` decides it."""
        box = self.box
        if p[0] < box.x_min or p[0] > box.x_max or p[1] < box.y_min or p[1] > box.y_max:
            return False
        if len(self.points) <= 64:
            return inside(p, self.points)
        return self.grid.crossings(p) % 2 == 1

    @cached_property
    def grid(self) -> _SideGrid:
        """The sides by grid cell, for strokes with many sides such as zone fills."""
        return _SideGrid(self.sides)


class _SideGrid:
    """Sides of one stroke in square cells, so that a lookup near a segment skips the far ones."""

    def __init__(self, sides: list[tuple[Point, Point]]) -> None:
        self.sides = sides
        xs = [p[0] for side in sides for p in side]
        ys = [p[1] for side in sides for p in side]
        # About as many cells across the stroke's box as it has sides.
        extent = max(max(xs) - min(xs), max(ys) - min(ys), 1e-3)
        self.cell = max(extent / max(1.0, math.sqrt(len(sides))), 1e-3)
        self.cells: dict[tuple[int, int], list[int]] = {}
        for index, (a, b) in enumerate(sides):
            for key in self._keys(
                min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])
            ):
                self.cells.setdefault(key, []).append(index)

    def _range(self, x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
        cell = self.cell
        return (
            math.floor(x0 / cell),
            math.floor(y0 / cell),
            math.floor(x1 / cell),
            math.floor(y1 / cell),
        )

    def _keys(self, x0: float, y0: float, x1: float, y1: float) -> Iterator[tuple[int, int]]:
        i0, j0, i1, j1 = self._range(x0, y0, x1, y1)
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                yield i, j

    @cached_property
    def _rows(self) -> dict[int, list[tuple[int, list[int]]]]:
        """The occupied cells of each row, left to right."""
        rows: dict[int, list[tuple[int, list[int]]]] = {}
        for (i, j), members in sorted(self.cells.items()):
            rows.setdefault(j, []).append((i, members))
        return rows

    def crossings(self, p: Point) -> int:
        """How many sides a ray from ``p`` towards +x crosses, with the rule of ``inside``."""
        i0, j, _, _ = self._range(p[0], p[1], p[0], p[1])
        seen: set[int] = set()
        count = 0
        for i, members in self._rows.get(j, ()):
            if i < i0:
                continue
            for index in members:
                if index in seen:
                    continue
                seen.add(index)
                (ax, ay), (bx, by) = self.sides[index]
                if (ay > p[1]) != (by > p[1]) and p[0] < (bx - ax) * (p[1] - ay) / (by - ay) + ax:
                    count += 1
        return count

    def near(self, a: Point, b: Point, reach: float) -> Iterable[tuple[Point, Point]]:
        """Every side that may lie within ``reach`` of the segment ``a``-``b``, and maybe more."""
        x0, y0 = min(a[0], b[0]) - reach, min(a[1], b[1]) - reach
        x1, y1 = max(a[0], b[0]) + reach, max(a[1], b[1]) + reach
        i0, j0, i1, j1 = self._range(x0, y0, x1, y1)
        found: set[int] = set()
        if (i1 - i0 + 1) * (j1 - j0 + 1) > len(self.cells):
            for (i, j), members in self.cells.items():
                if i0 <= i <= i1 and j0 <= j <= j1:
                    found.update(members)
        else:
            for key in self._keys(x0, y0, x1, y1):
                found.update(self.cells.get(key, ()))
        return [self.sides[i] for i in sorted(found)]


Shape = tuple[Stroke, ...]


# Distances --------------------------------------------------------------------------------------


def point_segment_distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    squared = dx * dx + dy * dy
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / squared if squared else 0.0
    t = min(1.0, max(0.0, t))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def inside(p: Point, ring: Sequence[Point]) -> bool:
    """Whether ``p`` is in the closed ring. Points on the border may go either way."""
    found = False
    for (ax, ay), (bx, by) in zip(ring, [*ring[1:], ring[0]], strict=True):
        if (ay > p[1]) != (by > p[1]) and p[0] < (bx - ax) * (p[1] - ay) / (by - ay) + ax:
            found = not found
    return found


def _apart(a: Box, b: Box, by: float = 0) -> bool:
    return (
        a.x_min - by > b.x_max
        or b.x_min - by > a.x_max
        or a.y_min - by > b.y_max
        or b.y_min - by > a.y_max
    )


def gap(a: Shape, b: Shape, limit: float = math.inf) -> float:
    """The distance between two shapes, not above 0 when they touch.

    Shapes further apart than ``limit`` may count as infinitely far, which is faster.
    """
    return min(
        (
            _between(s, t, limit) - s.radius - t.radius
            for s in a
            for t in b
            if not _apart(s.box, t.box, limit)
        ),
        default=math.inf,
    )


#: Above this many pairs of sides, a finite ``limit`` looks sides up through a grid.
_BRUTE_PAIRS = 64


def _between(s: Stroke, t: Stroke, limit: float = math.inf) -> float:
    if (s.filled and s.contains(t.points[0])) or (t.filled and t.contains(s.points[0])):
        return 0.0
    if math.isinf(limit) or len(s.sides) * len(t.sides) <= _BRUTE_PAIRS:
        pairs: Iterable[tuple[tuple[Point, Point], Iterable[tuple[Point, Point]]]] = (
            (side, t.sides) for side in s.sides
        )
    else:
        # Only sides whose centre lines come within the limit can give a distance that counts.
        reach = limit + s.radius + t.radius
        few, many = (s, t) if len(s.sides) <= len(t.sides) else (t, s)
        pairs = ((side, many.grid.near(*side, reach)) for side in few.sides)
    best = math.inf
    for (a, b), others in pairs:
        for c, d in others:
            if segments_touch(a, b, c, d):
                return 0.0
            best = min(
                best,
                point_segment_distance(a, c, d),
                point_segment_distance(b, c, d),
                point_segment_distance(c, a, b),
                point_segment_distance(d, a, b),
            )
    return best


def distance_to(shape: Shape, p: Point) -> float:
    return gap(shape, (Stroke((p,), 0.0),))


# Shapes -----------------------------------------------------------------------------------------


def arc_sweep(start: Point, mid: Point, end: Point) -> float:
    """The angle an arc turns through in radians, with its sign; 0 for points on one line."""
    center = arc_center(start, mid, end)
    if center is None:
        return 0.0
    cx, cy = center
    first, middle, last = (math.atan2(p[1] - cy, p[0] - cx) for p in (start, mid, end))
    sweep = (last - first) % math.tau
    return sweep if (middle - first) % math.tau <= sweep else sweep - math.tau


def arc_path(start: Point, mid: Point, end: Point, flat: float = FLAT_MM) -> list[Point]:
    """Points on an arc, so close that no chord is further than ``flat`` from it."""
    center = arc_center(start, mid, end)
    if center is None:
        return [start, mid, end]
    (cx, cy), radius = center, math.dist(center, start)
    sweep = arc_sweep(start, mid, end)
    step = 2 * math.acos(1 - flat / radius) if radius > flat else math.pi / 2
    count = max(2, math.ceil(abs(sweep) / step))
    first = math.atan2(start[1] - cy, start[0] - cx)
    turns = (first + sweep * i / count for i in range(1, count))
    inner = ((cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in turns)
    return [start, *inner, end]


def path_of(node: Node, flat: float = FLAT_MM) -> list[Point]:
    """The ``pts`` of a node with its arcs drawn out."""
    found: list[Point] = []
    pts = node.find("pts")
    for child in pts.nodes() if pts is not None else ():
        if child.head == "arc":
            start, mid, end = (point_of(child, name) for name in ("start", "mid", "end"))
            found += arc_path(start, mid, end, flat)
        else:
            found.append((child.get_float(0) or 0.0, child.get_float(1) or 0.0))
    return found


def _arc(start: Point, mid: Point, end: Point, half: float) -> Stroke:
    return Stroke(tuple(arc_path(start, mid, end)), half + FLAT_MM)


def track_shape(node: Node) -> Shape:
    half = float(node.value_of("width") or 0) / 2
    start, end = point_of(node, "start"), point_of(node, "end")
    if node.head == "arc":
        return (_arc(start, point_of(node, "mid"), end, half),)
    return (Stroke((start, end), half),)


def graphic_shape(node: Node) -> Shape:
    """The copper of a line, rectangle, arc, circle, polygon or curve. Nothing for text."""
    kind = node.head.partition("_")[2]
    half = float((node.find("stroke") or node).value_of("width") or 0) / 2
    solid = node.value_of("fill") not in (None, "no", "none")
    start, end = point_of(node, "start"), point_of(node, "end")
    if kind == "line":
        return (Stroke((start, end), half),)
    if kind == "arc":
        return (_arc(start, point_of(node, "mid"), end, half),)
    if kind == "circle":
        x, y = center = point_of(node, "center")
        r = math.dist(center, end)
        if solid:
            return (Stroke((center,), r + half),)
        left, right = (x - r, y), (x + r, y)
        return _arc(left, (x, y - r), right, half), _arc(right, (x, y + r), left, half)
    if kind == "curve":
        p = points_of(node)
        # This many steps stay well within the margin for curves of board size.
        if len(p) != 4:
            return ()
        return (Stroke(tuple(bezier_points((p[0], p[1], p[2], p[3]), 256)), half + 10 * FLAT_MM),)
    corners = path_of(node)
    if kind == "rect":
        corners = [start, (end[0], start[1]), end, (start[0], end[1])]
    if kind not in ("rect", "poly") or len(corners) < 2:
        return ()
    return (Stroke(tuple(corners if solid else [*corners, corners[0]]), half, solid),)


def _layer_row(node: Node, layer: str) -> Node | None:
    """What a padstack says about one layer, when it differs from the front."""
    stack = node.find("padstack")
    if stack is None:
        return None
    rows = {row.get(0): row for row in stack.find_all("layer")}
    return rows.get(layer) or (rows.get("Inner") if layer.startswith("In") else None)


def via_shape(node: Node, layer: str) -> Shape:
    row = _layer_row(node, layer)
    size = (row.value_of("size") if row is not None else None) or node.value_of("size") or 0
    return (Stroke((point_of(node, "at"),), float(size) / 2),)


def _pad_shape(pad: Node, layer: str) -> Shape:
    """The copper of a pad on one layer, around its own origin and before its rotation."""
    row = _layer_row(pad, layer)
    source = pad if row is None else row
    kind = pad.get(2) if row is None else row.value_of("shape")
    size = source.find("size") or pad.find("size")
    w = (size.get_float(0) if size is not None else None) or 0.0
    h = (size.get_float(1) if size is not None else None) or w
    holder = pad.find("drill") if row is None else row
    ox, oy = point_of(holder, "offset") if holder is not None else (0.0, 0.0)

    def shifted(strokes: Iterable[Stroke]) -> Shape:
        return tuple(s.moved(lambda p: (p[0] + ox, p[1] + oy)) for s in strokes)

    if kind == "custom":
        options, primitives = source.find("options"), source.find("primitives")
        kind = (options.value_of("anchor") if options is not None else None) or "circle"
        drawn = primitives.nodes() if primitives is not None else ()
        return shifted(
            [*_anchor(source, kind, w, h), *(s for node in drawn for s in graphic_shape(node))]
        )
    return shifted(_anchor(source, kind or "rect", w, h))


def _anchor(source: Node, kind: str, w: float, h: float) -> Shape:
    x, y, small = w / 2, h / 2, min(w, h)
    if kind == "circle":
        return (Stroke(((0.0, 0.0),), x),)
    if kind == "oval":
        r = small / 2
        return (Stroke(((r - x, r - y), (x - r, y - r)), r),)
    if kind == "trapezoid":
        delta = source.find("rect_delta")
        dx = ((delta.get_float(0) if delta is not None else None) or 0.0) / 2
        dy = ((delta.get_float(1) if delta is not None else None) or 0.0) / 2
        corners = ((-x - dy, y + dx), (x + dy, y - dx), (x - dy, -y + dx), (-x + dy, -y - dx))
        return (Stroke(corners, 0.0, True),)
    r = float(source.value_of("roundrect_rratio") or 0) * small if kind == "roundrect" else 0.0
    cut = float(source.value_of("chamfer_ratio") or 0) * small
    row = source.find("chamfer")
    chamfered = {a.value for a in row.atoms()} if row is not None and cut else set[str]()
    if not chamfered:
        x, y = x - r, y - r
        return (Stroke(((-x, -y), (x, -y), (x, y), (-x, y)), r, True),)
    outline: list[Point] = []
    for name, sx, sy in (
        ("top_left", -1, -1),
        ("top_right", 1, -1),
        ("bottom_right", 1, 1),
        ("bottom_left", -1, 1),
    ):
        if name in chamfered:
            corner = [(x, y - cut), (x - cut, y)]
        elif r:
            turn = math.pi / 48
            reach = r / math.cos(turn / 2)  # on the outside of the curve
            turns = (turn * (i + 0.5) for i in range(24))
            corner = [
                (x, y - r),
                *((x - r + reach * math.cos(a), y - r + reach * math.sin(a)) for a in turns),
                (x - r, y),
            ]
        else:
            corner = [(x, y)]
        outline += [(sx * px, sy * py) for px, py in corner]
    # The outline is convex, so its corners are in order around the middle.
    outline.sort(key=lambda p: math.atan2(p[1], p[0]))
    return (Stroke(tuple(outline), 0.0, True),)


# Pads in their place ----------------------------------------------------------------------------


@dataclass(frozen=True)
class PlacedPad:
    """One pad in board coordinates."""

    footprint: Node
    node: Node
    reference: str
    number: str
    position: Point
    rotation: float
    layers: frozenset[str]

    def shape(self, layer: str) -> Shape:
        place = _placer(self.position, self.rotation)
        return tuple(stroke.moved(place) for stroke in _pad_shape(self.node, layer))

    @property
    def through(self) -> bool:
        return _has_hole(self.node)

    @property
    def back(self) -> bool:
        """The side of the footprint, not of the pad's layers (A-RTE-04)."""
        return is_back(self.footprint.value_of("layer") or "")


def _has_hole(pad: Node) -> bool:
    return pad.get(1) in ("thru_hole", "np_thru_hole")


def _placer(at: Point, turn: float) -> Callable[[Point], Point]:
    def place(p: Point) -> Point:
        x, y = rotate(p, turn)
        return x + at[0], y + at[1]

    return place


def _turn_of(node: Node) -> float:
    at = node.find("at")
    return (at.get_float(2) if at is not None else None) or 0.0


def reference_of(footprint: Node) -> str:
    rows = (*footprint.find_all("property"), *footprint.find_all("fp_text"))
    return next((r.get(1) or "" for r in rows if r.get(0) in ("Reference", "reference")), "")


def pads_of(footprint: Node, copper: Sequence[str]) -> list[PlacedPad]:
    place = _placer(point_of(footprint, "at"), _turn_of(footprint))
    reference = reference_of(footprint)
    pads: list[PlacedPad] = []
    for pad in footprint.find_all("pad"):
        row = pad.find("layers")
        names = expand_layers([a.value for a in row.atoms()] if row is not None else [], copper)
        # A hole goes through every layer, whatever the list says.
        layers = frozenset(copper if _has_hole(pad) else filter(is_copper, names))
        at = place(point_of(pad, "at"))
        pads.append(
            PlacedPad(footprint, pad, reference, pad.get(0) or "", at, _turn_of(pad), layers)
        )
    return pads


def expand_layers(names: Iterable[str], copper: Sequence[str]) -> list[str]:
    """Layer names with ``*.Cu`` and ``F&B.Cu`` written out, in KiCad's order."""
    found: set[str] = set()
    for name in names:
        side, _, kind = name.rpartition(".")
        if name == "*.Cu":
            found.update(copper)
        elif "&" in side or side == "*":
            found.update(f"{s}.{kind}" for s in (side.split("&") if side != "*" else ("F", "B")))
        else:
            found.add(name)
    return sorted(found, key=lambda n: LAYER_ORDER.get(n, len(LAYER_ORDER)))


# The board's copper -----------------------------------------------------------------------------


@dataclass
class Copper:
    """One conductor: a pad, track, arc, via or copper graphic."""

    node: Node
    kind: str
    nets: frozenset[str | None]
    shapes: dict[str, Shape]
    position: Point
    pad: PlacedPad | None = None
    box: Box = field(init=False)

    def __post_init__(self) -> None:
        box = Box.union(stroke.box for shape in self.shapes.values() for stroke in shape)
        assert box is not None
        self.box = box

    def describe(self) -> str:
        net = self.net
        on = f" on net {net}" if net else " without a net"
        if self.pad is not None:
            return f"pad {self.pad.number} of {self.pad.reference}{on}"
        return f"a {self.kind}{on}"

    @property
    def net(self) -> str | None:
        return next(iter(self.nets)) if len(self.nets) == 1 else None


def via_span(node: Node, copper: Sequence[str]) -> list[str]:
    """The copper layers a via passes through."""
    row = node.find("layers")
    ends = [a.value for a in row.atoms()] if row is not None else []
    if len(ends) != 2 or any(end not in copper for end in ends):
        return list(copper)
    first, last = sorted(copper.index(end) for end in ends)
    return list(copper[first : last + 1])


def copper_of(board: BoardDoc, node: Node, copper: Sequence[str]) -> list[Copper]:
    """The conductors of one top-level item."""
    if node.head == "footprint":
        return _footprint_copper(board, node, copper)
    nets = frozenset({board.net_of(node)})
    if node.head == "via":
        shapes = {layer: via_shape(node, layer) for layer in via_span(node, copper)}
        return [Copper(node, "via", nets, shapes, point_of(node, "at"))]
    if node.head in ("segment", "arc"):
        kind, shape = ("track" if node.head == "segment" else "arc"), track_shape(node)
    elif node.head.startswith("gr_"):
        kind, shape = "graphic", graphic_shape(node)
    else:
        return []
    layer = node.value_of("layer") or node.value_of("layers") or ""
    if not shape or not is_copper(layer):
        return []
    return [Copper(node, kind, nets, {layer: shape}, shape[0].points[0])]


def _footprint_copper(board: BoardDoc, node: Node, copper: Sequence[str]) -> list[Copper]:
    pads = [
        Copper(
            pad.node,
            "pad",
            frozenset({board.net_of(pad.node)}),
            {layer: pad.shape(layer) for layer in pad.layers},
            pad.position,
            pad,
        )
        for pad in pads_of(node, copper)
        if pad.layers
    ]
    drawn: list[Copper] = []
    place = _placer(point_of(node, "at"), _turn_of(node))
    for child in node.nodes():
        layer = child.value_of("layer") or ""
        if not child.head.startswith("fp_") or not is_copper(layer):
            continue
        shape = tuple(stroke.moved(place) for stroke in graphic_shape(child))
        if not shape:
            continue
        # Copper drawn in a footprint has no net of its own: it joins the pads that it touches.
        joined = [
            p.nets for p in pads if layer in p.shapes and gap(shape, p.shapes[layer], 1) <= TOUCH_MM
        ]
        nets = frozenset[str | None]().union(*joined) or frozenset({None})
        drawn.append(Copper(child, "footprint graphic", nets, {layer: shape}, shape[0].points[0]))
    return [*pads, *drawn]


def reach(node: Node) -> Box | None:
    """A box that holds all the copper of a top-level item, read from its numbers alone.

    None when only its exact shapes can tell: arcs, copper graphics, padstacks, custom pads.
    """
    head = node.head
    if head == "segment":
        box = Box.around((point_of(node, "start"), point_of(node, "end")))
        return box and box.grown(float(node.value_of("width") or 0) / 2)
    if head == "via":
        if node.find("padstack") is not None:
            return None
        box = Box.around((point_of(node, "at"),))
        return box and box.grown(float(node.value_of("size") or 0) / 2)
    if head != "footprint":
        return None
    furthest = 0.0
    for child in node.nodes():
        kind = child.head
        if kind == "pad":
            rows = {row.head: row for row in reversed(list(child.nodes()))}
            if child.get(2) == "custom" or "padstack" in rows:
                return None
            size, drill, delta = rows.get("size"), rows.get("drill"), rows.get("rect_delta")
            w = (size.get_float(0) if size is not None else None) or 0.0
            h = (size.get_float(1) if size is not None else None) or w
            offset = point_of(drill, "offset") if drill is not None else (0.0, 0.0)
            skew = 0.0
            if delta is not None:
                skew = math.hypot(delta.get_float(0) or 0, delta.get_float(1) or 0)
            at = rows.get("at")
            x, y = (at.get_float(0) or 0.0, at.get_float(1) or 0.0) if at is not None else (0, 0)
            far = math.hypot(x, y) + math.hypot(*offset)
            furthest = max(furthest, far + math.hypot(w, h) / 2 + skew)
        elif kind.startswith("fp_") and is_copper(child.value_of("layer") or ""):
            return None
    box = Box.around((point_of(node, "at"),))
    # Rounded corners are drawn a little outside their arcs, so allow for that too.
    return box and box.grown(furthest * 1.001 + FLAT_MM)


class CopperMap:
    """Every conductor of a board, with quick access by place.

    With ``around``, only the items that may meet one of those boxes, which is much quicker.
    """

    def __init__(self, board: BoardDoc, around: Sequence[Box] | None = None) -> None:
        self.copper = board.layers.copper
        self.items: list[Copper] = []
        self._cells: dict[tuple[int, int], list[int]] = {}
        wanted: dict[tuple[int, int], list[Box]] = {}
        for box in around or ():
            for cell in grid_cells(box):
                wanted.setdefault(cell, []).append(box)
        for node in board.items():
            if around is not None and (box := reach(node)) is not None:
                near = (b for cell in grid_cells(box) for b in wanted.get(cell, ()))
                if all(_apart(box, b) for b in near):
                    continue
            for item in copper_of(board, node, self.copper):
                for cell in grid_cells(item.box):
                    self._cells.setdefault(cell, []).append(len(self.items))
                self.items.append(item)

    def near(self, box: Box) -> Iterator[Copper]:
        """The conductors whose box meets ``box``, in file order."""
        numbers = {n for cell in grid_cells(box) for n in self._cells.get(cell, ())}
        for number in sorted(numbers):
            if not _apart(self.items[number].box, box):
                yield self.items[number]

    def touching(self, item: Copper) -> Iterator[tuple[Copper, str]]:
        """Conductors of other nets that ``item`` overlaps or touches, with one shared layer."""
        for other in self.near(item.box.grown(TOUCH_MM)):
            if other.node is item.node or other.nets & item.nets:
                continue
            for layer in sorted(other.shapes.keys() & item.shapes.keys(), key=LAYER_ORDER.get):  # pyright: ignore[reportArgumentType, reportCallIssue]
                if gap(item.shapes[layer], other.shapes[layer], 1) <= TOUCH_MM:
                    yield other, layer
                    break


def grid_cells(box: Box) -> Iterator[tuple[int, int]]:
    xs = range(math.floor(box.x_min / _CELL_MM), math.floor(box.x_max / _CELL_MM) + 1)
    ys = range(math.floor(box.y_min / _CELL_MM), math.floor(box.y_max / _CELL_MM) + 1)
    return ((x, y) for x in xs for y in ys)


def contacts(
    board: BoardDoc, nodes: Iterable[Node], targets: Iterable[Node] = ()
) -> list[dict[str, Any]]:
    """Where the given items of ``board`` touch copper of another net, as error reasons.

    ``targets`` are pads without a net that the items are meant to touch.
    """
    meant = {id(n) for n in targets}
    found: list[dict[str, Any]] = []
    seen: set[frozenset[int]] = set()
    copper = board.layers.copper
    asked = [item for node in nodes for item in copper_of(board, node, copper)]
    everything = CopperMap(board, [item.box.grown(TOUCH_MM) for item in asked])
    for item in asked:
        for other, layer in everything.touching(item):
            pair = frozenset({id(item.node), id(other.node)})
            if pair in seen or (id(other.node) in meant and other.net is None):
                continue
            seen.add(pair)
            x, y = other.position
            found.append(
                {
                    "code": "other_net_contact",
                    "message": f"The {item.kind} touches {other.describe()} on {layer}.",
                    "uuid": item_id(other.node),
                    "kind": other.kind,
                    "net": other.net,
                    "layer": layer,
                    "position": {"x": round(x, 6), "y": round(y, 6)},
                    "reference": other.pad.reference if other.pad else None,
                    "pad": other.pad.number if other.pad else None,
                }
            )
    return found


def refuse_contact(
    board: BoardDoc, nodes: Iterable[Node], operation: str, targets: Iterable[Node] = ()
) -> None:
    """Refuse a planned change whose new or moved items would short two nets.

    Call it in a plan, when the items are on ``edit.board`` with their new geometry.
    """
    if reasons := contacts(board, nodes, targets):
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{reasons[0]['message']} Nothing was changed.",
            reason="other_net_contact",
            hint="Choose another path, layer or size.",
            operation=operation,
            reasons=reasons,
        )
