# SPDX-License-Identifier: Apache-2.0
"""Board outlines: building them and telling what Edge.Cuts holds (A-PCB-07, A-PCB-08)."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from ...errors import ErrorKind, OkmError
from ..sexpr import Node
from .geometry import (
    Box,
    Point,
    polygon_area,
    same_point,
    segments_touch,
    snap,
    snap_point,
    to_nm,
)
from .items import Facts, facts_of, points_of

EDGE = "Edge.Cuts"
_JOIN_MM = 0.001
_CLOSED = ("gr_rect", "gr_circle", "gr_poly")
_OPEN = ("gr_line", "gr_arc", "gr_curve")


@dataclass
class Outline:
    """What the top-level Edge.Cuts graphics form. Footprint graphics are not looked at."""

    loops: list[list[Node]] = field(default_factory=list[list[Node]])
    open_pieces: list[Node] = field(default_factory=list[Node])
    other: list[Node] = field(default_factory=list[Node])

    @property
    def nodes(self) -> list[Node]:
        return [*self.geometry, *self.other]

    @property
    def geometry(self) -> list[Node]:
        return [*(n for loop in self.loops for n in loop), *self.open_pieces]

    @property
    def single(self) -> bool:
        """Exactly one closed loop and nothing else."""
        return len(self.loops) == 1 and not self.open_pieces and not self.other

    @property
    def shape(self) -> Literal["rectangular", "unproven", "missing"]:
        if not self.nodes:
            return "missing"
        return "rectangular" if self.single and _is_rectangle(self.loops[0]) else "unproven"


def classify_outline(graphics: Iterable[Node]) -> Outline:
    """Sort the given Edge.Cuts graphics into closed loops, open pieces and the rest."""
    outline = Outline()
    chains: list[Node] = []
    for node in graphics:
        if node.head in _CLOSED:
            outline.loops.append([node])
        elif node.head in _OPEN:
            chains.append(node)
        else:
            outline.other.append(node)
    # Join pieces that share an end; a group where every end is shared by exactly two is a loop.
    joints: list[tuple[Point, list[int]]] = []
    for i, node in enumerate(chains):
        for end in _ends(node):
            at = next((j for j in joints if same_point(j[0], end, _JOIN_MM)), None)
            if at is None:
                joints.append((end, [i]))
            else:
                at[1].append(i)
    group = list(range(len(chains)))

    def root(i: int) -> int:
        while group[i] != i:
            i = group[i]
        return i

    for _, members in joints:
        for member in members[1:]:
            group[root(member)] = root(members[0])
    broken = {root(members[0]) for _, members in joints if len(members) != 2}
    for leader in dict.fromkeys(map(root, range(len(chains)))):
        pieces = [node for i, node in enumerate(chains) if root(i) == leader]
        if leader in broken:
            outline.open_pieces += pieces
        else:
            outline.loops.append(pieces)
    return outline


def _ends(node: Node) -> tuple[Point, Point]:
    if node.head == "gr_curve":
        points = points_of(node) or [(0.0, 0.0)]
        return points[0], points[-1]
    facts = facts_of(node)
    return facts["start"], facts["end"]


def _is_rectangle(loop: list[Node]) -> bool:
    """Proof that the loop is an upright rectangle. Anything unusual is simply not proven."""
    if len(loop) == 1:
        node = loop[0]
        if node.head == "gr_rect":
            corners = facts_of(node)
            box = Box.around([corners["start"], corners["end"]])
            # A KiCad 10 rectangle can have rounded corners.
            return box is not None and _has_area(box) and node.find("radius") is None
        if node.head != "gr_poly":
            return False
        points: list[Point] = []
        for point in points_of(node):
            if not points or not same_point(points[-1], point):
                points.append(point)
        if len(points) > 1 and same_point(points[0], points[-1]):
            points.pop()
        sides = list(zip(points, [*points[1:], *points[:1]], strict=True))
    else:
        if any(node.head != "gr_line" for node in loop):
            return False
        sides = [_ends(node) for node in loop]
    box = Box.around(p for side in sides for p in side)
    if len(sides) != 4 or box is None or not _has_area(box):
        return False
    corners = box.corners()
    wanted = list(zip(corners, [*corners[1:], corners[0]], strict=True))
    return all(
        any(
            (same_point(a, p) and same_point(b, q)) or (same_point(a, q) and same_point(b, p))
            for a, b in sides
        )
        for p, q in wanted
    )


def _has_area(box: Box) -> bool:
    return box.width > _JOIN_MM and box.height > _JOIN_MM


# Building ---------------------------------------------------------------------------------------


def _bad(field_name: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason=reason)


def _line(start: Point, end: Point) -> Facts:
    return {"type": "line", "start": start, "end": end}


def rectangle(x: float, y: float, width: float, height: float, radius: float = 0) -> list[Facts]:
    """Four lines, with an arc at each corner when ``radius`` is not 0."""
    if to_nm(width) <= 0 or to_nm(height) <= 0:
        raise _bad("width", "zero_size", "The width and height must be more than 0.")
    # Sides are added up in whole nanometres, so that neighbours meet exactly.
    left, top = snap(x), snap(y)
    right, bottom = snap(x + width), snap(y + height)
    r = snap(radius)
    if r > min(right - left, bottom - top) / 2 + 1e-9:
        raise _bad(
            "corner_radius",
            "corner_radius",
            "The corner radius is more than half of the shorter side.",
        )
    if r == 0:
        corners = [(left, top), (right, top), (right, bottom), (left, bottom)]
        return [_line(a, b) for a, b in zip(corners, [*corners[1:], corners[0]], strict=True)]
    items: list[Facts] = []
    diagonal = r * math.sqrt(0.5)
    # Clockwise on screen from the top side. Each corner: arc centre and the way out.
    turns = [
        ((right - r, top + r), (0, -1), (1, 0)),
        ((right - r, bottom - r), (1, 0), (0, 1)),
        ((left + r, bottom - r), (0, 1), (-1, 0)),
        ((left + r, top + r), (-1, 0), (0, -1)),
    ]
    arcs = [
        {
            "type": "arc",
            "start": snap_point((cx + r * ax, cy + r * ay)),
            "mid": snap_point((cx + diagonal * (ax + bx), cy + diagonal * (ay + by))),
            "end": snap_point((cx + r * bx, cy + r * by)),
        }
        for (cx, cy), (ax, ay), (bx, by) in turns
    ]
    for before, arc in zip([arcs[-1], *arcs[:-1]], arcs, strict=True):
        # With the largest radius a side has no length left.
        if not same_point(before["end"], arc["start"]):
            items.append(_line(before["end"], arc["start"]))
        items.append(arc)
    return items


def circle(x: float, y: float, radius: float) -> list[Facts]:
    if to_nm(radius) <= 0:
        raise _bad("radius", "zero_size", "The radius must be more than 0.")
    return [{"type": "circle", "center": snap_point((x, y)), "radius": snap(radius), "fill": False}]


def polygon(points: list[Point]) -> list[Facts]:
    """One closed polygon, checked to be simple."""
    corners = [snap_point(p) for p in points]
    if len(corners) < 3:
        raise _bad("points", "too_few_points", "A polygon needs at least 3 points.")
    if len(set(corners)) != len(corners):
        raise _bad("points", "repeated_point", "The polygon repeats a point.")
    if abs(polygon_area(corners)) < 1e-9:
        raise _bad("points", "zero_area", "The polygon has no area.")
    sides = list(zip(corners, [*corners[1:], corners[0]], strict=True))
    for i, (a, b) in enumerate(sides):
        for j in range(i + 1, len(sides)):
            c, d = sides[j]
            if j == i + 1 or (i == 0 and j == len(sides) - 1):
                continue
            if segments_touch(a, b, c, d):
                raise _bad("points", "self_intersecting", "The polygon crosses itself.")
    return [{"type": "poly", "points": corners, "fill": False}]


def outline_box(shapes: list[Facts]) -> Box:
    """The extent of shapes built by this module."""
    points: list[Point] = []
    for shape in shapes:
        if shape["type"] == "circle":
            (x, y), r = shape["center"], shape["radius"]
            points += [(x - r, y - r), (x + r, y + r)]
        else:
            points += shape.get("points") or [shape["start"], shape["end"]]
    box = Box.around(points)
    assert box is not None
    return box
