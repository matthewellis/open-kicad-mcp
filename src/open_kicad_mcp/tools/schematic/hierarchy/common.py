# SPDX-License-Identifier: Apache-2.0
"""Arguments, results and helpers shared by the sch_hierarchy tools."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, DesignResult, SheetEdit, sheet_path
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, SheetFile
from open_kicad_mcp.kicad.schematic.placement import snap
from open_kicad_mcp.kicad.schematic.sheet_boxes import (
    MIN_SIZE,
    Box,
    LooseEnd,
    Side,
    find_box,
    loose_ends,
)
from open_kicad_mcp.kicad.schematic.sheet_uses import entry_at, on_disk
from open_kicad_mcp.kicad.schematic.symbols import Point, mm
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolOutput

from ..common import SheetEditInput, SheetInput

SheetName = Annotated[str | None, Field(description="Name of the sheet box on this sheet.")]
SheetUuid = Annotated[str | None, Field(description="UUID of the sheet box, instead of its name.")]
EdgeSide = Annotated[Side, Field(description="Edge of the sheet box.")]


class BoxInput(SheetInput):
    sheet_name: SheetName = None
    sheet_uuid: SheetUuid = None


class BoxEditInput(SheetEditInput):
    sheet_name: SheetName = None
    sheet_uuid: SheetUuid = None


class PinPlace(Record):
    name: str
    x: float
    y: float


class SheetPinInfo(PinPlace):
    pin_type: str
    side: Side


class SheetInfo(Record):
    """A sheet box as it was read back from the file."""

    name: str
    file: str
    uuid: str
    x: float
    y: float
    width: float
    height: float
    #: In the first use of the parent sheet.
    page: str
    pins: list[SheetPinInfo]


class DetachedEnd(Record):
    """An end on the parent sheet that met a pin of the box and now meets nothing."""

    kind: Literal["wire", "bus", "label"]
    uuid: str
    x: float
    y: float


class PageInfo(Record):
    sheet_instance_path: str
    page: str


class ReferenceInfo(Record):
    sheet_file: str
    symbol_uuid: str
    sheet_instance_path: str
    reference: str


class DesignOutput(ToolOutput):
    """What a tool returns that can change several files."""

    schematic: str
    changed: bool
    #: Every file that was written; the given sheet alone when nothing changed.
    revisions: dict[str, str]


def pin_info(box: Box) -> list[SheetPinInfo]:
    return [
        SheetPinInfo(name=p.name, pin_type=p.type, side=p.side, x=mm(p.at[0]), y=mm(p.at[1]))
        for p in box.pins
    ]


def sheet_info(box: Box, design: Hierarchy, parent: str) -> SheetInfo:
    entry = entry_at(box.node, parent, design.project_name)
    return SheetInfo(
        name=box.name,
        file=box.file,
        uuid=box.uuid,
        x=mm(box.at[0]),
        y=mm(box.at[1]),
        width=mm(box.size[0]),
        height=mm(box.size[1]),
        page=(entry.value_of("page") if entry is not None else None) or "",
        pins=pin_info(box),
    )


def open_parent(design: DesignEdit, raw: str, expected: str | None) -> SheetEdit:
    return design.sheet(on_disk(sheet_path(design.ctx, raw)), expected)


def uses_of(sheet: SheetEdit) -> list[str]:
    """The paths of every use of a sheet in its design, as instance data names them."""
    for problem in sheet.hierarchy.problems:
        if problem.kind != "sheet_missing":
            sheet.ctx.warn("incomplete_hierarchy", problem.message)
    return [use.uuid_path for use in sheet.hierarchy.uses(sheet.path)]


def child_path(ctx: ToolContext, parent: Path, raw: str, *, field: str = "sheet_file") -> Path:
    """The canonical path of a sheet file that a tool argument names."""
    path = on_disk(resolve_path(raw.replace("\\", "/"), ctx.settings, base=parent.parent))
    if path.suffix != ".kicad_sch":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a .kicad_sch file.",
            field=field,
            reason="unsupported_extension",
        )
    return path


def missing_file(path: Path) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        f"There is no schematic {path.name}.",
        what="file",
        name=path.name,
        path=str(path),
    )


def box_size(width: float, height: float) -> Point:
    size = (snap(width), snap(height))
    for name, value in zip(("width", "height"), size, strict=True):
        if value < MIN_SIZE:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"The {name} of a sheet box must be at least 2.54 mm.",
                field=name,
                reason="out_of_range",
                minimum=2.54,
            )
    return size


def pair(first: float | None, second: float | None, names: tuple[str, str]) -> bool:
    """Whether two arguments that belong together are given."""
    if (first is None) != (second is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Give both {names[0]} and {names[1]}, or neither.",
            field=names[0] if first is None else names[1],
            reason="half_a_pair",
        )
    return first is not None


def settle_pins(sheet: SheetEdit, left: Iterable[Point]) -> list[DetachedEnd]:
    """Run after pins changed. Returns what ended on a pin that ``left`` and is now loose."""
    settled = sheet.settle()
    if settled.wires_split or settled.junctions_added or settled.junctions_removed:
        sheet.ctx.warn(
            "wiring_adjusted",
            f"Wires or junctions beside the moved pins were adjusted: {settled.wires_split} wires "
            f"split, {len(settled.junctions_added)} junctions added and "
            f"{len(settled.junctions_removed)} removed.",
        )
    found = loose_ends(settled.graph, left)
    if found:
        sheet.ctx.warn(
            "detached_wire_ends",
            f"{len(found)} wires or labels met a pin of this sheet box and now end on nothing.",
        )
    return [_detached(end) for end in found]


def _detached(end: LooseEnd) -> DetachedEnd:
    return DetachedEnd(kind=end.kind, uuid=end.uuid, x=mm(end.at[0]), y=mm(end.at[1]))


def warn_overlap(sheet: SheetEdit, box: Box) -> None:
    (x, y), (width, height) = box.at, box.size
    for other in sheet.root.find_all("sheet"):
        (ox, oy), (ow, oh) = Box(other).at, Box(other).size
        beside = x >= ox + ow or ox >= x + width or y >= oy + oh or oy >= y + height
        if other is not box.node and not beside:
            sheet.ctx.warn("sheets_overlap", f"The box overlaps {Box(other).name}.")


def after(result: DesignResult[Any], sheet: SheetEdit) -> SheetFile:
    """The sheet as written, or as it was when the edit did not change it."""
    saved = SheetFile(sheet.path, sheet.document, sheet.revision)
    return result.changed.get(sheet.path, saved)


def box_after(result: DesignResult[Any], sheet: SheetEdit, uuid: str) -> Box:
    return find_box(after(result, sheet).root, None, uuid)


def revisions(result: DesignResult[Any], sheet: SheetEdit) -> dict[str, str]:
    changed = {str(path): file.revision for path, file in result.changed.items()}
    return changed or {str(sheet.path): sheet.revision}
