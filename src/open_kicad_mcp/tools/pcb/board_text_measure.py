# SPDX-License-Identifier: Apache-2.0
"""``measure_text``: a text's size as KiCad draws it, or an estimate (A-INV-PCB-11)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.types import base_types_pb2
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import board_path
from open_kicad_mcp.kicad.board.schemas import PositiveMm
from open_kicad_mcp.kicad.text_extents import (
    Extents,
    TextStyle,
    approximate,
    extents_request,
    from_box,
    shapes_of,
    shapes_request,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput


class MeasureTextInput(ToolInput):
    text: Annotated[
        str,
        Field(min_length=1, max_length=10_000, description="Text variables are not expanded."),
    ]
    font: Annotated[
        str | None, Field(description="TrueType family name; absent: KiCad's stroke font.")
    ] = None
    size: Annotated[PositiveMm, Field(description="Glyph height and width.")] = 1.0
    thickness: Annotated[PositiveMm | None, Field(description="Default: size x 0.15.")] = None
    bold: bool = False
    italic: bool = False
    include_shapes: Annotated[
        bool, Field(description="Also return the outlines. Needs a running KiCad.")
    ] = False
    board: Annotated[
        str | None,
        Field(description="Ask the KiCad that has this board open; otherwise any running KiCad."),
    ] = None
    allow_approximate: Annotated[
        bool, Field(description="Estimate the size when no KiCad answers.")
    ] = True


class TextBox(Record):
    x: float
    y: float
    width: float
    height: float


class TextShape(Record):
    kind: Literal["polygon", "stroke"]
    points: list[list[float]]
    width: float


class MeasureTextOutput(ToolOutput):
    width: float
    height: float
    bbox: Annotated[TextBox, Field(description="Relative to the anchor, which is centred.")]
    shapes: list[TextShape]
    source: Literal["live", "approximate"]
    approximate: bool


def _output(found: Extents, source: Literal["live", "approximate"]) -> MeasureTextOutput:
    return MeasureTextOutput(
        width=found.width,
        height=found.height,
        bbox=TextBox(x=found.x, y=found.y, width=found.width, height=found.height),
        shapes=[TextShape(**s) for s in found.shapes],
        source=source,
        approximate=source == "approximate",
    )


async def _ask_kicad(args: MeasureTextInput, style: TextStyle, ctx: ToolContext) -> Extents:
    ipc = ctx.kicad.ipc()
    if args.board is not None:
        identity = await ipc.identify_board(board_path(ctx, args.board))
        if identity.outcome != "holds_board":
            raise OkmError(
                ErrorKind.KICAD_UNAVAILABLE,
                "No running KiCad has this board open.",
                reason="board_not_open",
            )
    box: Any = await ipc.request(
        lambda c: c.send(extents_request(args.text, style), base_types_pb2.Box2)
    )
    found = from_box(box)
    if args.include_shapes:
        reply: Any = await ipc.request(
            lambda c: c.send(
                shapes_request(args.text, style), base_commands_pb2.GetTextAsShapesResponse
            )
        )
        found.shapes = shapes_of(reply)
    return found


async def measure_text(args: MeasureTextInput, ctx: ToolContext) -> MeasureTextOutput:
    style = TextStyle(
        size=args.size,
        thickness=args.thickness or args.size * 0.15,
        bold=args.bold,
        italic=args.italic,
        font=args.font,
    )
    try:
        return _output(await _ask_kicad(args, style, ctx), "live")
    except OkmError as exc:
        if exc.kind is not ErrorKind.KICAD_UNAVAILABLE:
            raise
        unreachable = exc
    if args.include_shapes or not args.allow_approximate:
        need = "the outlines" if args.include_shapes else "an exact size"
        unreachable.message = f"{unreachable.message} Only a running KiCad can give {need}."
        raise unreachable
    if args.font:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Only a running KiCad can measure a TrueType font; the estimate covers the stroke "
            "font only.",
            capability="ipc_text_extents",
        )
    ctx.warn(
        "approximate",
        f"No KiCad answered ({unreachable.message}), so the size is an estimate of KiCad's "
        "stroke font from metrics measured on KiCad 10.0.6: exact there for printable ASCII, "
        "rougher for other characters.",
    )
    return _output(approximate(args.text, style), "approximate")
