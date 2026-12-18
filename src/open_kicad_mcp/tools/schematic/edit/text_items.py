# SPDX-License-Identifier: Apache-2.0
"""Free texts and text boxes: create, change, delete (A-INV-SCH-01)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.schematic.drawing import TextStyle, style_of_text, text_node
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import effects_of, set_justify
from open_kicad_mcp.kicad.schematic.items import find_item
from open_kicad_mcp.kicad.schematic.styles import (
    NO_BORDER,
    put,
    set_fill,
    set_font,
    set_href,
    set_stroke,
)
from open_kicad_mcp.kicad.schematic.symbols import mm, node_point
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import Millimetres
from ..common import XY, Rotation, SheetEditInput, SheetOutput
from .styles import (
    ColourIn,
    ColourOut,
    LineIn,
    LineOut,
    PointIn,
    check_target,
    given,
    invalid,
    refuse_fields,
    require,
)

TextKind = Literal["text", "textbox"]
Side = Literal["left", "center", "right"]
_HEADS: dict[str, TextKind] = {"text": "text", "text_box": "textbox"}
_LINK = re.compile(r"(https?|file)://\S+|#\S+")
_BOX = ("exclude_from_sim", "at", "size", "margins", "stroke", "fill", "effects", "uuid")
#: KiCad's margin for a new box, as a part of the letter size.
_MARGIN = 0.75


class Margins(ToolInput):
    left: Annotated[float, Field(ge=0, le=1000)]
    top: Annotated[float, Field(ge=0, le=1000)]
    right: Annotated[float, Field(ge=0, le=1000)]
    bottom: Annotated[float, Field(ge=0, le=1000)]


class BoxFill(ToolInput):
    color: ColourIn


class SetTextInput(SheetEditInput):
    uuid: Annotated[
        str | None, Field(description="The text or text box to change. Omit it to create one.")
    ] = None
    kind: TextKind | None = None
    text: Annotated[
        str | None,
        Field(min_length=1, description="Markup such as ~{RST} and ${VARIABLES} are kept."),
    ] = None
    x: Annotated[Millimetres | None, Field(description="Of a text, in mm.")] = None
    y: Millimetres | None = None
    start: Annotated[PointIn | None, Field(description="Corner of a text box, in mm.")] = None
    end: PointIn | None = None
    rotation: Annotated[
        Rotation, Field(description="Turning a box by 90 turns its frame around the centre.")
    ] = 0
    size: Annotated[float, Field(gt=0, le=1000, description="Letter size in mm.")] = 1.27
    thickness: Annotated[
        float | None, Field(ge=0, le=1000, description="Line width in mm; 0 is automatic.")
    ] = None
    font: Annotated[
        str | None, Field(min_length=1, description="TrueType family; null is KiCad's own font.")
    ] = None
    bold: bool = False
    italic: bool = False
    color: Annotated[ColourIn | None, Field(description="null is the theme's colour.")] = None
    justify: Side = "left"
    href: Annotated[
        str | None, Field(description="http(s)://, file:// or #2 for page 2; null removes it.")
    ] = None
    border: Annotated[LineIn | None, Field(description="Of a text box; null is none.")] = None
    fill: Annotated[BoxFill | None, Field(description="Of a text box; null is none.")] = None
    margins: Annotated[Margins | None, Field(description="Of a text box, in mm.")] = None
    delete: bool = False


class MarginsOut(Record):
    left: float
    top: float
    right: float
    bottom: float


class FillOut(Record):
    color: ColourOut | None


class SetTextOutput(SheetOutput):
    uuid: str
    kind: TextKind
    text: str
    x: float | None = None
    y: float | None = None
    start: XY | None = None
    end: XY | None = None
    rotation: int
    size: float
    thickness: float | None
    font: str | None
    bold: bool
    italic: bool
    color: ColourOut | None
    justify: Side
    href: str | None
    border: LineOut | None = None
    fill: FillOut | None = None
    margins: MarginsOut | None = None
    deleted: bool


async def set_schematic_text_item(args: SetTextInput, ctx: ToolContext) -> SetTextOutput:
    check_target(args, args.uuid, args.delete)
    if args.href is not None and not _LINK.fullmatch(args.href):
        raise invalid(
            "href", "A link starts with http://, https:// or file://, or is # and a page.", "href"
        )
    if args.uuid is None:
        box = args.kind == "textbox"
        require(args, args.kind or "text", "text", *(("start", "end") if box else ("x", "y")))

    def plan(edit: SheetEdit) -> tuple[str, Node]:
        if args.uuid is None:
            node = _new(args)
            edit.add(node)
            _change(node, args)
            return node.value_of("uuid") or "", node
        node = find_item(edit.root, args.uuid, "text item")
        kind = _HEADS.get(node.head)
        if kind is None or args.kind not in (None, kind):
            raise invalid(
                "kind",
                f"That item is a {kind or node.head}, not a {args.kind or 'text'}.",
                "kind_mismatch",
            )
        if args.delete:
            edit.remove(node)
        else:
            _change(node, args)
        return args.uuid, node

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuid, node = result.value
    if not args.delete:
        node = find_item(result.root, uuid)
    return SetTextOutput(**result.fields(), **_describe(node), uuid=uuid, deleted=args.delete)


def _new(args: SetTextInput) -> Node:
    assert args.text is not None
    if args.kind != "textbox":
        assert args.x is not None
        assert args.y is not None
        return text_node(args.text, args.x, args.y, args.rotation, TextStyle(size=args.size))
    node = text_node(args.text, 0, 0, args.rotation, TextStyle(args.size, justify="left top"))
    box = build("text_box", args.text, *(n.copy() for n in node.nodes()), build("uuid", new_uuid()))
    margin = round(_MARGIN * args.size, 4)
    for part in (
        build("size", 0, 0),
        build("margins", margin, margin, margin, margin),
        build("stroke", build("width", 0), build("type", sym("solid"))),
        build("fill", build("type", sym("none"))),
    ):
        put(box, _BOX, part.head, part)
    return box


def _change(node: Node, args: SetTextInput) -> None:
    box = node.head == "text_box"
    unfit = {"x", "y"} if box else {"start", "end", "border", "fill", "margins"}
    refuse_fields(args, "text box" if box else "text", unfit)
    if args.text is not None:
        node.set(0, args.text)
    at = node.find("at")
    if at is None:
        at = build("at", 0, 0, 0)
        put(node, _BOX, "at", at)
    for index, value in enumerate((args.x, args.y)):
        if value is not None:
            at.set(index, value)
    changed = args.model_fields_set
    if box:
        _set_frame(node, at, args)
    if "rotation" in changed:
        at.set(2, args.rotation)
    effects = effects_of(node)
    font = given(args, "size", "thickness", "bold", "italic", "color")
    set_font(effects, ({"face": args.font} if "font" in changed else {}) | font)
    if "justify" in changed:
        words = [args.justify] if args.justify != "center" else []
        set_justify(effects, " ".join([*words, "top" if box else "bottom"]))
    if "href" in changed:
        set_href(effects, args.href)
    if "border" in changed:
        line = {"width": NO_BORDER} if args.border is None else _line(node, args.border)
        set_stroke(_holder(node, "stroke"), line)
    if "fill" in changed:
        colour = None if args.fill is None else args.fill.color.channels()
        set_fill(_holder(node, "fill"), "none" if colour is None else "color", colour)
    if args.margins is not None:
        m = args.margins
        put(node, _BOX, "margins", build("margins", m.left, m.top, m.right, m.bottom))


def _line(node: Node, border: LineIn) -> dict[str, Any]:
    """Asking for a style or colour also brings a hidden border back."""
    line = given(border, "width", "style", "color")
    return line if LineOut.of(node).width >= 0 else {"width": 0} | line


def _holder(node: Node, head: str) -> Node:
    found = node.find(head)
    if found is None:
        found = build(head)
        put(node, _BOX, head, found)
    return found


def _set_frame(node: Node, at: Node, args: SetTextInput) -> None:
    """Corners in any order. Without new ones, a quarter turn keeps the centre."""
    size = node.find("size")
    if size is None:
        size = build("size", 0, 0)
        put(node, _BOX, "size", size)
    (left, top), (width, height) = node_point(at), node_point(size)
    x1, y1, x2, y2 = mm(left), mm(top), mm(left + width), mm(top + height)
    turned = (args.rotation - (at.get_float(2, 0) or 0)) % 180 != 0
    if args.start is None and args.end is None:
        if "rotation" not in args.model_fields_set or not turned:
            return
        x, y, w, h = (x1 + x2) / 2, (y1 + y2) / 2, (y2 - y1) / 2, (x2 - x1) / 2
        x1, y1, x2, y2 = x - w, y - h, x + w, y + h
    if args.start is not None:
        x1, y1 = args.start.pair()
    if args.end is not None:
        x2, y2 = args.end.pair()
    if x1 == x2 or y1 == y2:
        raise invalid("end", "The corners of a text box must differ in x and y.", "empty_box")
    at.set(0, round(min(x1, x2), 4))
    at.set(1, round(min(y1, y2), 4))
    size.set(0, round(abs(x2 - x1), 4))
    size.set(1, round(abs(y2 - y1), 4))


def _describe(node: Node) -> dict[str, Any]:
    style = style_of_text(node)
    at = node.find("at")
    x, y = node_point(at)
    words = style.justify.split()
    effects = node.find("effects")
    font = effects.find("font") if effects is not None else None
    common: dict[str, Any] = {
        "kind": _HEADS[node.head],
        "text": node.get(0) or "",
        "rotation": round(at.get_float(2, 0) or 0) % 360 if at is not None else 0,
        "size": style.size,
        "thickness": style.thickness,
        "font": style.face,
        "bold": style.bold,
        "italic": style.italic,
        "color": ColourOut.of(font),
        "justify": next((w for w in words if w in ("left", "right")), "center"),
        "href": style.href,
    }
    if node.head == "text":
        return common | {"x": mm(x), "y": mm(y)}
    width, height = node_point(node.find("size"))
    line = LineOut.of(node)
    fill = node.find("fill")
    filled = fill is not None and fill.value_of("type") == "color"
    margins = node.find("margins")
    return common | {
        "start": XY.of((x, y)),
        "end": XY.of((x + width, y + height)),
        "border": line if line.width >= 0 else None,
        "fill": FillOut(color=ColourOut.of(fill)) if filled else None,
        "margins": None
        if margins is None
        else MarginsOut(
            **{
                name: margins.get_float(i, 0) or 0
                for i, name in enumerate(("left", "top", "right", "bottom"))
            }
        ),
    }
