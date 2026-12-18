# SPDX-License-Identifier: Apache-2.0
"""save_design_block, and the block building that update_design_block shares (A-INV-SCH-15)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import anyio
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board.access import read_board
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.libraries import Libraries
from open_kicad_mcp.kicad.safety import FileChange, run_transaction
from open_kicad_mcp.kicad.schematic import design_blocks as blocks
from open_kicad_mcp.kicad.schematic.design_blocks import Block, Meta
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.instances import instance_entries
from open_kicad_mcp.kicad.schematic.sheet_uses import on_disk
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..analysis.common import Region
from ..edit.copying import COPYABLE, select
from .common import open_libraries, project_folder, require_ten, writable_library

BoardPart = Literal["footprints", "tracks", "vias", "zones", "graphics"]


class Source(Record):
    schematic: Annotated[str, Field(description="The sheet to take the block from.")]
    mode: Annotated[
        Literal["sheet", "selection"],
        Field(description="sheet: everything on it; selection: the items named below."),
    ] = "selection"
    uuids: list[str] | None = None
    references: list[str] | None = None
    region: Region | None = None
    group: Annotated[
        str | None, Field(description="UUID of a schematic group: its members (KiCad 10).")
    ] = None


class BoardSource(Record):
    board: Annotated[str, Field(description="The .kicad_pcb to take the layout from.")]
    references: list[str] | None = None
    uuids: list[str] | None = None
    region: Region | None = None
    include: list[BoardPart] = Field(
        default_factory=lambda: ["footprints", "tracks", "vias", "zones"]
    )


class SaveBlockInput(ToolInput):
    project: Annotated[str, Field(description="The .kicad_pro or its folder.")]
    library: Annotated[str, Field(description="A writable design-block library nickname.")]
    name: Annotated[str, Field(description="The block name; it names the files too.")]
    source: Source
    board: Annotated[
        BoardSource | None,
        Field(
            description="Also save the layout (KiCad 10). Default parts: the footprints of "
            "the chosen symbols and the copper between them."
        ),
    ] = None
    description: str = ""
    keywords: str = ""
    fields: Annotated[
        dict[str, str] | None,
        Field(description="Default fields: they become sheet fields when placed as a sheet."),
    ] = None
    overwrite: bool = False


class SaveBlockOutput(ToolOutput):
    id: str
    path: str
    files_written: list[str]
    symbol_count: int
    footprint_count: int
    has_board: bool


# Building a block -------------------------------------------------------------------------------


@dataclass
class Built:
    """The files of a block, in memory."""

    schematic: bytes
    major: int
    symbols: int
    symbol_uuids: set[str] = field(default_factory=set[str])
    board: bytes | None = None
    footprints: int = 0


def _mm_points(node: Node) -> list[tuple[float, float]]:
    pts = node.find("pts")
    return [
        (round(xy.get_float(0, 0.0) or 0.0, 4), round(xy.get_float(1, 0.0) or 0.0, 4))
        for xy in (pts.find_all("xy") if pts is not None else ())
    ]


def chosen_items(sheet: SheetEdit, source: Source) -> list[Node]:
    """The top-level items of a sheet that a source names."""
    root = sheet.root
    if source.mode == "sheet":
        items = [n for n in root.nodes() if n.head in COPYABLE]
    else:
        items: list[Node] = []
        if source.group is not None:
            group = next(
                (g for g in root.find_all("group") if g.value_of("uuid") == source.group), None
            )
            if group is None:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{sheet.path.name} has no group {source.group}.",
                    what="group",
                    name=source.group,
                )
            members = group.find("members")
            wanted = {a.value for a in members.atoms()} if members is not None else set[str]()
            items += [
                n for n in root.nodes() if n.head in COPYABLE and n.value_of("uuid") in wanted
            ]
        if source.uuids or source.references or source.region:
            pins: dict[str, list[tuple[float, float]]] = {}
            for pin in sheet.graph().pins:
                pins.setdefault(pin.symbol.uuid, []).append((mm(pin.at[0]), mm(pin.at[1])))
            items += select(
                root,
                uuids=source.uuids,
                references_=source.references,
                region=source.region,
                pins=pins,
            )
        items = list(dict.fromkeys(items))
    boxes = [n for n in items if n.head == "sheet"]
    if boxes:
        sheet.ctx.warn(
            "sheet_skipped",
            f"{len(boxes)} sheet boxes were left out: a design block holds one sheet.",
        )
        items = [n for n in items if n.head != "sheet"]
    if source.mode == "sheet":
        items = [n for n in items if n.head != "group" or n.find("lib_id") is None]
    if not items:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The selection is empty.",
            field="source",
            reason="empty_selection",
        )
    return items


def _dangling(sheet: SheetEdit, items: list[Node]) -> list[dict[str, object]]:
    """Wires outside the selection that end on a pin or wire end inside it."""
    chosen = {id(n) for n in items}
    inside: set[tuple[float, float]] = set()
    uuids = {n.value_of("uuid") for n in items if n.head == "symbol"}
    for pin in sheet.graph().pins:
        if pin.symbol.uuid in uuids:
            inside.add((round(mm(pin.at[0]), 4), round(mm(pin.at[1]), 4)))
    for item in items:
        if item.head in ("wire", "bus"):
            inside.update(_mm_points(item))
    found: list[dict[str, object]] = []
    for wire in sheet.root.find_all("wire"):
        if id(wire) in chosen:
            continue
        ends = [p for p in _mm_points(wire) if p in inside]
        if ends:
            found.append({"uuid": wire.value_of("uuid"), "x": ends[0][0], "y": ends[0][1]})
    return found


def _designators(sheet: SheetEdit, items: list[Node]) -> dict[str, str]:
    """Each symbol's designator in the first use of its sheet."""
    uses = sheet.hierarchy.uses(sheet.path)
    first = uses[0].uuid_path if uses else None
    names: dict[str, str] = {}
    for symbol in (n for n in items if n.head == "symbol"):
        reference = node_property(symbol, "Reference")
        for path, entry in instance_entries(symbol, sheet.hierarchy.project_name):
            if path == first:
                reference = entry.value_of("reference") or reference
        names[symbol.value_of("uuid") or ""] = reference
    return names


