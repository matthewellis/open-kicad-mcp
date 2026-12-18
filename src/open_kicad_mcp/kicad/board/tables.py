# SPDX-License-Identifier: Apache-2.0
"""Board tables, written or generated from the board (A-INV-PCB-06).

A board table is laid out as a schematic one: column widths, row heights, then every cell in
row-major order, and a merged cell spans several, the cells it covers keeping a span of zero.
Each cell is a text box with its corners and layer. Only the KiCad 10 format has an id on the
table itself, and only KiCad 10.0.7's API carries tables, so tables are written to closed boards.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from open_kicad_mcp.errors import ErrorKind, OkmError

from ..documents import new_uuid
from ..footprint_items import effects_node
from ..schematic.tables import Merge, Table, check, merges_from, to_csv
from ..sexpr import Node, build, sym
from .items import Facts, ItemKind, is_locked, is_yes, register_kind
from .layers import is_back
from .measure import text_box
from .model import BoardDoc
from .stackup import general_thickness, read_stackup
from .statistics import Counted

__all__ = ["Merge", "Table", "check", "merges_from", "to_csv"]

Content = Literal["custom", "stackup", "board_characteristics", "drill_table"]
Units = Literal["mm", "mils", "inch"]

MARGIN = 0.5
#: Stroke thickness of KiCad's default text, as a share of the text size.
_THICKNESS = 0.15
_UNITS: dict[str, tuple[float, int]] = {"mm": (1.0, 3), "mils": (0.0254, 1), "inch": (25.4, 4)}


@dataclass
class Look:
    layer: str
    text_size: float = 1.5
    external: bool = True
    header: bool = True
    rows: bool = True
    cols: bool = True
    width: float = 0.1


# Reading ------------------------------------------------------------------------------------------


def _cells(node: Node) -> list[Node]:
    holder = node.find("cells")
    return [] if holder is None else list(holder.find_all("table_cell"))


def _numbers(node: Node, head: str) -> list[float]:
    found = node.find(head)
    return [] if found is None else [float(a.value) for a in found.atoms()]


def read(node: Node) -> Table:
    widths = _numbers(node, "column_widths")
    cols = int(node.value_of("column_count") or len(widths) or 1)
    cells = _cells(node)
    rows = len(cells) // cols
    heights = _numbers(node, "row_heights")
    texts = [["" for _ in range(cols)] for _ in range(rows)]
    merges: list[Merge] = []
    for i, cell in enumerate(cells[: rows * cols]):
        row, col = divmod(i, cols)
        texts[row][col] = cell.get(0, "") or ""
        span = cell.find("span")
        across = int(span.get_float(0, 1) or 0) if span is not None else 1
        down = int(span.get_float(1, 1) or 0) if span is not None else 1
        if across > 1 or down > 1:
            merges.append(Merge(row, col, down, across))
    start = cells[0].find("start") if cells else None
    origin = (start.get_float(0) or 0.0, start.get_float(1) or 0.0) if start else (0.0, 0.0)
    border = node.find("border")
    return Table(origin, widths, heights, texts, merges, is_yes(border, "header"))


def look_of(node: Node) -> Look:
    border, separators = node.find("border"), node.find("separators")
    cells = _cells(node)
    font = cells[0].find("effects") if cells else None
    size = font.find("font") if font is not None else None
    height = size.find("size") if size is not None else None
    stroke = border.find("stroke") if border is not None else None
    return Look(
        layer=node.value_of("layer") or "Cmts.User",
        text_size=(height.get_float(0) if height is not None else None) or 1.5,
        external=is_yes(border, "external"),
        header=is_yes(border, "header"),
        rows=is_yes(separators, "rows"),
        cols=is_yes(separators, "cols"),
        width=float(stroke.value_of("width") or 0.1) if stroke is not None else 0.1,
    )


def _facts(node: Node) -> Facts:
    table = read(node)
    return {
        "type": "table",
        "layer": node.value_of("layer") or "",
        "locked": is_locked(node),
        "origin": table.origin,
        "column_widths": table.widths,
        "row_heights": table.heights,
        "cells": table.texts,
        "merged": [m.__dict__ for m in table.merges],
        "header": table.header,
    }


def _write(node: Node, facts: Facts) -> None:
    if "layer" in facts:
        node.set_child("layer", facts["layer"])


#: No ``message``: KiCad 10.0.6's API has no table type, so live edits are refused.
TABLE = register_kind(
    ItemKind("table", "table", read=_facts, write=_write, writable=frozenset({"type", "layer"}))
)


def tables_of(board: BoardDoc) -> list[Node]:
    return [n for n in board.root.nodes() if n.head == "table"]


def find(board: BoardDoc, uuid: str) -> Node:
    known = {n.value_of("uuid"): n for n in tables_of(board)}
    if uuid not in known:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no table {uuid}.",
            what="table",
            name=uuid,
            available=[k for k in known if k],
        )
    return known[uuid]


def describe(node: Node) -> dict[str, Any]:
    table = read(node)
    return {
        "uuid": node.value_of("uuid") or "",
        "rows": len(table.texts),
        "cols": len(table.widths),
        "origin": {"x": table.origin[0], "y": table.origin[1]},
        "column_widths": table.widths,
        "row_heights": table.heights,
        "cells": table.texts,
        "merged": [m.__dict__ for m in table.merges],
        "header": table.header,
        "layer": node.value_of("layer") or "",
    }


# Writing ------------------------------------------------------------------------------------------


def auto_sizes(
    texts: list[list[str]], merges: list[Merge], size: float
) -> tuple[list[float], list[float]]:
    """Column widths and row heights that fit the text, with the cell margins (A-INV-PCB-11)."""
    covered = {s for m in merges for s in m.covers()}
    thickness = size * _THICKNESS
    cols = max((len(r) for r in texts), default=0)
    widths, heights = [1.0] * cols, [1.0] * len(texts)
    for r, row in enumerate(texts):
        for c, text in enumerate(row):
            box = text_box(text or " ", (0, 0), size, thickness, "left", 0)
            heights[r] = max(heights[r], box.y_max - box.y_min + 2 * MARGIN)
            if (r, c) not in covered:
                widths[c] = max(widths[c], box.x_max - box.x_min + 2 * MARGIN)
    return [round(w, 2) for w in widths], [round(h, 2) for h in heights]


def build_table(table: Table, look: Look, uuid: str | None = None) -> Node:
    """A complete table node. ``table`` has passed :func:`check`."""
    cols = len(table.widths)
    spans: dict[tuple[int, int], tuple[int, int]] = {}
    for merge in table.merges:
        for spot in merge.covers():
            spans[spot] = (0, 0)
        spans[(merge.row, merge.col)] = (merge.cols, merge.rows)
    xs = [round(table.origin[0] + sum(table.widths[:c]), 4) for c in range(cols)]
    ys = [round(table.origin[1] + sum(table.heights[:r]), 4) for r in range(len(table.heights))]
    justify = ["left", "top", *(["mirror"] if is_back(look.layer) else [])]
    cells: list[Node] = []
    for row, texts in enumerate(table.texts):
        for col, text in enumerate(texts):
            across, down = spans.get((row, col), (1, 1))
            width = sum(table.widths[col : col + max(across, 1)])
            height = sum(table.heights[row : row + max(down, 1)])
            cells.append(
                build(
                    "table_cell",
                    "" if (across, down) == (0, 0) else text,
                    build("start", xs[col], ys[row]),
                    build("end", round(xs[col] + width, 4), round(ys[row] + height, 4)),
                    build("margins", MARGIN, MARGIN, MARGIN, MARGIN),
                    build("span", across, down),
                    build("layer", look.layer),
                    build("uuid", new_uuid()),
                    effects_node(
                        look.text_size, round(look.text_size * _THICKNESS, 4), justify=justify
                    ),
                )
            )

    def stroke() -> Node:
        return build("stroke", build("width", look.width), build("type", sym("solid")))

    return build(
        "table",
        build("column_count", cols),
        build("uuid", uuid or new_uuid()),
        build("layer", look.layer),
        build("border", build("external", look.external), build("header", look.header), stroke()),
        build("separators", build("rows", look.rows), build("cols", look.cols), stroke()),
        build("column_widths", *(round(w, 4) for w in table.widths)),
        build("row_heights", *(round(h, 4) for h in table.heights)),
        build("cells", *cells),
    )


def replace_contents(node: Node, new: Node) -> None:
    """Make ``node`` the table ``new`` describes, in place, so its id and place stay."""
    for child in list(node.nodes()):
        node.remove(child)
    for child in new.nodes():
        node.append(child.copy())


# Generated contents (A-INV-PCB-06) ----------------------------------------------------------------


def _length(value: float | None, units: str) -> str:
    if value is None:
        return ""
    scale, places = _UNITS[units]
    return f"{value / scale:.{places}f}"


def _number(value: float | None) -> str:
    return "" if value is None else f"{value:g}"


def _yes(value: bool | None) -> str:
    return "" if value is None else "Yes" if value else "No"


def generate(
    board: BoardDoc, content: Content, units: Units, project: Mapping[str, Any]
) -> list[list[str]]:
    """The cells of a generated table, header first. The same board gives the same cells."""
    if content == "stackup":
        return _stackup(board, units)
    if content == "drill_table":
        return _drills(board, units)
    return _characteristics(board, units, project)


def _stackup(board: BoardDoc, units: str) -> list[list[str]]:
    stackup = read_stackup(board.root)
    if stackup is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "The board file has no stackup section.",
            what="stackup",
            hint="Open Board Setup > Physical Stackup in KiCad once and save to create it.",
        )
    rows = [["Layer", "Type", "Material", f"Thickness ({units})", "εr", "Loss tangent", "Colour"]]
    for row in stackup.rows:
        ply = row.plies[0] if row.plies else None
        rows.append(
            [
                row.user_name or row.name,
                row.type,
                (ply.material if ply else None) or "",
                _length(row.thickness, units),
                _number(ply.epsilon_r if ply else None),
                _number(ply.loss_tangent if ply else None),
                (row.node.value_of("color") if row.node is not None else None) or "",
            ]
        )
    rows.append(["Total", "", "", _length(stackup.thickness, units), "", "", ""])
    return rows


def _drills(board: BoardDoc, units: str) -> list[list[str]]:
    rows = [[f"Diameter ({units})", "Shape", "Plated", "Count", "Layers"]]
    for hole in Counted(board, exclude_footprints_without_pads=False).drill_table():
        size = _length(hole["diameter"], units)
        if hole["length"] is not None:
            size = f"{size} × {_length(hole['length'], units)}"
        rows.append(
            [
                size,
                hole["shape"],
                _yes(hole["plated"]),
                str(hole["count"]),
                "-".join(hole["layers"]),
            ]
        )
    return rows


def _smallest(project: Mapping[str, Any], class_key: str, rule_key: str) -> float | None:
    settings = project.get("net_settings")
    classes = settings.get("classes") if isinstance(settings, dict) else None
    values = [
        float(c[class_key])
        for c in (classes if isinstance(classes, list) else [])
        if isinstance(c, dict) and isinstance(c.get(class_key), int | float)
    ]
    rules = project.get("board", {}).get("design_settings", {}).get("rules", {})
    rule = rules.get(rule_key) if isinstance(rules, dict) else None
    if isinstance(rule, int | float) and rule > 0:
        values.append(float(rule))
    return min(values, default=None)


def _characteristics(board: BoardDoc, units: str, project: Mapping[str, Any]) -> list[list[str]]:
    stackup = read_stackup(board.root)
    section = board.root.find("setup")
    section = section.find("stackup") if section is not None else None
    box = board.outline_box()
    size = (
        f"{_length(box.x_max - box.x_min, units)} × {_length(box.y_max - box.y_min, units)}"
        if box is not None
        else ""
    )
    thickness = (stackup.thickness if stackup else None) or general_thickness(board.root)
    counted = Counted(board, exclude_footprints_without_pads=False)
    return [
        ["Characteristic", f"Value ({units})"],
        ["Copper layer count", str(len(board.layers.copper))],
        ["Board thickness", _length(thickness, units)],
        ["Min track width", _length(_smallest(project, "track_width", "min_track_width"), units)],
        ["Min clearance", _length(_smallest(project, "clearance", "min_clearance"), units)],
        ["Min hole size", _length(counted.minima()["min_drill"], units)],
        ["Copper finish", (stackup.finish if stackup else None) or "None"],
        ["Castellated pads", _yes(section is not None and is_yes(section, "castellated_pads"))],
        ["Plated board edge", _yes(stackup.edge_plating if stackup else False)],
        ["Impedance control", _yes(stackup.impedance_controlled if stackup else False)],
        ["Board size", size],
    ]
