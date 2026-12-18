# SPDX-License-Identifier: Apache-2.0
"""Polygons and graphic objects of fabrication files (docs/spec/03-algorithms.md, A-GBR-04).

Positions are millimetres in the file's own axes (Y up). Polygons are integer nanometres, filled
by the non-zero rule, outlines counter-clockwise and holes clockwise. ``FabObject`` also keeps the
original segments, arcs and attributes, so that a board can be rebuilt from them.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import groupby, pairwise
from typing import Any, Literal, cast

import pyclipper

Point = tuple[float, float]
Box = tuple[float, float, float, float]
IntPath = list[tuple[int, int]]
Paths = list[IntPath]
#: x' = a x + b y, y' = c x + d y
Matrix = tuple[float, float, float, float]
Attributes = Mapping[str, tuple[str, ...]]
ObjectKind = Literal["flash", "draw", "arc", "region", "drill_hit"]

NM = 1_000_000
IDENTITY: Matrix = (1.0, 0.0, 0.0, 1.0)
CHORD_ERROR = 0.0005  # mm

_clipper = cast(Any, pyclipper)


# --- Polygons --------------------------------------------------------------------------------


def to_nm(points: Iterable[Point]) -> IntPath:
    return [(round(x * NM), round(y * NM)) for x, y in points]


def clip(
    operation: Literal["union", "difference", "intersection", "xor"], a: Paths, b: Paths
) -> Paths:
    """A polygon boolean. The result is simple: outlines positive, holes negative."""
    engine = _clipper.Pyclipper()
    for paths, role in ((a, _clipper.PT_SUBJECT), (b, _clipper.PT_CLIP)):
        for path in paths:
            try:
                engine.AddPath(path, role, True)
            except _clipper.ClipperException:
                continue  # fewer than three distinct points
    kind = getattr(_clipper, f"CT_{operation.upper()}")
    return _tuples(engine.Execute(kind, _clipper.PFT_NONZERO, _clipper.PFT_NONZERO))


def _tuples(solution: list[list[list[int]]]) -> Paths:
    return [[(x, y) for x, y in path] for path in solution]


def union(paths: Paths) -> Paths:
    return clip("union", paths, [])


def even_odd(paths: Paths) -> Paths:
    return _tuples(_clipper.SimplifyPolygons(paths, _clipper.PFT_EVENODD)) if paths else []


def opened(paths: Paths, width: float) -> Paths:
    """Morphological opening: parts narrower than ``width`` millimetres disappear."""
    for step in (-width / 2, width / 2):
        engine = _clipper.PyclipperOffset(2.0, CHORD_ERROR * NM)
        for path in paths:
            engine.AddPath(path, _clipper.JT_ROUND, _clipper.ET_CLOSEDPOLYGON)
        paths = _tuples(engine.Execute(step * NM))
        if not paths:
            break
    return paths


def area(paths: Paths) -> float:
    """Square millimetres, outlines minus holes."""
    return abs(sum(signed_area(path) for path in paths)) / NM**2


def signed_area(path: IntPath) -> float:
    """Square nanometres, positive for a counter-clockwise path."""
    return _clipper.Area(path)


def region_count(paths: Paths) -> int:
    return sum(1 for path in paths if signed_area(path) > 0)


def box_of(paths: Iterable[IntPath]) -> Box | None:
    points = [p for path in paths for p in path]
    if not points:
        return None
    xs, ys = zip(*points, strict=True)
    return min(xs) / NM, min(ys) / NM, max(xs) / NM, max(ys) / NM


def join_boxes(boxes: Iterable[Box | None]) -> Box | None:
    found = [b for b in boxes if b is not None]
    if not found:
        return None
    x1, y1, x2, y2 = zip(*found, strict=True)
    return min(x1), min(y1), max(x2), max(y2)


def shifted(paths: Paths, dx: float, dy: float) -> Paths:
    x0, y0 = round(dx * NM), round(dy * NM)
    return [[(x + x0, y + y0) for x, y in path] for path in paths] if x0 or y0 else paths


def apply(m: Matrix, p: Point) -> Point:
    return m[0] * p[0] + m[1] * p[1], m[2] * p[0] + m[3] * p[1]


def multiply(m: Matrix, n: Matrix) -> Matrix:
    return (
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
    )


def determinant(m: Matrix) -> float:
    return m[0] * m[3] - m[1] * m[2]


def rotation(degrees: float) -> Matrix:
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return c, -s, s, c


def _arc_points(centre: Point, r0: float, r1: float, start: float, sweep: float) -> list[Point]:
    """Points along an arc. Inner points sit slightly outside it, which keeps the area exact."""
    radius = max(r0, r1)
    if radius <= 0:
        return [centre]
    step = 2 * math.acos(max(0.0, 1 - CHORD_ERROR / radius))
    n = max(1, math.ceil(abs(sweep) / min(step, math.pi / 8)))
    lift = _lift(abs(sweep) / n)
    points: list[Point] = []
    for i in range(n + 1):
        r = (r0 + (r1 - r0) * i / n) * (lift if 0 < i < n else 1.0)
        angle = start + sweep * i / n
        points.append((centre[0] + r * math.cos(angle), centre[1] + r * math.sin(angle)))
    return points


def _lift(step: float) -> float:
    """Radius factor that gives a polygon with this vertex angle the area of the circle."""
    return math.sqrt(step / math.sin(step)) if step > 1e-6 else 1.0


def circle(centre: Point, diameter: float) -> list[Point]:
    n = 4 * (len(_arc_points((0, 0), diameter / 2, diameter / 2, 0, math.pi / 2)) - 1)
    return regular_polygon(centre, diameter * _lift(2 * math.pi / n), n, 0) if n else []


def rectangle(centre: Point, width: float, height: float) -> list[Point]:
    x, y, w, h = *centre, width / 2, height / 2
    return [(x - w, y - h), (x + w, y - h), (x + w, y + h), (x - w, y + h)]


def regular_polygon(centre: Point, diameter: float, count: int, degrees: float) -> list[Point]:
    angles = [math.radians(degrees) + 2 * math.pi * i / count for i in range(count)]
    r = diameter / 2
    return [(centre[0] + r * math.cos(a), centre[1] + r * math.sin(a)) for a in angles]


def _hull(points: Iterable[tuple[int, int]]) -> IntPath:
    ordered = sorted(set(points))
    if len(ordered) < 3:
        return ordered
    halves: list[IntPath] = []
    for source in (ordered, ordered[::-1]):
        half: IntPath = []
        for p in source:
            while len(half) > 1 and _cross(half[-2], half[-1], p) <= 0:
                half.pop()
            half.append(p)
        halves.append(half[:-1])
    return halves[0] + halves[1]


def _cross(o: Point, a: Point, b: Point) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def _edges(paths: Paths) -> Iterator[tuple[Point, Point]]:
    for path in paths:
        points = [(x / NM, y / NM) for x, y in path]
        yield from pairwise([*points, points[0]])


def _centroid(paths: Paths) -> Point | None:
    total = x_sum = y_sum = 0.0
    for a, b in _edges(paths):
        cross = a[0] * b[1] - b[0] * a[1]
        total += cross
        x_sum += (a[0] + b[0]) * cross
        y_sum += (a[1] + b[1]) * cross
    return (x_sum / (3 * total), y_sum / (3 * total)) if total else None


def _edge_distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length if length else 0.0
    t = max(0.0, min(1.0, t))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _point_distance(point: Point, paths: Paths) -> float:
    """Distance to a filled shape, 0 inside it."""
    winding, best = 0, math.inf
    for a, b in _edges(paths):
        best = min(best, _edge_distance(point, a, b))
        if (a[1] <= point[1]) != (b[1] <= point[1]):
            side = _cross(a, b, point)
            winding += (side > 0 and b[1] > a[1]) - (side < 0 and b[1] < a[1])
    return 0.0 if winding else best


# --- Objects ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    """A straight line, or an arc when ``centre`` is set. Equal ends make a full circle."""

    start: Point
    end: Point
    centre: Point | None = None
    clockwise: bool = False

    @property
    def sweep(self) -> float:
        """Signed angle in radians, counter-clockwise positive; 0 for a line."""
        if self.centre is None:
            return 0.0
        sign = -1 if self.clockwise else 1
        if self.start == self.end:
            return sign * 2 * math.pi
        return sign * ((sign * (self._angle(self.end) - self._angle(self.start))) % (2 * math.pi))

    @property
    def radius(self) -> float:
        """Mean of the radii at both ends, which rounding can make slightly different."""
        c = self.centre
        return (math.dist(self.start, c) + math.dist(self.end, c)) / 2 if c else 0.0

    def _angle(self, p: Point) -> float:
        assert self.centre is not None
        return math.atan2(p[1] - self.centre[1], p[0] - self.centre[0])

    def points(self) -> list[Point]:
        if self.centre is None:
            return [self.start, self.end]
        r0, r1 = math.dist(self.start, self.centre), math.dist(self.end, self.centre)
        points = _arc_points(self.centre, r0, r1, self._angle(self.start), self.sweep)
        return [self.start, *points[1:-1], self.end]

    @property
    def midpoint(self) -> Point:
        if self.centre is None:
            return (self.start[0] + self.end[0]) / 2, (self.start[1] + self.end[1]) / 2
        angle = self._angle(self.start) + self.sweep / 2
        dx, dy = self.radius * math.cos(angle), self.radius * math.sin(angle)
        return self.centre[0] + dx, self.centre[1] + dy

    def stroke(self, diameter: float) -> Paths:
        """The area swept by a round aperture."""
        r, quarter = diameter / 2, math.pi / 2
        if r <= 0:
            return []
        if self.centre is None:
            if self.start == self.end:
                return [to_nm(circle(self.start, diameter))]
            angle = math.atan2(self.end[1] - self.start[1], self.end[0] - self.start[0])
            ends = ((self.end, angle - quarter), (self.start, angle + quarter))
            return [to_nm(p for c, a in ends for p in _arc_points(c, r, r, a, math.pi))]
        radius, sweep = self.radius, abs(self.sweep)
        if radius <= r:
            chords = pairwise(self.points())
            return union([p for a, b in chords for p in Segment(a, b).stroke(diameter)])
        if sweep >= 2 * math.pi - 1e-9:
            outer, inner = (circle(self.centre, 2 * (radius + s * r)) for s in (1, -1))
            return [to_nm(outer), to_nm(reversed(inner))]
        first, last = (self.end, self.start) if self.clockwise else (self.start, self.end)
        begin = self._angle(first)
        outline = [
            *_arc_points(self.centre, radius + r, radius + r, begin, sweep),
            *_arc_points(last, r, r, begin + sweep, math.pi),
            *_arc_points(self.centre, radius - r, radius - r, begin + sweep, -sweep),
            *_arc_points(first, r, r, begin + math.pi, math.pi),
        ]
        return [to_nm(outline)]

    def moved(self, matrix: Matrix, dx: float, dy: float) -> Segment:
        def move(p: Point) -> Point:
            x, y = apply(matrix, p)
            return x + dx, y + dy

        centre = None if self.centre is None else move(self.centre)
        clockwise = self.clockwise != (determinant(matrix) < 0)
        return Segment(move(self.start), move(self.end), centre, clockwise)


def _no_attributes() -> Attributes:
    return {}


@dataclass(eq=False)
class Aperture:
    code: int
    #: C, R, O, P, a macro name, or "block"
    template: str
    #: Millimetres, except the vertex count and angle of P; macro parameters are as written.
    params: tuple[float, ...] = ()
    shape: Paths = field(default_factory=list[IntPath])
    attributes: Attributes = field(default_factory=_no_attributes)
    block: tuple[FabObject, ...] | None = None
    _cache: dict[Matrix, Paths] = field(default_factory=dict[Matrix, Paths], repr=False)

    def outline(self, matrix: Matrix) -> Paths:
        """The aperture's shape around the origin after an aperture transformation."""
        if matrix == IDENTITY:
            return self.shape
        if matrix not in self._cache:
            turned = [[apply(matrix, p) for p in path] for path in self.shape]
            order = -1 if determinant(matrix) < 0 else 1
            self._cache[matrix] = [[(round(x), round(y)) for x, y in p][::order] for p in turned]
        return self._cache[matrix]


