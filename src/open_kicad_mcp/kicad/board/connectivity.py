# SPDX-License-Identifier: Apache-2.0
"""Which copper is joined to which (A-INV-RTE-03): pads, tracks, arcs, vias and zone fills."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import cached_property

from ..sexpr import Node
from .contact import TOUCH_MM, Copper, CopperMap, Shape, Stroke, gap, grid_cells
from .geometry import Box, Point
from .model import BoardDoc
from .zones import filled_regions

#: How far ``gap`` must measure exactly when the question is only whether copper touches.
_NEAR_MM = 0.01


@dataclass
class Island:
    """One piece of a zone's stored fill on one layer."""

    zone: Node
    net: str | None
    layer: str
    outer: list[Point]
    holes: list[list[Point]]
    box: Box = field(init=False)

    def __post_init__(self) -> None:
        box = Box.around(self.outer)
        assert box is not None
        self.box = box

    @cached_property
    def area(self) -> Shape:
        return (Stroke(tuple(self.outer), 0.0, filled=True),)

    @cached_property
    def edges(self) -> Shape:
        """The borders of the holes in the fill."""
        return tuple(Stroke((*hole, hole[0]), 0.0) for hole in self.holes)

    def touches(self, shape: Shape) -> bool:
        # Only contact matters, so distances beyond _NEAR_MM need not be exact: a fill with many
        # sides then looks only at its sides next to the shape.
        if gap(shape, self.area, _NEAR_MM) > TOUCH_MM:
            return False
        if not self.holes:
            return True
        # Holes whose box is further than _NEAR_MM from the shape's are skipped by gap anyway.
        around = Box.union(s.box for s in shape)
        assert around is not None
        edges = self.edges
        near = tuple(edges[n] for n in self._holes_near(around.grown(_NEAR_MM)))
        if near and gap(shape, near, _NEAR_MM) <= TOUCH_MM:
            return True
        # Copper wholly inside a hole of the fill does not touch it.
        first = shape[0].points[0]
        areas = self.hole_areas
        return not any(areas[n].contains(first) for n in self._holes_near(Box(*first, *first)))

    @cached_property
    def hole_areas(self) -> tuple[Stroke, ...]:
        return tuple(Stroke(tuple(hole), 0.0, filled=True) for hole in self.holes)

    @cached_property
    def _hole_boxes(self) -> tuple[_HoleGrid, list[Box]]:
        boxes = [edge.box for edge in self.edges]
        return _HoleGrid(self.box, boxes), boxes

    def _holes_near(self, box: Box) -> list[int]:
        """The holes whose box meets ``box``, in order."""
        grid, boxes = self._hole_boxes
        return [n for n in grid.near(box) if not _apart(boxes[n], box)]


class _HoleGrid:
    """Boxes in square cells, about as many cells as boxes."""

    def __init__(self, extent: Box, boxes: list[Box]) -> None:
        side = max(extent.width, extent.height, 1e-3)
        self.cell = max(side / max(1.0, math.sqrt(len(boxes))), 1e-3)
        self.count = len(boxes)
        self.cells: dict[tuple[int, int], list[int]] = {}
        for number, box in enumerate(boxes):
            for key in self._keys(box):
                self.cells.setdefault(key, []).append(number)

    def _range(self, box: Box) -> tuple[int, int, int, int]:
        c = self.cell
        return (
            math.floor(box.x_min / c),
            math.floor(box.y_min / c),
            math.floor(box.x_max / c),
            math.floor(box.y_max / c),
        )

    def _keys(self, box: Box) -> Iterator[tuple[int, int]]:
        i0, j0, i1, j1 = self._range(box)
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                yield i, j

    def near(self, box: Box) -> list[int]:
        i0, j0, i1, j1 = self._range(box)
        if (i1 - i0 + 1) * (j1 - j0 + 1) > len(self.cells):
            return list(range(self.count))
        found: set[int] = set()
        for key in self._keys(box):
            found.update(self.cells.get(key, ()))
        return sorted(found)


