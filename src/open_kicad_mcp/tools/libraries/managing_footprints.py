# SPDX-License-Identifier: Apache-2.0
"""Whole footprints of a library: copy, rename, delete, export, import, and saving from a board."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board.access import read_board
from open_kicad_mcp.kicad.board.footprint_model import field_node, field_value, reference_of
from open_kicad_mcp.kicad.board.items import item_id
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.board.schemas import BoardPath, ReadSource, SourceEvidence
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.libraries import Kind, Libraries, split_lib_id
from open_kicad_mcp.kicad.library_edit import check_name, check_revision, library_revision
from open_kicad_mcp.kicad.library_form import library_document, library_form, move_anchor
from open_kicad_mcp.kicad.safety import FileChange
from open_kicad_mcp.kicad.schematic.hierarchy import walk_hierarchy
from open_kicad_mcp.kicad.sexpr import Document, Node, parse, read_bytes
from open_kicad_mcp.kicad.symbol_edit import invalid
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring import ExpectedRevision, commit
from .authoring_symbols import NewName
from .common import ProjectPath, library_tool, locate
from .editing_symbols import Anchor

Action = Literal["copy", "rename", "delete", "export", "import", "move_anchor"]


# manage_library_footprint


class ManageFootprintInput(ToolInput):
    action: Action
    footprint: Annotated[
        str | None,
        Field(description="Library:Name or a .kicad_mod path, for every action but import."),
    ] = None
    library: Annotated[
        str | None,
        Field(
            description="For copy and import: the target, a nickname or a .pretty directory. "
            "A missing directory is made."
        ),
    ] = None
    new_name: NewName | None = None
    file: Annotated[
        str | None, Field(description="The .kicad_mod file that export writes or import reads.")
    ] = None
    anchor: Annotated[
        Anchor | None,
        Field(description="For move_anchor: where the new origin is, in mm, +Y down."),
    ] = None
    overwrite: bool = False
    project: ProjectPath = None
    expected_revision: ExpectedRevision = None


class ManageFootprintOutput(ToolOutput):
    action: Action
    source: str
    destination: str | None
    name: str
    path: str | None
    anchor_moved_by: Anchor | None = None
    coordinate_space: Literal["footprint_local_y_down"] = "footprint_local_y_down"
    revision: Annotated[str | None, Field(description="Of the file that `path` names.")]
    changed: bool


@dataclass(frozen=True)
class _Source:
    path: Path
    data: bytes
    document: Document

    @property
    def root(self) -> Node:
        return self.document.root


def _read(path: Path, field: str, expected_revision: str | None) -> _Source:
    data = read_bytes(path)
    check_revision(path, file_revision(data), expected_revision)
    document = parse(data, path=path)
    if document.root.head != "footprint":
        old = document.root.head == "module"
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is not a footprint file"
            + (", but one from before KiCad 6." if old else "."),
            field=field,
            reason="wrong_file_type",
            hint="Save it with a newer KiCad first." if old else None,
            path=str(path),
        )
    return _Source(path, data, document)


def _find(args: ManageFootprintInput, ctx: ToolContext, libs: Libraries) -> Path:
    """The file of ``footprint``. KiCad's own libraries may only be read."""
    raw = args.footprint or ""
    stock = tuple(libs.paths.stock.values()) if args.action in {"copy", "export"} else ()
    if split_lib_id(raw):
        return resolve_path(str(libs.footprint_file(raw)), ctx.settings, extra_roots=stock)
    if raw.endswith(".kicad_mod"):
        return resolve_path(raw, ctx.settings, base=libs.project_dir, extra_roots=stock)
    raise invalid(
        "Give Library:Name or the path of a .kicad_mod file.", "footprint", "malformed_lib_id"
    )


def target_folder(raw: str, ctx: ToolContext, libs: Libraries) -> Path:
    """A library to write footprints to. A path that does not exist yet is fine."""
    if not ("/" in raw or "\\" in raw or raw.endswith(".pretty")):
        return resolve_path(str(locate(raw, Kind.FOOTPRINT, ctx, libs)[1]), ctx.settings)
    path = resolve_path(raw, ctx.settings, base=libs.project_dir)
    if path.suffix != ".pretty" or (path.exists() and not path.is_dir()):
        raise invalid(
            "A footprint library is a directory whose name ends in .pretty.",
            "library",
            "wrong_suffix",
        )
    return path


