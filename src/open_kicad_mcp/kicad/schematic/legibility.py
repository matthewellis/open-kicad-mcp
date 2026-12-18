# SPDX-License-Identifier: Apache-2.0
"""What makes a sheet hard to read (A-SCH-60)."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal, TypeAlias, get_args

from ..board.geometry import Box
from ..sexpr import Node
from .connectivity import Label, SheetGraph, Wire, segments
from .geometry import (
    Body,
    Page,
    Segment,
    cross,
    crosses,
    inside,
    meet,
    page_of,
    pairs,
    read_bodies,
    shared,
)
from .symbols import PlacedSymbol, to_units
from .texts import FieldText, label_box, read_field, text_box

ProblemKind: TypeAlias = Literal[
    "text_over_text",
    "text_over_body",
    "field_over_own_body",
    "body_over_body",
    "text_over_wire",
    "on_title_block",
    "outside_frame",
    "upside_down",
]
KINDS: tuple[ProblemKind, ...] = get_args(ProblemKind)

#: Texts this close read as one.
_PAD = to_units(0.15)
#: Texts may touch lines by this much.
_SHRINK = to_units(0.3)


@dataclass(frozen=True, eq=False)
class FreeText:
    uuid: str
    text: str
    box: Box


@dataclass(frozen=True, eq=False)
class LabelText:
    label: Label
    box: Box


Text: TypeAlias = FieldText | LabelText | FreeText
Item: TypeAlias = Text | Body | Wire


@dataclass(frozen=True)
class Problem:
    kind: ProblemKind
    items: tuple[Item, ...]
    box: Box


class Drawing:
    """Everything on a sheet that takes room."""

    def __init__(
        self, sheet: Node, graph: SheetGraph, reference: Callable[[PlacedSymbol], str]
    ) -> None:
        self.page: Page = page_of(sheet)
        self.wires = [*graph.wires, *graph.buses]
        self.bodies = [b for b in read_bodies(sheet, graph.symbols) if b.box is not None]
        self.fields = [
            field
            for symbol in graph.symbols
            for node in symbol.node.find_all("property")
            if (field := read_field(sheet, symbol, node, reference(symbol))) is not None
        ]
        self.labels = [
            LabelText(label, label_box(label))
            for label in graph.labels
            if label.type != "directive"
        ]
        self.texts = [
            FreeText(node.value_of("uuid") or "", node.get(0) or "", text_box(node))
            for node in sheet.find_all("text")
        ]

    @property
    def all_texts(self) -> list[Text]:
        return [*self.fields, *self.labels, *self.texts]


def find_problems(drawing: Drawing, kinds: Iterable[ProblemKind] = KINDS) -> list[Problem]:
    """Problems ordered by kind, then by place in the file."""
    wanted = set(kinds)
    return [p for kind in KINDS if kind in wanted for p in _FINDERS[kind](drawing)]


def _text_over_text(drawing: Drawing) -> Iterator[Problem]:
    for a, b in pairs(drawing.all_texts, _box, _PAD):
        yield Problem("text_over_text", (a, b), shared(a.box, b.box))


def _text_over_body(drawing: Drawing) -> Iterator[Problem]:
    for text, body in _text_and_bodies(drawing):
        if isinstance(text, FieldText) and text.symbol is body.symbol:
            continue
        lines, middle = (*body.lines, *body.pin_lines), text.box.center
        if _struck(text, lines) or (body.core is not None and inside(_whole(middle), body.core)):
            yield Problem("text_over_body", (text, body), text.box)


def _field_over_own_body(drawing: Drawing) -> Iterator[Problem]:
    for text, body in _text_and_bodies(drawing):
        own = isinstance(text, FieldText) and text.symbol is body.symbol
        if own and _struck(text, (*body.lines, *body.pin_lines)):
            yield Problem("field_over_own_body", (text, body), text.box)


def _body_over_body(drawing: Drawing) -> Iterator[Problem]:
    for a, b in pairs(drawing.bodies, _box, 1):  # so that a flat symbol meets its twin
        mine, theirs = _box(a), _box(b)
        if (
            _within(mine, theirs)
            or _within(theirs, mine)
            or any(cross(p, q) for p in a.lines for q in (*b.lines, *b.pin_lines))
            or any(cross(p, q) for p in a.pin_lines for q in b.lines)
        ):
            yield Problem("body_over_body", (a, b), shared(mine, theirs))


def _text_over_wire(drawing: Drawing) -> Iterator[Problem]:
    wires = [
        (wire, line)
        for wire in drawing.wires
        for line in segments(wire)
        if line[0][0] == line[1][0] or line[0][1] == line[1][1]
    ]
    for text in drawing.all_texts:
        box, seen = text.box.grown(-_SHRINK), set[int]()
        for wire, line in wires:
            if id(wire) not in seen and crosses(line, box):
                seen.add(id(wire))
                yield Problem("text_over_wire", (text, wire), text.box)


def _on_title_block(drawing: Drawing) -> Iterator[Problem]:
    for item in (*drawing.all_texts, *drawing.bodies, *drawing.wires):
        if isinstance(item, Wire):
            hit = any(crosses(s, drawing.page.title_block) for s in segments(item))
        else:
            hit = meet(_box(item), drawing.page.title_block)
        if hit:
            yield Problem("on_title_block", (item,), _box(item))


def _outside_frame(drawing: Drawing) -> Iterator[Problem]:
    frame = drawing.page.frame
    for item in (*drawing.all_texts, *drawing.bodies, *drawing.wires):
        if not _within(_box(item), frame):
            yield Problem("outside_frame", (item,), _box(item))


def _upside_down(drawing: Drawing) -> Iterator[Problem]:
    for field in drawing.fields:
        if field.angle == 180:
            yield Problem("upside_down", (field,), field.box)


_FINDERS: dict[ProblemKind, Callable[[Drawing], Iterator[Problem]]] = {
    "text_over_text": _text_over_text,
    "text_over_body": _text_over_body,
    "field_over_own_body": _field_over_own_body,
    "body_over_body": _body_over_body,
    "text_over_wire": _text_over_wire,
    "on_title_block": _on_title_block,
    "outside_frame": _outside_frame,
    "upside_down": _upside_down,
}


def _box(item: Item) -> Box:
    box = Box.around(item.points) if isinstance(item, Wire) else item.box
    assert box is not None  # bodies without one are left out
    return box


def _text_and_bodies(drawing: Drawing) -> Iterator[tuple[Text, Body]]:
    for a, b in pairs([*drawing.all_texts, *drawing.bodies], _box, 1):
        if isinstance(b, Body) and not isinstance(a, Body):
            yield a, b


def _struck(text: Text, lines: Iterable[Segment]) -> bool:
    core = text.box.grown(-_SHRINK)
    return any(crosses(line, core) for line in lines)


def _whole(point: tuple[float, float]) -> tuple[int, int]:
    return round(point[0]), round(point[1])


def _within(inner: Box, outer: Box) -> bool:
    return all(inside(_whole(corner), outer) for corner in inner.corners())
