# SPDX-License-Identifier: Apache-2.0
"""Board geometry in millimetres. Y points down; positive angles turn counter-clockwise."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from ...errors import ErrorKind, OkmError

Point = tuple[float, float]

#: Two values this close are the same KiCad coordinate (1 nm, plus float noise).
TOLERANCE_MM = 1.5e-6


def to_nm(mm: float) -> int:
    """KiCad's unit for lengths, rounded half away from zero (pcb.md P13)."""
    if not math.isfinite(mm) or abs(mm) > 2147:  # KiCad keeps coordinates in 32 bits
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{mm} mm is outside KiCad's coordinate range.",
            reason="out_of_range",
        )
    return int((Decimal(repr(float(mm))) * 1_000_000).quantize(Decimal(1), ROUND_HALF_UP))


def snap(mm: float) -> float:
    """``mm`` rounded to a whole nanometre."""
    return to_nm(mm) / 1e6


def snap_point(point: Point) -> Point:
    return snap(point[0]), snap(point[1])


def close(a: float, b: float, tolerance: float = TOLERANCE_MM) -> bool:
    return abs(a - b) <= tolerance


def same_point(a: Point, b: Point, tolerance: float = TOLERANCE_MM) -> bool:
    return close(a[0], b[0], tolerance) and close(a[1], b[1], tolerance)


def angle(degrees: float) -> float:
    """Normalised to [0, 360)."""
    return round(degrees % 360, 6) % 360


def rotate(point: Point, degrees: float) -> Point:
    """``point`` turned counter-clockwise about the origin, as seen on screen."""
    a = math.radians(degrees)
    x, y = point
    return x * math.cos(a) + y * math.sin(a), -x * math.sin(a) + y * math.cos(a)


@dataclass(frozen=True)
class Box:
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @classmethod
    def around(cls, points: Iterable[Point]) -> Box | None:
        listed = list(points)
        if not listed:
            return None
        xs, ys = [p[0] for p in listed], [p[1] for p in listed]
        return cls(min(xs), min(ys), max(xs), max(ys))

    @classmethod
    def union(cls, boxes: Iterable[Box | None]) -> Box | None:
        return cls.around(p for box in boxes if box for p in box.corners())

    @property
    def width(self) -> float:
        return self.x_max - self.x_min

    @property
    def height(self) -> float:
        return self.y_max - self.y_min

    @property
    def center(self) -> Point:
        return (self.x_min + self.x_max) / 2, (self.y_min + self.y_max) / 2

    def corners(self) -> tuple[Point, Point, Point, Point]:
        return (
            (self.x_min, self.y_min),
            (self.x_max, self.y_min),
            (self.x_max, self.y_max),
            (self.x_min, self.y_max),
        )

    def grown(self, by: float) -> Box:
        return Box(self.x_min - by, self.y_min - by, self.x_max + by, self.y_max + by)

    def to_dict(self) -> dict[str, float]:
        names = ("x_min", "y_min", "x_max", "y_max", "width", "height")
        return {name: round(getattr(self, name), 6) for name in names}


def arc_center(start: Point, mid: Point, end: Point) -> Point | None:
    """The centre of the circle through three points, or None when they are on one line."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return None
    a, b, c = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    return (
        (a * (by - cy) + b * (cy - ay) + c * (ay - by)) / d,
        (a * (cx - bx) + b * (ax - cx) + c * (bx - ax)) / d,
    )


def arc_points(start: Point, mid: Point, end: Point, step_degrees: float = 5) -> list[Point]:
    """Points along an arc, with both ends and every axis extreme, so their box is exact."""
    center = arc_center(start, mid, end)
    if center is None:
        return [start, mid, end]
    cx, cy = center
    radius = math.dist(center, start)

    def direction(p: Point) -> float:
        return math.atan2(p[1] - cy, p[0] - cx) % math.tau

    first = direction(start)
    sweep = (direction(end) - first) % math.tau
    if (direction(mid) - first) % math.tau > sweep:
        sweep -= math.tau
    count = max(1, math.ceil(abs(math.degrees(sweep)) / step_degrees))
    turns = {i / count for i in range(1, count)}
    for quarter in range(4):
        offset = (quarter * math.pi / 2 - first) % math.tau
        if sweep < 0:
            offset -= math.tau
        if sweep and 0 < offset / sweep < 1:
            turns.add(offset / sweep)
    inner = (first + sweep * t for t in sorted(turns))
    return [
        start,
        *((cx + radius * math.cos(a), cy + radius * math.sin(a)) for a in inner),
        end,
    ]


def bezier_points(control: tuple[Point, Point, Point, Point], steps: int = 32) -> list[Point]:
    """Points along a cubic Bézier curve, with every axis extreme."""

    def at(t: float) -> Point:
        u = 1 - t
        w = (u * u * u, 3 * u * u * t, 3 * u * t * t, t * t * t)
        return (
            sum(k * p[0] for k, p in zip(w, control, strict=True)),
            sum(k * p[1] for k, p in zip(w, control, strict=True)),
        )

    def extremes(axis: int) -> Iterator[float]:
        p0, p1, p2, p3 = (p[axis] for p in control)
        a, b, c = -p0 + 3 * p1 - 3 * p2 + p3, 2 * (p0 - 2 * p1 + p2), p1 - p0
        if abs(a) < 1e-12:
            if abs(b) > 1e-12:
                yield -c / b
        elif (root := b * b - 4 * a * c) >= 0:
            yield (-b + math.sqrt(root)) / (2 * a)
            yield (-b - math.sqrt(root)) / (2 * a)

    turns = {i / steps for i in range(steps + 1)}
    turns.update(t for axis in (0, 1) for t in extremes(axis) if 0 < t < 1)
    return [at(t) for t in sorted(turns)]


def polygon_area(points: list[Point]) -> float:
    """The signed area by the shoelace formula."""
    following = [*points[1:], *points[:1]]
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(points, following, strict=True)) / 2


def segments_touch(a: Point, b: Point, c: Point, d: Point) -> bool:
    """Whether the closed segments ab and cd share a point."""

    def side(p: Point, q: Point, r: Point) -> float:
        value = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return 0 if abs(value) < 1e-12 else value

    def between(p: Point, q: Point, r: Point) -> bool:
        return min(p[0], q[0]) <= r[0] <= max(p[0], q[0]) and (
            min(p[1], q[1]) <= r[1] <= max(p[1], q[1])
        )

    s1, s2, s3, s4 = side(a, b, c), side(a, b, d), side(c, d, a), side(c, d, b)
    if s1 * s2 < 0 and s3 * s4 < 0:
        return True
    return (
        (s1 == 0 and between(a, b, c))
        or (s2 == 0 and between(a, b, d))
        or (s3 == 0 and between(c, d, a))
        or (s4 == 0 and between(c, d, b))
    )
