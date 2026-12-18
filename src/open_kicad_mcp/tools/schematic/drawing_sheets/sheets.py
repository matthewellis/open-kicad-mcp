# SPDX-License-Identifier: Apache-2.0
"""get_drawing_sheet and set_drawing_sheet (A-INV-SCH-17)."""

from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from typing import Annotated, Any, Literal
from xml.etree import ElementTree

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import drawing_sheet as wks
from open_kicad_mcp.kicad import embedded_files
from open_kicad_mcp.kicad.cli import Output
from open_kicad_mcp.kicad.documents import blank_project, blank_schematic
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.json_file import parse_json
from open_kicad_mcp.kicad.libraries import find_paths
from open_kicad_mcp.kicad.raster import svg_to_png
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.schematic import page_setup
from open_kicad_mcp.kicad.sexpr import Document, parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Corner = Literal["top_left", "top_right", "bottom_left", "bottom_right"]
Kind = Literal["line", "rect", "text", "polygon", "bitmap"]
PageOption = Literal["all", "first", "not_first"]

#: A PNG preview larger than this is written to a file only.
INLINE_LIMIT = 2 * 1024 * 1024
PREVIEW_WIDTH = 1600


class Point(Record):
    x: float
    y: float
    corner: Annotated[
        Corner | None,
        Field(description="Corner the offset is measured from; default: the item's corner."),
    ] = None


class Xy(Record):
    x: float
    y: float


class Repeat(Record):
    count: Annotated[int, Field(ge=1)] = 1
    incr_x: float = 0.0
    incr_y: float = 0.0
    incr_label: Annotated[
        int, Field(description="Step for a trailing number or letter of repeated text.")
    ] = 1


class Font(Record):
    size_x: float | None = None
    size_y: float | None = None
    bold: bool | None = None
    italic: bool | None = None
    face: str | None = None
    line_width: float | None = None


class Margins(Record):
    left: float | None = None
    right: float | None = None
    top: float | None = None
    bottom: float | None = None


class Setup(Record):
    text_size: Annotated[
        list[float] | None, Field(description="[width, height] of text in mm.")
    ] = None
    line_width: float | None = None
    text_line_width: float | None = None
    margins: Margins | None = None


class Bitmap(Record):
    scale: float
    pixels: dict[str, int] | None


class Item(Record):
    index: int
    kind: Kind
    name: str
    comment: str | None = None
    start: Point | None = None
    end: Point | None = None
    pos: Point | None = None
    corner: Corner
    repeat: Repeat
    page_option: PageOption
    text: str | None = None
    keywords: list[str] | None = None
    font: Font | None = None
    justify: list[str] | None = None
    rotation: float | None = None
    line_width: float | None = None
    max_len: float | None = None
    max_height: float | None = None
    polygon_points: list[list[Xy]] | None = None
    bitmap: Bitmap | None = None


class Preview(Record):
    format: Literal["png", "svg"]
    path: Annotated[str | None, Field(description="The file written, when output was given.")]
    data: Annotated[str | None, Field(description="SVG text, or PNG as base64.")]


class SheetOutput(ToolOutput):
    source: Literal["file", "project", "builtin", "embedded"]
    path: str | None
    version: int | None
    setup: Setup
    items: list[Item]


class GetDrawingSheetInput(ToolInput):
    path: Annotated[str | None, Field(description="A .kicad_wks file.")] = None
    project: Annotated[
        str | None,
        Field(
            description="Instead of path: the drawing sheet this project uses, or KiCad's "
            "built-in one when it sets none."
        ),
    ] = None
    render: Literal["none", "png", "svg"] = "none"
    paper: Annotated[str, Field(description="Page size of the preview.")] = "A4"
    title_block: Annotated[
        dict[str, str] | None,
        Field(
            description="Values for the preview: title, revision, date, company, comment1 to "
            "comment9."
        ),
    ] = None
    output: Annotated[
        str | None, Field(description="Preview file; without it the preview is returned inline.")
    ] = None


class GetDrawingSheetOutput(SheetOutput):
    preview: Preview | None = None


async def get_drawing_sheet(args: GetDrawingSheetInput, ctx: ToolContext) -> GetDrawingSheetOutput:
    if (args.path is None) == (args.project is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give path or project, not both.",
            field="path",
            reason="path_or_project",
        )
    source, path, document = await _locate(args, ctx)
    body = _body(source, path, document)
    preview = None
    if args.render != "none":
        preview = await _preview(args, ctx, document)
    return GetDrawingSheetOutput(**body, preview=preview)


def _body(source: str, path: Path | None, document: Document) -> dict[str, Any]:
    described = wks.describe(document.root)
    return {"source": source, "path": None if path is None else str(path), **described}


