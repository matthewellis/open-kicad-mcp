# SPDX-License-Identifier: Apache-2.0
"""Turns labels, and hides pin names that say nothing (A-SCH-64, A-SCH-65)."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass

from ..board.geometry import Box
from ..sexpr import Node, build
from .connectivity import Label, SheetGraph
from .fields import effects_of, justify_of, set_justify
from .geometry import meet
from .symbols import read_definitions, to_units
from .texts import Layout, flagged_width, label_direction, line_height, size_of, split_justify

#: KiCad's own distance between a pin and its name.
_NAME_OFFSET = 1.016
#: Directions in the order in which equally good ones are preferred.
_DIRECTIONS = (0, 180, 90, 270)


# Labels -----------------------------------------------------------------------------------------


def turnable(graph: SheetGraph) -> list[Label]:
    return [label for label in graph.labels if label.type != "directive"]


def justify_for(label: Label, direction: int) -> str:
    """The justification that makes the text of a label run in a direction."""
    _, level = split_justify(justify_of(label.node))
    side = "right" if direction in (180, 270) else "left"
    return side if level == "center" else f"{side} {level}"


def points_to(label: Label, direction: int) -> bool:
    """Whether the label is stored in the way KiCad stores one of this direction."""
    return label.rotation == direction and justify_of(label.node) == justify_for(label, direction)


def turn(label: Label, direction: int) -> None:
    justify = justify_for(label, direction)
    at = label.node.find("at")
    assert at is not None  # or it would have no place
    at.set(2, direction)
    if justify_of(label.node) != justify:
        set_justify(effects_of(label.node), justify)


def away_from_pins(graph: SheetGraph) -> dict[Label, int | None]:
    """The direction in which each label runs away from the pin it is on; None without a pin."""
    found: dict[Label, int | None] = {}
    for label in turnable(graph):
        pins = [p for p in graph.pins if p.at == label.at and not p.pin.hidden]
        pins = [p for p in pins if p.is_component] or pins
        ways = [p.pin.outward for p in pins]
        # Where parts meet, any of their directions will do.
        current = label_direction(label)
        found[label] = current if current in ways else ways[0] if ways else None
    return found


# Declutter


@dataclass(frozen=True)
class Turn:
    label: Label
    direction: int


@dataclass(frozen=True)
class Declutter:
    turns: list[Turn]
    before: int
    after: int


def declutter(labels: Sequence[Label], obstacles: Sequence[Box], margin: float) -> Declutter:
    """Choose directions for labels whose texts run into something. ``margin`` is in mm."""
    gap = to_units(margin)
    ways = [label_direction(label) for label in labels]
    boxes = [_text_room(label, way) for label, way in zip(labels, ways, strict=True)]

    def hits(index: int, box: Box) -> int:
        others = (b for i, b in enumerate(boxes) if i != index)
        return sum(meet(box, b, gap) for b in others) + sum(meet(box, b, gap) for b in obstacles)

    def score() -> int:
        pairs = sum(meet(a, b, gap) for i, a in enumerate(boxes) for b in boxes[i + 1 :])
        return pairs + sum(meet(a, b, gap) for a in boxes for b in obstacles)

    before, start = score(), list(ways)
    counts = [hits(i, box) for i, box in enumerate(boxes)]
    for index in sorted(range(len(labels)), key=lambda i: -counts[i]):
        if not hits(index, boxes[index]):
            continue
        order = (ways[index], *(d for d in _DIRECTIONS if d != ways[index]))
        rooms = {d: _text_room(labels[index], d) for d in order}
        ways[index] = min(order, key=lambda d: hits(index, rooms[d]))
        boxes[index] = rooms[ways[index]]
    changed = [
        Turn(label, way) for label, way, old in zip(labels, ways, start, strict=True) if way != old
    ]
    return Declutter(changed, before, score())


def _text_room(label: Label, direction: int) -> Box:
    """The room that a label takes in a direction, centred on its wire."""
    side = "right" if direction in (180, 270) else "left"
    layout = Layout(direction in (90, 270), side, "center")
    return layout.box(label.at, flagged_width(label) + 1, line_height(size_of(label.node)))


# Pin names --------------------------------------------------------------------------------------


def wordless_symbols(sheet: Node, names: Collection[str] | None = None) -> Iterator[Node]:
    """Definitions on the sheet that show pin names which are empty or repeat the number."""
    library, definitions = sheet.find("lib_symbols"), read_definitions(sheet)
    for node in library.find_all("symbol") if library is not None else ():
        name = node.get(0) or ""
        pins = definitions[name].pins
        wanted = names is None or name in names
        if wanted and pins and all(p.name in ("", p.number) for p in pins) and not _says(node):
            yield node


def _says(definition: Node) -> bool:
    """Whether the symbol hides its pin names already, or asks to show them."""
    told = definition.find("pin_names")
    return told is not None and (
        told.find("hide") is not None or any(a.value == "hide" for a in told.atoms())
    )


def hide_pin_names(definition: Node) -> None:
    """Hide the names in the sheet's copy of a symbol."""
    told = definition.find("pin_names")
    if told is None:
        told = build("pin_names", build("offset", _NAME_OFFSET))
        before = definition.find("pin_numbers") or definition.find("power")
        first = next(definition.nodes(), None)
        if before is not None:
            definition.insert_after(before, told)
        elif first is not None:
            definition.insert_before(first, told)
        else:
            definition.append(told)
    told.append(build("hide", True))
