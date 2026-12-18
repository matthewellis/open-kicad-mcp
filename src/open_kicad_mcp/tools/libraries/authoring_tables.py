# SPDX-License-Identifier: Apache-2.0
"""Authoring of library tables: register, remove and change rows."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.from_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.formats import FileType, FormatInfo
from open_kicad_mcp.kicad.libraries import Kind, Libraries
from open_kicad_mcp.kicad.library_edit import (
    TableEdit,
    check_name,
    check_revision,
    check_table_text,
    has_flag,
    library_revision,
    library_uri,
    project_format,
    set_flag,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput, ToolSpec

from .authoring import ExpectedRevision, commit
from .common import ProjectPath, library_tool
from .tables import ListLibraryTableInput, TableEntry, table_entry

Scope = Literal["project", "global"]
# Every table type has the same features, and they depend only on the KiCad version.
_TABLE_FORMAT = FormatInfo(FileType.SYMBOL_LIB_TABLE, None, None, None, None)
LibraryType = Literal[
    "KiCad",
    "Legacy",
    "Altium",
    "Eagle",
    "CADSTAR",
    "EasyEDA",
    "EasyEDAPro",
    "Database",
    "HTTP",
    "GEDA",
]
SUFFIXES = {
    Kind.FOOTPRINT: (".pretty",),
    Kind.SYMBOL: (".kicad_sym", ".kicad_symdir"),
    Kind.DESIGN_BLOCK: (".kicad_blocks",),
}
# The names KiCad itself writes in a table, read from the KiCad 9 and 10 programs.
TYPE_NAMES: dict[Kind, dict[str, str]] = {
    Kind.SYMBOL: {
        "KiCad": "KiCad",
        "Legacy": "Legacy",
        "Altium": "Altium",
        "Eagle": "EAGLE",
        "CADSTAR": "CADSTAR Schematic Archive",
        "EasyEDA": "EasyEDA (JLCEDA) Std",
        "EasyEDAPro": "EasyEDA (JLCEDA) Pro",
        "Database": "Database",
        "HTTP": "HTTP",
    },
    Kind.FOOTPRINT: {
        "KiCad": "KiCad",
        "Legacy": "Legacy",
        "Altium": "Altium Designer",
        "Eagle": "Eagle",
        "CADSTAR": "CADSTAR PCB Archive",
        "EasyEDA": "EasyEDA / JLCEDA Std",
        "EasyEDAPro": "EasyEDA / JLCEDA Pro",
        "GEDA": "gEDA / Lepton EDA",
    },
    Kind.DESIGN_BLOCK: {"KiCad": "KiCad"},
}


def _kicad_major(ctx: ToolContext) -> int | None:
    """The installed KiCad's major version. Called from a worker thread."""
    text = (anyio.from_thread.run(ctx.kicad.cli_version) or "").partition(".")[0]
    return int(text) if text.isdigit() else None


def _table_path(
    kind: Kind, scope: Scope, table_path: str | None, ctx: ToolContext, libs: Libraries
) -> tuple[Path, Path | None]:
    """The table file to write, and the directory that ``${KIPRJMOD}`` stands for.

    KiCad's template for the global table is never written, and a global table is never created:
    KiCad would then skip its first-run setup.
    """
    if table_path is not None:
        path = resolve_path(table_path, ctx.settings, base=libs.project_dir)
        return path, path.parent
    if scope == "project":
        if libs.project_dir is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "The project table needs `project`.",
                field="project",
                reason="missing",
            )
        return resolve_path(kind.table, ctx.settings, base=libs.project_dir), libs.project_dir
    path, source = libs.global_table(kind)
    if path is None or source != "user":
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no global {kind.table} yet.",
            what="library_table",
            name=kind.table,
            searched=list(libs.paths.config_searched),
            hint="Start KiCad once so that it creates its tables, or use the project scope.",
        )
    return resolve_path(str(path), ctx.settings), libs.project_dir