async def _locate(
    args: GetDrawingSheetInput, ctx: ToolContext
) -> tuple[str, Path | None, Document]:
    if args.path is not None:
        path = _existing(args.path, ctx)
        return "file", path, wks.read(read_bytes(path), path)
    assert args.project is not None
    project = _project_file(args.project, ctx)
    content = parse_json(read_bytes(project), project)
    values = {
        key: str((content.get(key) or {}).get("page_layout_descr_file") or "")
        for key in ("schematic", "pcbnew")
    }
    value = values["schematic"] or values["pcbnew"]
    if values["schematic"] and values["pcbnew"] and values["schematic"] != values["pcbnew"]:
        ctx.warn(
            "boards_use_another_sheet",
            f"The board uses {values['pcbnew']}; this is the schematic's {values['schematic']}.",
        )
    major = await _major(ctx)
    paths = find_paths(ctx.kicad.cli().path, major)
    if not value:
        return "builtin", None, _builtin(paths.stock.get("TEMPLATE"), ctx)
    if value.startswith(embedded_files.URI):
        return "embedded", None, _embedded(project, value)
    expanded, missing = paths.expand(value, {"KIPRJMOD": str(project.parent)})
    if missing:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The drawing sheet {value} uses variables without a value: {', '.join(missing)}.",
            what="drawing_sheet",
            name=value,
        )
    path = Path(expanded)
    path = path if path.is_absolute() else project.parent / path
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The project's drawing sheet {value} does not exist.",
            what="drawing_sheet",
            name=value,
            path=str(path),
        )
    return "project", path, wks.read(read_bytes(path), path)


def _builtin(templates: Path | None, ctx: ToolContext) -> Document:
    """KiCad's default frame, which is what it draws when a project sets no drawing sheet."""
    file = None if templates is None else templates / "pagelayout_default.kicad_wks"
    if file is None or not file.is_file():
        ctx.warn(
            "builtin_sheet_not_found",
            "KiCad's default drawing sheet was not found with the installed KiCad, so no items "
            "are listed.",
        )
        return wks.new_sheet()
    return wks.converted(wks.read(read_bytes(file), file))


def _embedded(project: Path, value: str) -> Document:
    root = project.with_suffix(".kicad_sch")
    name = value.removeprefix(embedded_files.URI)
    if not root.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The drawing sheet {name} is embedded in {root.name}, which does not exist.",
            what="schematic",
            name=root.name,
        )
    file = embedded_files.find(parse(read_bytes(root), path=root).root, name)
    return wks.read(embedded_files.unpack(file), name)


def _existing(raw: str, ctx: ToolContext, field: str = "path") -> Path:
    path = resolve_path(raw, ctx.settings)
    if path.suffix != ".kicad_wks":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_wks file.",
            field=field,
            reason="unsupported_extension",
        )
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no drawing sheet {path.name}.",
            what="drawing_sheet",
            name=path.name,
            path=str(path),
        )
    return path


def _project_file(raw: str, ctx: ToolContext) -> Path:
    path = resolve_path(raw, ctx.settings)
    if path.is_dir():
        found = sorted(path.glob("*.kicad_pro"))
        path = found[0] if len(found) == 1 else path / f"{path.name}.kicad_pro"
    elif path.suffix != ".kicad_pro":
        path = path.with_suffix(".kicad_pro")
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no project file {path.name}.",
            what="project",
            name=path.name,
            path=str(path),
        )
    return path


async def _major(ctx: ToolContext) -> int | None:
    text = (await ctx.kicad.cli_version() or "").partition(".")[0]
    return int(text) if text.isdigit() else None


async def _preview(args: GetDrawingSheetInput, ctx: ToolContext, document: Document) -> Preview:
    page = page_setup.make_page(args.paper, False, None, None)
    target = None
    if args.output is not None:
        target = output_path(args.output, ctx.settings)
        if target.suffix.lower() != f".{args.render}":
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"A {args.render} preview needs an output ending in .{args.render}.",
                field="output",
                reason="unsupported_extension",
            )
    major = await _major(ctx)
    with tempfile.TemporaryDirectory(prefix="okm-wks-") as folder:
        root = Path(folder)
        sheet = blank_schematic(major=9 if major == 9 else 10)
        page_setup.set_page(sheet.root, page)
        if args.title_block:
            page_setup.set_title_block(sheet.root, _title_block(args.title_block))
        (root / "preview.kicad_sch").write_bytes(sheet.to_bytes())
        (root / "frame.kicad_wks").write_bytes(document.to_bytes())
        project = json.loads(blank_project("preview"))
        project.setdefault("schematic", {})["page_layout_descr_file"] = "frame.kicad_wks"
        (root / "preview.kicad_pro").write_text(json.dumps(project, indent=2))
        out = Output("svg", kind="directory")
        result = await ctx.kicad.cli_runner().run(
            ["sch", "export", "svg", "-o", out, root / "preview.kicad_sch"]
        )
    svgs = [data for name, data in result.contents.items() if name.endswith(".svg")]
    if not svgs:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "kicad-cli made no SVG of the preview page.",
            reason="no_output",
        )
    svg = svgs[0].decode("utf-8")
    if args.render == "svg":
        data = svg.encode("utf-8")
    else:
        box = [float(v) for v in (ElementTree.fromstring(svg).get("viewBox") or "").split()]
        ratio = box[3] / box[2] if len(box) == 4 and box[2] > 0 else 210 / 297
        data = svg_to_png(svg, PREVIEW_WIDTH, max(round(PREVIEW_WIDTH * ratio), 1), "white")
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return Preview(format="svg" if args.render == "svg" else "png", path=str(target), data=None)
    if args.render == "svg":
        return Preview(format="svg", path=None, data=svg)
    if len(data) > INLINE_LIMIT:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The PNG preview is larger than 2 MiB; give output to write it to a file.",
            field="output",
            reason="preview_too_large",
        )
    return Preview(format="png", path=None, data=base64.b64encode(data).decode("ascii"))