def build_schematic(sheet: SheetEdit, source: Source, name: str) -> tuple[Built, Node]:
    items = chosen_items(sheet, source)
    if loose := _dangling(sheet, items):
        sheet.ctx.warn(
            "dangling_selection",
            f"{len(loose)} wires leave the selection; their ends stay open in the block: "
            + ", ".join(f"({w['x']}, {w['y']})" for w in loose[:10]),
        )
    snapshot = parse(sheet.document.to_bytes()).root
    picked = {item.value_of("uuid") for item in items}
    copies = [n for n in snapshot.nodes() if n.head in COPYABLE and n.value_of("uuid") in picked]
    document = blocks.block_schematic(
        snapshot, sheet.info, copies, name, _designators(sheet, items)
    )
    data = document.to_bytes()
    root = parse(data).root
    uuids = {n.value_of("uuid") or "" for n in root.find_all("symbol")}
    return Built(data, sheet.info.major or 0, blocks.symbol_count(root), uuids), root


def build_board(board: BoardDoc, spec: BoardSource, symbol_uuids: set[str]) -> tuple[bytes, int]:
    require_ten(board.info.major, "fmt_design_block_pcb", "The board half of a design block")
    footprints = board.footprints()
    if spec.references:
        wanted = set(spec.references)
        chosen = [f for f in footprints if node_property(f, "Reference") in wanted]
        missing = wanted - {node_property(f, "Reference") for f in chosen}
        if missing:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no footprint {sorted(missing)[0]}.",
                what="footprint",
                name=sorted(missing)[0],
            )
    elif spec.uuids:
        chosen = [f for f in footprints if f.value_of("uuid") in set(spec.uuids)]
    elif spec.region is not None:
        box = spec.region
        (left, right), (top, bottom) = sorted((box.x1, box.x2)), sorted((box.y1, box.y2))
        chosen = []
        for footprint in footprints:
            at = footprint.find("at")
            x, y = (at.get_float(0, 0.0) or 0.0, at.get_float(1, 0.0) or 0.0) if at else (0, 0)
            if left <= x <= right and top <= y <= bottom:
                chosen.append(footprint)
    else:
        chosen = [f for f in footprints if blocks.symbol_of(f) in symbol_uuids]
    if "footprints" not in spec.include:
        chosen = []
    graphics: list[Node] = []
    if "graphics" in spec.include and spec.region is not None:
        box = spec.region
        (left, right), (top, bottom) = sorted((box.x1, box.x2)), sorted((box.y1, box.y2))
        for item in board.graphics():
            points = [
                (n.get_float(0, 0.0) or 0.0, n.get_float(1, 0.0) or 0.0)
                for n in item.walk()
                if n.head in ("start", "end", "mid", "center", "at", "xy")
            ]
            if points and all(left <= x <= right and top <= y <= bottom for x, y in points):
                graphics.append(item)
    if not chosen and not graphics:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "No footprint of the board belongs to the selection.",
            field="board",
            reason="empty_selection",
            hint="Update the board from the schematic first, or name the footprints.",
        )
    table = board.net_table if board.info.supports("net_table") else {}
    document, counts = blocks.block_board(board.root, table, chosen, spec.include, graphics)
    return document.to_bytes(), counts["footprints"]


