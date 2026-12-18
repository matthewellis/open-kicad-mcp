# SPDX-License-Identifier: Apache-2.0
"""import_eagle_project: an Eagle board and schematic to a new KiCad project (A-PRJ-10)."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliProbe, run_erc
from open_kicad_mcp.kicad.documents import LibTableRow, blank_project, library_table
from open_kicad_mcp.kicad.eagle import LIBRARY, Converted, convert, looks_like_xml
from open_kicad_mcp.kicad.formats import FileType
from open_kicad_mcp.kicad.safety import (
    FileChange,
    check_not_open_in_kicad,
    current_revision,
    run_transaction,
)
from open_kicad_mcp.kicad.sexpr import build, parse
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .boards import import_formats, invalid, missing, run_import, target_exists

ERC_TIMEOUT_S = 120.0


class ImportEagleInput(ToolInput):
    board_file: Annotated[str, Field(description="Eagle .brd (XML, Eagle 6 or later).")]
    schematic_file: Annotated[
        str | None, Field(description="Eagle .sch. Default: <board stem>.sch beside it, if any.")
    ] = None
    output_dir: Annotated[
        str | None, Field(description="Default: <board dir>/<project_name>; created if missing.")
    ] = None
    project_name: Annotated[
        str | None, Field(description='Default: the board stem. Spaces and <>:"/\\|?* become _.')
    ] = None
    overwrite: Annotated[bool, Field(description="Allow replacing existing output files.")] = False
    run_erc: Annotated[bool, Field(description="Check the converted schematic with ERC.")] = True
    schematic_converter: Literal["auto", "kicad_cli", "builtin"] = "auto"


class ProjectOut(Record):
    name: str
    directory: str
    project_file: str | None


class BoardOut(Record):
    path: str | None
    status: Literal["ok", "failed"]
    message: str


class SchematicCounts(Record):
    symbols: int
    placements: int
    sheets: int
    nets: int
    labels: int
    junctions: int
    dangling_wires: int


class SchematicOut(Record):
    path: str | None
    status: Literal["ok", "failed", "skipped"]
    converter: Literal["kicad_cli", "builtin"] | None
    message: str
    counts: SchematicCounts | None = None


class SymbolLibraryOut(Record):
    path: str
    nickname: str


class TableOut(Record):
    path: str
    action: Literal["created", "entry_added", "unchanged"]


class ErcOut(Record):
    ran: bool
    errors: int | None = None
    warnings: int | None = None
    by_type: dict[str, int] | None = None
    reason: str | None = None


class FailedHalf(Record):
    index: int
    item: Literal["board", "schematic"]
    kind: str
    message: str


class ImportOutcome(Record):
    status: Literal["complete", "partial"]
    requested: int
    completed: int
    failed_items: list[FailedHalf] = []


class ImportEagleOutput(ToolOutput):
    project: ProjectOut
    board: BoardOut
    schematic: SchematicOut
    symbol_library: SymbolLibraryOut | None
    library_table: TableOut | None
    erc: ErcOut
    outcome: ImportOutcome
    revisions: dict[str, str]


def _name(raw: str) -> str:
    """The project name: spaces and characters that files cannot hold become ``_``."""
    name = re.sub(r'[\s<>:"/\\|?*\x00-\x1f\x7f]', "_", raw.removesuffix(".kicad_pro"))
    if not 1 <= len(name) <= 100 or name.strip("._") == "":
        raise invalid("project_name", "The name cannot be used as a file name.", "bad_name")
    return name


def _table(
    path: Path, uri: str
) -> tuple[bytes | None, Literal["created", "entry_added", "unchanged"]]:
    """The project symbol table with an eagle_import row merged in; other rows are kept."""
    if not path.exists():
        row = LibTableRow(LIBRARY, uri, description="Symbols converted from Eagle")
        return library_table(FileType.SYMBOL_LIB_TABLE, [row]).to_bytes(), "created"
    document = parse(path.read_bytes(), path=path)
    for row in document.root.find_all("lib"):
        if row.value_of("name") == LIBRARY:
            if row.value_of("uri") == uri:
                return None, "unchanged"
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path} already has a different {LIBRARY} entry.",
                reason="library_table_entry_exists",
                paths=[str(path)],
                existing_uri=row.value_of("uri"),
            )
    document.root.append(
        build(
            "lib",
            build("name", LIBRARY),
            build("type", "KiCad"),
            build("uri", uri),
            build("options", ""),
            build("descr", "Symbols converted from Eagle"),
        )
    )
    return document.to_bytes(), "entry_added"


def _message(error: OkmError) -> str:
    tail = error.fields.get("stderr_tail")
    return f"{error.message} {tail}".strip() if tail else error.message


async def import_eagle_project(args: ImportEagleInput, ctx: ToolContext) -> ImportEagleOutput:
    board = resolve_path(args.board_file, ctx.settings)
    if not board.is_file():
        raise missing(board, "board_file")
    looks_like_xml(board, "board_file")
    schematic: Path | None
    if args.schematic_file is not None:
        schematic = resolve_path(args.schematic_file, ctx.settings)
        if not schematic.is_file():
            raise missing(schematic, "schematic_file")
        looks_like_xml(schematic, "schematic_file")
    else:
        sibling = board.with_suffix(".sch")
        schematic = sibling if sibling.is_file() else None
    name = _name(args.project_name or board.stem)
    folder = resolve_path(args.output_dir or str(board.parent / name), ctx.settings)
    if folder.exists() and not folder.is_dir():
        raise invalid("output_dir", f"{folder} is not a directory.", "not_a_directory")
    converter: Literal["kicad_cli", "builtin"] | None = None
    if schematic is not None:
        probe = (
            CliProbe(ctx.kicad.cli_runner().path)
            if args.schematic_converter == "kicad_cli"
            else None
        )
        if probe is not None and not await probe.has_subcommand("sch import"):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "This kicad-cli cannot import schematics.",
                capability="kicad-cli sch import",
                detected=await probe.version(),
            )
        converter = "builtin"  # no kicad-cli up to 10 imports schematics

    failed: list[FailedHalf] = []
    converted: Converted | None = None
    if schematic is not None:
        try:
            converted = convert(schematic, name)
        except OkmError as exc:
            failed.append(
                FailedHalf(index=1, item="schematic", kind=exc.kind.value, message=exc.message)
            )

    pcb = folder / f"{name}.kicad_pcb"
    root_sheet = folder / f"{name}.kicad_sch"
    library = folder / f"{name}_eagle.kicad_sym"
    project_file = folder / f"{name}.kicad_pro"
    table = folder / "sym-lib-table"
    planned = [pcb, project_file]
    if converted is not None:
        planned += [folder / f for f in converted.files] + [library]
    if (existing := [p for p in planned if p.exists()]) and not args.overwrite:
        raise target_exists(existing)
    for path in existing:
        check_not_open_in_kicad(path)

    board_data: bytes | None = None
    board_error: OkmError | None = None
    try:
        runner = ctx.kicad.cli_runner()
        accepted = await import_formats(CliProbe(runner.path))
        if "eagle" not in accepted:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "This kicad-cli does not import Eagle boards.",
                capability="kicad-cli pcb import --format eagle",
            )
        board_data, _, _ = await run_import(
            runner, board, pcb, "eagle", overwrite=args.overwrite, publish=False
        )
    except OkmError as exc:
        board_error = exc
        failed.insert(
            0, FailedHalf(index=0, item="board", kind=exc.kind.value, message=_message(exc))
        )

    if board_data is None and converted is None:
        if schematic is None and board_error is not None:
            raise board_error
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            "Neither the board nor the schematic could be converted. Nothing was written.",
            reason="import_failed",
            failed_items=[f.model_dump() for f in failed],
        )

    uri = f"${{KIPRJMOD}}/{library.name}"
    contents: dict[Path, bytes] = {}
    table_action = None
    if board_data is not None:
        contents[pcb] = board_data
    if converted is not None:
        for file, data in converted.files.items():
            contents[folder / file] = data
        contents[library] = converted.library
        table_data, table_action = _table(table, uri)
        if table_data is not None:
            contents[table] = table_data
    root_uuid = converted.root_uuid if converted is not None else None
    project = json.loads(blank_project(name, root_sheet_uuid=root_uuid))
    contents[project_file] = (json.dumps(project, indent=2) + "\n").encode()
    folder.mkdir(parents=True, exist_ok=True)
    changes = [FileChange(path, current_revision(path), data) for path, data in contents.items()]
    settings = ctx.settings
    written = run_transaction(
        folder,
        changes,
        lock_dir=settings.lock_dir,
        backup=settings.backup_policy,
        label="import_eagle_project",
        allowed_roots=settings.allowed_roots,
    )
    if converted is not None:
        for code, message in converted.warnings:
            ctx.warn(code, message)

    erc = ErcOut(ran=False, reason="no schematic" if converted is None else "not requested")
    if converted is not None and args.run_erc:
        try:
            report, _ = await run_erc(ctx.kicad.cli_runner(), root_sheet, timeout_s=ERC_TIMEOUT_S)
        except OkmError as exc:
            erc = ErcOut(ran=False, reason=exc.message)
        else:
            counted = [v for v in report.violations if not v.excluded]
            erc = ErcOut(
                ran=True,
                errors=sum(1 for v in counted if v.severity == "error"),
                warnings=sum(1 for v in counted if v.severity == "warning"),
                by_type=dict(Counter(v.rule for v in counted)),
            )

    requested = 1 + (schematic is not None)
    return ImportEagleOutput(
        project=ProjectOut(name=name, directory=str(folder), project_file=str(project_file)),
        board=BoardOut(
            path=str(pcb) if board_data is not None else None,
            status="ok" if board_data is not None else "failed",
            message="Converted by kicad-cli." if board_error is None else _message(board_error),
        ),
        schematic=SchematicOut(
            path=str(root_sheet) if converted is not None else None,
            status="skipped" if schematic is None else "ok" if converted else "failed",
            converter=converter,
            message="No Eagle schematic was given or found."
            if schematic is None
            else "Converted."
            if converted
            else next(f.message for f in failed if f.item == "schematic"),
            counts=SchematicCounts(**vars(converted.counts)) if converted else None,
        ),
        symbol_library=SymbolLibraryOut(path=str(library), nickname=LIBRARY) if converted else None,
        library_table=TableOut(path=str(table), action=table_action)
        if table_action is not None
        else None,
        erc=erc,
        outcome=ImportOutcome(
            status="partial" if failed else "complete",
            requested=requested,
            completed=requested - len(failed),
            failed_items=failed,
        ),
        revisions={str(p): r for p, r in written.items() if r is not None},
    )
