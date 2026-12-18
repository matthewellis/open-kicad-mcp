# SPDX-License-Identifier: Apache-2.0
"""set_board_table: board tables, written or generated from the board (A-INV-PCB-06)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, board_path, edit_board, read_board
from open_kicad_mcp.kicad.board import tables as t
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.schemas import XY, BoardEditInput, BoardEditOutput
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

Length = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Range(Record):
    row: Annotated[int, Field(ge=0)]
    col: Annotated[int, Field(ge=0)]
    rows: Annotated[int, Field(ge=1)] = 1
    cols: Annotated[int, Field(ge=1)] = 1


class Border(Record):
    external: bool = True
    header: Annotated[bool, Field(description="Line under the first row.")] = True
    width: Annotated[float, Field(ge=0)] = 0.1


class Separators(Record):
    rows: bool = True
    cols: bool = True


class SetBoardTableInput(BoardEditInput):
    action: Literal["create", "edit", "delete", "export_csv"]
    uuid: Annotated[str | None, Field(description="The table; required unless create.")] = None
    content: Annotated[
        t.Content | None,
        Field(
            description="create: default custom. A generated kind reads the board; on edit it "
            "regenerates the cells."
        ),
    ] = None
    cells: Annotated[
        list[list[str]] | None,
        Field(description="custom: texts row by row; every row the same length."),
    ] = None
    origin: Annotated[XY | None, Field(description="create: top-left corner, mm.")] = None
    layer: Annotated[str | None, Field(description="Default Cmts.User.")] = None
    column_widths: Annotated[
        list[Length] | None, Field(description="mm; default fits the text.")
    ] = None
    row_heights: Annotated[list[Length] | None, Field(description="mm; default fits the text.")] = (
        None
    )
    merge: Annotated[
        list[Range] | None, Field(description="Merged ranges; replaces the table's own.")
    ] = None
    text_size: Annotated[Length | None, Field(description="mm; default 1.5.")] = None
    border: Border | None = None
    separators: Separators | None = None
    header: Annotated[bool | None, Field(description="The first row is a header.")] = None
    units: Annotated[Literal["mm", "mils", "inch"], Field(description="Generated tables.")] = "mm"
    output: Annotated[str | None, Field(description="export_csv: the CSV file to write.")] = None


class SetBoardTableOutput(BoardEditOutput):
    uuid: str
    rows: int
    cols: int
    content: str | None = None
    cells: list[list[str]]
    origin: XY | None = None
    column_widths: list[float] = Field(default_factory=list[float])
    row_heights: list[float] = Field(default_factory=list[float])
    merged: list[Range] = Field(default_factory=list[Range])
    header: bool = False
    layer: str | None = None
    output: str | None = None


_SHAPE = ("content", "cells", "origin", "layer", "column_widths", "row_heights", "merge")
_LOOK = ("text_size", "border", "separators", "header")


def _invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def _check(args: SetBoardTableInput) -> None:
    given = [n for n in (*_SHAPE, *_LOOK) if getattr(args, n) is not None]
    generated = args.content not in (None, "custom")
    if args.action == "create":
        if args.uuid is not None:
            raise _invalid("uuid", "create makes a new table; leave uuid out.", "wrong_arguments")
        if args.origin is None:
            raise _invalid("origin", "create needs origin.", "missing_argument")
        if not generated and args.cells is None:
            raise _invalid("cells", "A custom table needs cells.", "missing_argument")
    elif args.uuid is None:
        raise _invalid("uuid", f"{args.action} needs the table's uuid.", "missing_argument")
    if generated and args.cells is not None:
        raise _invalid(
            "cells", f"A {args.content} table is generated; it takes no cells.", "wrong_arguments"
        )
    if args.action in ("delete", "export_csv") and given:
        raise _invalid(given[0], f"{args.action} takes no {given[0]}.", "wrong_arguments")
    if args.action == "edit" and not given:
        raise _invalid("uuid", "Nothing was asked to change.", "no_change")
    if args.action == "export_csv" and args.output is None:
        raise _invalid("output", "export_csv needs output.", "missing_argument")
    if args.action != "export_csv" and args.output is not None:
        raise _invalid("output", "output is only for export_csv.", "wrong_arguments")


def _closed(edit: BoardEdit) -> None:
    if edit.live:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad's API cannot write a table while the board is open.",
            capability="ipc_table_edit",
            required_version="10.0.7",
            hint="Close the board in KiCad and retry.",
        )
    edit.board.info.require("fmt_table_uuid")


def _table(args: SetBoardTableInput, edit: BoardEdit, old: Node | None, project: Any) -> Node:
    base = t.read(old) if old is not None else None
    before = t.look_of(old) if old is not None else t.Look("Cmts.User")
    layer = before.layer
    if args.layer is not None:
        layer = edit.board.layers.resolve(args.layer, allowed=lambda n: n != EDGE)
    border, separators = args.border, args.separators
    header = args.header if args.header is not None else before.header
    look = t.Look(
        layer,
        args.text_size or before.text_size,
        border.external if border else before.external,
        header,
        separators.rows if separators else before.rows,
        separators.cols if separators else before.cols,
        border.width if border else before.width,
    )
    if args.content not in (None, "custom"):
        texts = t.generate(edit.board, args.content, args.units, project)
    else:
        texts = [list(row) for row in (args.cells or (base.texts if base else []))]
    if args.merge is not None:
        merges = t.merges_from([m.model_dump() for m in args.merge])
    else:
        merges = [m for m in (base.merges if base else []) if m.row + m.rows <= len(texts)]
    if texts and any(len(row) != len(texts[0]) for row in texts):
        raise _invalid("cells", "Every row needs the same number of cells.", "ragged_cells")
    widths, heights = t.auto_sizes(texts, merges, look.text_size)
    keep = base is not None and args.cells is None and args.content is None
    if args.column_widths is not None:
        widths = list(args.column_widths)
    elif keep and base is not None and len(base.widths) == len(widths):
        widths = base.widths
    if args.row_heights is not None:
        heights = list(args.row_heights)
    elif keep and base is not None and len(base.heights) == len(heights):
        heights = base.heights
    origin = (args.origin.x, args.origin.y) if args.origin else (base.origin if base else (0, 0))
    table = t.Table(origin, widths, heights, texts, merges, header)
    t.check(table)
    return t.build_table(table, look, old.value_of("uuid") if old is not None else None)


async def set_board_table(args: SetBoardTableInput, ctx: ToolContext) -> SetBoardTableOutput:
    _check(args)
    if args.action == "export_csv":
        return await _export(args, ctx)
    project = NetClasses.of_board(board_path(ctx, args.board)).project

    def plan(edit: BoardEdit) -> str:
        _closed(edit)
        old = t.find(edit.board, args.uuid) if args.uuid is not None else None
        if args.action == "delete":
            assert old is not None
            edit.delete([old])
            return args.uuid or ""
        new = _table(args, edit, old, project)
        if old is None:
            return edit.add(new).value_of("uuid") or ""
        if (t.read(old), t.look_of(old)) == (t.read(new), t.look_of(new)):
            return args.uuid or ""  # regenerated on an unchanged board, say
        edit.rebuild(old, lambda: t.replace_contents(old, new), lambda a, b: t.read(a) == t.read(b))
        return args.uuid or ""

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="set_board_table",
        expected_revision=args.expected_revision,
    )
    if args.action == "delete":
        return SetBoardTableOutput(uuid=result.value, rows=0, cols=0, cells=[], **result.fields())
    content = args.content or ("custom" if args.action == "create" else None)
    described = t.describe(t.find(result.board, result.value))
    return SetBoardTableOutput(content=content, **described, **result.fields())


async def _export(args: SetBoardTableInput, ctx: ToolContext) -> SetBoardTableOutput:
    assert args.uuid is not None
    assert args.output is not None
    target = output_path(args.output, ctx.settings)
    if target.suffix.lower() != ".csv":
        raise _invalid("output", "The output must be a .csv file.", "unsupported_extension")
    read = await read_board(ctx, args.board)
    node = t.find(read.board, args.uuid)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(t.to_csv(t.read(node)).encode("utf-8"))
    return SetBoardTableOutput(
        source="live" if read.source == "live" else "file",
        revision=read.board.revision,
        changed=False,
        output=str(target),
        **t.describe(node),
    )