def _title_block(values: dict[str, str]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for key, value in values.items():
        name = key.lower()
        if name in page_setup.TITLE_HEADS:
            result[name] = value
        elif name == "rev":
            result["revision"] = value
        elif name.removeprefix("comment").removeprefix("_").isdigit():
            number = int(name.removeprefix("comment").removeprefix("_"))
            if not 1 <= number <= 9:
                raise _bad_title_key(key)
            result[str(number)] = value
        else:
            raise _bad_title_key(key)
    return result


def _bad_title_key(key: str) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"{key!r} is not part of a title block: use title, revision, date, company or "
        "comment1 to comment9.",
        field="title_block",
        reason="unknown_title_block_field",
    )


# set_drawing_sheet ------------------------------------------------------------------------------


class ItemSpec(Record):
    index: Annotated[int | None, Field(description="edit and delete: the item's index.")] = None
    kind: Kind | None = None
    name: Annotated[
        str | None, Field(description="add: a name for it; edit and delete: the item's name.")
    ] = None
    new_name: Annotated[str | None, Field(description="edit: rename the item.")] = None
    comment: str | None = None
    start: Point | None = None
    end: Point | None = None
    pos: Point | None = None
    corner: Corner | None = None
    repeat: Repeat | None = None
    page_option: PageOption | None = None
    text: str | None = None
    font: Font | None = None
    justify: list[Literal["left", "right", "center", "top", "bottom"]] | None = None
    rotation: float | None = None
    max_len: float | None = None
    max_height: float | None = None
    line_width: float | None = None
    points: Annotated[
        list[Xy] | None, Field(description="polygon: its corners, relative to pos.")
    ] = None
    image: Annotated[
        str | None, Field(description="bitmap: a PNG, JPEG or BMP file, embedded.")
    ] = None
    scale: float | None = None


class SetDrawingSheetInput(ToolInput):
    path: Annotated[str, Field(description="The .kicad_wks file.")]
    action: Literal["create", "add", "edit", "delete", "append_sheet", "set_setup"]
    from_: Annotated[
        Literal["empty", "default"],
        Field(alias="from", description="create: start empty or from KiCad's default frame."),
    ] = "empty"
    items: list[ItemSpec] | None = None
    setup: Setup | None = None
    source_sheet: Annotated[
        str | None, Field(description="append_sheet: the .kicad_wks whose items are appended.")
    ] = None
    overwrite: bool = False
    expected_revision: str | None = None


class SetDrawingSheetOutput(SheetOutput):
    revision: str
    changed: bool


_NEEDS = {
    "line": ("start", "end"),
    "rect": ("start", "end"),
    "text": ("pos", "text"),
    "polygon": ("pos", "points"),
    "bitmap": ("pos", "image"),
}


async def set_drawing_sheet(args: SetDrawingSheetInput, ctx: ToolContext) -> SetDrawingSheetOutput:
    path = resolve_path(args.path, ctx.settings)
    if path.suffix != ".kicad_wks":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_wks file.",
            field="path",
            reason="unsupported_extension",
        )
    before: bytes | None = None
    if args.action == "create":
        if path.exists() and not args.overwrite:
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} exists; pass overwrite to replace it.",
                reason="file_exists",
                paths=[str(path)],
            )
        if not path.parent.is_dir():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no folder {path.parent}.",
                what="directory",
                name=path.parent.name,
            )
        before = path.read_bytes() if path.exists() else None
        if args.from_ == "default":
            paths = find_paths(ctx.kicad.cli().path, await _major(ctx))
            document = _builtin(paths.stock.get("TEMPLATE"), ctx)
        else:
            document = wks.new_sheet()
        if args.items:
            _add(document, args.items, path.parent, ctx)
        if args.setup is not None:
            wks.set_setup(document.root, args.setup.model_dump())
    else:
        path = _existing(args.path, ctx)
        before = read_bytes(path)
        document = wks.converted(wks.read(before, path))
        _change(document, args, path, ctx)
    data = document.to_bytes()
    _warn_keywords(document, path, ctx)
    if before is not None and data == before:
        return SetDrawingSheetOutput(
            **_body("file", path, document), revision=file_revision(before), changed=False
        )
    revision = write_document(
        path,
        data,
        lock_dir=ctx.settings.lock_dir,
        expected_revision=args.expected_revision,
        must_not_exist=before is None,
        backup=ctx.settings.backup_policy,
    )
    return SetDrawingSheetOutput(**_body("file", path, document), revision=revision, changed=True)


