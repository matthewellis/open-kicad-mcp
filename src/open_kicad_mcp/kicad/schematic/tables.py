# SPDX-License-Identifier: Apache-2.0
"""Schematic tables (A-INV-SCH-04).

A table lists its column widths and row heights and then every cell in row-major order. A cell
is a text box; a merged cell spans several columns or rows, and the cells it covers stay in the
list with a span of zero. KiCad 10 gives the table a UUID of its own after the row heights; KiCad
9 refuses one, so a table in a KiCad 9 file is known by the UUID of its first cell.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from open_kicad_mcp.errors import ErrorKind, OkmError

from ..documents import new_uuid
from ..sexpr import Node, build, sym
from .drawing import colour_node
from .fields import parse_justify

DEFAULT_ROW_HEIGHT = 5.08
MARGIN = 0.9525
#: The first schematic format with tables (KiCad 8).
FIRST_MAJOR = 8
#: The first schematic format whose tables have a UUID of their own (KiCad 10).
UUID_MAJOR = 10


@dataclass(frozen=True)
class Merge:
    row: int
    col: int
    rows: int
    cols: int

    def covers(self) -> list[tuple[int, int]]:
        return [
            (r, c)
            for r in range(self.row, self.row + self.rows)
            for c in range(self.col, self.col + self.cols)
        ]


@dataclass
class TextStyle:
    size: float | None = None
    face: str | None = None
    bold: bool | None = None
    italic: bool | None = None
    justify: str | None = None


@dataclass
class Lines:
    """Border or separator settings; None keeps what the table has."""

    first: bool | None = None
    second: bool | None = None
    width: float | None = None
    colour: Sequence[float] | None = None


@dataclass
class Table:
    origin: tuple[float, float]
    widths: list[float]
    heights: list[float]
    texts: list[list[str]]
    merges: list[Merge] = field(default_factory=list[Merge])
    header: bool = False


def invalid(field_name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field_name, reason=reason)


def table_id(node: Node) -> str:
    own = node.value_of("uuid")
    if own:
        return own
    cells = node.find("cells")
    first = next(cells.find_all("table_cell"), None) if cells is not None else None
    return (first.value_of("uuid") if first is not None else None) or ""


def tables(root: Node) -> list[Node]:
    return list(root.find_all("table"))


def find(root: Node, uuid: str) -> Node:
    known = {table_id(n): n for n in tables(root)}
    if uuid not in known:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The sheet has no table {uuid}.",
            what="table",
            name=uuid,
            available=list(known),
        )
    return known[uuid]


def _cells(node: Node) -> list[Node]:
    holder = node.find("cells")
    return [] if holder is None else list(holder.find_all("table_cell"))


def _numbers(node: Node, head: str) -> list[float]:
    found = node.find(head)
    return [] if found is None else [float(a.value) for a in found.atoms()]


def _flag(node: Node | None, head: str) -> bool:
    found = node.find(head) if node is not None else None
    return found is not None and found.get(0) == "yes"


def read(node: Node) -> Table:
    widths = _numbers(node, "column_widths")
    cols = int(node.value_of("column_count") or len(widths) or 1)
    cells = _cells(node)
    rows = max(len(cells) // cols, 1) if cells else 0
    heights = _numbers(node, "row_heights") or [DEFAULT_ROW_HEIGHT] * rows
    texts = [["" for _ in range(cols)] for _ in range(rows)]
    merges: list[Merge] = []
    for i, cell in enumerate(cells[: rows * cols]):
        row, col = divmod(i, cols)
        texts[row][col] = cell.get(0, "") or ""
        span = cell.find("span")
        across, down = (
            (int(span.get_float(0, 1) or 0), int(span.get_float(1, 1) or 0)) if span else (1, 1)
        )
        if across > 1 or down > 1:
            merges.append(Merge(row, col, down, across))
    first = cells[0].find("at") if cells else None
    origin = (
        (first.get_float(0, 0.0) or 0.0, first.get_float(1, 0.0) or 0.0) if first else (0.0, 0.0)
    )
    return Table(origin, widths, heights, texts, merges, _flag(node.find("border"), "header"))


def describe(node: Node) -> dict[str, Any]:
    table = read(node)
    x, y = table.origin
    return {
        "uuid": table_id(node),
        "rows": len(table.texts),
        "cols": len(table.widths),
        "origin": {"x": x, "y": y},
        "column_widths": table.widths,
        "row_heights": table.heights,
        "cells": table.texts,
        "header": table.header,
        "bbox": {
            "x_min": x,
            "y_min": y,
            "x_max": round(x + sum(table.widths), 4),
            "y_max": round(y + sum(table.heights), 4),
        },
        "merged": [m.__dict__ for m in table.merges],
    }


def check(table: Table) -> list[tuple[int, int]]:
    """Refuse a table that cannot be drawn; return covered cells whose text will be dropped."""
    cols = len(table.widths)
    if not cols or not table.texts:
        raise invalid("cells", "A table needs at least one row and one column.", "empty_table")
    if any(len(row) != cols for row in table.texts):
        raise invalid(
            "cells",
            f"Every row needs {cols} cells, one per column width.",
            "ragged_cells" if len({len(r) for r in table.texts}) > 1 else "width_count_mismatch",
        )
    if len(table.heights) != len(table.texts):
        raise invalid(
            "row_heights",
            f"There are {len(table.texts)} rows but {len(table.heights)} row heights.",
            "height_count_mismatch",
        )
    if any(v <= 0 for v in [*table.widths, *table.heights]):
        raise invalid("column_widths", "Widths and heights must be positive.", "bad_size")
    taken: dict[tuple[int, int], Merge] = {}
    dropped: list[tuple[int, int]] = []
    for merge in table.merges:
        inside = (
            merge.rows >= 1
            and merge.cols >= 1
            and merge.row >= 0
            and merge.col >= 0
            and merge.row + merge.rows <= len(table.texts)
            and merge.col + merge.cols <= cols
        )
        if not inside:
            raise invalid(
                "merge", f"The merge {merge.__dict__} leaves the table.", "merge_out_of_range"
            )
        for spot in merge.covers():
            if spot in taken:
                raise invalid("merge", "Merged ranges overlap.", "overlapping_merges")
            taken[spot] = merge
            if spot != (merge.row, merge.col) and table.texts[spot[0]][spot[1]]:
                dropped.append(spot)
    return dropped


def _stroke(lines: Lines, old: Node | None) -> Node:
    stroke = (
        old.copy()
        if old is not None
        else build("stroke", build("width", 0), build("type", sym("solid")))
    )
    if lines.width is not None:
        stroke.set_child("width", lines.width)
    if lines.colour is not None:
        colour = colour_node(lines.colour)
        present = stroke.find("color")
        stroke.replace(present, colour) if present is not None else stroke.append(colour)
    return stroke


def _lines(
    head: str, names: tuple[str, str], lines: Lines, old: Node | None, defaults: tuple[bool, bool]
) -> Node:
    values = (lines.first, lines.second)
    flags = [
        v if v is not None else (_flag(old, n) if old is not None else d)
        for v, n, d in zip(values, names, defaults, strict=True)
    ]
    return build(
        head,
        build(names[0], flags[0]),
        build(names[1], flags[1]),
        _stroke(lines, old.find("stroke") if old is not None else None),
    )


def _effects(style: TextStyle, old: Node | None) -> Node:
    effects = (
        old.copy()
        if old is not None
        else build(
            "effects",
            build("font", build("size", 1.27, 1.27)),
            build("justify", sym("left"), sym("top")),
        )
    )
    font = effects.find("font") or effects.append(build("font"))
    if style.face is not None:
        old_face = font.find("face")
        if old_face is not None:
            font.remove(old_face)
        if style.face:
            font.insert(1, build("face", style.face))
    if style.size is not None:
        font.set_child("size", style.size, style.size)
    for name, value in (("bold", style.bold), ("italic", style.italic)):
        if value is None:
            continue
        present = font.find(name)
        if value:
            font.set_child(name, True)
        elif present is not None:
            font.remove(present)
    if style.justify is not None:
        present = effects.find("justify")
        words = parse_justify(style.justify)
        new = build("justify", *(sym(w) for w in words))
        if present is not None:
            effects.replace(present, new)
        elif words:
            effects.append(new)
    return effects


def build_table(
    table: Table,
    *,
    old: Node | None,
    border: Lines,
    separators: Lines,
    style: TextStyle,
    own_uuid: bool,
) -> Node:
    """The table node; cells and settings that are not changed keep their old nodes."""
    cols = len(table.widths)
    old_cells = _cells(old) if old is not None else []
    old_cols = int(old.value_of("column_count") or 0) if old is not None else 0
    spans: dict[tuple[int, int], tuple[int, int]] = {}
    for merge in table.merges:
        for spot in merge.covers():
            spans[spot] = (0, 0)
        spans[(merge.row, merge.col)] = (merge.cols, merge.rows)
    xs = [table.origin[0] + sum(table.widths[:c]) for c in range(cols)]
    ys = [table.origin[1] + sum(table.heights[:r]) for r in range(len(table.heights))]
    cells: list[Node] = []
    for row, texts in enumerate(table.texts):
        for col, text in enumerate(texts):
            across, down = spans.get((row, col), (1, 1))
            width = sum(table.widths[col : col + max(across, 1)])
            height = sum(table.heights[row : row + max(down, 1)])
            index = row * old_cols + col
            before = old_cells[index] if old_cols == cols and index < len(old_cells) else None
            if before is None and old_cells and old_cols:
                # A grown table: new cells look like the first old one.
                template = old_cells[0]
                effects = _effects(style, template.find("effects"))
                cell_uuid = new_uuid()
            else:
                effects = _effects(style, before.find("effects") if before is not None else None)
                cell_uuid = (before.value_of("uuid") if before is not None else None) or new_uuid()
            cells.append(
                build(
                    "table_cell",
                    "" if (across, down) == (0, 0) else text,
                    build("exclude_from_sim", False),
                    build("at", round(xs[col], 4), round(ys[row], 4), 0),
                    build("size", round(width, 4), round(height, 4)),
                    build("margins", MARGIN, MARGIN, MARGIN, MARGIN),
                    build("span", across, down),
                    build("fill", build("type", sym("none"))),
                    effects,
                    build("uuid", cell_uuid),
                )
            )
    if border.second is None:
        border = Lines(border.first, table.header, border.width, border.colour)
    table_uuid = (old.value_of("uuid") if old is not None else None) or new_uuid()
    return build(
        "table",
        build("column_count", cols),
        _lines(
            "border",
            ("external", "header"),
            border,
            old.find("border") if old else None,
            (True, False),
        ),
        _lines(
            "separators",
            ("rows", "cols"),
            separators,
            old.find("separators") if old else None,
            (True, True),
        ),
        build("column_widths", *(round(w, 4) for w in table.widths)),
        build("row_heights", *(round(h, 4) for h in table.heights)),
        build("uuid", table_uuid) if own_uuid else None,
        build("cells", *cells),
    )


def to_csv(table: Table) -> str:
    """RFC 4180 rows; a merged range keeps its text in its first cell only."""
    covered = {s for m in table.merges for s in m.covers() if s != (m.row, m.col)}
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    for r, row in enumerate(table.texts):
        writer.writerow(["" if (r, c) in covered else text for c, text in enumerate(row)])
    return out.getvalue()


def merges_from(items: Sequence[Mapping[str, int]]) -> list[Merge]:
    return [Merge(m["row"], m["col"], m["rows"], m["cols"]) for m in items]
