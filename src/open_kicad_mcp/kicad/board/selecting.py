# SPDX-License-Identifier: Apache-2.0
"""Choosing board items by kind, layer, net and place, as bulk edits and searches need."""

from __future__ import annotations

from collections.abc import Iterable

from ..sexpr import Node
from .contact import graphic_shape
from .footprint_model import words_of
from .geometry import Box
from .groups import GROUP, groups_of
from .items import item_id, point_of
from .layer_edits import written_layers
from .layers import is_copper
from .measure import item_box
from .model import BoardDoc
from .routing import zone_layers

_SHAPES = frozenset({"gr_line", "gr_rect", "gr_arc", "gr_circle", "gr_poly", "gr_curve"})
_WORDS = {
    "footprint": "footprint",
    "module": "footprint",
    "segment": "track",
    "arc": "arc",
    "via": "via",
    "gr_text": "text",
    "gr_text_box": "text",
    "dimension": "dimension",
    "image": "reference_image",
    "table": "table",
    "barcode": "barcode",
    "point": "point",
    "group": "group",
    **dict.fromkeys(_SHAPES, "graphic"),
}


def kind_name(node: Node) -> str:
    """What the tools call a board item, such as ``track`` or ``rule_area``."""
    if node.head != "zone":
        return _WORDS.get(node.head, "graphic")
    if node.find("keepout") is not None:
        return "rule_area"
    marks = node.find("attr")
    return "teardrop" if marks is not None and marks.find("teardrop") is not None else "zone"


def layers_of(node: Node) -> set[str]:
    """The layers of a top-level item. A via has those of its two ends."""
    return set(zone_layers(node) if node.head == "zone" else written_layers(node))


def extent(node: Node) -> Box | None:
    """The box of an item with the width of its lines."""
    if node.head in _SHAPES:
        return Box.union(stroke.box for stroke in graphic_shape(node))
    if node.head == "image":  # its size is in the picture, so only the centre is known
        x, y = point_of(node, "at")
        return Box(x, y, x, y)
    box = item_box(node)
    if box is not None and node.head in ("segment", "arc"):
        return box.grown(float(node.value_of("width") or 0) / 2)
    return box


def within(node: Node, region: Box) -> bool:
    """Whether the item is known to be fully inside the region."""
    box = extent(node)
    return (
        box is not None
        and region.x_min <= box.x_min
        and region.y_min <= box.y_min
        and box.x_max <= region.x_max
        and box.y_max <= region.y_max
    )


def matches(
    board: BoardDoc,
    node: Node,
    layers: Iterable[str] | None,
    nets: Iterable[str] | None,
    region: Box | None,
) -> bool:
    """Every filter that is given must hold. An item counts as on ``layers`` only when all of its
    layers are among them, so that a filter never reaches copper on a layer that it leaves out."""
    if layers is not None:
        own = layers_of(node)
        if not own or not own <= set(layers):
            return False
    if nets is not None and (board.net_of(node) not in set(nets)):
        return False
    return region is None or within(node, region)


def has_net(kind: str) -> bool:
    return kind in ("track", "arc", "via", "zone", "teardrop", "graphic", "zone_fill")


def board_only(footprint: Node) -> bool:
    return "board_only" in words_of(footprint.find("attr"))


def on_copper(node: Node) -> bool:
    return any(is_copper(name) or name.endswith(".Cu") for name in layers_of(node))


# Groups -------------------------------------------------------------------------------------------


def group_tree(board: BoardDoc) -> dict[str, set[str]]:
    """Every group and the UUIDs of all that is in it, nested groups included."""
    direct = {item_id(g) or "": set(GROUP.read(g)["members"]) for g in groups_of(board)}

    def below(uuid: str, seen: frozenset[str]) -> set[str]:
        found = set(direct[uuid])
        for member in direct[uuid] & direct.keys() - seen:
            found |= below(member, seen | {member})
        return found

    return {uuid: below(uuid, frozenset({uuid})) for uuid in direct}
