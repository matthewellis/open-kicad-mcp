# SPDX-License-Identifier: Apache-2.0
"""Finding board items by their text or by a point (A-INV-PCB-10)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from ..sexpr import Node
from .contact import (
    Shape,
    Stroke,
    distance_to,
    graphic_shape,
    pads_of,
    track_shape,
    via_shape,
    via_span,
)
from .footprint_geometry import extents_of, pad_layers
from .footprint_model import fields_of, reference_of
from .geometry import Box, Point
from .groups import GROUP, groups_of
from .items import facts_of, item_id, points_of
from .measure import text_box
from .model import BoardDoc
from .selecting import extent, kind_name, layers_of

#: KiCad's order when several items are under the cursor.
PRIORITY = {"pad": 0, "via": 1, "track": 2, "arc": 2, "footprint_text": 3, "zone": 5}
_OTHER, _FOOTPRINT = 4, 6
FIELDS = (
    "references",
    "values",
    "fields",
    "text",
    "net_names",
    "pad_numbers",
    "group_names",
    "zone_names",
)


@dataclass
class Hit:
    node: Node
    kind: str
    layers: list[str]
    box: Box | None
    reference: str | None = None
    matched_field: str | None = None
    text: str | None = None
    net: str | None = None
    distance: float | None = None
    rank: int = field(default=_OTHER)

    @property
    def uuid(self) -> str:
        return item_id(self.node) or ""


# By text ------------------------------------------------------------------------------------------


def find_text(board: BoardDoc, matcher: Callable[[str], bool], fields: set[str]) -> Iterator[Hit]:
    """Items with a text that the matcher accepts, in the order of the file."""

    def hit(node: Node, kind: str, name: str, text: str | None, **more: object) -> Iterator[Hit]:
        if text and name in fields and matcher(text):
            layers = sorted(layers_of(node)) if node.head != "pad" else []
            yield Hit(node, kind, layers, extent(node), matched_field=name, text=text, **more)  # pyright: ignore[reportArgumentType]

    for node in board.items():
        kind = kind_name(node)
        net = board.net_of(node)
        if node.head == "footprint":
            reference = reference_of(node)
            for name, facts in fields_of(node).items():
                which = {"Reference": "references", "Value": "values"}.get(name, "fields")
                yield from hit(node, "footprint", which, facts["value"], reference=reference)
            for pad in pads_of(node, board.layers.copper):
                more = {"reference": reference, "net": board.net_of(pad.node)}
                yield from hit(pad.node, "pad", "pad_numbers", pad.number, **more)
                yield from hit(pad.node, "pad", "net_names", more["net"], **more)  # pyright: ignore[reportArgumentType]
            for child in node.nodes():
                if child.head in ("fp_text", "fp_text_box"):
                    text = child.get(1) if child.head == "fp_text" else child.get(0)
                    yield from hit(child, "text", "text", text, reference=reference)
            continue
        if node.head in ("gr_text", "gr_text_box"):
            yield from hit(node, "text", "text", node.get(0))
        elif node.head == "dimension":
            yield from hit(node, "dimension", "text", facts_of(node).get("text"))
        elif node.head == "barcode":
            yield from hit(node, kind, "text", node.value_of("text"))
        elif node.head == "table":
            for cell in node.walk():
                if cell.head == "table_cell":
                    yield from hit(node, kind, "text", cell.get(0))
        if kind in ("zone", "rule_area", "teardrop"):
            yield from hit(node, kind, "zone_names", node.value_of("name"), net=net)
        if net is not None:
            yield from hit(node, kind, "net_names", net, net=net)
    for group in groups_of(board):
        yield from hit(group, "group", "group_names", GROUP.read(group)["name"])


def text_matcher(query: str, *, regex: bool, match_case: bool) -> Callable[[str], bool]:
    """A test for text; ``re.error`` for a bad expression."""
    if regex:
        pattern = re.compile(query, 0 if match_case else re.IGNORECASE)
        return lambda text: pattern.search(text) is not None
    if match_case:
        return lambda text: query in text
    folded = query.casefold()
    return lambda text: folded in text.casefold()


# By place -----------------------------------------------------------------------------------------


def _box_shape(box: Box | None) -> Shape:
    return () if box is None else (Stroke(box.corners(), 0.0, True),)


def _zone_distance(node: Node, point: Point) -> float:
    rings = [points_of(p) for p in node.find_all("polygon")]
    if not rings or len(rings[0]) < 3:
        return float("inf")
    outside = distance_to((Stroke(tuple(rings[0]), 0.0, True),), point)
    if outside > 0:
        return outside
    for hole in rings[1:]:
        ring = tuple(hole)
        if distance_to((Stroke(ring, 0.0, True),), point) <= 0:  # in a cut-out
            return distance_to((Stroke((*ring, ring[0]), 0.0),), point)
    return 0.0


def hit_test(board: BoardDoc, point: Point, layer: str | None, radius: float) -> list[Hit]:
    """Every item whose shape is within ``radius`` of the point, nearest first."""
    copper = board.layers.copper
    found: list[Hit] = []

    def add(hit: Hit, distance: float) -> None:
        if distance <= radius + 1e-6 and (layer is None or layer in hit.layers):
            hit.distance = round(max(distance, 0.0), 6)
            found.append(hit)

    for node in board.items():
        kind, net = kind_name(node), board.net_of(node)
        if node.head == "footprint":
            _footprint_hits(board, node, point, layer, add)
            continue
        if node.head in ("segment", "arc"):
            layers = sorted(layers_of(node))
            shapes = dict.fromkeys(layers, track_shape(node))
        elif node.head == "via":
            layers = via_span(node, copper)
            shapes = {name: via_shape(node, name) for name in layers}
        elif node.head == "zone":
            layers = sorted(layers_of(node))
            hit = Hit(node, kind, layers, extent(node), net=net, rank=PRIORITY["zone"])
            add(hit, _zone_distance(node, point))
            continue
        else:
            layers = sorted(layers_of(node))
            shape = graphic_shape(node) if node.head.startswith("gr_") else ()
            shapes = dict.fromkeys(layers, shape or _box_shape(extent(node)))
        wanted = [layer] if layer in shapes else list(shapes)
        if not wanted:
            continue
        distance = min(distance_to(shapes[name], point) for name in wanted)
        rank = PRIORITY.get(kind, _OTHER)
        add(Hit(node, kind, layers, extent(node), net=net, rank=rank), distance)
    found.sort(key=lambda h: (h.distance, h.rank))
    return found


def _footprint_hits(
    board: BoardDoc,
    footprint: Node,
    point: Point,
    layer: str | None,
    add: Callable[[Hit, float], None],
) -> None:
    copper = board.layers.copper
    reference = reference_of(footprint)
    for pad in pads_of(footprint, copper):
        layers = pad_layers(pad, copper)
        on = [name for name in layers if name in pad.layers]
        wanted = [layer] if layer in on else on or ["F.Cu"]
        distance = min(distance_to(pad.shape(name), point) for name in wanted)
        box = Box.union(s.box for s in pad.shape(wanted[0]))
        more = {"reference": reference, "net": board.net_of(pad.node)}
        add(Hit(pad.node, "pad", layers, box, rank=PRIORITY["pad"], **more), distance)  # pyright: ignore[reportArgumentType]
    for name, facts in fields_of(footprint).items():
        if not facts["visible"] or not facts["value"]:
            continue
        box = text_box(
            facts["value"],
            facts["position"],
            facts["size"],
            facts["thickness"],
            facts["justify"][0],
            facts["rotation"],
        )
        node = (
            next(n for n in footprint.find_all("property") if n.get(0) == name)
            if any(n.get(0) == name for n in footprint.find_all("property"))
            else footprint
        )
        hit = Hit(node, "text", [facts["layer"]], box, reference=reference, text=facts["value"])
        hit.rank = PRIORITY["footprint_text"]
        add(hit, distance_to(_box_shape(box), point))
    side = footprint.value_of("layer") or "F.Cu"
    body = extents_of(footprint, board.layers)
    box = body.courtyard or body.body
    layers = [side, *(n for n in (layer,) if n and n[0] == side[0])]
    hit = Hit(footprint, "footprint", layers, box, reference=reference, rank=_FOOTPRINT)
    add(hit, distance_to(_box_shape(box), point))
