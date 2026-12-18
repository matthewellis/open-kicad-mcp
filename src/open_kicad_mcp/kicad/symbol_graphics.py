# SPDX-License-Identifier: Apache-2.0
"""The drawing of a library symbol: new shapes, and ids for the shapes that are there.

KiCad stores no ids for the graphics of a symbol, and cannot load a library that has them. An id
here is computed from the shape's place and content, so it lasts until the shape changes.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorKind, OkmError
from .sexpr import Atom, Node, build, sym
from .symbol_edit import GRAPHICS, SymbolBody, invalid

_IDS = uuid.UUID("5a3c5d0e-5d0c-4f6b-9d5b-6f6b6d2f7a11")


def shape_ids(body: SymbolBody) -> dict[str, tuple[int, int, Node, Node]]:
    """Every shape by id: its unit, body style, the list that holds it and the shape."""
    seen: Counter[str] = Counter()
    found: dict[str, tuple[int, int, Node, Node]] = {}
    for unit, style, holder in body.holders():
        for node in holder.nodes():
            if node.head in GRAPHICS:
                key = f"{unit}/{style}/{_content(node)}"
                seen[key] += 1  # equal shapes are told apart by their order
                found[str(uuid.uuid5(_IDS, f"{key}/{seen[key]}"))] = (unit, style, holder, node)
    return found


def _content(node: Node) -> str:
    parts = [c.raw if isinstance(c, Atom) else _content(c) for c in node.children]
    return f"({' '.join(parts)})"


# Shapes

Mm = Annotated[float, Field(ge=-2000, le=2000)]
Length = Annotated[float, Field(gt=0, le=2000)]
Colour = Annotated[
    str, Field(pattern=r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$", description="#RRGGBB or #RRGGBBAA.")
]


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class XY(_Item):
    x: Mm
    y: Mm


class Stroke(_Item):
    width: Annotated[float, Field(ge=0, le=100, description="0 is the schematic's default.")] = (
        0.254
    )
    style: Literal["default", "solid", "dash", "dot", "dash_dot", "dash_dot_dot"] = "default"
    color: Colour | None = None


class _Drawn(_Item):
    stroke: Stroke = Stroke()


class _Filled(_Drawn):
    fill: Annotated[
        Literal["none", "outline", "background", "color"],
        Field(description="outline: the line colour. color: fill_color."),
    ] = "none"
    fill_color: Colour | None = None


class Polyline(_Filled):
    kind: Literal["polyline"]
    points: Annotated[
        list[XY], Field(min_length=2, description="Repeat the first point to close the outline.")
    ]


class Rectangle(_Filled):
    kind: Literal["rectangle"]
    start: XY
    end: XY
    radius: Annotated[Length | None, Field(description="Rounded corners. KiCad 10.")] = None


class Circle(_Filled):
    kind: Literal["circle"]
    center: XY
    radius: Length


class Arc(_Filled):
    """Through three points."""

    kind: Literal["arc"]
    start: XY
    mid: XY
    end: XY


class Bezier(_Filled):
    kind: Literal["bezier"]
    points: Annotated[list[XY], Field(min_length=4, max_length=4)]


Justify = Annotated[
    list[Literal["left", "right", "top", "bottom"]],
    Field(max_length=2, description="Empty for centred text."),
]


class Text(_Item):
    kind: Literal["text"]
    text: Annotated[str, Field(min_length=1)]
    x: Mm
    y: Mm
    angle: Annotated[float, Field(ge=0, lt=360)] = 0
    size: Length = 1.27
    bold: bool = False
    italic: bool = False
    justify: Justify = []


class TextBox(_Filled):
    kind: Literal["textbox"]
    start: XY
    end: XY
    text: str
    size: Length = 1.27
    margins: Annotated[float, Field(ge=0, le=100)] = 0.9525
    border: bool = True
    justify: Justify = ["left", "top"]


Shape: TypeAlias = Annotated[
    Polyline | Rectangle | Circle | Arc | Bezier | Text | TextBox, Field(discriminator="kind")
]


def _color(text: str) -> Node:
    red, green, blue = (int(text[i : i + 2], 16) for i in (1, 3, 5))
    alpha = int(text[7:9], 16) / 255 if len(text) == 9 else 1
    return build("color", red, green, blue, round(alpha, 4))


def _stroke(stroke: Stroke, *, visible: bool = True) -> Node:
    return build(
        "stroke",
        build("width", stroke.width if visible else -1),
        build("type", sym(stroke.style)),
        _color(stroke.color) if stroke.color else None,
    )


def _fill(shape: _Filled, where: str) -> Node:
    if (shape.fill == "color") != (shape.fill_color is not None):
        raise invalid("Give fill_color with the fill color, and only then.", where, "fill_color")
    colour = _color(shape.fill_color) if shape.fill_color else None
    return build("fill", build("type", sym(shape.fill)), colour)


def _effects(shape: Text | TextBox) -> Node:
    styled = shape if isinstance(shape, Text) else None
    if {*shape.justify} >= {"left", "right"} or {*shape.justify} >= {"top", "bottom"}:
        raise invalid("The text cannot be on two opposite sides.", "shapes", "justify")
    return build(
        "effects",
        build(
            "font",
            build("size", shape.size, shape.size),
            build("bold", True) if styled and styled.bold else None,
            build("italic", True) if styled and styled.italic else None,
        ),
        build("justify", *map(sym, shape.justify)) if shape.justify else None,
    )


def shape_node(
    shape: Shape, body: SymbolBody, where: str, warn: Callable[[str, str], None], *, private: bool
) -> Node:
    def at(head: str, p: XY) -> Node:
        return build(head, p.x, p.y)

    mark = sym("private") if private else None
    match shape:
        case Text():
            # Angles of symbol text are in tenths of a degree, unlike those of fields.
            spot = build("at", shape.x, shape.y, round(shape.angle * 10, 4))
            items = (*((mark,) if mark else ()), shape.text, spot, _effects(shape))
            return build("text", *items)
        case TextBox(start=a, end=b):
            left, top = min(a.x, b.x), max(a.y, b.y)
            width, height = abs(a.x - b.x), abs(a.y - b.y)
            if not width or not height:
                raise invalid("The text box has no area.", where, "empty_shape")
            items = (
                *((mark,) if mark else ()),
                shape.text,
                build("at", left, top, 0),
                build("size", width, -height),
                build("margins", *[shape.margins] * 4),
                _stroke(shape.stroke, visible=shape.border),
                _fill(shape, where),
                _effects(shape),
            )
            return build("text_box", *items)
        case Polyline(points=points) | Bezier(points=points):
            geometry = [build("pts", *(at("xy", p) for p in points))]
        case Rectangle(start=a, end=b):
            geometry = [at("start", a), at("end", b)]
            if shape.radius is not None and body.info.supports("rectangle_radius"):
                geometry.append(build("radius", shape.radius))
            elif shape.radius is not None:
                warn(
                    "rounded_rectangle_dropped_kicad9",
                    f"{where}: a KiCad 9 file has no rounded corners, so they are square.",
                )
        case Circle(center=c):
            geometry = [at("center", c), build("radius", shape.radius)]
        case Arc(start=a, mid=m, end=b):
            if abs((m.x - a.x) * (b.y - a.y) - (m.y - a.y) * (b.x - a.x)) < 1e-9:
                raise invalid("The three points of the arc are in line.", where, "bad_arc")
            geometry = [at("start", a), at("mid", m), at("end", b)]
    return build(shape.kind, mark, *geometry, _stroke(shape.stroke), _fill(shape, where))


# Editing


def add_shapes(body: SymbolBody, unit: int, style: int, nodes: Sequence[Node]) -> None:
    holder = body.place(unit, style)
    pin = holder.find("pin")
    for node in nodes:
        holder.append(node) if pin is None else holder.insert_before(pin, node)


def remove_shapes(body: SymbolBody, unit: int, style: int, ids: Collection[str] | None) -> int:
    """Remove the named shapes, or all of a unit and body style. Returns how many."""
    known = shape_ids(body)
    for i, wanted in enumerate(ids or ()):
        if wanted not in known:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{body.name} has no graphic with the id {wanted}.",
                what="graphic",
                name=wanted,
                field=f"uuids[{i}]",
                hint="An id changes when its graphic changes. Use those of the last result.",
            )
    doomed = [
        (holder, node)
        for key, (u, s, holder, node) in known.items()
        if (key in ids if ids is not None else u == unit and body.same_style(s, style))
    ]
    for holder, node in doomed:
        holder.remove(node)
    return len(doomed)
