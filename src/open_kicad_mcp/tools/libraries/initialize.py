# SPDX-License-Identifier: Apache-2.0
"""Set up the global library tables, as KiCad does on its first run."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.libraries import KiCadPaths, Kind, find_paths
from open_kicad_mcp.kicad.library_edit import TableEdit, check_table_text, save
from open_kicad_mcp.kicad.processes import (
    config_base_of,
    kicad_processes,
    program_major,
    same_folder,
)
from open_kicad_mcp.kicad.safety import FileChange, list_backups
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

_VERSION = re.compile(r"([1-9][0-9]?)(\.[0-9]+)*\Z")
#: The folders that KiCad names by its own version. Other variables belong to the user.
_BUILT_IN = re.compile(
    rb"\$\{KICAD[0-9]+_(SYMBOL_DIR|FOOTPRINT_DIR|3DMODEL_DIR|TEMPLATE_DIR|DESIGN_BLOCK_DIR|3RD_PARTY)\}"
)


class InitializeTablesInput(ToolInput):
    mode: Annotated[
        Literal["defaults", "copy_previous_version", "empty"],
        Field(
            description="defaults: KiCad's own libraries. copy_previous_version: the tables of the "
            "newest older KiCad, with its library folders changed to this version's."
        ),
    ]
    kind: Literal["symbol", "footprint", "design_block", "all"] = "all"
    kicad_version: Annotated[
        str | None, Field(description="Such as 10.0. Default: the installed KiCad.")
    ] = None
    replace: Annotated[
        bool, Field(description="Replace tables that exist. A backup is always kept.")
    ] = False


class InitializedTable(Record):
    kind: str
    path: str
    source: Annotated[str | None, Field(description="The table that was copied, if any.")]
    rows: int
    replaced: bool
    backup_path: str | None


class InitializeTablesOutput(ToolOutput):
    kicad_version: str
    tables: list[InitializedTable]
    changed: bool


@dataclass(frozen=True)
class _Plan:
    kind: Kind
    path: Path
    source: Path | None
    rows: int
    before: bytes | None
    data: bytes


async def refuse_running(major: int, base: Path) -> None:
    """Refuse while a KiCad of ``major`` (or of an unknown release) uses the config base
    folder ``base``: KiCad writes its tables back there when it exits. A KiCad that uses
    another config folder, such as the user's own beside a private one, is no obstacle."""
    for process in kicad_processes():
        if await program_major(process["executable"]) not in (None, major):
            continue
        if same_folder(config_base_of(process["pid"]), base):
            raise OkmError(
                ErrorKind.NOT_PERMITTED,
                "KiCad is running, and it writes its library tables again when it exits.",
                reason="file_open_in_kicad",
                hint="Quit KiCad and retry.",
                process=process["name"],
                pid=process["pid"],
            )


def _templates(kind: Kind, major: int, paths: KiCadPaths) -> Iterator[Path]:
    if own := paths.env.get(f"KICAD{major}_TEMPLATE_DIR"):
        yield Path(own) / kind.table
    yield from (share / "template" / kind.table for share in paths.shares)


def _default_table(kind: Kind, major: int, paths: KiCadPaths) -> Path | None:
    """KiCad's table for this version. Another installed version names its own folders."""
    for path in _templates(kind, major, paths):
        if path.is_file():
            found = {int(v) for v in re.findall(rb"\$\{KICAD([0-9]+)_", read_bytes(path))}
            if found <= {major}:
                return path
    return None


def _previous_table(kind: Kind, major: int, base: Path) -> Path | None:
    older = [
        (int(match[1]), folder / kind.table)
        for folder in (base.iterdir() if base.is_dir() else ())
        if (match := _VERSION.match(folder.name)) and int(match[1]) < major
    ]
    return next((p for _, p in sorted(older, reverse=True) if p.is_file()), None)


def _plan(kind: Kind, path: Path, source: Path | None, major: int) -> _Plan:
    before = read_bytes(path) if path.is_file() else None
    if source is None:
        table = TableEdit.create(path, kind)
        return _Plan(kind, path, None, 0, before, table.file.document.to_bytes())
    data = _BUILT_IN.sub(rb"${KICAD%d_\1}" % major, read_bytes(source))
    TableEdit.open(source, kind)  # refuses a file of another kind
    rows = list(parse(data, path=source).root.find_all("lib"))
    for row in rows:
        for field in row.nodes():
            check_table_text(field.get(0) or "", f"{source.name}: {row.value_of('name')}")
    return _Plan(kind, path, source, len(rows), before, data)


