# SPDX-License-Identifier: Apache-2.0
"""``set_board_outline`` and ``add_board_outline``."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, Facts, edit_board, item_id, kind_of
from open_kicad_mcp.kicad.board.outline import EDGE, circle, outline_box, polygon, rectangle
from open_kicad_mcp.kicad.board.schemas import (
    XY,
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

Shape = Literal["rectangle", "rounded_rectangle", "circle", "polygon"]
#: The size fields of each shape. The first ones are required.
_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "rectangle": (("width", "height"), ("x", "y")),
    "rounded_rectangle": (("width", "height", "corner_radius"), ("x", "y")),
    "circle": (("radius",), ("x", "y")),
    "polygon": (("points",), ()),
}
_SIZES = {"x", "y", "width", "height", "corner_radius", "radius", "points"}


class _ShapeInput(BoardEditInput):
    x: Annotated[Millimetres, Field(description="Left side, or the centre of a circle (mm).")] = 0
    y: Annotated[Millimetres, Field(description="Top side, or the centre of a circle (mm).")] = 0
    width: PositiveMm | None = None
    height: PositiveMm | None = None
    corner_radius: Annotated[
        float | None,
        Field(ge=0, allow_inf_nan=False, description="Rounded rectangles: at most half a side."),
    ] = None
    radius: Annotated[PositiveMm | None, Field(description="Circles.")] = None
    points: Annotated[
        list[XY] | None, Field(description="Polygons: the corners, without repeating the first.")
    ] = None
    line_width: PositiveMm = 0.05

    def shapes(self, shape: Shape) -> list[Facts]:
        required, optional = _FIELDS[shape]
        for name in required:
            if getattr(self, name) is None:
                raise _bad(name, "missing_size", f"A {shape} needs {name}.")
        for name in sorted((self.model_fields_set & _SIZES) - {*required, *optional}):
            if getattr(self, name):
                raise _bad(name, "property_not_applicable", f"A {shape} has no {name}.")
        if shape == "circle":
            made = circle(self.x, self.y, self.radius or 0)
        elif shape == "polygon":
            made = polygon([p.point for p in self.points or ()])
        else:
            size = self.width or 0, self.height or 0
            made = rectangle(self.x, self.y, *size, self.corner_radius or 0)
        return [{**facts, "layer": EDGE, "width": self.line_width} for facts in made]


class SetBoardOutlineInput(_ShapeInput):
    shape: Shape = "rectangle"
    clear_all_edge_cuts: Annotated[
        bool,
        Field(description="Also delete cut-outs and stray pieces on Edge.Cuts."),
    ] = False


class AddBoardOutlineInput(_ShapeInput):
    shape: Shape


class ItemRef(Record):
    uuid: str
    kind: str


class SetBoardOutlineOutput(BoardEditOutput):
    shape: Shape
    bbox: dict[str, float]
    created: list[ItemRef]
    removed: list[ItemRef]


class AddBoardOutlineOutput(BoardEditOutput):
    shape: Shape
    bbox: dict[str, float]
    created: list[ItemRef]
    line_count: int
    arc_count: int


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _refs(nodes: list[Node]) -> list[ItemRef]:
    return [ItemRef(uuid=item_id(n) or "", kind=kind_of(n).name) for n in nodes]


def _draw(edit: BoardEdit, shapes: list[Facts]) -> list[Node]:
    edit.board.layers.resolve(EDGE)
    return [edit.create(facts["type"], facts) for facts in shapes]


async def set_board_outline(args: SetBoardOutlineInput, ctx: ToolContext) -> SetBoardOutlineOutput:
    shapes = args.shapes(args.shape)

    def plan(edit: BoardEdit) -> tuple[list[Node], list[Node]]:
        outline = edit.board.outline
        if outline.nodes and not outline.single and not args.clear_all_edge_cuts:
            # Name what is in the way: with one loop the rest, otherwise everything.
            extra = (
                outline.open_pieces + outline.other if len(outline.loops) == 1 else (outline.nodes)
            )
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                "Edge.Cuts holds more than one closed outline, such as a cut-out or a stray piece.",
                reason="edge_cuts_not_single_outline",
                hint="Pass clear_all_edge_cuts: true to delete all of it, or delete single items "
                "with delete_board_graphics.",
                operation="set_board_outline",
                reasons=[
                    {
                        "code": "edge_cuts_not_single_outline",
                        "message": f"A {ref.kind} on Edge.Cuts.",
                        "uuid": ref.uuid,
                        "kind": ref.kind,
                    }
                    for ref in _refs(extra)
                ],
            )
        old = outline.nodes
        edit.delete(old)
        return _draw(edit, shapes), old

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_board_outline",
        expected_revision=args.expected_revision,
    )
    created, removed = result.value
    return SetBoardOutlineOutput(
        shape=args.shape,
        bbox=outline_box(shapes).to_dict(),
        created=_refs(created),
        removed=_refs(removed),
        **result.fields(),
    )


async def add_board_outline(args: AddBoardOutlineInput, ctx: ToolContext) -> AddBoardOutlineOutput:
    shapes = args.shapes(args.shape)
    result = await edit_board(
        ctx,
        args.board,
        lambda edit: _draw(edit, shapes),
        operation="add_board_outline",
        expected_revision=args.expected_revision,
    )
    created = _refs(result.value)
    return AddBoardOutlineOutput(
        shape=args.shape,
        bbox=outline_box(shapes).to_dict(),
        created=created,
        line_count=sum(c.kind == "line" for c in created),
        arc_count=sum(c.kind == "arc" for c in created),
        **result.fields(),
    )
