# SPDX-License-Identifier: Apache-2.0
"""set_schematic_table (A-INV-SCH-04)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.schematic import tables
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic, read_schematic
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..common import XY, SheetEditInput, SheetOutput

Length = Annotated[float, Field(gt=0)]
Colour = Annotated[
    list[float] | None,
    Field(description="[red, green, blue] from 0 to 255, optionally with opacity from 0 to 1."),
]


class Range(Record):
    row: Annotated[int, Field(ge=0)]
    col: Annotated[int, Field(ge=0)]
    rows: Annotated[int, Field(ge=1)] = 1
    cols: Annotated[int, Field(ge=1)] = 1


class CellUpdate(Record):
    row: Annotated[int, Field(ge=0)]
    col: Annotated[int, Field(ge=0)]
    text: str


class Border(Record):
    external: bool | None = None
    header: Annotated[bool | None, Field(description="Line under the first row.")] = None
    width: Annotated[float | None, Field(ge=0)] = None
    color: Colour = None


class Separators(Record):
    rows: bool | None = None
    cols: bool | None = None
    width: Annotated[float | None, Field(ge=0)] = None
    color: Colour = None


class TextOptions(Record):
    size: Annotated[float | None, Field(gt=0)] = None
    font: Annotated[str | None, Field(description="Font face; empty for KiCad's own.")] = None
    bold: bool | None = None
    italic: bool | None = None
    justify: Annotated[str | None, Field(description="For example 'left top' or 'center'.")] = None


class SetTableInput(SheetEditInput):
    action: Literal["create", "edit", "delete", "export_csv"]
    uuid: Annotated[str | None, Field(description="The table; required unless create.")] = None
    origin: Annotated[XY | None, Field(description="Top-left corner in mm; create.")] = None
    column_widths: list[Length] | None = None
    row_heights: Annotated[
        list[Length] | None, Field(description="mm, one per row; default 5.08 each.")
    ] = None
    cells: Annotated[
        list[list[str]] | None,
        Field(description="Texts row by row; every row as long as column_widths."),
    ] = None
    cell_updates: Annotated[
        list[CellUpdate] | None, Field(description="edit: change single cells; 0-based.")
    ] = None
    merge: Annotated[
        list[Range] | None, Field(description="Merged ranges; replaces the table's own.")
    ] = None
    header: bool | None = None
    border: Border | None = None
    separators: Separators | None = None
    text: TextOptions | None = None
    output: Annotated[str | None, Field(description="export_csv: the CSV file to write.")] = None


class Bbox(Record):
    x_min: float
    y_min: float
    x_max: float
    y_max: float


class SetTableOutput(SheetOutput):
    uuid: str
    rows: int
    cols: int
    origin: XY | None
    column_widths: list[float] = Field(default_factory=list[float])
    row_heights: list[float] = Field(default_factory=list[float])
    header: bool = False
    cells: list[list[str]]
    bbox: Bbox | None
    merged: list[Range]
    output: str | None = None


_SHAPE = ("origin", "column_widths", "row_heights", "cells", "cell_updates", "merge", "header")
_LOOK = ("border", "separators", "text")


async def set_schematic_table(args: SetTableInput, ctx: ToolContext) -> SetTableOutput:
    _check(args)
    if args.action == "export_csv":
        return await _export(args, ctx)

    def plan(edit: SheetEdit) -> str:
        major = edit.info.major
        if major is not None and major < tables.FIRST_MAJOR:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"{edit.path.name} is in the KiCad {major} format, which has no tables.",
                capability="fmt_sch_table",
                required_version=f"{tables.FIRST_MAJOR}.0",
            )
        if args.action == "delete":
            assert args.uuid is not None
            edit.remove(tables.find(edit.root, args.uuid))
            return args.uuid
        old = tables.find(edit.root, args.uuid) if args.uuid is not None else None
        table = _table(args, old, ctx)
        node = tables.build_table(
            table,
            old=old,
            border=_lines(args.border, "external", "header"),
            separators=_lines(args.separators, "rows", "cols"),
            style=_style(args.text),
            own_uuid=major is None or major >= tables.UUID_MAJOR,
        )
        if old is None:
            edit.place(node)
        else:
            edit.root.replace(old, node)
        return tables.table_id(node)

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuid = result.value
    if args.action == "delete":
        return SetTableOutput(
            **result.fields(),
            uuid=uuid,
            rows=0,
            cols=0,
            origin=None,
            cells=[],
            bbox=None,
            merged=[],
        )
    return SetTableOutput(**result.fields(), **tables.describe(tables.find(result.root, uuid)))


def _check(args: SetTableInput) -> None:
    given = [n for n in (*_SHAPE, *_LOOK) if getattr(args, n) is not None]
    if args.action == "create":
        if args.uuid is not None:
            raise _invalid(
                "uuid", "create makes a new table; leave uuid out.", "conflicting_arguments"
            )
        for name in ("origin", "column_widths", "cells"):
            if getattr(args, name) is None:
                raise _invalid(name, f"create needs {name}.", "missing_argument")
        if args.cell_updates is not None:
            raise _invalid("cell_updates", "cell_updates is for edit.", "conflicting_arguments")
    elif args.uuid is None:
        raise _invalid("uuid", f"{args.action} needs the table's uuid.", "missing_argument")
    if args.action in {"delete", "export_csv"} and given:
        raise _invalid(given[0], f"{args.action} takes no {given[0]}.", "conflicting_arguments")
    if args.action == "edit" and not given:
        raise _invalid("uuid", "Nothing was asked to change.", "no_change")
    if args.action == "export_csv" and args.output is None:
        raise _invalid("output", "export_csv needs output.", "missing_argument")
    if args.action != "export_csv" and args.output is not None:
        raise _invalid("output", "output is only for export_csv.", "conflicting_arguments")
    for name, part in (("border.color", args.border), ("separators.color", args.separators)):
        colour = part.color if part is not None else None
        if colour is not None and (
            len(colour) not in (3, 4)
            or any(not 0 <= c <= 255 for c in colour[:3])
            or (len(colour) == 4 and not 0 <= colour[3] <= 1)
        ):
            raise _invalid(name, "A colour is [red, green, blue] or with opacity.", "bad_colour")


def _invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def _table(args: SetTableInput, old: Node | None, ctx: ToolContext) -> tables.Table:
    base = tables.read(old) if old is not None else None
    texts = [list(r) for r in (args.cells or (base.texts if base else []))]
    widths = list(args.column_widths or (base.widths if base else []))
    if args.row_heights is not None:
        heights = list(args.row_heights)
    else:
        known = base.heights if base else []
        heights = [
            known[i] if i < len(known) else tables.DEFAULT_ROW_HEIGHT for i in range(len(texts))
        ]
    if args.merge is not None:
        merges = tables.merges_from([m.model_dump() for m in args.merge])
    elif base is not None:
        merges = [
            m for m in base.merges if m.row + m.rows <= len(texts) and m.col + m.cols <= len(widths)
        ]
    else:
        merges = []
    origin = (args.origin.x, args.origin.y) if args.origin else (base.origin if base else (0, 0))
    header = args.header if args.header is not None else bool(base and base.header)
    if args.border is not None and args.border.header is not None and args.header is None:
        header = args.border.header
    table = tables.Table(origin, widths, heights, texts, merges, header)
    for update in args.cell_updates or []:
        if update.row >= len(texts) or update.col >= len(widths):
            raise _invalid(
                "cell_updates",
                f"Cell ({update.row}, {update.col}) is outside the table of {len(texts)} rows "
                f"and {len(widths)} columns.",
                "cell_out_of_range",
            )
        texts[update.row][update.col] = update.text
    dropped = tables.check(table)
    if dropped:
        cells = ", ".join(f"({r}, {c})" for r, c in dropped)
        ctx.warn(
            "merged_text_dropped",
            f"Merged cells hide the text of {cells}; only the first cell of a range keeps "
            "its text.",
        )
    return table


def _lines(part: Border | Separators | None, first: str, second: str) -> tables.Lines:
    if part is None:
        return tables.Lines()
    return tables.Lines(getattr(part, first), getattr(part, second), part.width, part.color)


def _style(text: TextOptions | None) -> tables.TextStyle:
    if text is None:
        return tables.TextStyle()
    return tables.TextStyle(text.size, text.font, text.bold, text.italic, text.justify)


async def _export(args: SetTableInput, ctx: ToolContext) -> SetTableOutput:
    assert args.uuid is not None
    assert args.output is not None
    target = output_path(args.output, ctx.settings)
    if target.suffix.lower() != ".csv":
        raise _invalid("output", "The output must be a .csv file.", "unsupported_extension")
    sheet = await read_schematic(ctx, args.schematic)
    node = tables.find(sheet.root, args.uuid)
    data = tables.to_csv(tables.read(node))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data.encode("utf-8"))
    described: dict[str, Any] = tables.describe(node)
    return SetTableOutput(
        schematic=str(sheet.path),
        revision=sheet.revision,
        changed=False,
        output=str(target),
        **described,
    )
