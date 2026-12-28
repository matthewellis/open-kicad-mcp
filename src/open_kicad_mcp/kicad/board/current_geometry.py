# SPDX-License-Identifier: Apache-2.0
"""The geometry of one net for the copper current solver (``kicad/copper_current.py``)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from ..copper_current import NetCopper, Pad, Polygon, Stack, Via
from ..sexpr import Node
from .contact import PlacedPad, Shape, Stroke, pads_of, track_shape, via_span
from .geometry import Point
from .items import point_of, points_of
from .layers import LAYER_ORDER
from .model import BoardDoc
from .stackup import read_stackup

#: Sides of a polygon standing for a half circle. The chord is within 0.05 % of the radius.
_HALF_TURN = 64
#: Copper used when the board has no stackup: 1 oz outside, 0.5 oz inside.
OUTER_UM, INNER_UM = 35.0, 17.5
BOARD_MM = 1.6


# Shapes as polygons -----------------------------------------------------------------------------


def _disc(c: Point, r: float) -> list[Point]:
    n = 2 * _HALF_TURN
    return [
        (c[0] + r * math.cos(math.tau * k / n), c[1] + r * math.sin(math.tau * k / n))
        for k in range(n)
    ]


def _stadium(a: Point, b: Point, r: float) -> list[Point]:
    length = math.dist(a, b)
    if length < 1e-9:
        return _disc(a, r)
    angle = math.atan2(b[1] - a[1], b[0] - a[0])
    out: list[Point] = []
    for centre, start in ((b, angle - math.pi / 2), (a, angle + math.pi / 2)):
        for k in range(_HALF_TURN + 1):
            t = start + math.pi * k / _HALF_TURN
            out.append((centre[0] + r * math.cos(t), centre[1] + r * math.sin(t)))
    return out


def stroke_polygons(stroke: Stroke) -> list[Polygon]:
    """A stroke as polygons whose union is its copper."""
    found: list[Polygon] = []
    if stroke.filled and len(stroke.points) >= 3:
        found.append(list(stroke.points))
    if stroke.radius > 0:
        found += [_stadium(a, b, stroke.radius) for a, b in stroke.sides]
    return found


def shape_polygons(shape: Shape) -> list[Polygon]:
    return [poly for stroke in shape for poly in stroke_polygons(stroke)]


# Pads and nets ----------------------------------------------------------------------------------


def copper_layers(board: BoardDoc) -> list[str]:
    return sorted(board.layers.copper, key=lambda n: LAYER_ORDER.get(n, len(LAYER_ORDER)))


def pad_key(pad: PlacedPad) -> str:
    return f"{pad.reference}.{pad.number}"


def board_pads(
    board: BoardDoc, copper: Sequence[str]
) -> dict[str, list[tuple[str | None, PlacedPad]]]:
    """Every pad by ``REF.NUMBER``, with its net. A number can repeat inside a footprint."""
    found: dict[str, list[tuple[str | None, PlacedPad]]] = {}
    for footprint in board.root.find_all("footprint"):
        for pad in pads_of(footprint, copper):
            found.setdefault(pad_key(pad), []).append((board.net_of(pad.node), pad))
    return found


@dataclass
class NetGeometry:
    copper: NetCopper
    #: Layer -> zones of the net that cover that layer but have no fill on it.
    unfilled: dict[str, int] = field(default_factory=dict[str, int])
    zones: int = 0
    narrow_tracks: int = 0


def _zone_layers(zone: Node) -> set[str]:
    return {a.value for n in zone.nodes() if n.head in ("layer", "layers") for a in n.atoms()}


def net_geometry(
    board: BoardDoc,
    net: str,
    copper: Sequence[str],
    pads: Mapping[str, list[tuple[str | None, PlacedPad]]],
    *,
    tracks: bool,
    grid_mm: float,
) -> NetGeometry:
    """The fills, pads, vias and (if asked) tracks of one net."""
    result = NetGeometry(NetCopper(net))
    found = result.copper
    for node in board.items():
        if board.net_of(node) != net:
            continue
        if node.head == "zone":
            if node.find("keepout") is not None:
                continue
            result.zones += 1
            filled: set[str] = set()
            for fill in node.find_all("filled_polygon"):
                layer = fill.value_of("layer") or ""
                if layer in copper:
                    filled.add(layer)
                    found.fills.setdefault(layer, []).append(points_of(fill))
            named = _zone_layers(node)
            for layer in copper:
                on = layer in named or "*.Cu" in named
                on |= "F&B.Cu" in named and layer in ("F.Cu", "B.Cu")
                if on and layer not in filled:
                    result.unfilled[layer] = result.unfilled.get(layer, 0) + 1
        elif node.head == "via":
            drill = float(node.value_of("drill") or 0)
            span = tuple(via_span(node, copper))
            found.vias.append(Via(point_of(node, "at"), drill, span))
        elif tracks and node.head in ("segment", "arc"):
            layer = node.value_of("layer") or ""
            if layer in copper:
                width = float(node.value_of("width") or 0)
                result.narrow_tracks += width < 2 * grid_mm
                found.tracks.setdefault(layer, []).extend(shape_polygons(track_shape(node)))
    shapes: dict[str, dict[str, list[Polygon]]] = {}
    for key, rows in pads.items():
        for pad_net, pad in rows:
            if pad_net != net:
                continue
            merged = shapes.setdefault(key, {})
            for layer in pad.layers:
                merged.setdefault(layer, []).extend(shape_polygons(pad.shape(layer)))
    found.pads = [Pad(key, layers) for key, layers in shapes.items()]
    return result


# Stackup ----------------------------------------------------------------------------------------


@dataclass
class StackChoice:
    stack: Stack
    #: Layer -> where its copper thickness came from: ``argument``, ``stackup`` or ``default``.
    copper_source: dict[str, str]
    dielectric_source: str


def stack_of(
    board: BoardDoc,
    copper: Sequence[str],
    *,
    copper_um: Mapping[str, float] | None,
    dielectric_mm: Sequence[float] | None,
    via_plating_um: float,
) -> StackChoice:
    """The copper and dielectric thicknesses: from the arguments, the stackup, or defaults."""
    rows = read_stackup(board.root)
    from_stackup: dict[str, float] = {}
    gaps: list[float] | None = None
    if rows is not None:
        gaps, between, seen = [], 0.0, False
        complete = True
        for row in rows.rows:
            if row.type == "copper" and row.name in copper:
                if row.thickness:
                    from_stackup[row.name] = row.thickness * 1000
                if seen:
                    gaps.append(between)
                seen, between = True, 0.0
            elif row.type == "dielectric" and seen:
                if row.thickness is None:
                    complete = False
                between += row.thickness or 0.0
        if len(gaps) != len(copper) - 1 or not complete:
            gaps = None
    thickness: list[float] = []
    source: dict[str, str] = {}
    last = len(copper) - 1
    for k, name in enumerate(copper):
        if copper_um and name in copper_um:
            thickness.append(copper_um[name])
            source[name] = "argument"
        elif name in from_stackup:
            thickness.append(from_stackup[name])
            source[name] = "stackup"
        else:
            thickness.append(OUTER_UM if k in (0, last) else INNER_UM)
            source[name] = "default"
    if dielectric_mm is not None:
        chosen, where = list(dielectric_mm), "argument"
    elif gaps is not None:
        chosen, where = gaps, "stackup"
    else:
        general = board.root.find("general")
        total = (general.value_of("thickness") if general is not None else None) or BOARD_MM
        core = max(float(total) - sum(thickness) / 1000, 0.1)
        chosen, where = [core / max(last, 1)] * last, "default"
    stack = Stack(tuple(copper), tuple(thickness), tuple(chosen), via_plating_um)
    return StackChoice(stack, source, where)
