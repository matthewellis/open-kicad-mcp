# SPDX-License-Identifier: Apache-2.0
"""Library tables: which libraries are registered, and what a table file says."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import (
    Kind,
    Libraries,
    Library,
    Table,
    TableRow,
    footprint_names,
    load_symbols,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import ProjectPath, library_tool


class ListLibrariesInput(ToolInput):
    scope: Annotated[
        Literal["global", "project", "all"],
        Field(description="Which tables to read. The project's table needs `project`."),
    ] = "all"
    project: ProjectPath = None
    include_counts: Annotated[bool, Field(description="Count the items in each library.")] = False
    include_missing: Annotated[
        bool, Field(description="Keep rows whose library does not exist.")
    ] = True


class ListFootprintLibrariesInput(ListLibrariesInput):
    scan_dirs: Annotated[
        list[str] | None,
        Field(description="Directories whose .pretty folders are listed too."),
    ] = None


class LibraryRow(Record):
    nickname: str
    scope: Literal["global", "project", "scanned"]
    uri: str
    resolved_path: str | None
    exists: bool
    type: str
    options: str
    description: str
    via_table: list[str]
    shadowed: bool


class FootprintLibraryRow(LibraryRow):
    footprint_count: int | None


class SymbolLibraryRow(LibraryRow):
    layout: Literal["file", "directory", "unknown"]
    symbol_count: int | None


class ListLibrariesOutput(ToolOutput):
    count: int
    global_table: str | None
    global_table_source: Literal["user", "kicad_template", "none"]
    project_table: str | None


class ListFootprintLibrariesOutput(ListLibrariesOutput):
    libraries: list[FootprintLibraryRow]


class ListSymbolLibrariesOutput(ListLibrariesOutput):
    libraries: list[SymbolLibraryRow]


def _rows(args: ListLibrariesInput, kind: Kind, libs: Libraries) -> list[Library]:
    found = libs.listing(kind, args.scope)
    return [entry for entry in found if args.include_missing or entry.row.exists]


def _row_fields(entry: Library) -> dict[str, object]:
    row = entry.row
    return {
        "nickname": row.name,
        "scope": entry.scope,
        "uri": row.uri,
        "resolved_path": str(row.path) if row.path else None,
        "exists": row.exists,
        "type": row.type,
        "options": row.options,
        "description": row.description,
        "via_table": list(entry.via_table),
        "shadowed": entry.shadowed,
    }


def _summary(kind: Kind, libs: Libraries, rows: list[LibraryRow]) -> dict[str, object]:
    table, source = libs.global_table(kind)
    project = libs.project_table(kind)
    return {
        "count": len(rows),
        "libraries": rows,
        "global_table": str(table) if table else None,
        "global_table_source": source,
        "project_table": str(project) if project else None,
    }


def _count(entry: Library, count: Callable[[Path], int], libs: Libraries) -> int | None:
    row = entry.row
    if row.path is None or not row.exists or not row.is_kicad:
        return None
    try:
        return count(row.path)
    except OkmError as exc:
        libs.warn("library_skipped", f"{entry.nickname}: {exc.message}")
        return None


def _scanned(raw: str, ctx: ToolContext, libs: Libraries) -> list[Library]:
    folder = resolve_path(raw, ctx.settings, base=libs.project_dir)
    if not folder.is_dir():
        ctx.warn("scan_dir_missing", f"{folder} is not a directory.")
        return []
    found = sorted((p for p in folder.glob("*.pretty") if p.is_dir()), key=lambda p: p.name.lower())
    rows = [TableRow(p.stem, "KiCad", str(p), "", "", False, False, p, ()) for p in found]
    return [Library("scanned", row) for row in rows]


@library_tool
def list_footprint_libraries(
    args: ListFootprintLibrariesInput, ctx: ToolContext, libs: Libraries
) -> ListFootprintLibrariesOutput:
    entries = _rows(args, Kind.FOOTPRINT, libs)
    for folder in args.scan_dirs or []:
        entries += _scanned(folder, ctx, libs)
    rows: list[LibraryRow] = [
        FootprintLibraryRow.model_validate(
            {
                **_row_fields(entry),
                "footprint_count": _count(entry, lambda p: len(footprint_names(p)), libs)
                if args.include_counts
                else None,
            }
        )
        for entry in entries
    ]
    return ListFootprintLibrariesOutput.model_validate(_summary(Kind.FOOTPRINT, libs, rows))


def _layout(row: TableRow) -> Literal["file", "directory", "unknown"]:
    if row.path is None or not row.exists:
        return "unknown"
    return "directory" if row.path.is_dir() else "file"


@library_tool
def list_symbol_libraries(
    args: ListLibrariesInput, ctx: ToolContext, libs: Libraries
) -> ListSymbolLibrariesOutput:
    rows: list[LibraryRow] = [
        SymbolLibraryRow.model_validate(
            {
                **_row_fields(entry),
                "layout": _layout(entry.row),
                "symbol_count": _count(entry, lambda p: len(load_symbols(p)), libs)
                if args.include_counts
                else None,
            }
        )
        for entry in _rows(args, Kind.SYMBOL, libs)
    ]
    return ListSymbolLibrariesOutput.model_validate(_summary(Kind.SYMBOL, libs, rows))


class ListLibraryTableInput(ToolInput):
    table_type: Annotated[
        Literal["symbol", "footprint", "design_block"],
        Field(description="sym-lib-table, fp-lib-table or design-block-lib-table."),
    ]
    scope: Literal["project", "global"] = "project"
    project: ProjectPath = None
    table_path: Annotated[
        str | None,
        Field(description="The table file itself. Overrides `scope` and `project`."),
    ] = None


class TableEntry(Record):
    name: str
    type: str
    uri: str
    options: str
    description: str
    disabled: bool
    hidden: bool
    resolved_path: str | None
    exists: bool
    unresolved_variables: list[str]
    is_table_reference: bool
    included_library_count: int | None


class ListLibraryTableOutput(ToolOutput):
    table_path: str
    table_type: Literal["symbol", "footprint", "design_block"]
    format_version: int | None
    entry_count: int
    missing_count: int
    table_reference_count: int
    referenced_library_count: int
    entries: list[TableEntry]
    revision: str


def _table_file(
    args: ListLibraryTableInput, kind: Kind, ctx: ToolContext, libs: Libraries
) -> tuple[Path, Path | None]:
    """The table to read and the directory that ``${KIPRJMOD}`` stands for."""
    if args.table_path is not None:
        path = resolve_path(args.table_path, ctx.settings, base=libs.project_dir)
        searched, project_dir = [str(path)], path.parent
    elif args.scope == "project":
        if libs.project_dir is None:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "The project table needs `project`.",
                field="project",
                reason="missing",
            )
        path = libs.project_dir / kind.table
        searched, project_dir = [str(path)], libs.project_dir
    else:
        path, _ = libs.global_table(kind)
        template = libs.paths.stock.get("TEMPLATE")
        searched = [*libs.paths.config_searched, *([str(template)] if template else [])]
        project_dir = libs.project_dir
    if path is None or not path.is_file():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {kind.table}.",
            what="library_table",
            name=kind.table,
            searched=searched,
        )
    return path, project_dir


def table_entry(
    table: Table, row: TableRow, kind: Kind, project_dir: Path | None, libs: Libraries
) -> TableEntry:
    return TableEntry(
        name=row.name,
        type=row.type,
        uri=row.uri,
        options=row.options,
        description=row.description,
        disabled=row.disabled,
        hidden=row.hidden,
        resolved_path=str(row.path) if row.path else None,
        exists=row.exists,
        unresolved_variables=list(row.unresolved),
        is_table_reference=row.is_table,
        included_library_count=len(libs.nested(table, row, kind, project_dir))
        if row.is_table
        else None,
    )


@library_tool
def list_library_table(
    args: ListLibraryTableInput, ctx: ToolContext, libs: Libraries
) -> ListLibraryTableOutput:
    kind = Kind[args.table_type.upper()]
    path, project_dir = _table_file(args, kind, ctx, libs)
    table = libs.read_table(path, kind, project_dir)
    entries = [table_entry(table, row, kind, project_dir, libs) for row in table.rows]
    return ListLibraryTableOutput(
        table_path=os.fspath(path),
        table_type=args.table_type,
        format_version=table.version,
        entry_count=len(entries),
        missing_count=sum(not e.exists for e in entries),
        table_reference_count=sum(e.is_table_reference for e in entries),
        referenced_library_count=sum(e.included_library_count or 0 for e in entries),
        entries=entries,
        revision=table.revision,
    )
