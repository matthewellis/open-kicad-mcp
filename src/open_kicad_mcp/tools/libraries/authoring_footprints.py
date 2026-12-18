# SPDX-License-Identifier: Apache-2.0
"""Write new footprints and import 3D models."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.footprint_items import invalid
from open_kicad_mcp.kicad.footprint_new import (
    ClearanceRule,
    FootprintSpec,
    check_name,
    check_spec,
    format_major,
    generate,
    image_footprint,
)
from open_kicad_mcp.kicad.safety import current_revision, write_document
from open_kicad_mcp.kicad.sexpr import Document, parse, read_bytes
from open_kicad_mcp.kicad.tracing import load_image, trace
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import Bounds, same_path

NewLibrary = Annotated[
    str, Field(description="Absolute path of a .pretty directory; created if it is missing.")
]
Overwrite = Annotated[bool, Field(description="Replace an existing file.")]


def _target(library: str, name: str, ctx: ToolContext) -> Path:
    check_name(name)
    if not library.rstrip("/\\").endswith(".pretty"):
        message = "A footprint library is a directory whose name ends in .pretty."
        raise invalid("library", message, "wrong_suffix")
    folder = resolve_path(library, ctx.settings)
    if folder.exists() and not folder.is_dir():
        raise invalid("library", f"{folder} is not a directory.", "not_a_directory")
    return folder / f"{name}.kicad_mod"


def _refuse_existing(path: Path, overwrite: bool) -> None:
    if path.exists() and not overwrite:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{path} already exists.",
            reason="exists",
            hint="Set overwrite to replace it.",
            paths=[str(path)],
        )


def _major(folder: Path, ctx: ToolContext) -> int:
    major = format_major(folder)
    if major < formats.BASELINE_MAJOR:
        message = f"Written in the KiCad {major} format, like the rest of {folder.name}."
        ctx.warn("kicad9_format", message)
    return major


def _publish(
    path: Path,
    document: Document,
    ctx: ToolContext,
    *,
    overwrite: bool,
    expected_revision: str | None = None,
) -> str:
    data = document.to_bytes()
    parse(data, path=path)
    return write_document(
        path,
        data,
        lock_dir=ctx.settings.lock_dir,
        expected_revision=expected_revision,
        must_not_exist=not overwrite,
        backup=ctx.settings.backup_policy,
    )


class CreateFootprintInput(FootprintSpec, ToolInput):
    library: NewLibrary
    overwrite: Overwrite = False
    expected_revision: Annotated[
        str | None, Field(description="Revision of the file to replace, with overwrite.")
    ] = None


class Courtyard(Record):
    clearance: float | None
    rule: ClearanceRule
    bbox: Bounds


class CreateFootprintOutput(ToolOutput):
    footprint: str
    path: str
    format_version: int
    pad_count: int
    attributes: list[str]
    courtyard: Courtyard | None
    silkscreen_bbox: Bounds | None
    fab_bbox: Bounds | None
    pin1_marked: bool
    pin1_pad: str | None
    model_count: int
    coordinate_space: Literal["footprint_local"] = "footprint_local"
    revision: str
    changed: bool


def _bounds(box: Box | None) -> Bounds | None:
    return Bounds(**box.to_dict()) if box is not None else None


async def create_footprint(args: CreateFootprintInput, ctx: ToolContext) -> CreateFootprintOutput:
    check_spec(args)
    path = _target(args.library, args.name, ctx)

    def work() -> CreateFootprintOutput:
        _refuse_existing(path, args.overwrite)
        made = generate(args, _major(path.parent, ctx))
        revision = _publish(
            path,
            made.document,
            ctx,
            overwrite=args.overwrite,
            expected_revision=args.expected_revision,
        )
        frame = _bounds(made.courtyard)
        return CreateFootprintOutput(
            footprint=args.name,
            path=str(path),
            format_version=formats.inspect(made.document).version or 0,
            pad_count=len(args.pads),
            attributes=made.attributes,
            courtyard=Courtyard(clearance=made.clearance, rule=made.rule, bbox=frame)
            if frame and made.rule
            else None,
            silkscreen_bbox=_bounds(made.silkscreen),
            fab_bbox=_bounds(made.fab),
            pin1_marked=made.pin1_marked,
            pin1_pad=made.pin1_pad,
            model_count=len(args.models),
            revision=revision,
            changed=True,
        )

    return await anyio.to_thread.run_sync(work)


class CreateFootprintFromImageInput(ToolInput):
    image: Annotated[str, Field(description="Absolute path of a PNG or JPEG file.")]
    library: NewLibrary
    name: Annotated[str, Field(description="Footprint name; also its file name.")]
    width: Annotated[
        float,
        Field(gt=0, le=2000, description="Width of the inked area in mm; the height follows."),
    ]
    threshold: Annotated[
        int, Field(ge=0, le=255, description="Pixels darker than this grey level are ink.")
    ] = 128
    invert: Annotated[
        bool, Field(description="Light pixels are ink. Transparent pixels never are.")
    ] = False
    layer: Annotated[
        Literal["F.SilkS", "B.SilkS"], Field(description="B.SilkS mirrors the picture.")
    ] = "F.SilkS"
    overwrite: Overwrite = False


class CreateFootprintFromImageOutput(ToolOutput):
    footprint: str
    path: str
    width: float
    height: float
    layer: str
    polygon_count: int
    vertex_count: int
    revision: str
    changed: bool


async def create_footprint_from_image(
    args: CreateFootprintFromImageInput, ctx: ToolContext
) -> CreateFootprintFromImageOutput:
    path = _target(args.library, args.name, ctx)
    source = resolve_path(args.image, ctx.settings)

    def work() -> CreateFootprintFromImageOutput:
        _refuse_existing(path, args.overwrite)
        drawing = trace(
            load_image(source),
            args.width,
            threshold=args.threshold,
            invert=args.invert,
            mirror=args.layer == "B.SilkS",
        )
        document = image_footprint(
            args.name, drawing.polygons, args.layer, _major(path.parent, ctx)
        )
        return CreateFootprintFromImageOutput(
            footprint=args.name,
            path=str(path),
            width=drawing.width,
            height=drawing.height,
            layer=args.layer,
            polygon_count=len(drawing.polygons),
            vertex_count=sum(map(len, drawing.polygons)),
            revision=_publish(path, document, ctx, overwrite=args.overwrite),
            changed=True,
        )

    return await anyio.to_thread.run_sync(work)


MODEL_SUFFIXES = (".step", ".stp", ".stpz", ".wrl", ".wrz", ".igs", ".iges", ".x3d")


class Import3dModelInput(ToolInput):
    model: Annotated[str, Field(description=f"Absolute path of a {', '.join(MODEL_SUFFIXES)}.")]
    project: Annotated[str, Field(description="The .kicad_pro file or the project directory.")]
    dest_dir: Annotated[
        str | None,
        Field(
            description="Absolute or relative to the project; created if it is missing. "
            "Default: <project name>.3dshapes."
        ),
    ] = None
    new_name: Annotated[
        str | None, Field(description="New file name; the source's extension is added if absent.")
    ] = None
    overwrite: Overwrite = False


class Import3dModelOutput(ToolOutput):
    source: str
    destination: str
    dest_dir: str
    model_path: str
    copied: bool
    bytes: int


async def import_3d_model(args: Import3dModelInput, ctx: ToolContext) -> Import3dModelOutput:
    source = resolve_path(args.model, ctx.settings)
    suffix = Path(args.model).suffix
    if suffix.lower() not in MODEL_SUFFIXES:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{suffix or 'A file without extension'} is not a 3D model format KiCad reads.",
            field="model",
            reason="unsupported_extension",
            allowed=list(MODEL_SUFFIXES),
        )
    if not source.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND, f"No such file: {source}", what="model", path=str(source)
        )
    given = resolve_path(args.project, ctx.settings)
    if given.exists() and not given.is_dir() and given.suffix != ".kicad_pro":
        message = "Expected a .kicad_pro file or a project directory."
        raise invalid("project", message, "unsupported_extension")
    project = resolve_project(args.project, ctx.settings)
    name = Path(args.model).name
    if args.new_name is not None:
        check_name(args.new_name, "new_name")
        name = args.new_name
        added = Path(name).suffix.lower()
        if added not in MODEL_SUFFIXES:
            name += suffix
        elif added != suffix.lower():
            message = f"The extension must stay {suffix}: the file is copied, not converted."
            raise invalid("new_name", message, "extension_changed")
    folder = resolve_path(
        args.dest_dir or f"{project.name}.3dshapes", ctx.settings, base=project.directory
    )
    # A link in the folder must not lead outside the allowed roots.
    target = resolve_path(str(folder / name), ctx.settings)

    def work() -> Import3dModelOutput:
        copied = not same_path(source, target)
        if copied:
            _refuse_existing(target, args.overwrite)
            times = source.stat()
            write_document(
                target,
                read_bytes(source),
                lock_dir=ctx.settings.lock_dir,
                expected_revision=current_revision(target) if args.overwrite else None,
                must_not_exist=not args.overwrite,
                backup=ctx.settings.backup_policy,
            )
            os.utime(target, ns=(times.st_atime_ns, times.st_mtime_ns))
        root = project.directory.resolve()
        inside = target.is_relative_to(root)
        return Import3dModelOutput(
            source=str(source),
            destination=str(target),
            dest_dir=str(target.parent),
            model_path=f"${{KIPRJMOD}}/{target.relative_to(root).as_posix()}"
            if inside
            else target.as_posix(),
            copied=copied,
            bytes=target.stat().st_size,
        )

    return await anyio.to_thread.run_sync(work)