def _open(
    args: ListLibraryTableInput, expected: str | None, ctx: ToolContext, libs: Libraries
) -> tuple[TableEdit, Path | None]:
    kind = Kind[args.table_type.upper()]
    path, project_dir = _table_path(kind, args.scope, args.table_path, ctx, libs)
    if not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {path}.",
            what="library_table",
            name=path.name,
            searched=[str(path)],
        )
    table = TableEdit.open(path, kind)
    check_revision(path, table.file.revision, expected)
    return table, project_dir


# Registration


class RegisterInput(ToolInput):
    library_path: Annotated[str, Field(description="The library. It may not exist yet.")]
    nickname: Annotated[str | None, Field(description="Default: the name without suffix.")] = None
    scope: Scope = "project"
    project: ProjectPath = None
    description: str = ""
    replace_existing: Annotated[
        bool, Field(description="Point an existing row of this nickname at the library.")
    ] = False
    row_type: Annotated[
        Literal["library", "table"],
        Field(description="table registers another library table file. Needs KiCad 10."),
    ] = "library"
    library_type: Annotated[
        LibraryType, Field(description="File format, to use a library of another program in place.")
    ] = "KiCad"
    expected_revision: ExpectedRevision = None


class RegisterFootprintLibraryInput(RegisterInput):
    library_path: Annotated[str, Field(description="The .pretty directory. It may not exist yet.")]


class RegisterSymbolLibraryInput(RegisterInput):
    library_path: Annotated[
        str,
        Field(description="The .kicad_sym file or .kicad_symdir directory. It may not exist yet."),
    ]


class RegisterDesignBlockLibraryInput(RegisterInput):
    library_path: Annotated[
        str, Field(description="The .kicad_blocks directory. It may not exist yet.")
    ]
    create: Annotated[
        bool, Field(description="Create the empty library directory if it does not exist.")
    ] = False


class RegisterOutput(ToolOutput):
    nickname: str
    scope: Scope
    table: str
    uri: str
    requested_path: str
    state: Literal["inserted", "unchanged", "updated"]
    existing_uri: str | None
    repaired_table_root: bool
    created_table: bool
    revision: str
    changed: bool


def _reaches(table: Path, target: Path, kind: Kind, libs: Libraries) -> bool:
    """Whether ``table`` is ``target`` or includes it, directly or through other tables."""
    todo, seen = [table], set[str]()
    while todo:
        path = todo.pop()
        real = os.path.realpath(path)
        if real == os.path.realpath(target):
            return True
        if real in seen or not path.is_file():
            continue
        seen.add(real)
        rows = libs.read_table(path, kind, libs.project_dir).rows
        todo += [row.path for row in rows if row.is_table and row.path is not None]
    return False


def _row_type(args: RegisterInput, kind: Kind, ctx: ToolContext) -> str:
    """The row's type as KiCad writes it, after checking it and the path's suffix."""
    if args.row_type == "table":
        _TABLE_FORMAT.require("fmt_nested_lib_tables", kicad_major=_kicad_major(ctx) or 10)
        return "Table"
    if args.library_type not in TYPE_NAMES[kind]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"KiCad has no {kind.label} libraries of the type {args.library_type}.",
            field="library_type",
            reason="unsupported_library_type",
            valid_types=list(TYPE_NAMES[kind]),
        )
    suffixes = SUFFIXES[kind]
    if args.library_type == "KiCad" and not args.library_path.rstrip("/\\").endswith(suffixes):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"A KiCad {kind.label} library ends in {' or '.join(suffixes)}.",
            field="library_path",
            reason="unsupported_extension",
        )
    if args.library_type == "GEDA" and _kicad_major(ctx) == 9:
        return "GEDA/Pcb"
    return TYPE_NAMES[kind][args.library_type]


