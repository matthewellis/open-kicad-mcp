# SPDX-License-Identifier: Apache-2.0
"""Placement rule areas around the footprints of a sheet, component class or group (A-INV-PLC-02).

The footprints of a source are those of a sheet instance and its sub-sheets (by the footprint's
``sheetname``), of a component class, or of a group and the groups inside it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import combinations
from typing import Literal

from ..board import BoardDoc, Box, Point, item_id
from ..board.footprint_geometry import pad_box
from ..board.groups import groups_of, members_of
from ..board.routing import ZONE
from ..libraries import natural_key
from ..sexpr import Node
from .parts import SCALE, Layout, Part, clip, pyclipper, whole

SourceType = Literal["sheet", "component_class", "group"]
Shape = Literal["bbox", "convex_hull"]
#: Footprints further than this outside the board's box count as not placed.
UNPLACED_MM = 100.0
#: How much the pads' box grows for a footprint without a courtyard.
PAD_MARGIN_MM = 0.25
_ARC_MM = 0.005


def sheet_of(footprint: Node) -> str:
    return footprint.value_of("sheetname") or ""


def classes_of(footprint: Node) -> list[str]:
    rows = footprint.find("component_classes")
    return [c.get(0) or "" for c in rows.find_all("class")] if rows is not None else []


def sources_of(board: BoardDoc, kind: SourceType) -> dict[str, list[Node]]:
    """Every source of a kind with its footprints, in natural order of the names."""
    found: dict[str, list[Node]] = {}
    footprints = board.footprints()
    if kind == "sheet":
        for node in footprints:
            path = sheet_of(node).strip("/")
            parts = path.split("/") if path else []
            for depth in range(1, len(parts) + 1):
                found.setdefault("/" + "/".join(parts[:depth]) + "/", []).append(node)
    elif kind == "component_class":
        for node in footprints:
            for name in classes_of(node):
                found.setdefault(name, []).append(node)
    else:
        by_uuid = {item_id(n) or "": n for n in footprints}
        groups = {item_id(g) or "": g for g in groups_of(board)}

        def inside(group: Node, seen: set[str]) -> Iterable[Node]:
            for member in members_of(group):
                if member in by_uuid:
                    yield by_uuid[member]
                elif member in groups and member not in seen:
                    yield from inside(groups[member], seen | {member})

        for uuid, group in groups.items():
            if name := group.get(0) or "":
                found.setdefault(name, []).extend(inside(group, {uuid}))
    return {name: found[name] for name in sorted(found, key=natural_key)}


@dataclass
class PlannedArea:
    name: str
    source: str
    footprints: list[str]
    outline: list[Point]
    area: float
    overlaps_with: list[str] = field(default_factory=list[str])
    #: The UUID of an existing area that is the same, which then stays.
    kept: str | None = None


def footprint_rings(part: Part) -> list[list[Point]]:
    """The courtyard, front first, else the pads' box grown by 0.25 mm, in board coordinates."""
    for side in ("F", "B"):
        yard = part.yards.get(side)
        if yard is not None and yard.rings:
            return yard.rings
    box = Box.union(map(pad_box, part.pads))
    box = box.grown(PAD_MARGIN_MM) if box else Box(*part.position, *part.position)
    return [list(box.corners())]


def outline_for(rings: list[list[Point]], shape: Shape, margin: float) -> list[Point]:
    """The box or the convex hull around ``rings``, grown by ``margin``; corners counter-clockwise
    on screen, rounded to 1 um."""
    points = [p for ring in rings for p in ring]
    if shape == "bbox":
        box = Box.around(points)
        assert box is not None
        corners = list(box.grown(margin).corners())
    else:
        hull = convex_hull(points)
        offset = pyclipper.PyclipperOffset(2.0, _ARC_MM * SCALE)
        offset.AddPath(whole(hull), pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
        grown = offset.Execute(margin * SCALE) if margin > 0 else [whole(hull)]
        corners = [(x / SCALE, y / SCALE) for x, y in max(grown, key=pyclipper.Area)]
    rounded = [(round(x, 3), round(y, 3)) for x, y in corners]
    return [p for i, p in enumerate(rounded) if p != rounded[i - 1]]


def convex_hull(points: Iterable[Point]) -> list[Point]:
    """Andrew's monotone chain."""
    ordered = sorted(set(points))
    if len(ordered) < 3:
        return ordered

    def cross(o: Point, a: Point, b: Point) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def half(seq: list[Point]) -> list[Point]:
        chain: list[Point] = []
        for p in seq:
            while len(chain) >= 2 and cross(chain[-2], chain[-1], p) <= 0:
                chain.pop()
            chain.append(p)
        return chain[:-1]

    return half(ordered) + half(ordered[::-1])


def polygon_area(outline: list[Point]) -> float:
    return abs(pyclipper.Area(whole(outline))) / SCALE**2


def mark_overlaps(areas: list[PlannedArea]) -> None:
    """Name, on each area, the other areas that it shares some ground with."""
    for a, b in combinations(areas, 2):
        shared = clip([whole(a.outline)], [whole(b.outline)], pyclipper.CT_INTERSECTION)
        if sum(abs(pyclipper.Area(p)) for p in shared) / SCALE**2 > 1e-6:
            a.overlaps_with.append(b.name)
            b.overlaps_with.append(a.name)


def placement_areas(board: BoardDoc) -> list[tuple[Node, dict[str, str]]]:
    """The board's rule areas that place footprints, with their source type and source."""
    found: list[tuple[Node, dict[str, str]]] = []
    for node in board.root.find_all("zone"):
        placement = ZONE.read(node)["placement"]
        if placement:
            found.append((node, placement))
    return found


def unplaced(layout: Layout, part: Part) -> bool:
    """Whether a footprint lies far outside the outline's box, as new footprints do."""
    box = layout.board.outline_box()
    if box is None:
        return False
    (x, y), grown = part.position, box.grown(UNPLACED_MM)
    return not (grown.x_min <= x <= grown.x_max and grown.y_min <= y <= grown.y_max)
