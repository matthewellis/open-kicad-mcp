# SPDX-License-Identifier: Apache-2.0
"""The shape of a length-tuning meander (A-INV-RTE-04), free of any board.

Coordinates are local to the straight run that is tuned: ``x`` along it from its start, ``y``
to its left. A member of a differential pair is the centre line offset by ``o`` to the left, with
corners concentric to the centre line's, so the gap stays the same all along.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

Vec = tuple[float, float]
#: Points closer than this are the same point.
EPS = 1e-9


def add(a: Vec, b: Vec) -> Vec:
    return a[0] + b[0], a[1] + b[1]


def sub(a: Vec, b: Vec) -> Vec:
    return a[0] - b[0], a[1] - b[1]


def mul(a: Vec, k: float) -> Vec:
    return a[0] * k, a[1] * k


def unit(a: Vec) -> Vec:
    size = math.hypot(*a)
    return (a[0] / size, a[1] / size) if size > EPS else (0.0, 0.0)


def cross(a: Vec, b: Vec) -> float:
    return a[0] * b[1] - a[1] * b[0]


def left(d: Vec) -> Vec:
    return -d[1], d[0]


@dataclass(frozen=True)
class Piece:
    """A straight piece, or a quarter arc through ``mid``."""

    start: Vec
    end: Vec
    mid: Vec | None = None
    radius: float = 0.0

    @property
    def length(self) -> float:
        if self.mid is not None:
            return self.radius * math.pi / 2
        return math.dist(self.start, self.end)

    def moved(self, move: Callable[[Vec], Vec]) -> Piece:
        mid = None if self.mid is None else move(self.mid)
        return Piece(move(self.start), move(self.end), mid, self.radius)


@dataclass(frozen=True)
class Style:
    spacing: float
    rounded: bool
    radius: float  # of the centre line's corners, or a chamfer's setback
    single_sided: bool
    side: int  # +1 left, -1 right: where the first excursion goes


def slots(length: float, style: Style, n: int) -> list[float]:
    """Where ``n`` loops start along a run, centred on it."""
    s = style.spacing
    width = (n - 1) * 2 * s + (s if style.single_sided else 2 * s)
    first = (length - width) / 2
    return [first + 2 * s * i for i in range(n)]


def most_loops(length: float, style: Style, lead: float) -> int:
    """The most loops with at least ``lead`` of straight run at each end."""
    s = style.spacing
    room = length - 2 * lead
    extra = s if style.single_sided else 2 * s
    return max(0, math.floor((room - extra) / (2 * s) + 1e-9) + 1) if room >= extra else 0


def centre_line(length: float, style: Style, loops: Sequence[tuple[float, float]]) -> list[Vec]:
    """The corner points of the centre line; loops of amplitude 0 stay straight."""
    s, k = style.spacing, style.side
    points: list[Vec] = [(0.0, 0.0)]
    for x0, a in loops:
        if a <= EPS:
            continue
        if style.single_sided:
            points += [(x0, 0.0), (x0, k * a), (x0 + s, k * a), (x0 + s, 0.0)]
        else:
            points += [
                (x0, 0.0),
                (x0, k * a),
                (x0 + s, k * a),
                (x0 + s, -k * a),
                (x0 + 2 * s, -k * a),
                (x0 + 2 * s, 0.0),
            ]
    points.append((length, 0.0))
    return _simplified(points)


def _simplified(points: list[Vec]) -> list[Vec]:
    kept: list[Vec] = []
    for p in points:
        if kept and math.dist(kept[-1], p) <= EPS:
            continue
        if len(kept) >= 2:
            d1, d2 = unit(sub(kept[-1], kept[-2])), unit(sub(p, kept[-1]))
            if abs(cross(d1, d2)) <= 1e-9 and d1[0] * d2[0] + d1[1] * d2[1] > 0:
                kept[-1] = p
                continue
        kept.append(p)
    return kept


def pieces(points: Sequence[Vec], style: Style, offset: float) -> list[Piece]:
    """The pieces of one member, offset to the left of the centre line."""
    radii = [
        min(
            style.radius,
            math.dist(points[i - 1], points[i]) / 2,
            math.dist(points[i], points[i + 1]) / 2,
        )
        for i in range(1, len(points) - 1)
    ]
    out: list[Piece] = []
    here = add(points[0], (0.0, offset))
    for i in range(1, len(points) - 1):
        v = points[i]
        d1, d2 = unit(sub(v, points[i - 1])), unit(sub(points[i + 1], v))
        corner = add(v, mul(add(left(d1), left(d2)), offset))
        turn = 1 if cross(d1, d2) > 0 else -1
        r = radii[i - 1] - offset * turn
        if r <= 1e-6:
            out.append(Piece(here, corner))
            here = corner
            continue
        p1, p2 = sub(corner, mul(d1, r)), add(corner, mul(d2, r))
        out.append(Piece(here, p1))
        if style.rounded:
            centre = add(sub(corner, mul(d1, r)), mul(d2, r))
            mid = add(centre, mul(unit(sub(corner, centre)), r))
            out.append(Piece(p1, p2, mid, r))
        else:
            out.append(Piece(p1, p2))
        here = p2
    out.append(Piece(here, add(points[-1], (0.0, offset))))
    return [p for p in out if p.mid is not None or p.length > 1e-7]