def _register(args: RegisterInput, kind: Kind, ctx: ToolContext, libs: Libraries) -> RegisterOutput:
    if args.nickname is not None:
        check_name(args.nickname, "nickname")
    check_table_text(args.description, "description")
    check_table_text(args.library_path, "library_path")
    row_type = _row_type(args, kind, ctx)
    path, project_dir = _table_path(kind, args.scope, None, ctx, libs)
    stock = tuple(libs.paths.stock.values())
    library = resolve_path(
        args.library_path, ctx.settings, base=libs.project_dir, extra_roots=stock
    )
    nickname = args.nickname if args.nickname is not None else library.stem
    check_name(nickname, "nickname")
    if args.row_type == "table" and _reaches(library, path, kind, libs):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{library.name} would include itself.",
            field="library_path",
            reason="table_cycle",
        )
    make = isinstance(args, RegisterDesignBlockLibraryInput) and args.create
    make = make and not library.exists()
    if make:  # only inside the allowed roots, not in KiCad's own folders
        resolve_path(args.library_path, ctx.settings, base=libs.project_dir)
    elif not library.exists():
        ctx.warn("library_missing", f"{library} does not exist yet.")
    if library.suffix == ".kicad_symdir" and project_dir is not None:
        major = project_format(project_dir)
        if major is not None and major < 10:
            ctx.warn("symdir_requires_kicad_10", "KiCad 9 cannot read symbol library folders.")

    created = not path.exists()
    table = (
        TableEdit.create(path, kind) if created else TableEdit.open(path, kind, repair_root=True)
    )
    repaired = table.file.document.changed and not created
    check_revision(path, table.file.revision, args.expected_revision)
    uri = library_uri(library, project_dir if args.scope == "project" else None)
    row = table.find(nickname)
    state: Literal["inserted", "unchanged", "updated"] = "unchanged"
    existing: str | None = None
    if row is None:
        table.insert(nickname, row_type, uri, args.description)
        state = "inserted"
    else:
        old_type, existing = row.value_of("type") or "", row.value_of("uri")
        differs = existing != uri or old_type.lower() != row_type.lower()
        if args.replace_existing and differs:
            if existing is None:
                raise _no_uri(nickname, path)
            row.set_child("uri", uri)
            if old_type.lower() != row_type.lower():
                row.set_child("type", row_type)
            state = "updated"
        elif existing != uri and _target(nickname, path, kind, libs) != library:
            ctx.warn(
                "nickname_points_elsewhere",
                f"{nickname} is already registered for {existing}. "
                "Set replace_existing to change it.",
            )
    written = table.find(nickname)
    assert written is not None
    changed = commit(ctx, path, table.changes(), f"register_{kind.label}_library")
    if make:
        library.mkdir(parents=True)
        changed = True
    return RegisterOutput(
        nickname=nickname,
        scope=args.scope,
        table=str(path),
        uri=written.value_of("uri") or "",
        requested_path=str(library),
        state=state,
        existing_uri=existing,
        repaired_table_root=repaired,
        created_table=created,
        revision=library_revision(path),
        changed=changed,
    )


def _target(nickname: str, table: Path, kind: Kind, libs: Libraries) -> Path | None:
    """Where the existing row of a nickname leads."""
    try:
        rows = libs.read_table(table, kind, libs.project_dir).rows
    except OkmError:  # the root is being repaired
        return None
    found = next((row.path for row in rows if row.name == nickname), None)
    return Path(os.path.realpath(found)) if found else None


def _no_uri(nickname: str, path: Path) -> OkmError:
    return OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"The row of {nickname} has no uri to change.",
        field="nickname",
        reason="row_without_uri",
        path=str(path),
    )


@library_tool
def register_footprint_library(
    args: RegisterFootprintLibraryInput, ctx: ToolContext, libs: Libraries
) -> RegisterOutput:
    return _register(args, Kind.FOOTPRINT, ctx, libs)


@library_tool
def register_symbol_library(
    args: RegisterSymbolLibraryInput, ctx: ToolContext, libs: Libraries
) -> RegisterOutput:
    return _register(args, Kind.SYMBOL, ctx, libs)


@library_tool
def register_design_block_library(
    args: RegisterDesignBlockLibraryInput, ctx: ToolContext, libs: Libraries
) -> RegisterOutput:
    return _register(args, Kind.DESIGN_BLOCK, ctx, libs)


