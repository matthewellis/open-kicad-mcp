# SPDX-License-Identifier: Apache-2.0
"""The extents of a footprint by purpose, and the copper of its pads, in board coordinates."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast

import pyclipper as _pyclipper

from ..libraries import is_hidden, natural_key
from ..sexpr import Node
from .contact import (
    TOUCH_MM,
    CopperMap,
    PlacedPad,
    Shape,
    expand_layers,
    gap,
    pads_of,
)
from .footprint_model import fields_of, number_of, rotation_of, to_board
from .geometry import Box, Point, polygon_area
from .items import is_yes, point_of, points_of
from .layers import LayerTable
from .measure import shape_points, text_box
from .model import BoardDoc

pyclipper = cast(Any, _pyclipper)  # it has no type information
#: KiCad's default limit for the distance between a curve and its chords.
MAX_ERROR_MM = 0.005
_SCALE = 1e6


@dataclass
class Extents:
    """Boxes by purpose (A-PCB-14). None where the footprint has nothing of the kind."""

    raw: Box | None
    body: Box | None
    body_source: str
    pads: Box | None
    courtyard: Box | None
    keepout: Box | None
    fab: Box | None
    silk: Box | None
    text: Box | None


@dataclass
class _Parts:
    raw: list[Box] = field(default_factory=list[Box])
    text: list[Box] = field(default_factory=list[Box])
    keepout: list[Box] = field(default_factory=list[Box])
    layers: dict[str, list[Box]] = field(default_factory=dict[str, list[Box]])


def extents_of(footprint: Node, layers: LayerTable) -> Extents:
    parts = _Parts()
    for facts in fields_of(footprint).values():
        if facts["visible"] and facts["value"]:
            side = _seen_side(facts["justify"][0], facts["mirrored"])
            box = text_box(
                facts["value"],
                facts["position"],
                facts["size"],
                facts["thickness"],
                side,
                facts["rotation"],
            )
            parts.raw.append(box)
            parts.text.append(box)
    for child in footprint.nodes():
        _add_child(parts, footprint, child, layers)
    pads = [box for pad in pads_of(footprint, layers.copper) if (box := pad_box(pad))]
    raw = Box.union([*parts.raw, *pads])
    fab, silk, front, back = (
        Box.union(box for name in names for box in parts.layers.get(name, ()))
        for names in (("F.Fab", "B.Fab"), ("F.SilkS", "B.SilkS"), ("F.CrtYd",), ("B.CrtYd",))
    )
    pad_extent = Box.union(pads)
    body = fab or pad_extent or raw
    return Extents(
        raw=raw,
        body=body,
        body_source="fab" if fab else "pads" if pad_extent else "raw",
        pads=pad_extent,
        courtyard=front or back,
        keepout=Box.union(parts.keepout),
        fab=fab,
        silk=silk,
        text=Box.union(parts.text),
    )


def _add_child(parts: _Parts, footprint: Node, child: Node, layers: LayerTable) -> None:
    if child.head == "zone":  # in board coordinates already
        box = Box.around(p for outline in child.find_all("polygon") for p in points_of(outline))
        if box is not None:
            parts.raw.append(box)
            parts.keepout += [box] if child.find("keepout") is not None else []
        return
    if child.head == "fp_text":
        box = _text(footprint, child)
        if box is not None:
            parts.raw.append(box)
            parts.text.append(box)
        return
    if child.head == "fp_text_box":
        corners = (
            points_of(child)
            if child.find("pts") is not None
            else _corners(point_of(child, "start"), point_of(child, "end"))
        )
        box = Box.around(to_board(footprint, p) for p in corners)
        if box is not None:
            parts.raw.append(box)
            parts.text.append(box)
        return
    if not child.head.startswith("fp_"):
        return
    box = Box.around(to_board(footprint, p) for p in shape_points(child))
    if box is None:
        return
    name = child.value_of("layer") or ""
    parts.raw.append(box)
    parts.layers.setdefault(name, []).append(box)
    layer = layers.get(name)
    if layer is not None and "keepout" in (layer.user_name or "").lower().replace("-", ""):
        parts.keepout.append(box)


def _corners(a: Point, b: Point) -> list[Point]:
    return [a, (b[0], a[1]), b, (a[0], b[1])]


def _text(footprint: Node, node: Node) -> Box | None:
    """The extent of a free text. Reference and value texts of old boards are fields."""
    if node.get(0) in ("reference", "value") or is_hidden(node) or not node.get(1):
        return None
    font = next((n for n in node.walk() if n.head == "font"), node)
    words = [a.raw for n in node.walk() if n.head == "justify" for a in n.atoms()]
    size = number_of(font, "size") or 1.0
    return text_box(
        node.get(1) or "",
        to_board(footprint, point_of(node, "at")),
        size,
        number_of(font, "thickness") or size * 0.15,
        _seen_side(next((w for w in words if w in ("left", "right")), "center"), "mirror" in words),
        rotation_of(node),
    )


def _seen_side(side: str, mirrored: bool) -> str:
    return {"left": "right", "right": "left"}.get(side, side) if mirrored else side


# Pads -------------------------------------------------------------------------------------------


def natural_pads(footprint: Node, layers: LayerTable) -> list[PlacedPad]:
    return sorted(pads_of(footprint, layers.copper), key=lambda p: natural_key(p.number))


def pad_box(pad: PlacedPad) -> Box | None:
    shapes = [pad.shape(name) for name in sorted(pad.layers)] or [pad.shape("F.Cu")]
    return Box.union(stroke.box for shape in shapes for stroke in shape)


def pad_layers(pad: PlacedPad, copper: list[str]) -> list[str]:
    """Every layer of the pad by its own name, with wildcards written out."""
    row = pad.node.find("layers")
    return expand_layers([a.value for a in row.atoms()] if row is not None else [], copper)


def outline_of(shape: Shape, max_error: float = MAX_ERROR_MM) -> list[Point]:
    """One outline around a pad's copper, with round parts as chords (A-INV-PCB-08).

    Holes inside the copper are left out, and of separate pieces only the largest is given.
    """
    pieces: list[list[tuple[int, int]]] = []
    for stroke in shape:
        path = [(round(x * _SCALE), round(y * _SCALE)) for x, y in stroke.points]
        if stroke.filled and not stroke.radius:
            pieces.append(path if pyclipper.Orientation(path) else path[::-1])
            continue
        offset = pyclipper.PyclipperOffset(2.0, max_error * _SCALE)
        kind = pyclipper.ET_CLOSEDPOLYGON if stroke.filled else pyclipper.ET_OPENROUND
        offset.AddPath(path, pyclipper.JT_ROUND, kind)
        pieces += [[(x, y) for x, y in ring] for ring in offset.Execute(stroke.radius * _SCALE)]
    if len(pieces) > 1:
        union = pyclipper.Pyclipper()
        union.AddPaths(pieces, pyclipper.PT_SUBJECT, True)
        joined = union.Execute(pyclipper.CT_UNION, pyclipper.PFT_NONZERO, pyclipper.PFT_NONZERO)
        pieces = [[(x, y) for x, y in ring] for ring in joined]
    rings = [[(x / _SCALE, y / _SCALE) for x, y in ring] for ring in pieces]
    return max(rings, key=lambda ring: abs(polygon_area(ring)), default=[])


class Presence:
    """On which copper layers pads really have copper, after unused layers are removed."""

    def __init__(self, board: BoardDoc) -> None:
        self._board = board
        self._map: CopperMap | None = None

    def layers(self, pad: PlacedPad) -> list[str]:
        copper = self._board.layers.copper
        named = [name for name in copper if name in pad.layers]
        if not pad.through or not is_yes(pad.node, "remove_unused_layers"):
            return named
        ends = {copper[0], copper[-1]} if is_yes(pad.node, "keep_end_layers") else set[str]()
        row = pad.node.find("zone_layer_connections")
        zones = {a.value for a in row.atoms()} if row is not None else set[str]()
        return [n for n in named if n in ends or n in zones or self._connected(pad, n)]

    def _connected(self, pad: PlacedPad, layer: str) -> bool:
        net = self._board.net_of(pad.node)
        box = pad_box(pad)
        if net is None or box is None:
            return False
        if self._map is None:
            self._map = CopperMap(self._board)
        shape = pad.shape(layer)
        return any(
            gap(shape, other.shapes[layer], TOUCH_MM) <= TOUCH_MM
            for other in self._map.near(box.grown(TOUCH_MM))
            if other.node is not pad.node and net in other.nets and layer in other.shapes
        )


def region_has(box: Box, points: Iterable[Point]) -> bool:
    return any(box.x_min <= x <= box.x_max and box.y_min <= y <= box.y_max for x, y in points)
