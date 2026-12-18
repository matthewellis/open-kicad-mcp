# SPDX-License-Identifier: Apache-2.0
"""save_board and save_board_as (A-PRJ-07)."""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad import formats
from open_kicad_mcp.kicad.board import LiveBoard, open_live_board, read_board
from open_kicad_mcp.kicad.board.access import SETTLE_S
from open_kicad_mcp.kicad.board.schemas import BoardPath
from open_kicad_mcp.kicad.json_file import dump_json, parse_json
from open_kicad_mcp.kicad.safety import FileChange, current_revision, kicad_lock_path
from open_kicad_mcp.kicad.sexpr import read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

from .common import exists, invalid, refuse_open, write_files

AllowUpgrade = Annotated[
    bool, Field(description="Allow KiCad to write a newer file format than the file has now.")
]


async def _check_format(live: LiveBoard, allowed: bool) -> int | None:
    """The version of the file, unless saving would silently move it to a newer format."""
    if not live.path.is_file():
        return None
    info = formats.inspect_file(live.path)
    running = (await live.ipc.version()).major
    if info.major is not None and info.major < running and not allowed:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{live.path.name} is in the KiCad {info.major} format and KiCad {running} would "
            "write it in its own, which older versions cannot open.",
            reasons=["format_upgrade_required"],
            hint="Pass allow_format_upgrade: true to accept the new format.",
            format_version=info.version,
        )
    return info.version


def _check_revision(expected: str | None, actual: str) -> None:
    if expected is not None and expected != actual:
        raise OkmError(
            ErrorKind.CONFLICT,
            "The board changed since it was read. Nothing was saved.",
            reason="revision_mismatch",
            expected_revision=expected,
            current_revision=actual,
        )


class SaveBoardInput(ToolInput):
    board: BoardPath
    expected_revision: Annotated[
        str | None, Field(description="Fail if KiCad's board has another revision.")
    ] = None
    allow_format_upgrade: AllowUpgrade = False
    timeout_seconds: Annotated[int, Field(ge=1, le=300)] = 30


class SaveBoardOutput(ToolOutput):
    board: str
    saved: bool
    revision: str
    live_revision: str
    format_version_before: int | None
    format_version_after: int | None
    format_upgraded: bool
    changed: bool


async def save_board(args: SaveBoardInput, ctx: ToolContext) -> SaveBoardOutput:
    try:
        live = await open_live_board(ctx, args.board)
    except OkmError as exc:
        if exc.reason == "open_documents_ambiguous":
            exc.kind = ErrorKind.AMBIGUOUS_TARGET
        elif exc.reason == "no_pcb_editor":  # KiCad answers, and its list is complete
            exc.kind = ErrorKind.WRONG_DOCUMENT
            exc.fields = {"requested": args.board, "open_documents": []}
        raise
    snapshot = await live.snapshot()
    _check_revision(args.expected_revision, snapshot.revision)
    before_version = await _check_format(live, args.allow_format_upgrade)
    before = current_revision(live.path)
    written = _written(live.path)
    await live.command(lambda b: b.save(), operation="save_board", capability="ipc_board_edit")

    # KiCad rewrites the file on every save, also when nothing changed.
    deadline = time.monotonic() + min(args.timeout_seconds, SETTLE_S)
    while _written(live.path) == written:
        if time.monotonic() > deadline:
            raise OkmError(
                ErrorKind.READBACK_MISMATCH,
                f"KiCad reported success, but {live.path.name} was not written.",
                operation="save_board",
                hint="Save the board in KiCad and check for a message there.",
            )
        await asyncio.sleep(0.05)
    data = read_bytes(live.path)
    after = formats.inspect(data, path=live.path).version
    return SaveBoardOutput(
        board=str(live.path),
        saved=True,
        revision=file_revision(data),
        live_revision=snapshot.revision,
        format_version_before=before_version,
        format_version_after=after,
        format_upgraded=before_version is not None and before_version != after,
        changed=file_revision(data) != before,
    )


