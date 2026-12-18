# SPDX-License-Identifier: Apache-2.0
"""Exact distances between copper shapes, with the two closest points (A-VER-12)."""

from __future__ import annotations

import math

from open_kicad_mcp.kicad.board.contact import Shape, Stroke, inside, point_segment_distance
from open_kicad_mcp.kicad.board.geometry import Point, segments_touch


def _foot(p: Point, a: Point, b: Point) -> Point:
    dx, dy = b[0] - a[0], b[1] - a[1]
    squared = dx * dx + dy * dy
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / squared if squared else 0.0
    t = min(1.0, max(0.0, t))
    return a[0] + t * dx, a[1] + t * dy


def _crossing(a: Point, b: Point, c: Point, d: Point) -> Point:
    """A common point of two segments that touch."""
    rx, ry, sx, sy = b[0] - a[0], b[1] - a[1], d[0] - c[0], d[1] - c[1]
    cross = rx * sy - ry * sx
    if cross:
        t = ((c[0] - a[0]) * sy - (c[1] - a[1]) * sx) / cross
        return a[0] + t * rx, a[1] + t * ry
    ends = (*((p, c, d) for p in (a, b)), *((p, a, b) for p in (c, d)))
    return min(ends, key=lambda e: point_segment_distance(*e))[0]


def _spines(s: Stroke, t: Stroke, best: float) -> tuple[float, Point, Point]:
    """The closest points of two strokes without their radius. Gives up beyond ``best``."""
    result = (math.inf, s.points[0], t.points[0])
    if s.filled and inside(t.points[0], s.points):
        return 0.0, t.points[0], t.points[0]
    if t.filled and inside(s.points[0], t.points):
        return 0.0, s.points[0], s.points[0]
    for a, b in s.sides:
        for c, d in t.sides:
            # Cheap bound first: zone fills have many sides.
            dx = max(min(a[0], b[0]) - max(c[0], d[0]), min(c[0], d[0]) - max(a[0], b[0]), 0.0)
            dy = max(min(a[1], b[1]) - max(c[1], d[1]), min(c[1], d[1]) - max(a[1], b[1]), 0.0)
            if math.hypot(dx, dy) > min(best, result[0]):
                continue
            if segments_touch(a, b, c, d):
                p = _crossing(a, b, c, d)
                return 0.0, p, p
            for p, q in (
                (a, _foot(a, c, d)),
                (b, _foot(b, c, d)),
                (_foot(c, a, b), c),
                (_foot(d, a, b), d),
            ):
                if (distance := math.dist(p, q)) < result[0]:
                    result = distance, p, q
    return result


def closest_points(a: Shape, b: Shape) -> tuple[float, Point, Point]:
    """The gap between two shapes, not below 0, and the points on their edges that face it."""
    best = (math.inf, (0.0, 0.0), (0.0, 0.0))
    for s in a:
        for t in b:
            spine, p, q = _spines(s, t, best[0] + s.radius + t.radius)
            gap = max(0.0, spine - s.radius - t.radius)
            if gap >= best[0]:
                continue
            if spine > 0 and gap > 0:
                ux, uy = (q[0] - p[0]) / spine, (q[1] - p[1]) / spine
                p = p[0] + ux * s.radius, p[1] + uy * s.radius
                q = q[0] - ux * t.radius, q[1] - uy * t.radius
            elif spine > 0:  # the strokes overlap: any point between the spines is common
                share = min(1.0, s.radius / spine)
                p = q = p[0] + (q[0] - p[0]) * share, p[1] + (q[1] - p[1]) * share
            best = gap, p, q
    return best
