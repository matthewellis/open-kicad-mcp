# SPDX-License-Identifier: Apache-2.0
"""convert_image: a picture as a symbol, footprint, drawing-sheet logo or PostScript file.

Tracing is A-LIB-14; the outputs follow A-INV-LIB-07.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.geometry import Point
from open_kicad_mcp.kicad.footprint_items import is_inner
from open_kicad_mcp.kicad.footprint_new import image_footprint
from open_kicad_mcp.kicad.formats import FormatInfo, inspect
from open_kicad_mcp.kicad.libraries import Libraries
from open_kicad_mcp.kicad.library_edit import library_revision, property_node
from open_kicad_mcp.kicad.safety import current_revision, write_document
from open_kicad_mcp.kicad.sexpr import Document, Node, build, parse, read_bytes, sym
from open_kicad_mcp.kicad.tracing import RASTER_FORMATS, Tracing, load_image, trace
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring import already_there, commit, target_library
from .authoring_footprints import _major, _publish, _refuse_existing, _target  # pyright: ignore[reportPrivateUsage]
from .common import library_tool

OutputKind = Literal["symbol", "footprint", "drawing_sheet", "postscript"]
Corner = Literal["lt", "lb", "rt", "rb"]
#: The drawing-sheet format of KiCad 8 to 10.
WKS_VERSION = 20231118
MM_TO_PT = 72 / 25.4
LAYERS = (
    *("F.SilkS", "B.SilkS", "F.Mask", "B.Mask", "F.Cu", "B.Cu", "F.Fab", "B.Fab"),
    *("F.Adhes", "B.Adhes", "F.Paste", "B.Paste", "F.CrtYd", "B.CrtYd", "Dwgs.User"),
    *("Cmts.User", "Eco1.User", "Eco2.User", "Margin"),
)


class Size(Record):
    width: Annotated[float | None, Field(gt=0, le=2000, description="mm")] = None
    height: Annotated[float | None, Field(gt=0, le=2000, description="mm")] = None
    dpi: Annotated[
        float | None, Field(gt=0, le=100000, description="Use the pixel size at this resolution.")
    ] = None


class Position(Record):
    x: float = 0
    y: float = 0
    corner: Corner = "lt"


class ConvertImageInput(ToolInput):
    image: Annotated[
        str, Field(description="PNG, JPEG, BMP, GIF (first frame) or TIFF, told by content.")
    ]
    output_kind: OutputKind
    target: Annotated[
        str,
        Field(
            description="symbol: .kicad_sym (created if missing); footprint: .pretty; "
            "drawing_sheet: .kicad_wks; postscript: .ps."
        ),
    ]
    name: Annotated[str | None, Field(description="Symbol or footprint name.")] = None
    size: Annotated[
        Size, Field(description="mm, or dpi. With lock_aspect give only one of width and height.")
    ]
    lock_aspect: bool = True
    threshold: Annotated[int, Field(ge=0, le=255)] = 128
    negative: Annotated[bool, Field(description="Light pixels are ink.")] = False
    layer: Annotated[
        str | None,
        Field(description="Footprint only. Default F.SilkS; back layers mirror the picture."),
    ] = None
    position: Annotated[
        Position | None,
        Field(description="Drawing sheet only: the anchor and the page corner it is from."),
    ] = None
    append: Annotated[bool, Field(description="Drawing sheet only: add to an existing file.")] = (
        False
    )
    overwrite: Annotated[bool, Field(description="Replace an existing item or file.")] = False


class ConvertImageOutput(ToolOutput):
    output_kind: OutputKind
    path: str
    name: str | None
    width: float
    height: float
    polygon_count: int
    vertex_count: int
    revision: str
    changed: bool


def _invalid(message: str, field: str, reason: str = "invalid_value") -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _check(args: ConvertImageInput) -> None:
    kind = args.output_kind
    if args.layer is not None and kind != "footprint":
        raise _invalid("`layer` is only for footprint output.", "layer", "not_applicable")
    if (args.position is not None or args.append) and kind != "drawing_sheet":
        field = "position" if args.position is not None else "append"
        raise _invalid(f"`{field}` is only for drawing_sheet output.", field, "not_applicable")
    if kind in ("symbol", "footprint") and not args.name:
        raise _invalid(f"A {kind} needs a `name`.", "name", "missing")
    size = args.size
    given = [v for v in (size.width, size.height, size.dpi) if v is not None]
    if not given:
        raise _invalid("Give size.width, size.height or size.dpi.", "size", "missing")
    if size.dpi is not None and len(given) > 1:
        raise _invalid("size.dpi goes alone.", "size", "conflicting")
    if args.lock_aspect and size.width is not None and size.height is not None:
        raise _invalid("With lock_aspect give only one of width and height.", "size", "conflicting")
    suffixes = {"symbol": ".kicad_sym", "drawing_sheet": ".kicad_wks", "postscript": ".ps"}
    if kind in suffixes and not args.target.endswith(suffixes[kind]):
        raise _invalid(
            f"For {kind} output the target ends in {suffixes[kind]}.", "target", "wrong_suffix"
        )
    if kind == "footprint":
        layer = args.layer or "F.SilkS"
        if layer not in LAYERS and not layer.startswith("User.") and not is_inner(layer):
            raise _invalid(f"A picture cannot go on {layer}.", "layer", "unsupported_layer")


def _traced(args: ConvertImageInput, source: Path, mirror: bool) -> Tracing:
    image = load_image(source, formats=RASTER_FORMATS)
    size = args.size
    if size.dpi is not None:
        width = image.width / size.dpi * 25.4
    elif size.width is not None:
        width = size.width
    else:
        assert size.height is not None
        width = size.height * image.width / image.height
    drawn = trace(
        image,
        width,
        threshold=args.threshold,
        invert=args.negative,
        mirror=mirror,
        crop=False,
    )
    if size.height is not None and size.width is not None and drawn.height:
        scale = size.height / drawn.height
        polygons = [[(x, round(y * scale, 6)) for x, y in ring] for ring in drawn.polygons]
        return Tracing(polygons, drawn.width, round(size.height, 6))
    return drawn


# Symbol


def _symbol(name: str, drawing: Tracing, info: FormatInfo) -> Node:
    """A logo symbol: graphics only, kept out of the BOM and off the board (A-INV-LIB-07)."""
    half = drawing.height / 2
    shapes = [
        build(
            "polyline",
            build("pts", *(build("xy", x, round(-y, 6)) for x, y in ring)),
            build("stroke", build("width", 0), build("type", sym("default"))),
            build("fill", build("type", sym("outline"))),
        )
        for ring in drawing.polygons
    ]
    return build(
        "symbol",
        name,
        build("exclude_from_sim", True),
        build("in_bom", False),
        build("on_board", False),
        property_node(info, "Reference", "#LOGO", 0, round(half + 1.27, 4), hidden=True),
        property_node(info, "Value", name, 0, round(-half - 1.27, 4), hidden=True),
        property_node(info, "Footprint", "", 0, 0, hidden=True),
        property_node(info, "Datasheet", "", 0, 0, hidden=True),
        build("symbol", f"{name}_0_1", *shapes),
        build("embedded_fonts", False) if info.supports("embedded_files") else None,
    )


def _write_symbol(
    args: ConvertImageInput, drawing: Tracing, ctx: ToolContext
) -> tuple[Path, str, bool]:
    edit, _ = target_library(args.target, "target", ctx, None)
    name = args.name or ""
    if name in edit and not args.overwrite:
        raise already_there(name, edit.path, "name")
    document = edit.document_of(name)
    edit.put(_symbol(name, drawing, inspect(document)), document)
    changed = commit(ctx, edit.path, edit.changes(), "convert_image")
    return edit.path, library_revision(edit.path), changed


# Drawing sheet


def _sheet_polygon(drawing: Tracing, position: Position) -> Node:
    """One polygon item. Points go right and down from its anchor, which sits so that the
    picture lies inside the page from the chosen corner."""
    w, h = drawing.width / 2, drawing.height / 2
    right, bottom = position.corner[0] == "r", position.corner[1] == "b"
    dx, dy = (-w if right else w), (-h if bottom else h)
    return build(
        "polygon",
        build("name", ""),
        build("pos", position.x, position.y, sym(f"{position.corner}corner")),
        build("rotate", 0),
        build("linewidth", 0),
        *(
            build("pts", *(build("xy", round(x + dx, 4), round(y + dy, 4)) for x, y in ring))
            for ring in drawing.polygons
        ),
    )


def _sheet_bytes(path: Path, polygon: Node, append: bool, overwrite: bool) -> bytes:
    if path.exists():
        if append:
            document = parse(read_bytes(path), path=path)
            if document.root.head not in ("kicad_wks", "page_layout"):
                raise _invalid(f"{path.name} is not a drawing sheet.", "target", "wrong_file_type")
            document.root.append(polygon)
            return document.to_bytes()
        if not overwrite:
            _refuse_existing(path, False)
    setup = build(
        "setup",
        build("textsize", 1.5, 1.5),
        build("linewidth", 0.15),
        build("textlinewidth", 0.15),
        build("left_margin", 10),
        build("right_margin", 10),
        build("top_margin", 10),
        build("bottom_margin", 10),
    )
    root = build(
        "kicad_wks",
        build("version", WKS_VERSION),
        build("generator", "open_kicad_mcp"),
        setup,
        polygon,
    )
    return Document(root).to_bytes()


# PostScript


def _postscript(drawing: Tracing) -> bytes:
    """One page the size of the picture, one even-odd filled path per outline."""
    w, h = drawing.width * MM_TO_PT, drawing.height * MM_TO_PT

    def at(point: Point) -> str:
        x = (point[0] + drawing.width / 2) * MM_TO_PT
        y = h - (point[1] + drawing.height / 2) * MM_TO_PT
        return f"{x:.3f} {y:.3f}"

    lines = [
        "%!PS-Adobe-3.0",
        "%%Creator: open-kicad-mcp",
        f"%%BoundingBox: 0 0 {round(w + 0.5)} {round(h + 0.5)}",
        f"%%HiResBoundingBox: 0 0 {w:.3f} {h:.3f}",
        "%%LanguageLevel: 2",
        "%%Pages: 1",
        "%%EndComments",
        "%%Page: 1 1",
        f"<< /PageSize [{w:.3f} {h:.3f}] >> setpagedevice",
        "0 setgray",
    ]
    for ring in drawing.polygons:
        lines.append(f"newpath {at(ring[0])} moveto")
        lines += [f"{at(point)} lineto" for point in ring[1:]]
        lines.append("closepath eofill")
    lines += ["showpage", "%%EOF", ""]
    return "\n".join(lines).encode("ascii")


def _write_file(path: Path, data: bytes, ctx: ToolContext, *, replace: bool) -> str:
    before = current_revision(path) if path.exists() else None
    if before is not None and not replace:
        _refuse_existing(path, False)
    return write_document(
        path,
        data,
        lock_dir=ctx.settings.lock_dir,
        expected_revision=before,
        must_not_exist=before is None,
        backup=ctx.settings.backup_policy,
    )


def _result(
    args: ConvertImageInput, path: Path, drawing: Tracing, revision: str, changed: bool
) -> ConvertImageOutput:
    rings: Sequence[Sequence[Point]] = drawing.polygons
    return ConvertImageOutput(
        output_kind=args.output_kind,
        path=str(path),
        name=args.name,
        width=drawing.width,
        height=drawing.height,
        polygon_count=len(rings),
        vertex_count=sum(map(len, rings)),
        revision=revision,
        changed=changed,
    )


async def convert_image(args: ConvertImageInput, ctx: ToolContext) -> ConvertImageOutput:
    _check(args)
    source = resolve_path(args.image, ctx.settings)
    kind = args.output_kind
    if kind == "symbol":

        @library_tool
        def symbol_work(
            args: ConvertImageInput, ctx: ToolContext, libs: Libraries
        ) -> ConvertImageOutput:
            drawing = _traced(args, source, mirror=False)
            path, revision, changed = _write_symbol(args, drawing, ctx)
            return _result(args, path, drawing, revision, changed)

        return await symbol_work(args, ctx)

    def work() -> ConvertImageOutput:
        if kind == "footprint":
            layer = args.layer or "F.SilkS"
            path = _target(args.target, args.name or "", ctx)
            _refuse_existing(path, args.overwrite)
            drawing = _traced(args, source, mirror=layer.startswith("B."))
            document = image_footprint(
                args.name or "", drawing.polygons, layer, _major(path.parent, ctx)
            )
            revision = _publish(path, document, ctx, overwrite=args.overwrite)
            return _result(args, path, drawing, revision, True)
        path = resolve_path(args.target, ctx.settings)
        drawing = _traced(args, source, mirror=False)
        if kind == "drawing_sheet":
            polygon = _sheet_polygon(drawing, args.position or Position())
            data = _sheet_bytes(path, polygon, args.append, args.overwrite)
            parse(data, path=path)
            replace = args.append or args.overwrite
        else:
            data, replace = _postscript(drawing), args.overwrite
        revision = _write_file(path, data, ctx, replace=replace)
        return _result(args, path, drawing, revision, True)

    return await anyio.to_thread.run_sync(work)


CONVERT_TOOL = ToolSpec(
    name="convert_image",
    description="Convert a raster image into a KiCad symbol, footprint, drawing-sheet logo or "
    "PostScript file, as KiCad's Image Converter does.",
    input=ConvertImageInput,
    output=ConvertImageOutput,
    handler=convert_image,
    mode_class="write",
    access="write-file",
)
