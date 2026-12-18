# SPDX-License-Identifier: Apache-2.0
"""What the design-block tools share: finding libraries and blocks (A-INV-SCH-15)."""

from __future__ import annotations

import os
from pathlib import Path

import anyio

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import Kind, Libraries, find_paths, nearest, split_lib_id
from open_kicad_mcp.kicad.schematic.design_blocks import Block, block_at
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path


async def open_libraries(ctx: ToolContext, folder: Path | None) -> Libraries:
    """The design-block libraries a project folder sees: its table and the user's."""
    cli = ctx.kicad.cli().path
    major = (await ctx.kicad.cli_version() or "").partition(".")[0]
    paths = await anyio.to_thread.run_sync(
        lambda: find_paths(cli, int(major) if major.isdigit() else None)
    )
    return Libraries(paths, folder, ctx.warn)


def project_folder(ctx: ToolContext, raw: str) -> Path:
    """The folder with the .kicad_pro at or above ``raw``; else the folder of ``raw``."""
    path = resolve_path(raw, ctx.settings)
    start = path if path.is_dir() else path.parent
    for folder in (start, *start.parents):
        if any(folder.glob("*.kicad_pro")):
            return folder
    return start


def library_dir(libs: Libraries, nickname: str) -> Path:
    """The folder of a registered design-block library."""
    entries = libs.effective(Kind.DESIGN_BLOCK)
    entry = next((e for e in entries if e.nickname == nickname), None)
    if entry is None:
        known = [e.nickname for e in entries]
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No design-block library is called {nickname}.",
            what="library",
            name=nickname,
            suggestions=nearest(nickname, known),
            known_libraries=known[:20],
            hint="Register it with register_design_block_library.",
        )
    row = entry.row
    if row.path is None or not row.path.is_dir():
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The library {nickname} is registered, but {row.uri} is not a folder.",
            what="library",
            name=nickname,
            unresolved_variables=list(row.unresolved) or None,
        )
    return row.path


def writable_library(libs: Libraries, nickname: str) -> Path:
    folder = library_dir(libs, nickname)
    if not os.access(folder, os.W_OK):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            f"The library folder {folder} is read-only.",
            reason="library_read_only",
            path=str(folder),
        )
    return folder


def find_block(libs: Libraries, block_id: str) -> tuple[Block, Path]:
    """``Lib:Block`` as a block whose folder exists, and the library folder."""
    parts = split_lib_id(block_id)
    if parts is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{block_id!r} is not of the form Library:Block.",
            field="block",
            reason="bad_lib_id",
        )
    nickname, name = parts
    folder = library_dir(libs, nickname)
    block = block_at(folder, nickname, name)
    if not block.folder.is_dir():
        known = [p.name.removesuffix(".kicad_block") for p in folder.glob("*.kicad_block")]
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The library {nickname} has no block {name}.",
            what="design_block",
            name=block_id,
            suggestions=nearest(name, known),
        )
    return block, folder


def require_ten(major: int | None, capability: str, what: str) -> None:
    if (major or 0) < 10:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"{what} needs the KiCad 10 format; this design is in the KiCad {major} format.",
            capability=capability,
            required_version="10",
        )
