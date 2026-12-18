# SPDX-License-Identifier: Apache-2.0
"""Free texts and rectangles on a sheet."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.drawing import (
    TextStyle,
    colour_node,
    colour_of,
    rectangle_node,
    set_radius,
    style_of_text,
    text_node,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic, read_schematic
from open_kicad_mcp.kicad.schematic.symbols import is_set, mm, node_point
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..arguments import Millimetres
from ..common import XY, Rotation, SheetEditInput, SheetInput, SheetOutput

ColourInput = Annotated[
    list[float],
    Field(
        min_length=3,
        max_length=4,
        description="Red, green and blue from 0 to 255, then opacity from 0 to 1.",
    ),
]
Size = Annotated[float, Field(gt=0, le=1000)]
ColourOutput = list[float]


def _check_colour(colour: list[float] | None, name: str) -> None:
    if colour is None:
        return
    channels, opacity = colour[:3], colour[3:]
    if any(c not in range(256) for c in channels) or any(not 0 <= o <= 1 for o in opacity):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A colour is three whole numbers from 0 to 255, then optionally an opacity from 0 "
            "to 1.",
            field=name,
            reason="bad_colour",
        )


def _colour(holder: Node | None) -> ColourOutput | None:
    found = colour_of(holder)
    return None if found is None else list(found)


# Texts ------------------------------------------------------------------------------------------


class AddTextInput(SheetEditInput):
    text: Annotated[str, Field(min_length=1)]
    x: Annotated[Millimetres, Field(description="In mm; not snapped to the grid.")]
    y: Millimetres
    rotation: Rotation = 0
    size: Annotated[Size, Field(description="Height of the letters in mm.")] = 1.27
    thickness: Annotated[Size | None, Field(description="Line width in mm.")] = None
    bold: bool = False
    italic: bool = False
    color: ColourInput | None = None
    justify: Annotated[
        str,
        Field(description="left or right and top or bottom, such as 'right top'; or center."),
    ] = "left bottom"
    font: Annotated[
        str | None, Field(min_length=1, description="TrueType family instead of KiCad's font.")
    ] = None
    href: Annotated[
        str | None, Field(min_length=1, description="Link: a URL, or #2 for page 2.")
    ] = None


class AddTextOutput(SheetOutput):
    uuid: str
    text: str
    x: float
    y: float
    rotation: int
    size: float
    thickness: float | None
    justify: str
    bold: bool
    italic: bool
    color: ColourOutput | None
    font: str | None
    href: str | None


async def add_schematic_text(args: AddTextInput, ctx: ToolContext) -> AddTextOutput:
    _check_colour(args.color, "color")
    style = TextStyle(
        size=args.size,
        thickness=args.thickness,
        bold=args.bold,
        italic=args.italic,
        colour=args.color,
        justify=args.justify,
        face=args.font,
        href=args.href,
    )

    def plan(edit: SheetEdit) -> str:
        node = edit.add(text_node(args.text, args.x, args.y, args.rotation, style))
        return node.value_of("uuid") or ""

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    node = next(n for n in result.root.find_all("text") if n.value_of("uuid") == result.value)
    now = style_of_text(node)
    x, y = node_point(node.find("at"))
    return AddTextOutput(
        **result.fields(),
        uuid=result.value,
        text=node.get(0) or "",
        x=mm(x),
        y=mm(y),
        rotation=_angle(node),
        size=now.size,
        thickness=now.thickness,
        justify=now.justify,
        bold=now.bold,
        italic=now.italic,
        color=None if now.colour is None else list(now.colour),
        font=now.face,
        href=now.href,
    )


def _angle(node: Node) -> int:
    at = node.find("at")
    return round(at.get_float(2, 0) or 0) % 360 if at is not None else 0


class ListTextsInput(SheetInput):
    contains: Annotated[
        str | None, Field(description="Only texts with this in them, in any case.")
    ] = None
    include_text_boxes: bool = False


class TextBox(Record):
    x: float
    y: float
    width: float
    height: float


class TextItem(Record):
    uuid: str
    kind: Literal["text", "text_box"]
    text: str
    x: float
    y: float
    rotation: int
    size: float
    bold: bool
    italic: bool
    justify: str
    color: ColourOutput | None
    box: TextBox | None = None


class ListTextsOutput(ToolOutput):
    count: int
    texts: list[TextItem]
    revision: str


async def list_schematic_texts(args: ListTextsInput, ctx: ToolContext) -> ListTextsOutput:
    sheet = await read_schematic(ctx, args.schematic)
    wanted = (args.contains or "").casefold()
    texts = [
        _text_item(node, "text" if node.head == "text" else "text_box")
        for node in sheet.root.nodes()
        if node.head == "text" or (args.include_text_boxes and node.head == "text_box")
        if wanted in (node.get(0) or "").casefold()
    ]
    return ListTextsOutput(count=len(texts), texts=texts, revision=sheet.revision)


def _text_item(node: Node, kind: Literal["text", "text_box"]) -> TextItem:
    style = style_of_text(node)
    x, y = node_point(node.find("at"))
    box = None
    if (size := node.find("size")) is not None:
        width, height = node_point(size)
        box = TextBox(x=mm(x), y=mm(y), width=mm(width), height=mm(height))
    return TextItem(
        uuid=node.value_of("uuid") or "",
        kind=kind,
        text=node.get(0) or "",
        x=mm(x),
        y=mm(y),
        rotation=_angle(node),
        size=style.size,
        bold=style.bold,
        italic=style.italic,
        justify=style.justify,
        color=None if style.colour is None else list(style.colour),
        box=box,
    )


# Rectangles -------------------------------------------------------------------------------------

LineType = Literal["default", "solid", "dash", "dot", "dash_dot", "dash_dot_dot"]
FillType = Literal["none", "outline", "background", "color"]


class Stroke(Record):
    width: float
    type: str
    color: ColourOutput | None = None


class Fill(Record):
    type: str
    color: ColourOutput | None = None


class Rectangle(Record):
    uuid: str
    start: XY
    end: XY
    stroke: Stroke
    fill: Fill
    radius: float | None = None
    locked: bool | None = None


def _rectangle(node: Node) -> Rectangle:
    stroke, fill = node.find("stroke"), node.find("fill")
    width = stroke.find("width") if stroke is not None else None
    radius = node.find("radius")
    return Rectangle(
        uuid=node.value_of("uuid") or "",
        start=XY.of(node_point(node.find("start"))),
        end=XY.of(node_point(node.find("end"))),
        stroke=Stroke(
            width=(width.get_float(0) if width is not None else None) or 0,
            type=(stroke.value_of("type") if stroke is not None else None) or "default",
            color=_colour(stroke),
        ),
        fill=Fill(
            type=(fill.value_of("type") if fill is not None else None) or "none",
            color=_colour(fill),
        ),
        radius=radius.get_float(0) if radius is not None else None,
        locked=True if is_set(node, "locked") else None,
    )


class ListRectanglesOutput(ToolOutput):
    count: int
    rectangles: list[Rectangle]
    revision: str


async def list_schematic_rectangles(args: SheetInput, ctx: ToolContext) -> ListRectanglesOutput:
    sheet = await read_schematic(ctx, args.schematic)
    found = [_rectangle(n) for n in sheet.root.find_all("rectangle")]
    return ListRectanglesOutput(count=len(found), rectangles=found, revision=sheet.revision)


class PointInput(ToolInput):
    x: Millimetres
    y: Millimetres


class StrokeInput(ToolInput):
    width: Annotated[
        float | None, Field(ge=0, le=100, description="In mm; 0 is KiCad's default width.")
    ] = None
    type: LineType | None = None
    color: ColourInput | None = None


class FillInput(ToolInput):
    type: Annotated[FillType | None, Field(description="color needs a color as well.")] = None
    color: ColourInput | None = None


class SetRectangleInput(SheetEditInput):
    uuid: Annotated[
        str | None, Field(description="The rectangle to change. Omit it to draw a new one.")
    ] = None
    start: PointInput | None = None
    end: PointInput | None = None
    stroke: StrokeInput | None = None
    fill: FillInput | None = None
    radius: Annotated[
        float | None, Field(ge=0, le=1000, description="Corner radius in mm. KiCad 10 files only.")
    ] = None
    delete: Annotated[bool, Field(description="Delete the rectangle named by uuid.")] = False


class SetRectangleOutput(SheetOutput):
    uuid: str
    action: Literal["created", "updated", "deleted"]
    rectangle: Rectangle | None = None
    changed_fields: list[str]


async def set_schematic_rectangle(args: SetRectangleInput, ctx: ToolContext) -> SetRectangleOutput:
    _check_rectangle(args)

    def plan(edit: SheetEdit) -> tuple[str, list[str]]:
        if args.uuid is None:
            assert args.start is not None
            assert args.end is not None
            node = rectangle_node((args.start.x, args.start.y), (args.end.x, args.end.y))
            _apply(edit, node, args)
            return edit.add(node).value_of("uuid") or "", []
        node = _find_rectangle(edit.root, args.uuid)
        if args.delete:
            edit.remove(node)
            return args.uuid, []
        before = _rectangle(node)
        _apply(edit, node, args)
        now = _rectangle(node)
        names = ("start", "end", "stroke", "fill", "radius")
        return args.uuid, [n for n in names if getattr(before, n) != getattr(now, n)]

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuid, names = result.value
    return SetRectangleOutput(
        **result.fields(),
        uuid=uuid,
        action="deleted" if args.delete else "updated" if args.uuid else "created",
        rectangle=None if args.delete else _rectangle(_find_rectangle(result.root, uuid)),
        changed_fields=names,
    )


def _check_rectangle(args: SetRectangleInput) -> None:
    given = args.model_dump(exclude_none=True, include={"start", "end", "stroke", "fill", "radius"})
    if args.delete and (args.uuid is None or given):
        raise _invalid("delete", "delete goes with uuid and nothing else.", "conflicting_arguments")
    if args.uuid is None and (args.start is None or args.end is None):
        raise _invalid("start", "A new rectangle needs start and end.", "missing_argument")
    if args.uuid is not None and not args.delete and all(v == {} for v in given.values()):
        raise _invalid("uuid", "Nothing was asked to change.", "no_change")
    for name, part in (("stroke.color", args.stroke), ("fill.color", args.fill)):
        if part is not None:
            _check_colour(part.color, name)


def _invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def _find_rectangle(sheet: Node, uuid: str) -> Node:
    known = {n.value_of("uuid") or "": n for n in sheet.find_all("rectangle")}
    if uuid not in known:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The sheet has no rectangle {uuid}.",
            what="rectangle",
            name=uuid,
            available=list(known),
        )
    return known[uuid]


def _apply(edit: SheetEdit, node: Node, args: SetRectangleInput) -> None:
    for head, point in (("start", args.start), ("end", args.end)):
        if point is not None:
            node.set_child(head, point.x, point.y)
    if args.stroke is not None:
        stroke = _part(node, "stroke")
        if args.stroke.width is not None:
            stroke.set_child("width", args.stroke.width)
        if args.stroke.type is not None:
            stroke.set_child("type", sym(args.stroke.type))
        _set_colour(stroke, args.stroke.color)
    if args.fill is not None:
        fill = _part(node, "fill")
        if args.fill.type is not None:
            fill.set_child("type", sym(args.fill.type))
        _set_colour(fill, args.fill.color)
        if fill.value_of("type") != "color":
            if args.fill.color is not None:
                raise _invalid("fill.color", "Only the fill type color has one.", "colour_unused")
            if (old := fill.find("color")) is not None:
                fill.remove(old)
        elif fill.find("color") is None:
            raise _invalid("fill.color", "The fill type color needs a color.", "missing_argument")
    if args.radius is not None:
        set_radius(node, args.radius, edit.info)


def _part(node: Node, head: str) -> Node:
    """The stroke or fill, added where KiCad writes it when the file has none."""
    found = node.find(head)
    if found is not None:
        return found
    anchor = node.find("stroke") or node.find("radius") or node.find("end")
    assert anchor is not None
    return node.insert_after(anchor, build(head))


def _set_colour(holder: Node, colour: list[float] | None) -> None:
    if colour is None:
        return
    if (old := holder.find("color")) is not None:
        holder.replace(old, colour_node(colour))
    else:
        holder.append(colour_node(colour))