# Removing and changing rows


class RemoveEntryInput(ListLibraryTableInput):
    nicknames: Annotated[
        list[str], Field(min_length=1, description="Exact nicknames of the rows to remove.")
    ]
    dry_run: Annotated[bool, Field(description="Check and report without writing.")] = False
    expected_revision: ExpectedRevision = None


class TableEditOutput(ToolOutput):
    table_path: str
    table_type: Literal["symbol", "footprint", "design_block"]
    dry_run: bool
    revision: str
    changed: bool


class RemoveEntryOutput(TableEditOutput):
    removed: list[TableEntry]
    not_found: list[str]
    table_references_removed: list[str]
    referenced_library_count: int
    remaining_count: int


def _missing(names: list[str], table: TableEdit) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        f"{table.file.path.name} has no row called {' or '.join(names)}.",
        what="library_table_entry",
        name=names[0],
        candidates=table.nicknames,
    )


@library_tool
def remove_library_table_entry(
    args: RemoveEntryInput, ctx: ToolContext, libs: Libraries
) -> RemoveEntryOutput:
    edit, project_dir = _open(args, args.expected_revision, ctx, libs)
    path, kind = edit.file.path, edit.kind
    wanted = list(dict.fromkeys(args.nicknames))
    not_found = [name for name in wanted if name not in edit.nicknames]
    if len(not_found) == len(wanted):
        raise _missing(wanted, edit)
    before = libs.read_table(path, kind, project_dir)
    removed = [
        table_entry(before, row, kind, project_dir, libs)
        for row in before.rows
        if row.name in wanted
    ]
    for row in edit.rows:
        if row.value_of("name") in wanted:
            edit.file.root.remove(row)
    references = [entry for entry in removed if entry.is_table_reference]
    count = sum(entry.included_library_count or 0 for entry in references)
    if references:
        verb = "would become" if args.dry_run else "become"
        ctx.warn(
            "table_reference_removed",
            f"{count} libraries in the referenced table {verb} unregistered.",
        )
    changed = _finish(edit, args.dry_run, ctx, "remove_library_table_entry")
    return RemoveEntryOutput(
        table_path=str(path),
        table_type=args.table_type,
        dry_run=args.dry_run,
        removed=removed,
        not_found=not_found,
        table_references_removed=[entry.name for entry in references],
        referenced_library_count=count,
        remaining_count=len(edit.rows),
        revision=library_revision(path),
        changed=changed,
    )


def _finish(edit: TableEdit, dry_run: bool, ctx: ToolContext, label: str) -> bool:
    """Check the edit, and write it unless this is a dry run."""
    changes = edit.changes()
    return not dry_run and commit(ctx, edit.file.path, changes, label)


class SetUriInput(ListLibraryTableInput):
    nickname: str
    uri: Annotated[
        str | None,
        Field(description="New location, written as given; may use variables such as ${KIPRJMOD}."),
    ] = None
    enabled: bool | None = None
    hidden: Annotated[
        bool | None, Field(description="Hide the library in KiCad's choosers. Needs KiCad 10.")
    ] = None
    position: Annotated[
        Annotated[int, Field(ge=0)] | Literal["first", "last"] | None,
        Field(description="Move the row to this place, counted from 0."),
    ] = None
    description: str | None = None
    options: str | None = None
    dry_run: Annotated[bool, Field(description="Check and report without writing.")] = False
    expected_revision: ExpectedRevision = None


class SetUriOutput(TableEditOutput):
    nickname: str
    previous_uri: str
    uri: str
    resolved_path: str | None
    exists: bool
    enabled: bool
    hidden: bool
    position: int