# Writing a block --------------------------------------------------------------------------------


def refuse_existing(block: Block) -> None:
    if block.folder.exists():
        raise OkmError(
            ErrorKind.CONFLICT,
            f"The library already has a block {block.name}.",
            reason="block_exists",
            hint="Pass overwrite: true to replace it.",
            path=str(block.folder),
        )


def write_block(
    ctx: ToolContext,
    project_dir: Path,
    library_dir: Path,
    block: Block,
    built: Built,
    meta: Meta,
    *,
    overwrite: bool,
) -> list[str]:
    """Write the files of a block as one transaction. Old files that the block lost go."""
    if not overwrite:
        refuse_existing(block)
    wanted: dict[Path, bytes | None] = {
        block.schematic: built.schematic,
        block.board: built.board,
        block.meta_file: blocks.meta_bytes(meta),
    }
    changes: list[FileChange] = []
    for path, data in wanted.items():
        before = file_revision(read_bytes(path)) if path.is_file() else None
        if data is None and before is None:
            continue
        changes.append(FileChange(path, before, data))
    settings = ctx.settings
    run_transaction(
        project_dir,
        changes,
        lock_dir=settings.lock_dir,
        backup=settings.backup_policy,
        label=f"design block {block.id}",
        allowed_roots=(*settings.allowed_roots, library_dir),
    )
    return [str(c.path) for c in changes if c.data is not None]


async def read_source(ctx: ToolContext, source: Source, name: str) -> tuple[Built, Path]:
    """The block schematic built from a source sheet, and the sheet's path. Nothing is written."""
    path = on_disk(sheet_path(ctx, source.schematic))

    def plan(design: DesignEdit) -> Built:
        sheet = design.sheet(path)
        return build_schematic(sheet, source, name)[0]

    result = await edit_design(ctx, plan, dry_run=True)
    return result.value, path


async def add_board(ctx: ToolContext, built: Built, spec: BoardSource | None) -> None:
    if spec is None:
        return
    require_ten(built.major, "fmt_design_block_pcb", "The board half of a design block")
    read = await read_board(ctx, spec.board)
    built.board, built.footprints = await anyio.to_thread.run_sync(
        lambda: build_board(read.board, spec, built.symbol_uuids)
    )


async def save_design_block(args: SaveBlockInput, ctx: ToolContext) -> SaveBlockOutput:
    blocks.check_name(args.name)
    project_dir = project_folder(ctx, args.project)
    libs: Libraries = await open_libraries(ctx, project_dir)
    library_dir = await anyio.to_thread.run_sync(lambda: writable_library(libs, args.library))
    block = blocks.block_at(library_dir, args.library, args.name)
    if not args.overwrite:
        refuse_existing(block)
    built, _ = await read_source(ctx, args.source, args.name)
    await add_board(ctx, built, args.board)
    meta = Meta(args.description, args.keywords, dict(args.fields or {}))
    written = await anyio.to_thread.run_sync(
        lambda: write_block(
            ctx, project_dir, library_dir, block, built, meta, overwrite=args.overwrite
        )
    )
    return SaveBlockOutput(
        id=block.id,
        path=str(block.folder),
        files_written=written,
        symbol_count=built.symbols,
        footprint_count=built.footprints,
        has_board=built.board is not None,
    )