def _initialize(
    args: InitializeTablesInput, ctx: ToolContext, major: int, paths: KiCadPaths
) -> InitializeTablesOutput:
    settings = ctx.settings
    base = Path(paths.config_searched[0]).parent
    folder = resolve_path(str(base / f"{major}.0"), settings)
    kinds = list(Kind) if args.kind == "all" else [Kind[args.kind.upper()]]
    plans: list[_Plan] = []
    missing: list[Kind] = []
    for kind in kinds:
        source = None
        if args.mode != "empty":
            if args.mode == "defaults":
                source = _default_table(kind, major, paths)
            else:
                source = _previous_table(kind, major, base)
            if source is None:
                missing.append(kind)
                continue
        plans.append(_plan(kind, folder / kind.table, source, major))
    if not plans:
        what = (
            f"KiCad {major} has no default table"
            if args.mode == "defaults"
            else f"No KiCad before {major} has a table"
        )
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{what} of this kind.",
            what="library_table",
            name=", ".join(kind.table for kind in missing),
            hint="The mode empty makes a table without rows.",
        )
    for kind in missing:
        ctx.warn("no_source_table", f"There is no {kind.table} to copy, so it was not written.")
    present = [p.path for p in plans if p.before is not None]
    if present and not args.replace:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{present[0].name} exists already.",
            reason="exists",
            hint="Set replace to write it anew. A backup is kept.",
            paths=[str(p) for p in present],
        )
    folder.mkdir(parents=True, exist_ok=True)
    # The tables are the user's own work, so they are kept even when backups are turned off.
    policy = replace(settings.backup_policy, enabled=True)
    edits = [
        FileChange(p.path, None if p.before is None else file_revision(p.before), p.data)
        for p in plans
        if p.data != p.before
    ]
    changed = save(
        edits,
        lock_dir=settings.lock_dir,
        journal_dir=settings.data_dir,
        backup=policy,
        allowed_roots=settings.allowed_roots,
        label="initialize_library_tables",
    )
    tables: list[InitializedTable] = []
    for plan in plans:
        replaced = plan.before is not None and plan.data != plan.before
        backup = next(iter(list_backups(plan.path, policy)), None) if replaced else None
        tables.append(
            InitializedTable(
                kind=plan.kind.label,
                path=str(plan.path),
                source=str(plan.source) if plan.source else None,
                rows=plan.rows,
                replaced=replaced,
                backup_path=str(backup) if backup else None,
            )
        )
    return InitializeTablesOutput(kicad_version=f"{major}.0", tables=tables, changed=changed)


async def initialize_library_tables(
    args: InitializeTablesInput, ctx: ToolContext
) -> InitializeTablesOutput:
    wanted = args.kicad_version or await ctx.kicad.cli_version()
    match = _VERSION.match(wanted) if wanted else None
    if args.kicad_version is not None and (match is None or int(match[1]) < 9):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{args.kicad_version!r} is not a KiCad version from 9.0 on.",
            field="kicad_version",
            reason="invalid_version",
        )
    paths = find_paths(ctx.kicad.cli().path, int(match[1]) if match else None)
    major = int(Path(paths.config_searched[0]).name.partition(".")[0])
    await refuse_running(major, Path(paths.config_searched[0]).parent)
    return await anyio.to_thread.run_sync(_initialize, args, ctx, major, paths)


INITIALIZE_TOOL = ToolSpec(
    name="initialize_library_tables",
    description="Create the global library tables of a KiCad version: with KiCad's own "
    "libraries, copied from an older version, or empty. KiCad must be closed. Only for a new "
    "setup: use register_symbol_library and register_footprint_library to add libraries.",
    input=InitializeTablesInput,
    output=InitializeTablesOutput,
    handler=initialize_library_tables,
    mode_class="write",
    access="write-file",
    destructive=True,
    idempotent=False,
)
