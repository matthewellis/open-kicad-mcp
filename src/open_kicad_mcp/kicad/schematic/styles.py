# SPDX-License-Identifier: Apache-2.0
"""Changing the font, line and fill of drawn items. Parts that are not named stay (A-INV-SCH-12)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ..sexpr import Node, build, sym
from .drawing import colour_node

#: In the order KiCad writes them.
_FONT = ("face", "size", "line_spacing", "thickness", "bold", "italic", "color")
_STROKE = ("width", "type", "color")
_FILL = ("type", "color")
_EFFECTS = ("font", "justify", "hide", "href")
NO_BORDER = -1


def put(parent: Node, order: Sequence[str], head: str, new: Node | None) -> None:
    """Set, add in KiCad's order, or with None remove, one part of an item."""
    old = parent.find(head)
    if old is not None:
        parent.remove(old) if new is None else parent.replace(old, new)
    elif new is not None:
        earlier = order[: order.index(head)]
        before = [n for n in parent.nodes() if n.head in earlier]
        first = next(parent.nodes(), None)
        if before:
            parent.insert_after(before[-1], new)
        elif first is not None:
            parent.insert_before(first, new)
        else:
            parent.append(new)


def set_font(effects: Node, changes: Mapping[str, object]) -> None:
    """``changes`` may have face, size, thickness, bold, italic and color. None is the default."""
    font = effects.find("font")
    if font is None:
        font = build("font")
        put(effects, _EFFECTS, "font", font)
    for head, value in changes.items():
        match head, value:
            case "size", float() | int():
                new = build("size", value, value)
            case "color", [*channels]:
                new = colour_node([float(str(c)) for c in channels])
            case (("bold" | "italic"), _):
                new = build(head, True) if value else None
            case "face", str():
                new = build("face", value)
            case "thickness", float() | int():
                new = build("thickness", value) if value else None
            case _:
                new = None
        put(font, _FONT, head, new)


def set_href(effects: Node, href: str | None) -> None:
    put(effects, _EFFECTS, "href", build("href", href) if href else None)


def set_stroke(stroke: Node, changes: Mapping[str, object]) -> None:
    """``changes`` may have width, style and color. The color None is that of the theme."""
    for name, value in changes.items():
        match name, value:
            case "width", float() | int():
                put(stroke, _STROKE, "width", build("width", value))
            case "style", str():
                put(stroke, _STROKE, "type", build("type", sym(value)))
            case "color", [*channels]:
                put(stroke, _STROKE, "color", colour_node([float(str(c)) for c in channels]))
            case "color", None:
                put(stroke, _STROKE, "color", None)
            case _:
                pass


def set_fill(fill: Node, type_: str, colour: Sequence[float] | None) -> None:
    put(fill, _FILL, "type", build("type", sym(type_)))
    put(fill, _FILL, "color", colour_node(colour) if colour is not None else None)