def _apart(a: Box, b: Box) -> bool:
    return a.x_min > b.x_max or b.x_min > a.x_max or a.y_min > b.y_max or b.y_min > a.y_max


Part = Copper | Island


def islands(board: BoardDoc) -> tuple[list[Island], list[Node]]:
    """The fill islands of the board's copper zones, and the zones that have no stored fill."""
    found: list[Island] = []
    unfilled: list[Node] = []
    for zone in board.root.find_all("zone"):
        if zone.find("keepout") is not None:
            continue
        regions = filled_regions(zone)
        if not regions:
            unfilled.append(zone)
        net = board.net_of(zone)
        for layer, parts in regions.items():
            found.extend(Island(zone, net, layer, outer, holes) for outer, holes in parts)
    return found, unfilled


class CopperGraph:
    """The board's conductors, to walk from one to all that touch it."""

    def __init__(self, board: BoardDoc, through_zones: bool = True) -> None:
        self.map = CopperMap(board)
        self.islands, self.unfilled = islands(board) if through_zones else ([], [])
        self._island_cells: dict[tuple[int, int], list[int]] = {}
        # By id: every part is held by the map or the island list for the graph's lifetime.
        self._neighbours: dict[int, list[Part]] = {}
        for index, island in enumerate(self.islands):
            for cell in grid_cells(island.box):
                self._island_cells.setdefault(cell, []).append(index)

    def _islands_near(self, box: Box) -> Iterator[Island]:
        """Islands whose box may meet ``box``, in the order of ``islands``."""
        numbers = {
            n for cell in grid_cells(box.grown(TOUCH_MM)) for n in self._island_cells.get(cell, ())
        }
        for number in sorted(numbers):
            yield self.islands[number]

    def neighbours(self, part: Part) -> Iterator[Part]:
        """What touches ``part``, worked out once per part: walks of many nets meet again."""
        found = self._neighbours.get(id(part))
        if found is None:
            found = self._neighbours[id(part)] = list(self._touching(part))
        return iter(found)

    def _touching(self, part: Part) -> Iterator[Part]:
        if isinstance(part, Island):
            for other in self.map.near(part.box.grown(TOUCH_MM)):
                if part.layer in other.shapes and part.touches(other.shapes[part.layer]):
                    yield other
            for other in self._islands_near(part.box):
                if other is not part and other.layer == part.layer and _overlap(part, other):
                    yield other
            return
        for other in self.map.near(part.box.grown(TOUCH_MM)):
            if other is part:
                continue
            for layer in part.shapes.keys() & other.shapes.keys():
                if gap(part.shapes[layer], other.shapes[layer], 1) <= TOUCH_MM:
                    yield other
                    break
        for island in self._islands_near(part.box):
            shape = part.shapes.get(island.layer)
            if shape is not None and not _far(part.box, island.box) and island.touches(shape):
                yield island

    def walk(self, starts: Sequence[Part]) -> list[Part]:
        """Everything joined to ``starts``, nearest first, ``starts`` included."""
        seen = {id(start) for start in starts}
        found: list[Part] = list(starts)
        todo = deque(starts)
        while todo:
            for other in self.neighbours(todo.popleft()):
                if id(other) not in seen:
                    seen.add(id(other))
                    found.append(other)
                    todo.append(other)
        return found


def _far(a: Box, b: Box) -> bool:
    return (
        a.x_min - TOUCH_MM > b.x_max
        or b.x_min - TOUCH_MM > a.x_max
        or a.y_min - TOUCH_MM > b.y_max
        or b.y_min - TOUCH_MM > a.y_max
    )


def _overlap(a: Island, b: Island) -> bool:
    """Fills of two zones that meet, such as two pours of one net."""
    return not _far(a.box, b.box) and a.touches(b.area)
