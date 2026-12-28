# SPDX-License-Identifier: Apache-2.0
"""Listing, changing and deleting board graphics, and adding text."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    GRAPHIC_TYPES,
    BoardDoc,
    BoardEdit,
    BoardRead,
    BoardResult,
    Facts,
    edit_board,
    facts_of,
    is_back,
    is_copper,
    item_box,
    item_id,
    kind_of,
    read_board,
)
from open_kicad_mcp.kicad.board.geometry import arc_center
from open_kicad_mcp.kicad.board.items import TEXTBOX_MARGIN
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    BoardReadInput,
    BoardReadOutput,
    Millimetres,
    PositiveMm,
    xy,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

GraphicType = Literal[
    "line", "rect", "arc", "circle", "poly", "curve", "text", "textbox", "dimension"
]
Types = Annotated[list[GraphicType] | None, Field(description="Only these types.")]
Layer = Annotated[str | None, Field(description="Only this layer.")]
_POINTS = ("start", "end", "mid", "center", "position")


def _bad(field: str, reason: str, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


def _select(
    board: BoardDoc,
    layer: str | None,
    types: Sequence[str] | None,
    uuids: Sequence[str] | None,
) -> list[Node]:
    """The graphics that match every filter given."""
    on = None if layer is None else board.layers.resolve(layer)
    return [
        node
        for node in board.graphics()
        if (on is None or facts_of(node)["layer"] == on)
        and (types is None or kind_of(node).name in types)
        and (uuids is None or item_id(node) in uuids)
    ]


def _describe(node: Node) -> dict[str, Any]:
    facts = facts_of(node)
    points = {name: xy(facts[name]) for name in _POINTS if name in facts}
    corners = {"points": [xy(p) for p in facts["points"]]} if "points" in facts else {}
    box = item_box(node)
    bbox = {k: v for k, v in box.to_dict().items() if "_" in k} if box else None
    return {"uuid": item_id(node), **facts, **points, **corners, "bbox": bbox}


# list_board_graphics ----------------------------------------------------------------------------


class ListBoardGraphicsInput(BoardReadInput):
    layer: Layer = None
    types: Types = None
    uuids: list[str] | None = None


class ListBoardGraphicsOutput(BoardReadOutput):
    count: int
    graphics: list[dict[str, Any]]


async def list_board_graphics(
    args: ListBoardGraphicsInput, ctx: ToolContext
) -> ListBoardGraphicsOutput:
    read = await read_board(ctx, args.board, args.board_source)
    found = [_describe(n) for n in _select(read.board, args.layer, args.types, args.uuids)]
    return ListBoardGraphicsOutput(count=len(found), graphics=found, **read.fields())


# update_board_graphic ---------------------------------------------------------------------------


class UpdateBoardGraphicInput(BoardEditInput):
    uuid: str
    layer: str | None = None
    width: Annotated[PositiveMm | None, Field(description="Line or text stroke width.")] = None
    fill: bool | None = None
    start: XY | None = None
    end: XY | None = None
    mid: XY | None = None
    center: XY | None = None
    radius: PositiveMm | None = None
    points: list[XY] | None = None
    position: XY | None = None
    rotation: Annotated[float | None, Field(allow_inf_nan=False)] = None
    text: Annotated[str | None, Field(min_length=1)] = None
    size: Annotated[
        PositiveMm | None,
        Field(description="Text glyph height. Without glyph_width the width becomes the same."),
    ] = None
    glyph_width: Annotated[
        PositiveMm | None, Field(description="Text glyph width, when it differs from the height.")
    ] = None
    mirrored: Annotated[
        bool | None,
        Field(
            description="Text and text boxes: read mirrored. Text on a back layer must be "
            "mirrored; changing the layer does not change it."
        ),
    ] = None
    justify: Annotated[
        Literal["left", "center", "right"] | None,
        Field(description="Text and text boxes: horizontal alignment."),
    ] = None


class UpdateBoardGraphicOutput(BoardEditOutput):
    graphic: dict[str, Any]
    changed_fields: list[str]


async def update_board_graphic(
    args: UpdateBoardGraphicInput, ctx: ToolContext
) -> UpdateBoardGraphicOutput:
    wanted: Facts = {}
    for name in UpdateBoardGraphicInput.model_fields.keys() - {
        "board",
        "uuid",
        "expected_revision",
    }:
        value = getattr(args, name)
        if isinstance(value, XY):
            value = value.point
        elif name == "points" and value is not None:
            value = [p.point for p in value]
        elif name == "rotation" and value is not None:
            value %= 360
        if value is not None:
            wanted[name] = value
    if not wanted:
        raise _bad("layer", "no_value", "Give at least one property to change.")

    def plan(edit: BoardEdit) -> tuple[Node, Facts]:
        node = next((n for n in edit.board.graphics() if item_id(n) == args.uuid), None)
        if node is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no graphic of its own with the UUID {args.uuid}.",
                what="graphic",
                name=args.uuid,
                hint="Graphics inside a footprint are changed with edit_placed_footprint_graphic.",
            )
        kind, before = kind_of(node), facts_of(node)
        if "size" in wanted and "glyph_width" not in wanted and "glyph_width" in kind.writable:
            wanted["glyph_width"] = wanted["size"]  # one size is both, as before glyph_width
        if "layer" in wanted:
            wanted["layer"] = edit.board.layers.resolve(
                wanted["layer"],
                allowed=(lambda n: n != EDGE) if "text" in before else None,
            )
        if not wanted.keys() - kind.writable:
            _check_shape({**before, **wanted})
        edit.update(node, wanted)
        return node, before

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="update_board_graphic",
        expected_revision=args.expected_revision,
    )
    node, before = result.value
    after = result.item(node)
    now = facts_of(after)
    return UpdateBoardGraphicOutput(
        graphic=_describe(after),
        changed_fields=sorted(name for name in wanted if now.get(name) != before.get(name)),
        **result.fields(),
    )


def _check_shape(facts: Facts) -> None:
    """Refuse values that would leave an item KiCad cannot draw."""
    kind = facts["type"]
    if kind == "arc" and arc_center(facts["start"], facts["mid"], facts["end"]) is None:
        raise _bad("mid", "not_an_arc", "The start, middle and end are on one line.")
    if kind == "poly" and len(facts["points"]) < 3:
        raise _bad("points", "too_few_points", "A polygon needs at least 3 points.")
    if kind == "curve" and len(facts["points"]) != 4:
        raise _bad("points", "wrong_point_count", "A Bezier curve has exactly 4 points.")
    if kind in ("line", "rect") and facts["start"] == facts["end"]:
        raise _bad("end", "zero_size", "The start and end are the same point.")


# delete_board_graphics --------------------------------------------------------------------------


class DeleteBoardGraphicsInput(BoardEditInput):
    uuids: Annotated[list[str] | None, Field(min_length=1)] = None
    layer: Layer = None
    types: Types = None
    dry_run: Annotated[bool, Field(description="Report the matches without deleting.")] = False


class DeleteBoardGraphicsOutput(ToolOutput):
    """The edit fields are null on a dry run, which changes nothing."""

    matched: int
    deleted: int
    dry_run: bool
    graphics: list[dict[str, Any]]
    missing_uuids: list[str]
    source: Literal["live", "file", "saved_file"]
    revision: str
    fallback_reason: dict[str, str] | None = None
    changed: bool | None = None
    undo: dict[str, Any] | None = None
    saved: bool | None = None


async def delete_board_graphics(
    args: DeleteBoardGraphicsInput, ctx: ToolContext
) -> DeleteBoardGraphicsOutput:
    if args.uuids is None and args.layer is None and args.types is None:
        raise _bad(
            "filter",
            "missing_filter",
            "Give uuids, layer or types. Types are " + ", ".join(GRAPHIC_TYPES) + ".",
        )
    only_uuids = args.layer is None and args.types is None

    def select(board: BoardDoc) -> list[Node]:
        found = _select(board, args.layer, args.types, args.uuids)
        if not found and only_uuids:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                "No board graphic has any of these UUIDs.",
                what="graphic",
                name=(args.uuids or [""])[0],
            )
        return found

    def plan(edit: BoardEdit) -> list[Node]:
        found = select(edit.board)
        edit.delete(found)
        return found

    outcome: BoardRead | BoardResult[list[Node]]
    if args.dry_run:
        outcome = await read_board(ctx, args.board)
        found = select(outcome.board)
        fields: dict[str, Any] = {
            "source": outcome.source,
            "revision": outcome.board.revision,
        }
    else:
        outcome = await edit_board(
            ctx,
            args.board,
            plan,
            operation="delete_board_graphics",
            expected_revision=args.expected_revision,
        )
        found, fields = outcome.value, outcome.fields()
    ids = {item_id(n) for n in found}
    return DeleteBoardGraphicsOutput(
        matched=len(found),
        deleted=0 if args.dry_run else len(found),
        dry_run=args.dry_run,
        graphics=[_origin(n) for n in found],
        missing_uuids=[u for u in args.uuids or () if u not in ids],
        **fields,
    )


def _origin(node: Node) -> dict[str, Any]:
    facts = facts_of(node)
    at = facts.get("start") or facts.get("center") or facts.get("position")
    at = at or (facts.get("points") or [(0.0, 0.0)])[0]
    kept = {"uuid": item_id(node), "type": facts["type"], "layer": facts["layer"]}
    return {**kept, **xy(at)}


# add_board_text ---------------------------------------------------------------------------------


class Border(ToolInput):
    enabled: bool = True
    width: PositiveMm = 0.1
    style: Literal["default", "solid", "dash", "dot", "dash_dot", "dash_dot_dot"] = "default"


class Margins(ToolInput):
    left: Millimetres
    top: Millimetres
    right: Millimetres
    bottom: Millimetres


class AddBoardTextInput(BoardEditInput):
    text: Annotated[str, Field(min_length=1)]
    kind: Literal["text", "textbox"] = "text"
    x: Annotated[Millimetres | None, Field(description="Anchor of a text.")] = None
    y: Millimetres | None = None
    start: Annotated[XY | None, Field(description="A corner of a text box.")] = None
    end: Annotated[XY | None, Field(description="The opposite corner of a text box.")] = None
    layer: str = "F.SilkS"
    size: Annotated[
        PositiveMm, Field(description="Glyph height, and width unless glyph_width is given.")
    ] = 1.0
    glyph_width: Annotated[
        PositiveMm | None,
        Field(description="Glyph width, for glyphs narrower or wider than they are tall."),
    ] = None
    thickness: Annotated[
        PositiveMm | None,
        Field(description="Stroke width. Default: 0.15 times the size, 0.2 for bold."),
    ] = None
    rotation: Annotated[Millimetres, Field(description="Degrees. Only for kind text.")] = 0
    bold: bool = False
    italic: bool = False
    mirror: Annotated[
        Literal["auto", "true", "false"] | bool,
        Field(description="auto: mirror on back layers, as KiCad does."),
    ] = "auto"
    justify: Literal["left", "center", "right"] = "center"
    font: Annotated[
        str | None, Field(min_length=1, description="TrueType family. Default: KiCad's font.")
    ] = None
    knockout: Annotated[
        bool, Field(description="Cut the text out of a filled box. Copper, silkscreen or mask.")
    ] = False
    border: Annotated[
        Border | None,
        Field(
            description="Text boxes. Default: none. While KiCad has the board open, only a default "
            "border can be made: pass {}."
        ),
    ] = None
    margins: Annotated[Margins | None, Field(description="Text boxes.")] = None


class AddBoardTextOutput(BoardEditOutput):
    uuid: str
    kind: str
    text: str
    x: float | None
    y: float | None
    start: dict[str, float] | None
    end: dict[str, float] | None
    layer: str
    size: float
    glyph_width: float
    thickness: float
    rotation: float
    bold: bool
    italic: bool
    mirrored: bool
    justify: str
    font: str | None
    knockout: bool
    border: dict[str, Any] | None
    margins: dict[str, float] | None


def _takes_knockout(layer: str) -> bool:
    return is_copper(layer) or layer.endswith((".SilkS", ".Mask"))


def _text_place(args: AddBoardTextInput) -> Facts:
    """Where the text goes, after checking that the arguments fit its kind."""
    box = args.kind == "textbox"
    for name in ("x", "y") if box else ("start", "end", "border", "margins"):
        if getattr(args, name) is not None:
            raise _bad(name, "property_not_applicable", f"A {args.kind} has no {name}.")
    for name in ("start", "end") if box else ("x", "y"):
        if getattr(args, name) is None:
            raise _bad(name, "missing_position", f"A {args.kind} needs {name}.")
    if not box:
        return {"position": (args.x, args.y), "rotation": args.rotation % 360}
    if args.rotation:
        raise _bad("rotation", "property_not_applicable", "A text box cannot be rotated here.")
    assert args.start
    assert args.end
    (ax, ay), (bx, by) = args.start.point, args.end.point
    if ax == bx or ay == by:
        raise _bad("end", "zero_size", "The text box has no area.")
    border = args.border or Border(enabled=False)
    sides = dict.fromkeys(("left", "top", "right", "bottom"), TEXTBOX_MARGIN)
    return {
        "start": (min(ax, bx), min(ay, by)),
        "end": (max(ax, bx), max(ay, by)),
        "border": border.model_dump(),
        "margins": args.margins.model_dump() if args.margins else sides,
    }


async def add_board_text(args: AddBoardTextInput, ctx: ToolContext) -> AddBoardTextOutput:
    place = _text_place(args)

    def plan(edit: BoardEdit) -> Node:
        layer = edit.board.layers.resolve(args.layer, allowed=lambda n: n != EDGE)
        if args.knockout:
            edit.board.layers.resolve(layer, allowed=_takes_knockout)
            if args.kind == "textbox" and (edit.board.info.major or 0) < 10:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    "Knockout text boxes need a KiCad 10 board.",
                    capability="fmt_textbox_knockout",
                    required_version="10",
                )
        mirror = is_back(layer) if args.mirror == "auto" else args.mirror in (True, "true")
        facts = {
            "text": args.text,
            "layer": layer,
            "size": args.size,
            "glyph_width": args.glyph_width or args.size,
            "width": args.thickness or args.size * (0.2 if args.bold else 0.15),
            "bold": args.bold,
            "italic": args.italic,
            "mirrored": mirror,
            "justify": args.justify,
            "font": args.font,
            "knockout": args.knockout,
        }
        return edit.create(args.kind, {**facts, **place})

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="add_board_text",
        expected_revision=args.expected_revision,
    )
    node = result.item(result.value)
    facts = facts_of(node)
    x, y = facts.get("position", (None, None))
    return AddBoardTextOutput(
        uuid=item_id(node) or "",
        kind=facts["type"],
        x=x,
        y=y,
        start=xy(facts["start"]) if "start" in facts else None,
        end=xy(facts["end"]) if "end" in facts else None,
        thickness=facts["width"],
        rotation=facts.get("rotation", 0),
        border=facts.get("border"),
        margins=facts.get("margins"),
        **{
            name: facts[name]
            for name in (
                "text",
                "layer",
                "size",
                "glyph_width",
                "bold",
                "italic",
                "mirrored",
                "justify",
                "font",
                "knockout",
            )
        },
        **result.fields(),
    )