@dataclass(eq=False)
class FabObject:
    """One flash, stroke, region or drilled hole."""

    kind: ObjectKind
    line: int
    dark: bool
    #: Flash or hole position; for other kinds the start of the first segment.
    position: Point
    aperture: Aperture | None = None
    #: One stroke for draws, arcs and slots; the closed contours of a region; empty for a flash.
    contours: tuple[tuple[Segment, ...], ...] = ()
    matrix: Matrix = IDENTITY
    attributes: Attributes = field(default_factory=_no_attributes)
    #: Aperture attributes: those of the aperture, or for a region those in force.
    aperture_attributes: Attributes = field(default_factory=_no_attributes)

    @cached_property
    def paths(self) -> Paths:
        aperture = self.aperture
        if aperture is None:
            contours = [[p for s in c for p in s.points()[:-1]] for c in self.contours]
            return even_odd([to_nm(c) for c in contours])
        shape = aperture.outline(self.matrix)
        if not self.contours:
            return shifted(shape, *self.position)
        segments = self.contours[0]
        if aperture.template == "C":
            width = aperture.params[0] * math.sqrt(abs(determinant(self.matrix)))
            strokes = [p for s in segments for p in s.stroke(width)]
            return strokes if len(segments) == 1 else union(strokes)
        corners = [[p for path in shape for p in path]]
        hulls = [
            _hull(p for end in chord for p in shifted(corners, *end)[0])
            for s in segments
            for chord in pairwise(s.points())
        ]
        return hulls if len(hulls) == 1 else union(hulls)

    @cached_property
    def box(self) -> Box | None:
        return box_of(self.paths)

    @property
    def anchor(self) -> Point:
        """The point that stands for the object in distances and query results."""
        if self.kind == "region":
            return _centroid(self.paths) or self.position
        if self.contours and len(self.contours[0]) == 1:
            return self.contours[0][0].midpoint
        return self.position

    @property
    def nets(self) -> tuple[str, ...]:
        """Net names; copper that joins nets can have more than one."""
        return tuple(name for name in self.attributes.get(".N", ()) if name)

    @property
    def component(self) -> str | None:
        return self._value(".P", 0) or self._value(".C", 0)

    @property
    def pin(self) -> str | None:
        return self._value(".P", 1)

    def _value(self, name: str, index: int) -> str | None:
        values = self.attributes.get(name, ())
        return (values[index] or None) if len(values) > index else None

    def placed(
        self,
        matrix: Matrix,
        dx: float,
        dy: float,
        *,
        invert: bool = False,
        aperture_matrix: Matrix | None = None,
    ) -> FabObject:
        """A transformed copy. The aperture follows ``matrix`` unless told otherwise."""
        x, y = apply(matrix, self.position)
        own = matrix if aperture_matrix is None else aperture_matrix
        return replace(
            self,
            dark=self.dark != invert,
            position=(x + dx, y + dy),
            contours=tuple(tuple(s.moved(matrix, dx, dy) for s in c) for c in self.contours),
            matrix=self.matrix if own == IDENTITY else multiply(own, self.matrix),
        )

    def distance_to(self, point: Point) -> float:
        """Millimetres from ``point`` to the shape; 0 inside it."""
        return _point_distance(point, self.paths)

    def edge_distance(self, other: FabObject) -> float:
        """Shortest distance between two shapes; 0 when they touch or overlap."""
        a, b = self.paths, other.paths
        if not a or not b or self.box is None or other.box is None:
            return math.dist(self.anchor, other.anchor)
        if clip("intersection", a, b):
            return 0.0
        best = _point_distance((a[0][0][0] / NM, a[0][0][1] / NM), b)
        # Only edges near the other shape can be closer than that first distance.
        near = _near(a, other.box, best), _near(b, self.box, best)
        for ours, theirs in (near, near[::-1]):
            for p in {end for edge in ours for end in edge}:
                best = min([best, *(_edge_distance(p, *edge) for edge in theirs)])
        return best