def _rename(root: Node, new: str) -> None:
    """Change the name, and the Value when it only repeated the name."""
    old = (root.get(0) or "").rpartition(":")[2]
    value = field_node(root, "Value")
    if value is not None and value.get(1) == old:
        value.set(1, new)
    root.set(0, new)


def _written(path: Path, data: bytes, overwrite: bool) -> FileChange | None:
    """The write that puts ``data`` at ``path``, or None when it is there already."""
    if not path.exists():
        return FileChange(path, None, data)
    if not overwrite:
        raise exists([path])
    before = read_bytes(path)
    return None if before == data else FileChange(path, file_revision(before), data)


def exists(paths: Sequence[Path]) -> OkmError:
    return OkmError(
        ErrorKind.CONFLICT,
        f"{paths[0]} already exists.",
        reason="exists",
        hint="Set overwrite to replace it.",
        paths=[str(p) for p in paths],
    )


_USES = {
    "footprint": ("copy", "rename", "delete", "export", "move_anchor"),
    "library": ("copy", "import"),
    "file": ("export", "import"),
    "anchor": ("move_anchor",),
}


def _check(args: ManageFootprintInput) -> None:
    for name, actions in _USES.items():
        given = getattr(args, name) is not None
        if given != (args.action in actions):
            verb, reason = ("does not use", "unused") if given else ("needs", "missing")
            raise invalid(f"The action {args.action} {verb} {name}.", name, reason)
    if args.action == "rename" and args.new_name is None:
        raise invalid("A rename needs new_name.", "new_name", "missing")
    if args.new_name is not None:
        if args.action not in {"rename", "copy", "import"}:
            raise invalid(f"The action {args.action} does not use new_name.", "new_name", "unused")
        check_name(args.new_name, "new_name")


@library_tool
def manage_library_footprint(
    args: ManageFootprintInput, ctx: ToolContext, libs: Libraries
) -> ManageFootprintOutput:
    _check(args)
    file = None
    if args.file is not None:
        file = resolve_path(args.file, ctx.settings)
        if args.action == "export" and file.suffix != ".kicad_mod":
            raise invalid("Name a .kicad_mod file.", "file", "unsupported_extension")
    importing = args.action == "import"
    path = file if importing and file is not None else _find(args, ctx, libs)
    source = _read(path, "file" if importing else "footprint", args.expected_revision)
    name = args.new_name or path.stem
    changes: list[FileChange | None] = []
    target: Path | None = path
    if args.action in {"copy", "import"} and args.library is not None:
        check_name(name, "new_name")
        target = target_folder(args.library, ctx, libs) / f"{name}.kicad_mod"
        if target.exists() and target.samefile(path):
            raise invalid("The copy needs another name or library.", "new_name", "same_file")
        _rename(source.root, name)
        changes.append(_written(target, source.document.to_bytes(), args.overwrite))
    elif args.action == "export" and file is not None:
        target = file
        changes.append(_written(file, source.data, args.overwrite))
    elif args.action == "rename":
        target = path.with_name(f"{name}.kicad_mod")
        if target != path:
            if target.exists() and target.samefile(path):
                raise invalid(
                    "This file system does not tell the two names apart.",
                    "new_name",
                    "case_only_rename",
                    hint="Rename it to another name first.",
                )
            _rename(source.root, name)
            changes.append(_written(target, source.document.to_bytes(), args.overwrite))
            changes.append(FileChange(path, file_revision(source.data), None))
    elif args.action == "delete":
        target = None
        changes.append(FileChange(path, file_revision(source.data), None))
    elif args.anchor is not None:
        inspect(source.document).require_writable()
        move_anchor(source.root, args.anchor.dx, args.anchor.dy)
        changes.append(_written(path, source.document.to_bytes(), overwrite=True))
    wanted = [change for change in changes if change is not None]
    for change in wanted:
        if change.data is not None:
            parse(change.data, path=change.path)
    if args.action in {"rename", "delete"}:
        _warn_if_used(path, ctx, libs)
    changed = commit(ctx, target or path, wanted, f"manage_library_footprint {args.action}")
    return ManageFootprintOutput(
        action=args.action,
        source=str(path),
        destination=str(target) if target not in (None, path) else None,
        name=name,
        path=str(target) if target else None,
        anchor_moved_by=args.anchor,
        revision=file_revision(read_bytes(target)) if target else None,
        changed=changed,
    )


