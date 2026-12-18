# SPDX-License-Identifier: Apache-2.0
"""``import_graphics``: DXF or SVG drawings as graphics of a board, sheet or footprint."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, edit_board, item_id
from open_kicad_mcp.kicad.board.annotations import require_live_10
from open_kicad_mcp.kicad.board.groups import new_group
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.schemas import XY
from open_kicad_mcp.kicad.documents import new_uuid
from open_kicad_mcp.kicad.footprint_edit import AFTER_GRAPHICS, FootprintFile
from open_kicad_mcp.kicad.footprint_items import XY as FootprintXY  # noqa: N811 - a class
from open_kicad_mcp.kicad.footprint_items import (
    Arc,
    Circle,
    Line,
    Polygon,
    check_layer,
    shape_node,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.sexpr import Node, build, read_bytes, sym
from open_kicad_mcp.kicad.vector_import import (
    MAX_FILE_BYTES,
    Drawing,
    Placed,
    Shape,
    place,
    read_dxf,
    read_svg,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

_BOARD, _SHEET, _FOOTPRINT = ".kicad_pcb", ".kicad_sch", ".kicad_mod"


class ImportGraphicsInput(ToolInput):
    target: Annotated[str, Field(description=".kicad_pcb, .kicad_sch or .kicad_mod file.")]
    source: Annotated[str, Field(description=".dxf or .svg file.")]
    layer: Annotated[
        str | None, Field(description="Needed for a board or footprint; Edge.Cuts is allowed.")
    ] = None
    scale: Annotated[
        float, Field(gt=0, le=10_000, allow_inf_nan=False, description="After unit conversion.")
    ] = 1.0
    dxf_units: Annotated[
        Literal["mm", "cm", "inch", "mil", "auto"],
        Field(description="auto: the file's $INSUNITS, else mm."),
    ] = "auto"
    origin: Annotated[XY | None, Field(description="Where the source origin lands, mm.")] = None
    placement: Annotated[
        Literal["origin", "fit_at"],
        Field(description="fit_at: the drawing's top left corner goes to origin."),
    ] = "origin"
    line_width: Annotated[
        float | None,
        Field(gt=0, le=100, allow_inf_nan=False, description="Default 0.1, 0.15 on a sheet."),
    ] = None
    as_: Annotated[
        Literal["lines", "polygons"],
        Field(alias="as", description="polygons: closed paths become filled polygons."),
    ] = "lines"
    dxf_layers: Annotated[
        list[str] | None, Field(min_length=1, description="Only these DXF layers.")
    ] = None
    group: Annotated[
        bool, Field(description="Board and sheet: put the new items in one new group.")
    ] = True
    expected_revision: str | None = None


class Counts(Record):
    lines: int = 0
    arcs: int = 0
    circles: int = 0
    polygons: int = 0
    beziers: int = 0


class Skipped(Record):
    entity: str
    reason: str
    count: int


class Bbox(Record):
    x: float
    y: float
    width: float
    height: float


class ImportGraphicsOutput(ToolOutput):
    target: str
    counts: Counts
    skipped: list[Skipped]
    bbox: Annotated[Bbox, Field(description="Of the imported items, mm.")]
    group_uuid: str | None
    uuids: list[str]
    revision: str
    changed: bool
    source: Annotated[Literal["live", "file"] | None, Field(description="Board targets only.")] = (
        None
    )
    fallback_reason: dict[str, str] | None = None
    undo: dict[str, Any] | None = None
    saved: bool | None = None


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _read(args: ImportGraphicsInput, ctx: ToolContext) -> Drawing:
    path = resolve_path(args.source, ctx.settings)
    suffix = path.suffix.lower()
    if suffix not in (".dxf", ".svg"):
        raise _bad("source", "unsupported_format", "The source must be a .dxf or .svg file.")
    if not path.is_file():
        raise OkmError(ErrorKind.NOT_FOUND, f"No such file: {path}", what="source", path=str(path))
    if path.stat().st_size > MAX_FILE_BYTES:
        raise _bad("source", "file_too_large", "The source file is larger than 32 MiB.")
    data = read_bytes(path)
    if suffix == ".svg":
        if args.dxf_layers is not None:
            raise _bad("dxf_layers", "not_a_dxf", "dxf_layers applies to DXF files only.")
        return read_svg(data)
    return read_dxf(data, args.dxf_units, args.dxf_layers)


def _count(shapes: list[Shape]) -> Counts:
    counts = Counts()
    for shape in shapes:
        name = {"line": "lines", "arc": "arcs", "circle": "circles", "poly": "polygons"}
        setattr(counts, name[shape.kind], getattr(counts, name[shape.kind]) + 1)
    return counts


# Boards -----------------------------------------------------------------------------------------


def _board_facts(shape: Shape, layer: str, width: float) -> tuple[str, dict[str, Any]]:
    common: dict[str, Any] = {"layer": layer, "width": width}
    filled = shape.filled and layer != EDGE
    if shape.kind == "line":
        start, end = shape.points
        return "line", {**common, "start": start, "end": end}
    if shape.kind == "arc":
        start, mid, end = shape.points
        return "arc", {**common, "start": start, "mid": mid, "end": end}
    if shape.kind == "circle":
        return "circle", {
            **common,
            "center": shape.points[0],
            "radius": shape.radius,
            "fill": filled,
        }
    return "poly", {**common, "points": shape.points, "fill": filled}


async def _to_board(
    args: ImportGraphicsInput, ctx: ToolContext, placed: Placed, name: str
) -> dict[str, Any]:
    assert args.layer is not None
    width = args.line_width or 0.1

    def plan(edit: BoardEdit) -> tuple[list[Node], Node | None]:
        layer = edit.board.layers.resolve(args.layer or "")
        if args.group:
            require_live_10(edit, "ipc_groups", "groups")
        nodes = [edit.create(*_board_facts(s, layer, width)) for s in placed.shapes]
        group = None
        if args.group and not edit.live:
            group = edit.add(new_group(name, [item_id(n) or "" for n in nodes]))
        return nodes, group

    result = await edit_board(
        ctx,
        args.target,
        plan,
        operation="import_graphics",
        expected_revision=args.expected_revision,
    )
    nodes, group = result.value
    uuids = [item_id(n) or "" for n in nodes]
    fields = result.fields()
    if args.group and result.source == "live" and uuids:
        # KiCad 10.0.6 refuses a group whose members are in the same commit ("no overlapping
        # layers with the board"), so the group is a second commit and a second undo step.
        try:
            grouped = await edit_board(
                ctx,
                args.target,
                lambda edit: edit.add(new_group(name, uuids)),
                operation="import_graphics",
            )
        except OkmError as exc:
            ctx.warn(
                "group_not_created",
                f"The drawing was imported but KiCad did not group it: {exc.message}",
            )
        else:
            group = grouped.value
            steps = result.undo_steps + grouped.undo_steps
            fields = {**grouped.fields(), "undo": {"steps": steps}}
    return {
        "uuids": uuids,
        "group_uuid": None if group is None else item_id(group),
        **fields,
    }


# Schematics -------------------------------------------------------------------------------------


def _mm(value: float) -> float:
    return round(value, 4)


def _xy(head: str, point: tuple[float, float]) -> Node:
    return build(head, _mm(point[0]), _mm(point[1]))


def _sheet_node(shape: Shape, width: float) -> Node:
    stroke = build("stroke", build("width", width), build("type", sym("default")))
    fill = build("fill", build("type", sym("outline" if shape.filled else "none")))
    if shape.kind == "arc":
        start, mid, end = shape.points
        return build("arc", _xy("start", start), _xy("mid", mid), _xy("end", end), stroke, fill)
    if shape.kind == "circle":
        center = shape.points[0]
        return build(
            "circle", _xy("center", center), build("radius", _mm(shape.radius)), stroke, fill
        )
    corners = [_xy("xy", p) for p in shape.points]
    if shape.kind == "poly":
        corners.append(_xy("xy", shape.points[0]))
    return build("polyline", build("pts", *corners), stroke, fill)


async def _to_sheet(
    args: ImportGraphicsInput, ctx: ToolContext, placed: Placed, name: str
) -> dict[str, Any]:
    if args.layer is not None:
        raise _bad("layer", "not_applicable", "A schematic has no layers; leave layer out.")
    width = args.line_width or 0.15

    def plan(edit: SheetEdit) -> tuple[list[Node], Node | None]:
        if args.group:
            edit.info.require("fmt_groups_sch")
        nodes = [edit.add(_sheet_node(s, width)) for s in placed.shapes]
        group = None
        if args.group:
            uuids = [n.value_of("uuid") or "" for n in nodes]
            group = edit.add(
                build("group", name, build("uuid", new_uuid()), build("members", *uuids))
            )
        return nodes, group

    result = await edit_schematic(ctx, args.target, plan, expected_revision=args.expected_revision)
    nodes, group = result.value
    return {
        "uuids": [n.value_of("uuid") or "" for n in nodes],
        "group_uuid": None if group is None else group.value_of("uuid"),
        "revision": result.sheet.revision,
        "changed": result.changed,
    }


# Footprints -------------------------------------------------------------------------------------


def _footprint_node(shape: Shape, layer: str, width: float) -> Node:
    def xy(point: tuple[float, float]) -> FootprintXY:
        return FootprintXY(x=round(point[0], 6), y=round(point[1], 6))

    fill: Literal["none", "solid"] = "solid" if shape.filled and layer != EDGE else "none"
    if shape.kind == "line":
        start, end = shape.points
        item: Any = Line(type="line", start=xy(start), end=xy(end), stroke_width=width)
    elif shape.kind == "arc":
        start, mid, end = shape.points
        item = Arc(type="arc", start=xy(start), mid=xy(mid), end=xy(end), stroke_width=width)
    elif shape.kind == "circle":
        item = Circle(
            type="circle",
            center=xy(shape.points[0]),
            radius=round(shape.radius, 6),
            stroke_width=width,
            fill=fill,
        )
    else:
        points = [xy(p) for p in shape.points]
        item = Polygon(type="poly", points=points, stroke_width=width, fill=fill)
    return shape_node(item, layer)


def _to_footprint(args: ImportGraphicsInput, ctx: ToolContext, placed: Placed) -> dict[str, Any]:
    assert args.layer is not None
    check_layer(args.layer, "layer")
    path = resolve_path(args.target, ctx.settings)
    file = FootprintFile.open(path, args.expected_revision)
    if args.layer.startswith("In"):
        file.info.require("fmt_fp_inner_layers")
    width = args.line_width or 0.1
    nodes = [_footprint_node(s, args.layer, width) for s in placed.shapes]
    file.add(nodes, before=AFTER_GRAPHICS)
    changed = file.save(ctx.settings.lock_dir, ctx.settings.backup_policy)
    return {
        "uuids": [n.value_of("uuid") or "" for n in nodes],
        "group_uuid": None,
        "revision": file.revision,
        "changed": changed,
    }


async def import_graphics(args: ImportGraphicsInput, ctx: ToolContext) -> ImportGraphicsOutput:
    suffix = Path(args.target).suffix.lower()
    if suffix not in (_BOARD, _SHEET, _FOOTPRINT):
        raise _bad(
            "target", "unsupported_target", "The target must be a board, sheet or footprint."
        )
    if suffix != _SHEET and args.layer is None:
        raise _bad("layer", "missing_layer", "Give the layer to draw on.")
    drawing = _read(args, ctx)
    for code, message in drawing.notes:
        ctx.warn(code, message)
    origin = (0.0, 0.0) if args.origin is None else args.origin.point
    placed = place(
        drawing,
        scale=args.scale,
        origin=origin,
        fit_at=args.placement == "fit_at",
        polygons=args.as_ == "polygons",
    )
    name = Path(args.source).stem
    if suffix == _BOARD:
        written = await _to_board(args, ctx, placed, name)
    elif suffix == _SHEET:
        written = await _to_sheet(args, ctx, placed, name)
    else:
        written = _to_footprint(args, ctx, placed)
    box = placed.box
    return ImportGraphicsOutput(
        target=args.target,
        counts=_count(placed.shapes),
        skipped=[
            Skipped(entity=entity, reason=reason, count=count)
            for (entity, reason), count in sorted(drawing.skipped.items())
        ],
        bbox=Bbox(
            x=round(box.x_min, 6),
            y=round(box.y_min, 6),
            width=round(box.width, 6),
            height=round(box.height, 6),
        ),
        **written,
    )