def _near(paths: Paths, box: Box, reach: float) -> list[tuple[Point, Point]]:
    return [
        (a, b)
        for a, b in _edges(paths)
        if max(a[0], b[0]) >= box[0] - reach
        and max(a[1], b[1]) >= box[1] - reach
        and min(a[0], b[0]) <= box[2] + reach
        and min(a[1], b[1]) <= box[3] + reach
    ]


def merge(operation: Literal["union", "difference"], base: Paths, paths: Paths) -> Paths:
    """Add ``paths`` to a simple shape (from ``clip``) or take them away.

    Only the parts of the shape near ``paths`` are recomputed, so files that switch polarity often
    stay fast. The rest can be kept because a simple shape has no overlapping paths.
    """
    box = box_of(paths)
    if box is None:
        return base
    x1, y1, x2, y2 = (round(v * NM) for v in box)
    near: Paths = []
    far: Paths = []
    for path in base:
        xs, ys = [p[0] for p in path], [p[1] for p in path]
        apart = max(xs) < x1 or min(xs) > x2 or max(ys) < y1 or min(ys) > y2
        (far if apart else near).append(path)
    changed = union(near + paths) if operation == "union" else clip("difference", near, paths)
    return far + changed


def image(objects: Iterable[FabObject]) -> Paths:
    """The dark area: objects combined in file order, clear ones removing what is below them."""
    result: Paths = []
    for dark, run in groupby(objects, key=lambda o: o.dark):
        paths = [p for o in run for p in o.paths]
        result = merge("union" if dark else "difference", result, paths)
    return result