def _warn_if_used(path: Path, ctx: ToolContext, libs: Libraries) -> None:
    """Say which files of the project still name the footprint."""
    folder, nickname = libs.project_dir, libs.nickname_of(Kind.FOOTPRINT, path.parent)
    if folder is None or nickname is None:
        return
    name = f"{nickname}:{path.stem}"
    users = [p for p in folder.glob("*.kicad_pcb") if _names(read_bytes(p), name)]
    for project in folder.glob("*.kicad_pro"):
        root = project.with_suffix(".kicad_sch")
        if root.is_file():
            files = walk_hierarchy(root, allowed_roots=ctx.settings.allowed_roots).files
            users += [p for p, f in files.items() if _names(f.document.to_bytes(), name)]
    if users:
        listed = ", ".join(sorted({p.name for p in users}))
        ctx.warn("footprint_referenced_by_project", f"{listed} still names {name}.")


def _names(data: bytes, lib_id: str) -> bool:
    return f'"{lib_id}"'.encode() in data


# export_footprints_to_library


class ExportFootprintsInput(ToolInput):
    board: BoardPath
    board_source: ReadSource = "auto"
    references: Annotated[
        list[str] | None, Field(min_length=1, description="Default: every footprint.")
    ] = None
    library: Annotated[
        str, Field(description="Nickname, or a .pretty directory, which is made if missing.")
    ]
    name_from: Annotated[
        Literal["lib_id", "value", "reference"],
        Field(description="What names a footprint."),
    ] = "lib_id"
    duplicate_names: Annotated[
        Literal["first", "suffix"],
        Field(
            description="Several footprints with one name: save the first and list the rest as "
            "skipped, or save each, the later ones as <name>_2, <name>_3 and so on."
        ),
    ] = "first"
    normalise: Annotated[
        bool,
        Field(
            description="Turn footprints back to the front, with the texts of a library item. "
            "Position, rotation and nets are always removed."
        ),
    ] = True
    overwrite: bool = False
    project: ProjectPath = None


class WrittenFootprint(Record):
    reference: Annotated[str, Field(description="Of the board footprint it was saved from.")]
    uuid: Annotated[str, Field(description="Of the board footprint it was saved from.")]
    name: str
    path: str


class SkippedFootprint(Record):
    reference: str
    uuid: str
    reason: str
    message: str


class ExportFootprintsOutput(ToolOutput):
    source: Literal["live", "saved_file"]
    source_evidence: SourceEvidence
    library: str
    written: list[WrittenFootprint]
    skipped: list[SkippedFootprint]
    revision: str
    changed: bool


def board_project(path: Path) -> str | None:
    """The folder of the project that a board belongs to."""
    return next((str(f) for f in path.parents if any(f.glob("*.kicad_pro"))), None)


class LibraryScope(ToolInput):
    """Opens the libraries of a project in :func:`library_tool`."""

    project: str | None


