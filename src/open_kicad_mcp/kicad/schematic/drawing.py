# SPDX-License-Identifier: Apache-2.0
"""Texts and rectangles that are drawn on a sheet, and deleting items."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..formats import FormatInfo
from ..sexpr import Node, build, sym
from .checks import floating_labels
from .connectivity import Label, NoConnect, Pin, distance
from .fields import parse_justify
from .symbols import Point, is_set, to_units
from .wiring import Settled

if TYPE_CHECKING:
    from .edit import SheetEdit

#: Red, green and blue from 0 to 255 and opacity from 0 to 1.
Colour = tuple[int, int, int, float]
_DEFAULT_COLOUR: Colour = (0, 0, 0, 0)

#: Items that can be deleted by UUID. Sheets have tools of their own.
DELETABLE = frozenset(
    {"symbol", "wire", "bus", "bus_entry", "junction", "no_connect", "text", "text_box"}
    | {"label", "global_label", "hierarchical_label", "directive_label", "netclass_flag"}
    | {"rectangle", "polyline", "arc", "circle", "bezier", "image", "table", "rule_area"}
)


# Colours ----------------------------------------------------------------------------------------


def colour_node(colour: Sequence[float]) -> Node:
    red, green, blue = (round(c) for c in colour[:3])
    return build("color", red, green, blue, colour[3] if len(colour) > 3 else 1)


def colour_of(holder: Node | None) -> Colour | None:
    """None when the item has KiCad's default colour, which files store as all zeros."""
    node = holder.find("color") if holder is not None else None
    if node is None:
        return None
    red, green, blue = (round(node.get_float(i, 0) or 0) for i in range(3))
    colour = (red, green, blue, node.get_float(3, 0) or 0)
    return None if colour == _DEFAULT_COLOUR else colour


# Texts ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TextStyle:
    size: float = 1.27
    thickness: float | None = None
    bold: bool = False
    italic: bool = False
    colour: Sequence[float] | None = None
    justify: str = "left bottom"
    face: str | None = None
    href: str | None = None


def text_node(text: str, x: float, y: float, rotation: int, style: TextStyle) -> Node:
    justify = parse_justify(style.justify)
    font = build(
        "font",
        build("face", style.face) if style.face else None,
        build("size", style.size, style.size),
        build("thickness", style.thickness) if style.thickness else None,
        build("bold", True) if style.bold else None,
        build("italic", True) if style.italic else None,
        colour_node(style.colour) if style.colour else None,
    )
    effects = build(
        "effects",
        font,
        build("justify", *(sym(w) for w in justify)) if justify else None,
        build("href", style.href) if style.href else None,
    )
    return build(
        "text", text, build("exclude_from_sim", False), build("at", x, y, rotation), effects
    )


def style_of_text(node: Node) -> TextStyle:
    """KiCad centres a text whose file entry does not say how to justify it."""
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    justify = effects.find("justify") if effects is not None else None
    words = [a.value for a in justify.atoms() if a.value != "mirror"] if justify else []
    size = font.find("size") if font is not None else None
    thickness = font.find("thickness") if font is not None else None
    return TextStyle(
        size=(size.get_float(0) if size is not None else None) or 1.27,
        thickness=thickness.get_float(0) if thickness is not None else None,
        bold=font is not None and is_set(font, "bold"),
        italic=font is not None and is_set(font, "italic"),
        colour=colour_of(font),
        justify=" ".join(words) or "center",
        face=font.value_of("face") if font is not None else None,
        href=effects.value_of("href") if effects is not None else None,
    )


# Rectangles -------------------------------------------------------------------------------------


def rectangle_node(start: tuple[float, float], end: tuple[float, float]) -> Node:
    return build(
        "rectangle",
        build("start", *start),
        build("end", *end),
        build("stroke", build("width", 0), build("type", sym("default"))),
        build("fill", build("type", sym("none"))),
    )


def set_radius(node: Node, radius: float, info: FormatInfo) -> None:
    info.require("rectangle_radius")
    if (old := node.find("radius")) is not None:
        old.set(0, radius)
    else:
        anchor = node.find("end")
        assert anchor is not None
        node.insert_after(anchor, build("radius", radius))


# Deleting ---------------------------------------------------------------------------------------


@dataclass
class Removed:
    no_connects: list[str] = field(default_factory=list[str])
    #: Labels that were left on nothing.
    labels: list[Label] = field(default_factory=list[Label])


def remove_items(
    edit: SheetEdit, nodes: Iterable[Node], *, labels_too: bool = False
) -> tuple[Removed, Settled]:
    """Delete items, the no-connect flags on pins that go, and junctions nobody needs then."""
    gone = {id(n) for n in nodes}
    graph = edit.graph()
    pins = [p for p in graph.pins if id(p.symbol.node) in gone]
    points = {p.at for p in pins}
    removed = Removed()
    for point in points:
        here = graph.at(point)
        if any(isinstance(i, Pin) and id(i.symbol.node) not in gone for i in here):
            continue
        for item in here:
            if isinstance(item, NoConnect) and id(item.node) not in gone:
                gone.add(id(item.node))
                removed.no_connects.append(item.uuid)
    for node in list(edit.root.nodes()):
        if id(node) in gone:
            edit.remove(node)
    if labels_too:
        for label in floating_labels(edit.graph()):
            if any(_near(label.at, p) for p in points):
                removed.labels.append(label)
                edit.remove(label.node)
    return removed, edit.settle()


def _near(a: Point, b: Point) -> bool:
    return distance(a, b) <= to_units(0.01)
