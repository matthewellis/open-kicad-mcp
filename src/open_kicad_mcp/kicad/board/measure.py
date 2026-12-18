# SPDX-License-Identifier: Apache-2.0
"""Extents of board items. Line widths are left out; text extents are approximate."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator

from ..sexpr import Node
from .geometry import Box, Point, arc_points, bezier_points, rotate
from .items import facts_of, point_of, points_of

_NARROW = frozenset(" il.,:;!|")


def text_box(text: str, at: Point, size: float, thickness: float, justify: str, turn: float) -> Box:
    """The approximate extent of stroke-font text (A-INV-PCB-11)."""
    lines = text.split("\n")
    width = thickness * 2 + max(
        sum(0.5 if c in _NARROW else 0.75 if c.islower() else 0.9 for c in line) * size
        for line in lines
    )
    height = size * (1 + 1.6 * (len(lines) - 1)) + thickness
    left = {"left": 0.0, "center": -width / 2, "right": -width}[justify]
    box = Box(left, -height / 2, left + width, height / 2)
    turned = Box.around(rotate(p, turn) for p in box.corners())
    assert turned is not None
    return Box(
        turned.x_min + at[0], turned.y_min + at[1], turned.x_max + at[0], turned.y_max + at[1]
    )


def shape_points(node: Node) -> list[Point]:
    """Points whose box is the exact extent of a graphic (``gr_*`` or ``fp_*``)."""
    kind = node.head.partition("_")[2] or node.head
    if kind in ("line", "rect"):
        start, end = point_of(node, "start"), point_of(node, "end")
        # All four corners, because the caller may turn them.
        return (
            [start, end] if kind == "line" else [start, (end[0], start[1]), end, (start[0], end[1])]
        )
    if kind == "arc":
        return arc_points(point_of(node, "start"), point_of(node, "mid"), point_of(node, "end"))
    if kind == "circle":
        center, end = point_of(node, "center"), point_of(node, "end")
        r = math.dist(center, end)
        return [
            (center[0] + r * math.cos(math.radians(a)), center[1] + r * math.sin(math.radians(a)))
            for a in range(0, 360, 5)
        ]
    if kind in ("poly", "curve"):
        points = points_of(node)
        if kind == "curve" and len(points) == 4:
            return bezier_points((points[0], points[1], points[2], points[3]))
        return points
    return []


def _graphic(node: Node) -> Box | None:
    if node.head == "gr_text":
        f = facts_of(node)
        side: str = f["justify"]
        if f["mirrored"]:
            side = {"left": "right", "right": "left", "center": "center"}[side]
        return text_box(f["text"], f["position"], f["size"], f["width"], side, f["rotation"])
    if node.head == "gr_text_box":
        facts = facts_of(node)
        return Box.around([facts["start"], facts["end"]])
    return Box.around(shape_points(node))


def _pad_points(pad: Node) -> Iterator[Point]:
    """The corners of a pad, relative to the footprint and turned with it."""
    at, size = pad.find("at"), pad.find("size")
    if at is None or size is None:
        return
    turn = at.get_float(2) or 0
    w, h = (size.get_float(0) or 0) / 2, (size.get_float(1) or 0) / 2
    drill = pad.find("drill")
    ox, oy = point_of(drill, "offset") if drill is not None else (0.0, 0.0)
    corners = [(ox - w, oy - h), (ox + w, oy - h), (ox + w, oy + h), (ox - w, oy + h)]
    primitives = pad.find("primitives")
    for shape in primitives.nodes() if primitives is not None else ():
        corners += shape_points(shape)
    for corner in corners:
        yield rotate(corner, turn)


def footprint_box(footprint: Node) -> Box | None:
    """The extent of a footprint's pads and graphics, without its text."""
    x, y = point_of(footprint, "at")
    at = footprint.find("at")
    turn = (at.get_float(2) if at is not None else None) or 0
    points: list[Point] = []
    for child in footprint.nodes():
        if child.head == "pad":
            anchor = rotate(point_of(child, "at"), turn)  # pad angles include the footprint's
            points += [(anchor[0] + dx, anchor[1] + dy) for dx, dy in _pad_points(child)]
        elif child.head.startswith("fp_") and not child.head.startswith("fp_text"):
            points += [rotate(p, turn) for p in shape_points(child)]
    return Box.around((x + px, y + py) for px, py in points)


def _track(node: Node) -> Box | None:
    if node.head == "via":
        at, r = point_of(node, "at"), float(node.value_of("size") or 0) / 2
        return Box(at[0], at[1], at[0], at[1]).grown(r)
    return Box.around(shape_points(node)) if node.head == "arc" else _ends(node)


def _ends(node: Node) -> Box | None:
    return Box.around([point_of(node, "start"), point_of(node, "end")])


def _zone(node: Node) -> Box | None:
    return Box.around(p for outline in node.find_all("polygon") for p in points_of(outline))


def _table(node: Node) -> Box | None:
    cells = node.find("cells")
    return Box.union(_ends(cell) for cell in cells.nodes()) if cells is not None else None


def _dimension(node: Node) -> Box | None:
    texts = (_graphic(text) for text in node.find_all("gr_text"))
    return Box.union([Box.around(points_of(node)), *texts])


def _barcode(node: Node) -> Box | None:
    at, size = node.find("at"), node.find("size")
    if at is None or size is None:
        return None
    (x, y), turn = point_of(node, "at"), at.get_float(2) or 0
    w, h = (size.get_float(0) or 0) / 2, (size.get_float(1) or 0) / 2
    turned = (rotate(p, turn) for p in ((-w, -h), (w, -h), (w, h), (-w, h)))
    return Box.around((x + dx, y + dy) for dx, dy in turned)


def _marker(node: Node) -> Box:
    x, y = point_of(node, "at")
    return Box(x, y, x, y).grown(float(node.value_of("size") or 0) / 2)


_MEASURES: dict[str, Callable[[Node], Box | None]] = {
    "footprint": footprint_box,
    "segment": _track,
    "arc": _track,
    "via": _track,
    "zone": _zone,
    "table": _table,
    "dimension": _dimension,
    "barcode": _barcode,
    "point": _marker,
    **dict.fromkeys(
        (
            "gr_line",
            "gr_rect",
            "gr_arc",
            "gr_circle",
            "gr_poly",
            "gr_curve",
            "gr_text",
            "gr_text_box",
        ),
        _graphic,
    ),
}
#: Items on the board that this module cannot measure.
UNMEASURED = frozenset({"image", "target"})


def item_box(node: Node) -> Box | None:
    """The extent of a top-level board item, or None when it has none or cannot be measured."""
    measure = _MEASURES.get(node.head)
    return None if measure is None else measure(node)
