# SPDX-License-Identifier: Apache-2.0
"""create_schematic and set_schematic_page."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import embedded_files
from open_kicad_mcp.kicad.documents import blank_schematic
from open_kicad_mcp.kicad.formats import BASELINE_MAJOR, inspect
from open_kicad_mcp.kicad.json_file import dump_json, parse_json, set_at
from open_kicad_mcp.kicad.schematic import page_setup
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design
from open_kicad_mcp.kicad.schematic.sheet_uses import on_disk
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..common import SheetEditInput, SheetOutput
from .common import after, open_parent

Paper = Annotated[
    str, Field(description=f"{', '.join(page_setup.PAPERS)} or User, in any letter case.")
]
Width = Annotated[float | None, Field(description="Page width in mm; only with paper User.")]
Height = Annotated[float | None, Field(description="Page height in mm; only with paper User.")]


class CreateSchematicInput(ToolInput):
    path: Annotated[str, Field(description="New .kicad_sch file; its folder must exist.")]
    paper: Paper = "A4"
    portrait: bool = False
    width_mm: Width = None
    height_mm: Height = None
    title: Annotated[str | None, Field(description="Title for the title block.")] = None


class CreateSchematicOutput(ToolOutput):
    created: str
    uuid: str
    paper: str
    portrait: bool
    width_mm: float
    height_mm: float
    format_version: int
    revision: str


async def create_schematic(args: CreateSchematicInput, ctx: ToolContext) -> CreateSchematicOutput:
    page = page_setup.make_page(args.paper, args.portrait, args.width_mm, args.height_mm)
    raw = args.path if args.path.endswith(".kicad_sch") else f"{args.path}.kicad_sch"
    path = on_disk(resolve_path(raw, ctx.settings))
    if not path.parent.is_dir():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no folder {path.parent}.",
            what="directory",
            name=path.parent.name,
            path=str(path.parent),
        )

    def plan(design: DesignEdit) -> SheetEdit:
        version = page_setup.design_version(path.parent, ctx.settings.allowed_roots)
        document = blank_schematic()
        if version is not None and version[0] < BASELINE_MAJOR:
            document.root.set_child("version", version[1])
            ctx.warn(
                "matched_project_format",
                f"The file is in the KiCad {version[0]} format, like the project's root sheet.",
            )
        page_setup.set_page(document.root, page)
        if args.title is not None:
            page_setup.set_title_block(document.root, {"title": args.title})
        return design.create(path, document)

    result = await edit_design(ctx, plan)
    sheet = after(result, result.value)
    info, written = inspect(sheet.document), page_setup.read_page(sheet.root)
    return CreateSchematicOutput(
        created=str(sheet.path),
        uuid=sheet.uuid,
        paper=written.paper,
        portrait=args.portrait,
        width_mm=written.width,
        height_mm=written.height,
        format_version=info.version or 0,
        revision=sheet.revision,
    )


class TitleBlockInput(ToolInput):
    """Members that are left out stay as they are; null removes one."""

    title: str | None = None
    date: str | None = None
    revision: str | None = None
    company: str | None = None
    comments: Annotated[
        dict[str, str | None], Field(description='Comments by number, "1" to "9".')
    ] = Field(default_factory=dict[str, str | None])

    def changes(self) -> dict[str, str | None]:
        for number in self.comments:
            if number not in "123456789" or len(number) != 1:
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f'Comments are numbered "1" to "9", not {number!r}.',
                    field="title_block.comments",
                    reason="bad_comment_number",
                )
        given = {k: getattr(self, k) for k in page_setup.TITLE_HEADS if k in self.model_fields_set}
        return given | self.comments


class TitleBlockInfo(Record):
    title: str | None = None
    date: str | None = None
    revision: str | None = None
    company: str | None = None
    comments: dict[str, str] = Field(default_factory=dict[str, str])


class ContentBox(Record):
    x1: float
    y1: float
    x2: float
    y2: float


class SetPageInput(SheetEditInput):
    paper: Annotated[
        str | None,
        Field(description=f"{', '.join(page_setup.PAPERS)} or User; unchanged if omitted."),
    ] = None
    portrait: bool = False
    width_mm: Width = None
    height_mm: Height = None
    title_block: TitleBlockInput | None = None
    drawing_sheet: Annotated[
        str | None,
        Field(
            description="A .kicad_wks file for all schematic sheets of the project, or null for "
            "KiCad's own. Saved in the project file."
        ),
    ] = None
    embed_drawing_sheet: Annotated[
        bool, Field(description="Store the drawing sheet inside the root schematic.")
    ] = False


class SetPageOutput(SheetOutput):
    paper: str
    portrait: bool
    width_mm: float
    height_mm: float
    title_block: TitleBlockInfo
    drawing_sheet: str | None = None
    #: The extent of everything drawn, when it reaches past the page.
    content_outside_frame: ContentBox | None = None
    project_revision: str | None = None


async def set_schematic_page(args: SetPageInput, ctx: ToolContext) -> SetPageOutput:
    new_sheet = "drawing_sheet" in args.model_fields_set
    if args.paper is None:
        extra = {"portrait", "width_mm", "height_mm"} & args.model_fields_set
        if extra or not (args.title_block or new_sheet):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "Give paper, title_block or drawing_sheet. A size needs paper.",
                field="paper",
                reason="nothing_to_change" if not extra else "missing_paper",
            )
    if args.embed_drawing_sheet and args.drawing_sheet is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "embed_drawing_sheet needs the drawing_sheet to embed.",
            field="embed_drawing_sheet",
            reason="missing_drawing_sheet",
        )
    page = None
    if args.paper is not None:
        page = page_setup.make_page(args.paper, args.portrait, args.width_mm, args.height_mm)
    titles = args.title_block.changes() if args.title_block else {}

    def plan(design: DesignEdit) -> tuple[SheetEdit, str | None, str | None]:
        sheet = open_parent(design, args.schematic, args.expected_revision)
        if page is not None:
            page_setup.set_page(sheet.root, page)
        page_setup.set_title_block(sheet.root, titles)
        if not new_sheet:
            return sheet, None, None
        return sheet, *_set_drawing_sheet(
            design, sheet, args.drawing_sheet, embed=args.embed_drawing_sheet
        )

    result = await edit_design(ctx, plan)
    sheet, stored, project_revision = result.value
    saved = after(result, sheet)
    written, extent = page_setup.read_page(saved.root), page_setup.content_box(saved.root)
    outside = None
    if page is not None and extent is not None and not page_setup.fits(written, extent):
        outside = ContentBox(x1=extent[0], y1=extent[1], x2=extent[2], y2=extent[3])
        ctx.warn(
            "content_outside_frame",
            f"Items reach from ({extent[0]}, {extent[1]}) to ({extent[2]}, {extent[3]}), past the "
            f"{written.width} x {written.height} mm page.",
        )
    titles_now: dict[str, Any] = page_setup.title_block(saved.root)
    comments = {k: titles_now.pop(k) for k in list(titles_now) if k.isdecimal()}
    return SetPageOutput(
        schematic=str(saved.path),
        revision=saved.revision,
        changed=bool(result.changed) or project_revision is not None,
        paper=written.paper,
        portrait=written.portrait or (written.paper == page_setup.USER and args.portrait),
        width_mm=written.width,
        height_mm=written.height,
        title_block=TitleBlockInfo(**titles_now, comments=comments),
        drawing_sheet=stored,
        content_outside_frame=outside,
        project_revision=project_revision,
    )


_SETTING = ("schematic", "page_layout_descr_file")


def _set_drawing_sheet(
    design: DesignEdit, sheet: SheetEdit, raw: str | None, *, embed: bool
) -> tuple[str, str | None]:
    """Returns the setting, and the project file's new revision if that changed it."""
    project = sheet.hierarchy.project_file
    if project is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{sheet.path.name} belongs to no project, and the drawing sheet is saved there.",
            what="project_file",
            name=sheet.path.stem,
        )
    if raw is None:
        value = ""
    else:
        path = _drawing_sheet(design.ctx, project, raw)
        value = _embed(design, sheet, path) if embed else _stored_path(project, path)
    data = read_bytes(project)
    content = parse_json(data, project)
    before = dump_json(content, like=data)
    set_at(content, _SETTING, value)
    new = dump_json(content, like=data)
    if new == before:
        return value, None
    design.file(project, file_revision(data), new)
    return value, file_revision(new)


def _drawing_sheet(ctx: ToolContext, project: Path, raw: str) -> Path:
    path = on_disk(resolve_path(raw, ctx.settings, base=project.parent))
    if path.suffix != ".kicad_wks":
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Expected a .kicad_wks file.",
            field="drawing_sheet",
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


def _stored_path(project: Path, path: Path) -> str:
    if path.is_relative_to(project.parent):
        return Path(os.path.relpath(path, project.parent)).as_posix()
    return str(path)


def _embed(design: DesignEdit, sheet: SheetEdit, path: Path) -> str:
    """Put a drawing sheet in the root schematic, where KiCad looks for it for every sheet."""
    data = read_bytes(path)
    new = embedded_files.pack(path.name, "worksheet", data)
    root = design.sheet(on_disk(sheet.hierarchy.root.path)).root
    old = next((f for f in embedded_files.read(root) if f.name == path.name), None)
    if old is None or (old.kind, old.checksum.upper()) != (new.kind, new.checksum):
        # Only a drawing sheet may take the place of an earlier one.
        embedded_files.add(root, new, replace=old is not None and old.kind == new.kind)
    return f"{embedded_files.URI}{path.name}"
