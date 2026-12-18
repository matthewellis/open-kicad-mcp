# SPDX-License-Identifier: Apache-2.0
"""The top-level sheets of a KiCad 10 project (A-INV-SCH-13)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.documents import blank_schematic, new_uuid
from open_kicad_mcp.kicad.formats import inspect_file
from open_kicad_mcp.kicad.json_file import Json, dump_json, parse_json
from open_kicad_mcp.kicad.safety import check_not_open_in_kicad
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, edit_design
from open_kicad_mcp.kicad.schematic.hierarchy import walk_hierarchy
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

Action = Literal["list", "add", "remove", "rename", "reorder"]
KEY = "top_level_sheets"


class TopLevelInput(ToolInput):
    project: Annotated[str, Field(description="The .kicad_pro or its directory.")]
    action: Annotated[Action, Field(description="'list' writes nothing.")]
    file: Annotated[
        str | None,
        Field(
            description="add, remove, rename: the .kicad_sch, relative to the project. 'add' "
            "creates it in the KiCad 10 format when it is missing."
        ),
    ] = None
    name: Annotated[str | None, Field(description="The sheet's name (add, rename).")] = None
    order: Annotated[
        list[str] | None,
        Field(description="reorder: every current top-level file exactly once."),
    ] = None
    delete_file: Annotated[
        bool, Field(description="remove: also delete the file, unless another sheet uses it.")
    ] = False
    expected_revision: Annotated[
        str | None, Field(description="Refuse if the .kicad_pro is not at this revision.")
    ] = None


class TopLevelSheet(Record):
    file: str
    name: str
    uuid: str
    #: Null when the file is missing.
    page: str | None


class TopLevelOutput(ToolOutput):
    top_level_sheets: list[TopLevelSheet]
    created_files: list[str]
    revision: str
    changed: bool


@dataclass
class _Entry:
    file: str
    name: str
    uuid: str
    row: Json

    def to_json(self) -> Json:
        return {**self.row, "uuid": self.uuid, "name": self.name, "filename": self.file}


def _bad(message: str, reason: str, field: str, **details: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **details)


def _listed(project: Json) -> list[_Entry] | None:
    """The project's list, or None when it has none, which means the one root sheet."""
    schematic: Any = project.get("schematic")
    listed: Any = schematic.get(KEY) if isinstance(schematic, dict) else None
    if listed is None:
        return None
    if not isinstance(listed, list):
        raise _bad("schematic.top_level_sheets is not a list.", "malformed_project", "project")
    found: list[_Entry] = []
    for item in cast("list[Any]", listed):
        row = cast(Json, item) if isinstance(item, dict) else {}
        file, name, uuid = row.get("filename"), row.get("name", ""), row.get("uuid", "")
        if not isinstance(file, str) or not file or not isinstance(name, str):
            raise _bad("A top-level sheet has no file name.", "malformed_project", "project")
        found.append(_Entry(file, name, str(uuid or ""), row))
    return found


def _file_uuid(path: Path) -> str:
    if not path.is_file():
        return ""
    root = parse(read_bytes(path), path=path).root
    return root.value_of("uuid") or ""


def _root_entry(files: ProjectFiles) -> _Entry:
    root = files.roles["root_schematic"]
    return _Entry(root.name, files.name, _file_uuid(root), {})


def _current(files: ProjectFiles, project: Json) -> list[_Entry]:
    listed = _listed(project)
    return [_root_entry(files)] if listed is None else listed


def _page(path: Path) -> str | None:
    if not path.is_file():
        return None
    root = parse(read_bytes(path), path=path).root
    pages = root.find("sheet_instances")
    for entry in pages.find_all("path") if pages is not None else ():
        if entry.get(0) == "/":
            return entry.value_of("page") or "1"
    return "1"


def _relative(files: ProjectFiles, ctx: ToolContext, raw: str) -> tuple[str, Path]:
    raw = raw if raw.endswith(".kicad_sch") else f"{raw}.kicad_sch"
    path = resolve_path(raw, ctx.settings, base=files.directory)
    if not path.is_relative_to(files.directory.resolve()):
        raise _bad(f"{raw} is not inside the project folder.", "outside_project", "file")
    return path.relative_to(files.directory.resolve()).as_posix(), path


def _find(entries: list[_Entry], file: str) -> _Entry:
    found = next((e for e in entries if Path(e.file).as_posix() == file), None)
    if found is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{file} is not a top-level sheet of the project.",
            what="sheet",
            name=file,
            top_level=[e.file for e in entries],
        )
    return found


def _next_page(files: ProjectFiles, entries: list[_Entry]) -> str:
    pages = [_page(files.directory / e.file) for e in entries]
    numbers = [int(p) for p in pages if p is not None and p.isascii() and p.isdigit()]
    return str(max(numbers, default=len(entries)) + 1)


