# SPDX-License-Identifier: Apache-2.0
"""How much room a placed symbol takes, and where its texts go beside it (A-SCH-24)."""

from __future__ import annotations

from ..formats import FormatInfo
from ..libraries import Box, outline
from ..sexpr import Node
from .embedding import parts_of
from .fields import FieldPlacement, definition_of, place_field
from .symbols import PlacedSymbol, Point, mm, to_units, transform

#: The distance between a text and the body, or the pins.
GAP = to_units(2.54)


def body_box(sheet: Node, symbol: PlacedSymbol) -> Box:
    """The box around graphics and pins on the sheet, in mm and without texts."""
    definition = definition_of(sheet, symbol.node)
    x, y = symbol.at
    points: list[tuple[float, float]] = []
    for unit, style, part in parts_of(definition) if definition is not None else ():
        if unit in (0, symbol.unit) and style in (0, symbol.style):
            for shape in part.nodes():
                for px, py in outline(shape):
                    offset = (to_units(px), -to_units(py))
                    dx, dy = transform(offset, symbol.rotation, symbol.mirror)
                    points.append((mm(x + dx), mm(y + dy)))
    pins = [(mm(p.at[0]), mm(p.at[1])) for p in symbol.pins]
    margin = 0 if points else 1.27
    box = Box.around(points + pins, margin) or Box.around([(mm(x), mm(y))], 2.54)
    assert box is not None
    return box


def arrange_fields(symbol: PlacedSymbol, info: FormatInfo) -> None:
    """Put Reference and Value beside the body, or above and below it, readable on the sheet."""
    if symbol.is_power:
        return
    x, y = symbol.at
    xs, ys = [p.at[0] for p in symbol.pins], [p.at[1] for p in symbol.pins]
    above, below = y - GAP, y + GAP
    if len(symbol.pins) == 2 and max(ys) - min(ys) > max(xs) - min(xs):
        _put(symbol, "Reference", (x - GAP, y), "right", info)
        _put(symbol, "Value", (x + GAP, y), "left", info)
        return
    if len(symbol.pins) > 2:
        above, below = min(ys) - GAP, max(ys) + GAP
    _put(symbol, "Reference", (x, above), "center", info)
    _put(symbol, "Value", (x, below), "center", info)


def _put(symbol: PlacedSymbol, name: str, at: Point, justify: str, info: FormatInfo) -> None:
    # KiCad turns texts with the symbol but keeps them readable, which flips the side that some
    # of them start from. Seen in plots of KiCad 10.0.6 for every rotation and mirror.
    turned = symbol.rotation in (90, 270)
    if (symbol.rotation in (90, 180)) != (symbol.mirror == "y"):
        justify = {"left": "right", "right": "left"}.get(justify, justify)
    spot = FieldPlacement(mm(at[0]), mm(at[1]), 90 if turned else 0, justify=justify)
    place_field(symbol.node, name, spot, info)