def _set_row(args: SetUriInput, row: Node, edit: TableEdit, ctx: ToolContext) -> None:
    texts = {"uri": args.uri, "descr": args.description, "options": args.options}
    for head, text in texts.items():
        if text is not None:
            check_table_text(text, "description" if head == "descr" else head)
            row.set_child(head, text)
    if args.enabled is not None:
        set_flag(row, "disabled", not args.enabled)
    if args.hidden is not None:
        if args.hidden:
            # A table does not say which KiCad it is for, so the installed one decides.
            _TABLE_FORMAT.require("fmt_lib_table_hidden", kicad_major=_kicad_major(ctx) or 10)
        set_flag(row, "hidden", args.hidden)
    if args.position is not None:
        last = len(edit.rows) - 1
        place = {"first": 0, "last": last}.get(str(args.position), args.position)
        if not isinstance(place, int) or place > last:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"The last position in this table is {last}.",
                field="position",
                reason="out_of_range",
            )
        edit.move(row, place)


@library_tool
def set_library_table_uri(args: SetUriInput, ctx: ToolContext, libs: Libraries) -> SetUriOutput:
    fields = ("uri", "enabled", "hidden", "position", "description", "options")
    if all(getattr(args, name) is None for name in fields):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Give at least one of {', '.join(fields)}.",
            field="uri",
            reason="missing",
        )
    if args.uri is not None and not args.uri.strip():
        raise OkmError(ErrorKind.INVALID_ARGUMENT, "The uri is empty.", field="uri", reason="empty")
    edit, project_dir = _open(args, args.expected_revision, ctx, libs)
    path = edit.file.path
    row = edit.find(args.nickname)
    if row is None:
        raise _missing([args.nickname], edit)
    previous = row.value_of("uri")
    if previous is None:
        raise _no_uri(args.nickname, path)
    _set_row(args, row, edit, ctx)
    changed = _finish(edit, args.dry_run, ctx, "set_library_table_uri")
    uri = row.value_of("uri") or ""
    target, _ = libs.resolve_uri(uri, path.parent, project_dir)
    exists = target is not None and target.exists()
    if not exists:
        ctx.warn("target_missing", f"Nothing exists at {target or uri}.")
    return SetUriOutput(
        table_path=str(path),
        table_type=args.table_type,
        dry_run=args.dry_run,
        nickname=args.nickname,
        previous_uri=previous,
        uri=uri,
        resolved_path=str(target) if target else None,
        exists=exists,
        enabled=not has_flag(row, "disabled"),
        hidden=has_flag(row, "hidden"),
        position=edit.rows.index(row),
        revision=library_revision(path),
        changed=changed,
    )


def _spec(name: str, description: str, models: Any, handler: Callable[..., Any]) -> ToolSpec:
    removing = name == "remove_library_table_entry"
    return ToolSpec(
        name=name,
        description=description,
        input=models[0],
        output=models[1],
        handler=handler,
        mode_class="write",
        access="write-file",
        destructive=removing,
        idempotent=not removing,
    )


TABLE_TOOLS: tuple[ToolSpec, ...] = (
    _spec(
        "register_footprint_library",
        "Add a .pretty directory to the project's or the global footprint library table, so "
        "KiCad finds it.",
        (RegisterFootprintLibraryInput, RegisterOutput),
        register_footprint_library,
    ),
    _spec(
        "register_symbol_library",
        "Add a symbol library to the project's or the global symbol library table, so KiCad "
        "finds it.",
        (RegisterSymbolLibraryInput, RegisterOutput),
        register_symbol_library,
    ),
    _spec(
        "register_design_block_library",
        "Add a .kicad_blocks directory to the project's or the global design block library "
        "table, so KiCad finds it. The project table is created if needed.",
        (RegisterDesignBlockLibraryInput, RegisterOutput),
        register_design_block_library,
    ),
    _spec(
        "remove_library_table_entry",
        "Remove rows from a library table by nickname. The libraries themselves stay.",
        (RemoveEntryInput, RemoveEntryOutput),
        remove_library_table_entry,
    ),
    _spec(
        "set_library_table_uri",
        "Change a row of a library table: where it points, whether it is enabled or hidden, "
        "its place, description or options.",
        (SetUriInput, SetUriOutput),
        set_library_table_uri,
    ),
)
