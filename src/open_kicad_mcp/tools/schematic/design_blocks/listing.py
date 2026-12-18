# SPDX-License-Identifier: Apache-2.0
"""list_design_blocks (A-INV-SCH-15, ranking as A-LIB-04)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import anyio
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import Kind, Libraries, NamePattern
from open_kicad_mcp.kicad.schematic.design_blocks import (
    Block,
    blocks_in,
    footprint_count,
    read_meta,
    symbol_count,
)
from open_kicad_mcp.kicad.sexpr import parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import open_libraries, project_folder

_RANK = {"exact": 0, "prefix": 1, "substring": 2, "text": 3}


class ListBlocksInput(ToolInput):
    project: Annotated[
        str | None,
        Field(description="The .kicad_pro or its folder: adds the project's table."),
    ] = None
    library: Annotated[str | None, Field(description="Only this library nickname.")] = None
    query: Annotated[
        str | None,
        Field(
            description="Matches names first, then descriptions, keywords and fields; * is "
            "a wildcard."
        ),
    ] = None
    limit: Annotated[int, Field(ge=1, le=5000)] = 200


class BlockInfo(Record):
    id: str
    library: str
    name: str
    description: str
    keywords: str
    fields: dict[str, str]
    has_schematic: bool
    has_board: bool
    symbol_count: int
    footprint_count: int
    path: str


class LibraryInfo(Record):
    nickname: str
    uri: str
    scope: Literal["project", "global", "scanned"]
    status: Literal["ok", "missing", "unreadable"]


class ListBlocksOutput(ToolOutput):
    blocks: list[BlockInfo]
    libraries: list[LibraryInfo]
    truncated: bool


def describe(block: Block, ctx: ToolContext) -> BlockInfo:
    meta, problem = read_meta(block.meta_file)
    if problem:
        ctx.warn("block_metadata_unreadable", f"{block.id}: {problem}")
    symbols = footprints = 0
    for path, count, kind in (
        (block.schematic, symbol_count, "schematic"),
        (block.board, footprint_count, "board"),
    ):
        if not path.is_file():
            continue
        try:
            number = count(parse(read_bytes(path), path=path).root)
        # A broken file of any kind is listed, with a warning, not a failed listing.
        except Exception as exc:  # noqa: BLE001
            ctx.warn("block_file_unreadable", f"The {kind} of {block.id}: {exc}")
            continue
        if kind == "schematic":
            symbols = number
        else:
            footprints = number
    return BlockInfo(
        id=block.id,
        library=block.library,
        name=block.name,
        description=meta.description,
        keywords=meta.keywords,
        fields=meta.fields,
        has_schematic=block.schematic.is_file(),
        has_board=block.board.is_file(),
        symbol_count=symbols,
        footprint_count=footprints,
        path=str(block.folder),
    )


def _rank(info: BlockInfo, pattern: NamePattern) -> int | None:
    found = pattern.match(info.name)
    if found is not None:
        return _RANK[found]
    texts = [info.description, info.keywords, *info.fields.keys(), *info.fields.values()]
    return _RANK["text"] if any(pattern.found_in(t) for t in texts) else None


def _list(args: ListBlocksInput, ctx: ToolContext, libs: Libraries) -> ListBlocksOutput:
    try:
        libs.listing(Kind.DESIGN_BLOCK)
    except OkmError as exc:
        raise OkmError(
            ErrorKind.INVALID_CONFIGURATION,
            f"A design-block library table cannot be read: {exc.message}",
            reason="table_unreadable",
            field="project",
        ) from exc
    entries = libs.effective(Kind.DESIGN_BLOCK)
    if args.library is not None and all(e.nickname != args.library for e in entries):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No design-block library is called {args.library}.",
            what="library",
            name=args.library,
            known_libraries=[e.nickname for e in entries][:20],
        )
    libraries: list[LibraryInfo] = []
    found: list[BlockInfo] = []
    for entry in entries:
        if args.library is not None and entry.nickname != args.library:
            continue
        path: Path | None = entry.row.path
        status: Literal["ok", "missing", "unreadable"] = "ok"
        blocks: list[Block] = []
        if path is None or not path.is_dir():
            status = "missing"
        else:
            try:
                blocks = blocks_in(path, entry.nickname)
            except OSError:
                status = "unreadable"
        libraries.append(
            LibraryInfo(
                nickname=entry.nickname, uri=entry.row.uri, scope=entry.scope, status=status
            )
        )
        found += (describe(b, ctx) for b in blocks)
    if args.query:
        pattern = NamePattern(args.query)
        ranked = [(r, i, b) for i, b in enumerate(found) if (r := _rank(b, pattern)) is not None]
        found = [b for _, _, b in sorted(ranked, key=lambda t: (t[0], t[1]))]
    return ListBlocksOutput(
        blocks=found[: args.limit],
        libraries=libraries,
        truncated=len(found) > args.limit,
    )


async def list_design_blocks(args: ListBlocksInput, ctx: ToolContext) -> ListBlocksOutput:
    folder = project_folder(ctx, args.project) if args.project is not None else None
    libs = await open_libraries(ctx, folder)
    return await anyio.to_thread.run_sync(lambda: _list(args, ctx, libs))