async def export_footprints_to_library(
    args: ExportFootprintsInput, ctx: ToolContext
) -> ExportFootprintsOutput:
    read = await read_board(ctx, args.board, args.board_source)

    @library_tool
    def work(scope: LibraryScope, ctx: ToolContext, libs: Libraries) -> ExportFootprintsOutput:
        folder = target_folder(args.library, ctx, libs)
        plan, skipped = _saved_footprints(args, read.board, folder, ctx)
        present = [path for path in plan if path.exists()]
        if present and not args.overwrite:
            raise exists(present)
        changes = [
            change
            for path, (_, _, data) in plan.items()
            if (change := _written(path, data, overwrite=True)) is not None
        ]
        changed = commit(ctx, folder, changes, "export_footprints_to_library")
        fields = read.fields()
        return ExportFootprintsOutput(
            source=fields["source"],
            source_evidence=fields["source_evidence"],
            library=str(folder),
            written=[
                WrittenFootprint(reference=reference, uuid=uuid, name=path.stem, path=str(path))
                for path, (reference, uuid, _) in plan.items()
            ],
            skipped=skipped,
            revision=library_revision(folder),
            changed=changed,
        )

    return await work(LibraryScope(project=args.project or board_project(read.path)), ctx)


def _saved_footprints(
    args: ExportFootprintsInput, board: BoardDoc, folder: Path, ctx: ToolContext
) -> tuple[dict[Path, tuple[str, str, bytes]], list[SkippedFootprint]]:
    """The files to write, each with its footprint's reference and uuid, in board order, and
    what is left out."""
    footprints = list(
        board.footprints()
    )  # board order, so later same-named ones are numbered in it
    if args.references is not None:
        missing = [r for r in args.references if r not in map(reference_of, footprints)]
        if missing:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no footprint {', '.join(missing)}.",
                what="footprint",
                name=missing[0],
                field="references",
                missing=missing,
            )
        footprints = [f for f in footprints if reference_of(f) in args.references]
    plan: dict[Path, tuple[str, str, bytes]] = {}
    skipped: list[SkippedFootprint] = []
    taken: dict[str, str] = {}
    for footprint in footprints:
        reference, uuid = reference_of(footprint), item_id(footprint) or ""
        texts = {
            "lib_id": (footprint.get(0) or "").rpartition(":")[2],
            "value": field_value(footprint, "Value"),
            "reference": reference,
        }
        name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "_", texts[args.name_from]).strip(". ")
        reason, message = "", ""
        if not name:
            reason, message = "no_name", f"It has no {args.name_from}."
        elif name.casefold() in taken and args.duplicate_names == "first":
            reason = "duplicate_name"
            message = (
                f"{taken[name.casefold()]} was saved as {name} already. Its contents may differ; "
                'duplicate_names: "suffix" saves it under a numbered name.'
            )
        else:
            if name.casefold() in taken:
                first, number = name, 2
                while f"{first}_{number}".casefold() in taken:
                    number += 1
                name = f"{first}_{number}"
                ctx.warn(
                    "duplicate_name_renamed",
                    f"{reference} has the same name as {taken[first.casefold()]}; saved as {name}.",
                )
            try:
                form = library_form(footprint, board, unflip=args.normalise)
            except OkmError as exc:
                if exc.kind is not ErrorKind.PLAN_BLOCKED:
                    raise
                reason, message = str(exc.reason or "unsupported"), exc.message
            else:
                taken[name.casefold()] = reference
                document = library_document(form, name, board, reset_texts=args.normalise)
                plan[folder / f"{name}.kicad_mod"] = (reference, uuid, document.to_bytes())
        if reason:
            skipped.append(
                SkippedFootprint(reference=reference, uuid=uuid, reason=reason, message=message)
            )
    if not plan:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "There is no footprint to save.",
            what="footprint",
            name="",
            skipped=[s.model_dump() for s in skipped],
        )
    return plan, skipped


MANAGE_FOOTPRINT_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="manage_library_footprint",
        description="Copy, rename or delete a footprint of a library, export it to a file or "
        "import one, or move its origin. Give `project` to be told when a renamed or deleted "
        "footprint is still in use there.",
        input=ManageFootprintInput,
        output=ManageFootprintOutput,
        handler=manage_library_footprint,
        mode_class="write",
        access="write-file",
        destructive=True,
        idempotent=False,
    ),
    ToolSpec(
        name="export_footprints_to_library",
        description="Save footprints that are placed on a board to a footprint library, for "
        "example to recover a lost library.",
        input=ExportFootprintsInput,
        output=ExportFootprintsOutput,
        handler=export_footprints_to_library,
        mode_class="write",
        access="write-file",
        destructive=True,
    ),
)
