# SPDX-License-Identifier: Apache-2.0
"""``import_svg_logo``."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, edit_board, is_copper, item_id
from open_kicad_mcp.kicad.board.artwork import import_svg
from open_kicad_mcp.kicad.board.geometry import to_nm
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.sexpr import Node, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path


class ImportSvgLogoInput(BoardEditInput):
    svg: Annotated[str, Field(description="Path of the SVG file.")]
    width: Annotated[PositiveMm, Field(description="Width of the artwork on the board.")]
    x: Annotated[Millimetres, Field(description="Left side of the artwork.")] = 0
    y: Annotated[Millimetres, Field(description="Top side of the artwork.")] = 0
    layer: str = "F.SilkS"
    filled: Annotated[bool, Field(description="false: draw the outlines only.")] = True
    stroke_width: Annotated[
        float,
        Field(ge=0, allow_inf_nan=False, description="Must be over 0 when filled is false."),
    ] = 0


class ImportSvgLogoOutput(BoardEditOutput):
    polygon_count: int
    hole_count: int
    strokes_not_drawn: int
    skipped_elements: int
    size: dict[str, float]
    layer: str
    uuids: list[str]


def _takes_artwork(layer: str) -> bool:
    return is_copper(layer) or layer.endswith((".SilkS", ".Mask", ".Fab")) or "User" in layer


async def import_svg_logo(args: ImportSvgLogoInput, ctx: ToolContext) -> ImportSvgLogoOutput:
    if not args.filled and to_nm(args.stroke_width) == 0:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Outlines need a stroke_width over 0.",
            field="stroke_width",
            reason="missing_stroke_width",
        )
    art = import_svg(
        read_bytes(resolve_path(args.svg, ctx.settings)),
        at=(args.x, args.y),
        width=args.width,
        filled=args.filled,
    )
    if art.has_stylesheet:
        ctx.warn(
            "svg_stylesheet_ignored",
            "The SVG has a <style> sheet, which is not applied, so shapes may be drawn that it "
            "hides. Save the SVG with presentation attributes instead.",
        )

    def plan(edit: BoardEdit) -> tuple[str, list[Node]]:
        layer = edit.board.layers.resolve(args.layer, allowed=_takes_artwork)
        facts = {"layer": layer, "fill": args.filled, "width": args.stroke_width}
        return layer, [edit.create("poly", {**facts, "points": p}) for p in art.polygons]

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="import_svg_logo",
        expected_revision=args.expected_revision,
    )
    layer, nodes = result.value
    size = art.box.to_dict()
    return ImportSvgLogoOutput(
        polygon_count=len(nodes),
        hole_count=art.holes,
        strokes_not_drawn=art.strokes_not_drawn,
        skipped_elements=art.skipped,
        size={"width": size["width"], "height": size["height"]},
        layer=layer,
        uuids=[item_id(n) or "" for n in nodes],
        **result.fields(),
    )