def _change(document: Document, args: SetDrawingSheetInput, path: Path, ctx: ToolContext) -> None:
    root = document.root
    if args.action == "set_setup":
        if args.setup is None:
            raise _missing("setup", "set_setup needs setup.")
        wks.set_setup(root, args.setup.model_dump())
    elif args.action == "add":
        _add(document, _given(args), path.parent, ctx)
    elif args.action == "edit":
        targets = [(spec, _target(root, spec)) for spec in _given(args)]
        for spec, node in targets:
            kind = wks.KINDS[node.head]
            if spec.kind is not None and spec.kind != kind:
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"Item {spec.index if spec.index is not None else spec.name} is a {kind}, "
                    f"not a {spec.kind}.",
                    field="items.kind",
                    reason="kind_mismatch",
                )
            values = spec.model_dump(exclude={"index", "kind", "name", "new_name", "image"})
            values["name"] = spec.new_name
            image = _image(spec, path.parent, ctx) if spec.image is not None else None
            wks.apply_item(node, values, image=image)
    elif args.action == "delete":
        targets = [_target(root, spec) for spec in _given(args)]
        for node in dict.fromkeys(targets):
            root.remove(node)
    elif args.action == "append_sheet":
        if args.source_sheet is None:
            raise _missing("source_sheet", "append_sheet needs source_sheet.")
        source = _existing(args.source_sheet, ctx, "source_sheet")
        for item in wks.items(wks.read(read_bytes(source), source).root):
            root.append(wks.modernise(item))
    elif args.action == "create":  # pragma: no cover - handled by the caller
        raise AssertionError


def _given(args: SetDrawingSheetInput) -> list[ItemSpec]:
    if not args.items:
        raise _missing("items", f"{args.action} needs items.")
    return args.items


def _target(root: Any, spec: ItemSpec) -> Any:
    if spec.index is None and spec.name is None:
        raise _missing("items.index", "Name each item by index or name.")
    return wks.find_item(root, index=spec.index, name=spec.name)


def _add(document: Document, specs: list[ItemSpec], folder: Path, ctx: ToolContext) -> None:
    for spec in specs:
        if spec.kind is None:
            raise _missing("items.kind", "Each new item needs a kind.")
        missing = [f for f in _NEEDS[spec.kind] if getattr(spec, f) is None]
        if missing:
            raise _missing(f"items.{missing[0]}", f"A {spec.kind} needs {' and '.join(missing)}.")
        if spec.kind == "polygon" and len(spec.points or []) < 3:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "A polygon needs at least three points.",
                field="items.points",
                reason="too_few_points",
            )
        node = wks.make_item(spec.kind)
        values = spec.model_dump(exclude={"index", "kind", "new_name", "image"})
        if spec.name is None:
            values["name"] = ""
        image = _image(spec, folder, ctx) if spec.kind == "bitmap" else None
        wks.apply_item(node, values, image=image)
        document.root.append(node)


def _image(spec: ItemSpec, folder: Path, ctx: ToolContext) -> bytes:
    assert spec.image is not None
    image = resolve_path(spec.image, ctx.settings, base=folder)
    if not image.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no image {image.name}.",
            what="image",
            name=image.name,
            path=str(image),
        )
    return wks.png_of(image)


def _missing(field: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason="missing_argument")


def _warn_keywords(document: Document, path: Path, ctx: ToolContext) -> None:
    variables: set[str] = set()
    for project in path.parent.glob("*.kicad_pro"):
        try:
            content = parse_json(read_bytes(project), project)
        except OkmError:
            continue
        variables |= set((content.get("text_variables") or {}).keys())
    unknown = wks.unknown_keywords(wks.texts(document.root), variables)
    if unknown:
        hint = " KiCad calls the date ISSUE_DATE." if "DATE" in unknown else ""
        ctx.warn(
            "unknown_keyword",
            "KiCad has no value for " + ", ".join("${" + k + "}" for k in unknown) + ", and "
            "prints such text as it stands." + hint,
        )
