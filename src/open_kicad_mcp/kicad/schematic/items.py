# SPDX-License-Identifier: Apache-2.0
"""Any item of a sheet by UUID: what kind it is, how much room it takes, and shifting it."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..libraries import Box, outline
from ..sexpr import Node
from .bodies import body_box
from .drawing import style_of_text
from .images import image_size
from .symbols import PlacedSymbol, Point, mm, node_point

ItemKind: TypeAlias = Literal[
    "symbol",
    "wire",
    "bus",
    "bus_entry",
    "junction",
    "no_connect",
    "text",
    "textbox",
    "label",
    "global_label",
    "hierarchical_label",
    "directive_label",
    "rectangle",
    "shape",
    "rule_area",
    "image",
    "table",
    "sheet",
    "group",
]
_KINDS: dict[str, ItemKind] = {
    "symbol": "symbol",
    "wire": "wire",
    "bus": "bus",
    "bus_entry": "bus_entry",
    "junction": "junction",
    "no_connect": "no_connect",
    "text": "text",
    "text_box": "textbox",
    "label": "label",
    "global_label": "global_label",
    "hierarchical_label": "hierarchical_label",
    "netclass_flag": "directive_label",
    "directive_label": "directive_label",
    "rectangle": "rectangle",
    "polyline": "shape",
    "circle": "shape",
    "arc": "shape",
    "bezier": "shape",
    "rule_area": "rule_area",
    "image": "image",
    "table": "table",
    "sheet": "sheet",
    "group": "group",
}
LABEL_KINDS: frozenset[ItemKind] = frozenset(
    {"label", "global_label", "hierarchical_label", "directive_label"}
)
_POINTS = frozenset({"at", "start", "mid", "end", "center", "xy"})
#: Width of a character and height of a line, as parts of the letter size (A-SCH-60).
_ADVANCE, _LINE = 0.95, 1.2
_FLAG = 1.5
_MARKUP = re.compile(r"[~^_]\{([^{}]*)\}")


def kind_of(node: Node) -> ItemKind | None:
    """None for what is no item of the sheet, such as its paper size."""
    return _KINDS.get(node.head)


def item_uuid(node: Node) -> str:
    """The UUID that KiCad knows an item by. A rule area has it in its outline."""
    if node.head == "rule_area" and (line := node.find("polyline")) is not None:
        node = line
    return node.value_of("uuid") or ""


def items_of(sheet: Node) -> dict[str, Node]:
    """Every item of the sheet that has a UUID, in file order."""
    return {u: n for n in sheet.nodes() if n.head in _KINDS and (u := item_uuid(n))}


def find_item(sheet: Node, uuid: str, what: str = "item") -> Node:
    found = items_of(sheet).get(uuid)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND, f"The sheet has no {what} {uuid}.", what=what, name=uuid
        )
    return found


def renew_uuids(node: Node) -> None:
    """Give a copy, and everything in it, new UUIDs."""
    for part in node.walk():
        if part.head == "uuid":
            part.set(0, new_uuid())


def anchor_of(node: Node) -> Point:
    """The point that stands for an item: its position, or else its first point."""
    for part in node.walk():
        if part is not node and part.head in _POINTS:
            return node_point(part)
    return (0, 0)


def shift_item(node: Node, by: Point) -> None:
    """Move an item with all its parts, such as the fields of a label or the pins of a sheet."""
    if by == (0, 0):
        return
    for part in node.walk():
        if part.head in _POINTS and part is not node:
            x, y = node_point(part)
            part.set(0, mm(x + by[0]))
            part.set(1, mm(y + by[1]))


def item_box(sheet: Node, node: Node, symbols: Mapping[str, PlacedSymbol]) -> Box:
    """The room an item takes, in mm. Texts are estimated; fields do not count."""
    uuid = item_uuid(node)
    if uuid in symbols:
        return body_box(sheet, symbols[uuid])
    x, y = (mm(v) for v in anchor_of(node))
    match kind_of(node):
        case "text" | "label" | "global_label" | "hierarchical_label" | "directive_label":
            return text_room(node, node.get(0) or "", flag=node.head.startswith(("glob", "hier")))
        case "textbox" | "sheet" | "bus_entry":
            width, height = (mm(v) for v in node_point(node.find("size")))
            points = [(x, y), (x + width, y + height)]
        case "image":
            width, height = image_size(node)
            points = [(x - width / 2, y - height / 2), (x + width / 2, y + height / 2)]
        case "rule_area" | "table" | "wire" | "bus":
            corners = (node_point(p) for p in node.walk() if p.head in ("xy", "at"))
            points = [(mm(a), mm(b)) for a, b in corners]
        case _:
            points = outline(node)
    return Box.around(points or [(x, y)]) or Box(x, y, x, y)


def text_room(node: Node, text: str, *, flag: bool = False) -> Box:
    """The estimated room of a text at the node's position, as it is turned and justified."""
    at = node.find("at")
    x, y = (mm(v) for v in node_point(at))
    angle = round(at.get_float(2, 0) or 0) % 180 if at is not None else 0
    style = style_of_text(node)
    lines = plain_text(text).split("\n")
    width = max(1, *(len(line) for line in lines)) * _ADVANCE * style.size
    height = len(lines) * _LINE * style.size
    if flag:
        width += _FLAG * style.size
    words = style.justify.split()
    left = 0.0 if "left" in words else -width if "right" in words else -width / 2
    top = 0.0 if "top" in words else -height if "bottom" in words else -height / 2
    corners = [(left, top), (left + width, top + height)]
    if angle == 90:
        corners = [(b, -a) for a, b in corners]
    box = Box.around([(x + a, y + b) for a, b in corners])
    assert box is not None
    return box


def plain_text(text: str) -> str:
    """Without the braces of KiCad's markup, such as ``~{RST}``."""
    while (shorter := _MARKUP.sub(r"\1", text)) != text:
        text = shorter
    return text


def lies_in(box: Box, region: Box) -> bool:
    return (
        region.x_min <= box.x_min
        and box.x_max <= region.x_max
        and region.y_min <= box.y_min
        and box.y_max <= region.y_max
    )


def symbols_by_uuid(symbols: Iterable[PlacedSymbol]) -> dict[str, PlacedSymbol]:
    return {s.uuid: s for s in symbols}