async def set_top_level_sheets(args: TopLevelInput, ctx: ToolContext) -> TopLevelOutput:
    files = resolve_project(args.project, ctx.settings)
    _check_arguments(args)
    created: list[str] = []

    def plan(design: DesignEdit) -> None:
        design.anchor = files.directory
        data = read_bytes(files.project_file)
        revision = file_revision(data)
        if args.expected_revision not in (None, revision):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{files.project_file.name} changed since it was read.",
                reason="revision_mismatch",
                hint="List the top-level sheets again and retry with the current revision.",
                paths=[str(files.project_file)],
                expected_revision=args.expected_revision,
                current_revision=revision,
            )
        root = files.roles["root_schematic"]
        if not root.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The project has no schematic {root.name}.",
                what="file",
                name=root.name,
                path=str(root),
            )
        if args.action == "list":
            return
        inspect_file(root).require("fmt_multi_top_sheets")
        check_not_open_in_kicad(files.project_file)
        project = parse_json(data, files.project_file)
        entries = _current(files, project)
        entries = _change(args, ctx, files, design, entries, created)
        schematic = cast(Json, project.setdefault("schematic", {}))
        schematic[KEY] = [e.to_json() for e in entries]
        design.file(files.project_file, revision, dump_json(project, like=data))

    before = file_revision(read_bytes(files.project_file))
    await edit_design(ctx, plan)
    data = read_bytes(files.project_file)
    project = parse_json(data, files.project_file)
    sheets = [
        TopLevelSheet(file=e.file, name=e.name, uuid=e.uuid, page=_page(files.directory / e.file))
        for e in _current(files, project)
    ]
    revision = file_revision(data)
    return TopLevelOutput(
        top_level_sheets=sheets,
        created_files=created,
        revision=revision,
        changed=revision != before,
    )


def _check_arguments(args: TopLevelInput) -> None:
    needs: dict[str, tuple[str, ...]] = {
        "add": ("file",),
        "remove": ("file",),
        "rename": ("file", "name"),
        "reorder": ("order",),
    }
    for name in needs.get(args.action, ()):
        if getattr(args, name) is None:
            raise _bad(f"{args.action} needs {name}.", "missing_argument", name)
    if args.name is not None and (not args.name.strip() or not args.name.isprintable()):
        raise _bad("The sheet name needs printable text.", "bad_name", "name")


def _change(
    args: TopLevelInput,
    ctx: ToolContext,
    files: ProjectFiles,
    design: DesignEdit,
    entries: list[_Entry],
    created: list[str],
) -> list[_Entry]:
    if args.action == "reorder":
        assert args.order is not None
        by_file = {Path(e.file).as_posix(): e for e in entries}
        wanted = [_relative(files, ctx, f)[0] for f in args.order]
        if sorted(wanted) != sorted(by_file):
            raise _bad(
                "order must name every top-level sheet exactly once.",
                "order_mismatch",
                "order",
                top_level=sorted(by_file),
            )
        return [by_file[f] for f in wanted]
    assert args.file is not None
    file, path = _relative(files, ctx, args.file)
    if args.action == "add":
        if any(Path(e.file).as_posix() == file for e in entries):
            raise _bad(f"{file} is already a top-level sheet.", "already_top_level", "file")
        if path.exists():
            if not path.is_file():
                raise _bad(f"{file} is not a file.", "not_a_file", "file")
            uuid = _file_uuid(path)
            if not uuid:
                raise _bad(f"{file} has no sheet UUID.", "malformed_schematic", "file")
        else:
            if not path.parent.is_dir():
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"There is no folder {path.parent}.",
                    what="directory",
                    name=path.parent.name,
                    path=str(path.parent),
                )
            uuid = new_uuid()
            page = _next_page(files, entries)
            design.create(path, blank_schematic(major=10, sheet_uuid=uuid, page=page))
            created.append(str(path))
        return [*entries, _Entry(file, args.name or path.stem, uuid, {})]
    entry = _find(entries, file)
    if args.action == "rename":
        assert args.name is not None
        entry.name = args.name
        return entries
    rest = [e for e in entries if e is not entry]
    if not rest:
        raise _bad("The last top-level sheet cannot be removed.", "last_sheet", "file")
    if path == files.roles["root_schematic"].resolve():
        ctx.warn(
            "project_root_removed",
            f"kicad-cli and the tools that take the project still open {path.name}.",
        )
    if args.delete_file and path.is_file():
        _refuse_used(files, ctx, rest, path)
        design.remove(path, file_revision(read_bytes(path)))
    return rest


def _refuse_used(files: ProjectFiles, ctx: ToolContext, rest: list[_Entry], path: Path) -> None:
    for entry in rest:
        top = files.directory / entry.file
        if not top.is_file():
            continue
        design = walk_hierarchy(
            top, project_file=files.project_file, allowed_roots=ctx.settings.allowed_roots
        )
        if path in design.files and path != design.root.path:
            raise _bad(
                f"{entry.file} uses {path.name} as a subsheet, so the file is kept.",
                "file_in_use",
                "delete_file",
            )


__all__ = ["TopLevelInput", "TopLevelOutput", "set_top_level_sheets"]
