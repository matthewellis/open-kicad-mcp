# SPDX-License-Identifier: Apache-2.0
"""Copper and silkscreen checks of the DFM audit: vias in pads, acid traps, silk on pads."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from open_kicad_mcp.kicad.board import BoardDoc
from open_kicad_mcp.kicad.board.contact import (
    PlacedPad,
    Shape,
    Stroke,
    gap,
    graphic_shape,
    pads_of,
    via_span,
)
from open_kicad_mcp.kicad.board.geometry import Box, Point, rotate
from open_kicad_mcp.kicad.board.items import point_of
from open_kicad_mcp.kicad.board.layers import is_back
from open_kicad_mcp.kicad.sexpr import Node

#: Overlaps smaller than this are rounding, not overlaps.
OVERLAP_MM = 0.001
#: Track ends closer than this meet.
_SAME_POINT_MM = 0.0005
#: Tracks that double back at less than this angle overlap; that is not a trap.
_FOLDED_DEG = 1.0
ACUTE_DEG = 90.0


@dataclass(frozen=True)
class Found:
    """One fault, with where it is."""

    message: str
    at: Point
    references: tuple[str, ...] = ()
    net: str | None = None


def _placer(footprint: Node) -> Callable[[Point], Point]:
    at = point_of(footprint, "at")
    row = footprint.find("at")
    turn = (row.get_float(2) if row is not None else None) or 0.0

    def place(p: Point) -> Point:
        x, y = rotate(p, turn)
        return x + at[0], y + at[1]

    return place


def _pads(board: BoardDoc) -> list[PlacedPad]:
    copper = board.layers.copper
    return [pad for f in board.footprints() for pad in pads_of(f, copper)]


_CELL_MM = 5.0


class _PadIndex:
    """Pad copper by layer, each shape made once, found by grid cell (pads in file order)."""

    def __init__(self, pads: list[PlacedPad]) -> None:
        self.pads = pads
        self._shapes: dict[tuple[int, str], tuple[Shape, Box]] = {}
        self._cells: dict[str, dict[tuple[int, int], list[int]]] = {}

    def _shape(self, index: int, layer: str) -> tuple[Shape, Box] | None:
        key = (index, layer)
        if key not in self._shapes:
            shape = self.pads[index].shape(layer)
            box = Box.union(stroke.box for stroke in shape)
            if box is None:
                return None
            self._shapes[key] = (shape, box)
        return self._shapes[key]

    def _grid(self, layer: str) -> dict[tuple[int, int], list[int]]:
        if layer not in self._cells:
            cells: dict[tuple[int, int], list[int]] = defaultdict(list)
            for index, pad in enumerate(self.pads):
                found = self._shape(index, layer) if layer in pad.layers else None
                if found is not None:
                    for key in _keys(found[1]):
                        cells[key].append(index)
            self._cells[layer] = cells
        return self._cells[layer]

    def overlapping(self, shape: Shape, layer: str) -> Iterator[PlacedPad]:
        """Pads on ``layer`` whose copper overlaps ``shape``, in file order."""
        box = Box.union(stroke.box for stroke in shape)
        if box is None:
            return
        grid = self._grid(layer)
        near = sorted({i for key in _keys(box) for i in grid.get(key, ())})
        for index in near:
            found = self._shape(index, layer)
            assert found is not None
            if _apart(box, found[1]):
                continue
            if gap(shape, found[0], 1.0) < -OVERLAP_MM:
                yield self.pads[index]


def _keys(box: Box) -> Iterator[tuple[int, int]]:
    for i in range(math.floor(box.x_min / _CELL_MM), math.floor(box.x_max / _CELL_MM) + 1):
        for j in range(math.floor(box.y_min / _CELL_MM), math.floor(box.y_max / _CELL_MM) + 1):
            yield i, j


def _apart(a: Box, b: Box) -> bool:
    return a.x_min > b.x_max or b.x_min > a.x_max or a.y_min > b.y_max or b.y_min > a.y_max


def vias_in_pads(board: BoardDoc) -> Iterator[Found]:
    """Via holes that open into the copper of a surface-mount pad."""
    copper = board.layers.copper
    pads = _PadIndex([p for p in _pads(board) if not p.through])
    for via in board.root.find_all("via"):
        at = point_of(via, "at")
        drill = float(via.value_of("drill") or 0) / 2
        hole: Shape = (Stroke((at,), drill),)
        for layer in via_span(via, copper):
            hit = next(pads.overlapping(hole, layer), None)
            if hit is not None:
                yield Found(
                    f"A via at ({at[0]:g}, {at[1]:g}) opens into pad {hit.number} of "
                    f"{hit.reference} on {layer}.",
                    at,
                    (hit.reference,),
                    board.net_of(via),
                )
                break


def _key(p: Point) -> tuple[int, int]:
    return round(p[0] / _SAME_POINT_MM), round(p[1] / _SAME_POINT_MM)


def acid_traps(board: BoardDoc) -> Iterator[Found]:
    """Places where two straight tracks of a net meet at an acute angle."""
    ends: dict[tuple[str, tuple[int, int]], list[tuple[Point, Point, str | None]]] = defaultdict(
        list
    )
    for track in board.root.find_all("segment"):
        start, end = point_of(track, "start"), point_of(track, "end")
        if math.dist(start, end) < _SAME_POINT_MM:
            continue
        layer, net = track.value_of("layer") or "", board.net_of(track)
        ends[(layer, _key(start))].append((start, end, net))
        ends[(layer, _key(end))].append((end, start, net))
    for (layer, _), meeting in sorted(ends.items(), key=lambda e: (e[0][0], e[0][1])):
        sharpest = None
        for i, (here, a, net) in enumerate(meeting):
            for _, b, other in meeting[i + 1 :]:
                if net != other:
                    continue  # DRC reports tracks of two nets that touch
                angle = _angle(here, a, b)
                if _FOLDED_DEG < angle < ACUTE_DEG - 1e-6 and (
                    sharpest is None or angle < sharpest[0]
                ):
                    sharpest = (angle, here, net)
        if sharpest is not None:
            angle, here, net = sharpest
            yield Found(
                f"Two tracks of {net or 'no net'} meet at {angle:.0f} degrees on {layer} at "
                f"({here[0]:g}, {here[1]:g}).",
                here,
                net=net,
            )


def _angle(vertex: Point, a: Point, b: Point) -> float:
    ax, ay = a[0] - vertex[0], a[1] - vertex[1]
    bx, by = b[0] - vertex[0], b[1] - vertex[1]
    cosine = (ax * bx + ay * by) / (math.hypot(ax, ay) * math.hypot(bx, by))
    return math.degrees(math.acos(max(-1.0, min(1.0, cosine))))


def _silk(board: BoardDoc) -> Iterator[tuple[bool, Shape, str | None]]:
    """Silkscreen lines and shapes in board coordinates: (back, shape, owner)."""
    for node in board.root.nodes():
        layer = node.value_of("layer") or ""
        if node.head.startswith("gr_") and layer.endswith(".SilkS"):
            yield is_back(layer), graphic_shape(node), None
    for footprint in board.footprints():
        place = _placer(footprint)
        owner = _reference(footprint)
        for child in footprint.nodes():
            layer = child.value_of("layer") or ""
            if child.head.startswith("fp_") and layer.endswith(".SilkS"):
                shape = tuple(s.moved(place) for s in graphic_shape(child))
                yield is_back(layer), shape, owner


def _reference(footprint: Node) -> str:
    rows = (*footprint.find_all("property"), *footprint.find_all("fp_text"))
    return next((r.get(1) or "" for r in rows if r.get(0) in ("Reference", "reference")), "")


def silk_over_pads(board: BoardDoc) -> Iterator[Found]:
    """Silkscreen lines and shapes that lie on the copper of a pad on the same side."""
    pads = _PadIndex(_pads(board))
    reported: set[tuple[str, str]] = set()
    for back, shape, owner in _silk(board):
        if not shape:
            continue
        layer = "B.Cu" if back else "F.Cu"
        for pad in pads.overlapping(shape, layer):
            key = (pad.reference, pad.number)
            if key not in reported:
                reported.add(key)
                whose = f"of {owner}" if owner else "of the board"
                yield Found(
                    f"Silkscreen {whose} lies on pad {pad.number} of {pad.reference}.",
                    pad.position,
                    tuple(dict.fromkeys(r for r in (pad.reference, owner) if r)),
                )
