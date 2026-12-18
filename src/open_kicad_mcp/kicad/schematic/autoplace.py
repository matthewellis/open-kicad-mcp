# SPDX-License-Identifier: Apache-2.0
"""Finds tidy places for the fields of symbols (A-SCH-63)."""

from __future__ import annotations

import math
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypeAlias

from ..board.geometry import Box
from ..sexpr import Node
from .connectivity import distance, segments
from .embedding import find_property
from .fields import FieldPlacement, definition_of, justify_of
from .geometry import crosses, meet
from .legibility import Drawing
from .symbols import PlacedSymbol, Point, mm, node_point, to_units, transform
from .texts import Layout, Side, field_angle, line_height, stored_angle, stored_justify

Where: TypeAlias = Literal["above", "below", "left", "right"]

_GRID = 12_700
_BODY_MARGIN, _FIELD_MARGIN = to_units(0.3), to_units(0.2)
#: A label this close to a pin belongs to it.
_ON_PIN = to_units(0.6)
_ASIDE = to_units(0.635)
#: Half the side of the box that stands for a symbol without a definition.
_NO_BODY = to_units(2.54)


# Library positions ------------------------------------------------------------------------------


def library_spot(sheet: Node, symbol: PlacedSymbol, name: str) -> FieldPlacement | None:
    """Where the library has a field, turned with the symbol. None when it does not say."""
    definition = definition_of(sheet, symbol.node)
    found = find_property(definition, name) if definition is not None else None
    at = found.find("at") if found is not None else None
    if found is None or at is None:
        return None
    x, y = node_point(at)
    dx, dy = transform((x, -y), symbol.rotation, symbol.mirror)
    return FieldPlacement(
        mm(symbol.at[0] + dx),
        mm(symbol.at[1] + dy),
        field_angle(found) % 180,
        justify=justify_of(found),
    )


# Free places ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TextSize:
    """The size of a text to place, in mm."""

    width: float
    size: float


@dataclass(frozen=True)
class Spot:
    at: Point
    layout: Layout
    box: Box


@dataclass
class FreePlaces:
    """Places fields one symbol after another. Every symbol on the sheet is in the way."""

    drawing: Drawing
    clearance: float
    #: Boxes of fields that are placed, or that stay where they are.
    taken: list[Box] = field(default_factory=list[Box])

    def __post_init__(self) -> None:
        self._boxes = {b.symbol.uuid: b.box for b in self.drawing.bodies}
        self._rooms = {b.symbol.uuid: self._room(b.symbol) for b in self.drawing.bodies}
        self._lines = [s for wire in self.drawing.wires for s in segments(wire)]
        self._texts = [t.box for t in (*self.drawing.labels, *self.drawing.texts)]

    def _room(self, symbol: PlacedSymbol) -> Box:
        """The body with its pins, and the labels on those pins."""
        box = self._boxes.get(symbol.uuid) or Box(*symbol.at, *symbol.at).grown(_NO_BODY)
        on_pins = [
            label.box
            for label in self.drawing.labels
            if any(distance(label.label.at, p.at) <= _ON_PIN for p in symbol.pins)
        ]
        return Box.union([box, *on_pins]) or box

    def place(self, symbol: PlacedSymbol, texts: Sequence[TextSize]) -> tuple[list[Spot], bool]:
        """Spots for the texts on one side of a symbol, and whether that side is free.

        Sides that are free of symbols and fields come first. Of those the first one is taken that
        the fewest wires and other texts cross.
        """
        others = [room for uuid, room in self._rooms.items() if uuid != symbol.uuid]
        order = _order(symbol)
        sides = [self._side(symbol, texts, where) for where in order]
        # Beside a wire that leaves the middle of the top or bottom.
        for side in ("left", "right"):
            sides += [
                self._side(symbol, texts, where, side)
                for where in order
                if where in ("above", "below")
            ]

        def free(spots: list[Spot]) -> bool:
            return not any(
                meet(spot.box, room, margin)
                for spot in spots
                for rooms, margin in ((others, _BODY_MARGIN), (self.taken, _FIELD_MARGIN))
                for room in rooms
            )

        def hits(spots: list[Spot]) -> int:
            return sum(
                crosses(line, spot.box, closed=True) for spot in spots for line in self._lines
            ) + sum(meet(spot.box, box, _FIELD_MARGIN) for spot in spots for box in self._texts)

        spots = min(filter(free, sides), key=hits, default=None)
        chosen = spots or sides[0]
        self.taken += [spot.box for spot in chosen]
        return chosen, spots is not None

    def _side(
        self,
        symbol: PlacedSymbol,
        texts: Sequence[TextSize],
        where: Where,
        side: Side = "center",
    ) -> list[Spot]:
        """The texts in lines on one side. ``side`` is how they stand above and below."""
        room = self._rooms.get(symbol.uuid) or self._room(symbol)
        gap = to_units(self.clearance)
        tallest = max(line_height(text.size) for text in texts)
        # Whole grid steps, with some air between the lines.
        step = math.ceil(to_units(tallest * 1.1) / _GRID) * _GRID
        half = to_units(tallest / 2)
        x, y = symbol.at
        x += {"left": _ASIDE, "center": 0, "right": -_ASIDE}[side]
        if where == "above":
            start, step = math.floor((room.y_min - gap - half) / _GRID) * _GRID, -step
        elif where == "below":
            start = math.ceil((room.y_max + gap + half) / _GRID) * _GRID
        else:
            start = _snap(y)
            x = round(room.x_max) + gap if where == "right" else round(room.x_min) - gap
            side = "left" if where == "right" else "right"
        layout = Layout(False, side, "center")
        return [
            Spot(at, layout, layout.box(at, text.width, line_height(text.size)))
            for i, text in enumerate(texts)
            for at in ((x, start + i * step),)
        ]


def _snap(value: int) -> int:
    return round(value / _GRID) * _GRID


def _order(symbol: PlacedSymbol) -> tuple[Where, ...]:
    if len(symbol.pins) == 2:
        (ax, ay), (bx, by) = (p.at for p in symbol.pins)
        if abs(ay - by) > abs(ax - bx):
            return "right", "left", "above", "below"
    return "above", "below", "right", "left"


def placement(symbol: PlacedSymbol, spot: Spot) -> FieldPlacement:
    """What to write for a field that is to be read from left to right."""
    angle = stored_angle(symbol, 0)
    justify = stored_justify(symbol, angle, spot.layout.side)
    return FieldPlacement(mm(spot.at[0]), mm(spot.at[1]), angle, justify=justify)


def field_boxes(drawing: Drawing, moving: Collection[int]) -> Iterator[Box]:
    """The visible fields that stay. ``moving`` holds the ids of the field nodes that do not."""
    for text in drawing.fields:
        if id(text.node) not in moving:
            yield text.box
