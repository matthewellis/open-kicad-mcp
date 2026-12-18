# SPDX-License-Identifier: Apache-2.0
"""Where texts are on a sheet: their size, and how KiCad turns them (A-SCH-60, A-SCH-62).

Seen in plots of KiCad 9.0.6 and 10.0.6:

- A field turns and flips with its symbol, but KiCad keeps it readable, so a text that would end
  up upside down is drawn from its other side.
- The angle of a label only chooses between horizontal and vertical. Its justification chooses
  the side of the anchor, and without one the text is centred on the anchor.

Boxes are in sheet units (0.0001 mm).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypeAlias

from ..board.geometry import Box
from ..libraries import is_hidden
from ..sexpr import Node
from .connectivity import Label
from .embedding import property_name, unit_count
from .fields import definition_of, justify_of
from .hierarchy import unescape
from .symbols import PlacedSymbol, Point, is_set, node_point, to_units, transform

Side: TypeAlias = Literal["left", "center", "right"]
Level: TypeAlias = Literal["top", "center", "bottom"]

DEFAULT_SIZE = 1.27
_ADVANCE, _LINE, _SPACING, _FLAG = 0.95, 1.2, 1.35, 1.5
_MARKUP = re.compile(r"[~^_]\{([^{}]*)\}")
_OTHER = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}


# Size -------------------------------------------------------------------------------------------


def plain(text: str) -> str:
    """What a reader sees: without overbar and subscript marks, and with escapes decoded."""
    text = unescape(text)
    while (inner := _MARKUP.sub(r"\1", text)) != text:
        text = inner
    return text


def width_of(text: str, size: float) -> float:
    """The width in mm of the longest line."""
    return max(1, *map(len, plain(text).split("\n"))) * _ADVANCE * size


def line_height(size: float) -> float:
    return _LINE * size


def size_of(node: Node) -> float:
    """The text height in mm."""
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    size = font.find("size") if font is not None else None
    return (size.get_float(0) if size is not None else None) or DEFAULT_SIZE


@dataclass(frozen=True)
class Layout:
    """How a text is drawn, as seen on the sheet: reading to the right, or upwards."""

    vertical: bool
    side: Side
    level: Level

    @property
    def angle(self) -> int:
        return 90 if self.vertical else 0

    def box(self, at: Point, width: float, height: float, gap: float = 0) -> Box:
        """``width`` and ``height`` in mm are those of the text as it is read.

        ``gap`` keeps the text off a wire at the anchor. KiCad also lifts a centred label by it.
        """
        along = {"left": 0.0, "center": -width / 2, "right": -width}[self.side]
        across = {"top": gap, "center": -height / 2 - gap, "bottom": -height - gap}[self.level]
        x, y = at
        if self.vertical:  # reading upwards, so the next line is to the right
            left, top = x + to_units(across), y - to_units(along + width)
            return Box(left, top, left + to_units(height), top + to_units(width))
        left, top = x + to_units(along), y + to_units(across)
        return Box(left, top, left + to_units(width), top + to_units(height))


def split_justify(text: str) -> tuple[Side, Level]:
    """Both parts of a justification such as ``left bottom``."""
    words = text.split()
    side: Side = "left" if "left" in words else "right" if "right" in words else "center"
    level: Level = "top" if "top" in words else "bottom" if "bottom" in words else "center"
    return side, level


# Fields -----------------------------------------------------------------------------------------


def _flips(symbol: PlacedSymbol, stored_angle: int) -> tuple[bool, bool, bool]:
    """Whether a text is vertical, and whether KiCad swaps its sides and its levels."""
    turn = stored_angle + symbol.rotation
    along = transform((1, 0), turn, symbol.mirror)
    across = transform((0, 1), turn, symbol.mirror)
    vertical = along[0] == 0
    if vertical:
        return True, along == (0, 1), across == (-1, 0)
    return False, along == (-1, 0), across == (0, -1)


def stored_angle(symbol: PlacedSymbol, drawn: int) -> int:
    """The angle to write for a field that is to be read at ``drawn``."""
    return (drawn - symbol.rotation) % 180


def drawn_layout(symbol: PlacedSymbol, angle: int, justify: str) -> Layout:
    vertical, swap_sides, swap_levels = _flips(symbol, angle)
    side, level = split_justify(justify)
    if swap_sides and side != "center":
        side = "right" if side == "left" else "left"
    if swap_levels and level != "center":
        level = "bottom" if level == "top" else "top"
    return Layout(vertical, side, level)


def stored_justify(symbol: PlacedSymbol, angle: int, drawn: str) -> str:
    """The justification to write, with the stored ``angle``, for one that looks like ``drawn``."""
    _, swap_sides, swap_levels = _flips(symbol, angle)
    words = [
        _OTHER.get(w, w)
        if (swap_sides and w in ("left", "right")) or (swap_levels and w in ("top", "bottom"))
        else w
        for w in drawn.split()
    ]
    return " ".join(words)


@dataclass(frozen=True, eq=False)
class FieldText:
    """A visible field with a text in it."""

    symbol: PlacedSymbol
    node: Node
    name: str
    text: str
    layout: Layout
    angle: int
    box: Box


def field_angle(node: Node) -> int:
    """The stored angle, as a multiple of 90."""
    at = node.find("at")
    return round((at.get_float(2, 0) or 0) / 90) * 90 % 360 if at is not None else 0


def read_field(sheet: Node, symbol: PlacedSymbol, node: Node, reference: str) -> FieldText | None:
    """None for a field that is hidden or empty, which KiCad also writes as ``~``.

    ``reference`` is the designator to show.
    """
    name, text = property_name(node), node.get(1) or ""
    if name == "Reference":
        text = reference + _unit_letter(sheet, symbol)
    if is_hidden(node) or text.strip() in ("", "~"):
        return None
    if is_set(node, "show_name"):
        text = f"{name}: {text}"
    angle, size = field_angle(node), size_of(node)
    layout = drawn_layout(symbol, angle, justify_of(node))
    box = layout.box(node_point(node.find("at")), width_of(text, size), line_height(size))
    return FieldText(symbol, node, name, text, layout, angle, box)


def _unit_letter(sheet: Node, symbol: PlacedSymbol) -> str:
    """KiCad adds the unit to the designator of parts with several."""
    definition = definition_of(sheet, symbol.node)
    if definition is None or unit_count(definition) < 2:
        return ""
    letters, unit = "", symbol.unit
    while unit > 0:
        unit, rest = divmod(unit - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


# Labels and free texts --------------------------------------------------------------------------


def label_direction(label: Label) -> int:
    """Where the text runs from the anchor: 0 right, 90 up, 180 left, 270 down."""
    side, _ = split_justify(justify_of(label.node))
    return label.rotation % 180 + (180 if side == "right" else 0)


def label_box(label: Label) -> Box:
    side, level = split_justify(justify_of(label.node))
    size, text = size_of(label.node), width_of(label.text, size_of(label.node))
    vertical = label.rotation % 180 == 90
    if label.type == "local":
        return Layout(vertical, side, level).box(label.at, text, line_height(size), 0.2 * size)
    # The text is in a flag, which is always centred on the wire.
    return Layout(vertical, side, "center").box(label.at, text + _FLAG * size, line_height(size))


def flagged_width(label: Label) -> float:
    """The width in mm of a label with its flag, if it has one."""
    size = size_of(label.node)
    return width_of(label.text, size) + (0 if label.type == "local" else _FLAG * size)


def text_box(node: Node) -> Box:
    """The box of a free text."""
    text, size, at = node.get(0) or "", size_of(node), node.find("at")
    side, level = split_justify(justify_of(node))
    height = text.count("\n") * _SPACING * size + size
    angle = round((at.get_float(2, 0) or 0) if at is not None else 0) % 180
    return Layout(angle == 90, side, level).box(node_point(at), width_of(text, size), height)