def _written(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_ino


class SaveBoardAsInput(ToolInput):
    board: BoardPath
    output: Annotated[str, Field(description="The new .kicad_pcb file.")]
    overwrite: bool = False
    include_project: Annotated[
        bool, Field(description="Also copy the project settings and custom rules.")
    ] = False
    board_source: Annotated[
        Literal["auto", "live", "saved"],
        Field(description="auto copies KiCad's board when it is open there, else the file."),
    ] = "auto"
    allow_format_upgrade: AllowUpgrade = False
    expected_revision: Annotated[
        str | None, Field(description="Fail if the copied board has another revision.")
    ] = None


class SaveBoardAsOutput(ToolOutput):
    board: str
    output: str
    source: Literal["live", "saved"]
    files_written: list[dict[str, Any]]
    format_version: int | None
    format_upgraded: bool
    changed: bool


async def save_board_as(args: SaveBoardAsInput, ctx: ToolContext) -> SaveBoardAsOutput:
    output = resolve_path(args.output, ctx.settings)
    if output.suffix != ".kicad_pcb":
        raise invalid("output", "Expected a .kicad_pcb file.", "unsupported_extension")
    read = await read_board(ctx, args.board, args.board_source)
    board = read.path
    if output == board or (output.exists() and output.samefile(board)):
        raise invalid("output", "The output is the board itself; use save_board.", "same_file")
    if args.board_source == "auto" and read.live is None and kicad_lock_path(board).exists():
        raise OkmError(
            ErrorKind.UNSAFE_FILE_FALLBACK,
            f"KiCad has {board.name} open but does not answer, so its file may be out of date.",
            reason="lock_file_present",
            hint='Save in KiCad, then pass board_source: "saved" to copy the file.',
            path=str(board),
        )
    _check_revision(args.expected_revision, read.board.revision)

    siblings: dict[Path, bytes] = {}
    if args.include_project:
        for suffix in (".kicad_pro", ".kicad_dru"):
            if (source := board.with_suffix(suffix)).is_file():
                data = read_bytes(source)
                if suffix == ".kicad_pro":
                    data = _renamed_project(data, source, output)
                siblings[output.with_suffix(suffix)] = data
        if output.with_suffix(".kicad_pro") not in siblings:
            ctx.warn("no_project_file", f"{board.name} has no project file to copy.")
    targets = [output, *siblings]
    if not args.overwrite and (existing := [t for t in targets if t.exists()]):
        raise exists(existing)
    await refuse_open(ctx, targets)

    before_version = None
    if read.live is not None:
        before_version = await _check_format(read.live, args.allow_format_upgrade)
        data = await _live_copy(read.live, output)
    else:
        data = read_bytes(board)
        before_version = formats.inspect(data, path=board).version
    version = formats.inspect(data, path=output).version
    revisions = write_files(
        ctx,
        output.parent,
        [FileChange(t, current_revision(t), d) for t, d in {output: data, **siblings}.items()],
        "save_board_as",
    )
    return SaveBoardAsOutput(
        board=str(board),
        output=str(output),
        source="saved" if read.live is None else "live",
        files_written=[{"path": str(p), "revision": r} for p, r in revisions.items()],
        format_version=version,
        format_upgraded=before_version is not None and before_version != version,
        changed=True,
    )


def _renamed_project(data: bytes, source: Path, output: Path) -> bytes:
    project = parse_json(data, source)
    meta = project.setdefault("meta", {})
    meta["filename"] = output.with_suffix(".kicad_pro").name
    return dump_json(project, data)


async def _live_copy(live: LiveBoard, output: Path) -> bytes:
    """KiCad's board as KiCad writes it, made in a private folder beside ``output``."""
    output.parent.mkdir(parents=True, exist_ok=True)
    folder = output.parent / f".okm-{uuid.uuid4().hex}"
    folder.mkdir(mode=0o700)
    copy = folder / output.name
    try:
        await live.command(
            lambda b: b.save_as(str(copy), overwrite=True, include_project=False),
            operation="save_board_as",
            capability="ipc_save_copy",
        )
        deadline = time.monotonic() + SETTLE_S
        while not copy.is_file() and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        if not copy.is_file():
            raise OkmError(
                ErrorKind.READBACK_MISMATCH,
                "KiCad reported success, but it wrote no copy.",
                operation="save_board_as",
            )
        return read_bytes(copy)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
