# SPDX-License-Identifier: Apache-2.0
"""Compare a placed symbol or footprint with its library (A-INV-LIB-10)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.access import read_board
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.schemas import ReadSource
from open_kicad_mcp.kicad.compare_svg import (
    MARKER,
    draw,
    footprint_picture,
    frame_around,
    overlay,
    symbol_picture,
)
from open_kicad_mcp.kicad.formats import inspect
from open_kicad_mcp.kicad.libraries import Libraries, nearest
from open_kicad_mcp.kicad.library_compare import Difference, compare_footprints, compare_symbols
from open_kicad_mcp.kicad.library_form import library_document, library_form
from open_kicad_mcp.kicad.safety import atomic_write
from open_kicad_mcp.kicad.schematic.embedding import definition, embedded
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, find_hierarchy
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, read_symbols
from open_kicad_mcp.kicad.sexpr import Document, parse_file, read_bytes
from open_kicad_mcp.kicad.symbol_edit import invalid
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .common import ProjectPath, library_tool
from .managing_footprints import LibraryScope, board_project

Category = Literal[
    "pin",
    "graphic",
    "field",
    "pad",
    "layer",
    "attribute",
    "model",
    "property",
    "library_missing",
]


class Visual(Record):
    output_dir: Annotated[
        str, Field(description="Folder for placed.svg, library.svg and diff.svg. Needs kicad-cli.")
    ]


class CompareInput(ToolInput):
    kind: Literal["symbol", "footprint"]
    schematic: Annotated[str | None, Field(description="The .kicad_sch, for a symbol.")] = None
    board: Annotated[str | None, Field(description="The .kicad_pcb, for a footprint.")] = None
    board_source: ReadSource = "auto"
    reference: Annotated[str, Field(description="Such as U1.")]
    library_item: Annotated[
        str | None, Field(description="Library:Name to compare with, instead of the item's own.")
    ] = None
    project: ProjectPath = None
    visual: Visual | None = None


class DifferenceRecord(Record):
    category: Category
    id: Annotated[str, Field(description="Pin or pad number, field name, or what it is.")]
    change: Annotated[
        Literal["added", "removed", "changed"],
        Field(description="added: only in the placed item. removed: only in the library."),
    ]
    placed: dict[str, Any] | None
    library: dict[str, Any] | None


class VisualPaths(Record):
    placed: str
    library: str
    diff: Annotated[str, Field(description="Only placed: red. Only in the library: blue.")]


class CompareOutput(ToolOutput):
    reference: str
    lib_id: str
    library_found: bool
    identical: bool
    differences: list[DifferenceRecord]
    summary: dict[str, int]
    visual: VisualPaths | None
    coordinate_space: Literal["symbol_local_y_up", "footprint_local_y_down"]


@dataclass(frozen=True)
class _Compared:
    lib_id: str
    #: None when the library or the item is missing.
    differences: list[Difference] | None
    missing: str = ""
    #: Makes the two documents to draw.
    pictures: Callable[[], tuple[Document, Document]] | None = None


def _missing(lib_id: str, exc: OkmError) -> _Compared:
    """A library item that is not there is a result, not an error."""
    if exc.kind is not ErrorKind.NOT_FOUND:
        raise exc
    return _Compared(lib_id, None, exc.message)


def _find_symbol(hierarchy: Hierarchy, path: Path, reference: str) -> tuple[Path, PlacedSymbol]:
    """A symbol by its reference, in the given sheet or else anywhere in the design."""
    known: set[str] = set()
    for use in sorted(hierarchy.instances, key=lambda i: i.path != path):
        for symbol in read_symbols(use.root):
            found = symbol.reference(hierarchy.project_name, use.uuid_path)
            if found == reference:
                return use.path, symbol
            known.add(found)
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The design has no symbol {reference}.",
        what="symbol",
        name=reference,
        field="reference",
        suggestions=nearest(reference, sorted(known)),
    )


async def _compare_symbol(args: CompareInput, ctx: ToolContext, schematic: str) -> _Compared:
    path = resolve_path(schematic, ctx.settings).resolve()
    if path.suffix != ".kicad_sch":
        raise invalid("Name a .kicad_sch file.", "schematic", "unsupported_extension")

    @library_tool
    def work(scope: LibraryScope, ctx: ToolContext, libs: Libraries) -> _Compared:
        hierarchy = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
        sheet, placed = _find_symbol(hierarchy, path, args.reference)
        document = hierarchy.files[sheet].document
        info = inspect(document)
        lib_id = placed.node.value_of("lib_id") or ""
        name = placed.node.value_of("lib_name") or lib_id
        copy = embedded(document.root, name)
        if copy is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{sheet.name} does not hold the definition of {name}.",
                what="embedded_symbol",
                name=name,
                path=str(sheet),
            )
        wanted = args.library_item or lib_id
        try:
            library = definition(libs, wanted, info)
        except OkmError as exc:
            return _missing(wanted, exc)

        def pictures() -> tuple[Document, Document]:
            frame = frame_around([copy, library])
            unit, style = placed.unit, placed.style
            return (
                symbol_picture(copy, unit, style, info, frame),
                symbol_picture(library, unit, style, info, frame),
            )

        return _Compared(wanted, compare_symbols(copy, library, info), pictures=pictures)

    return await work(LibraryScope(project=args.project or board_project(path)), ctx)


async def _compare_footprint(args: CompareInput, ctx: ToolContext, board: str) -> _Compared:
    read = await read_board(ctx, board, args.board_source)
    doc = read.board

    @library_tool
    def work(scope: LibraryScope, ctx: ToolContext, libs: Libraries) -> _Compared:
        footprints = {reference_of(f): f for f in reversed(doc.footprints())}
        placed = footprints.get(args.reference)
        if placed is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no footprint {args.reference}.",
                what="footprint",
                name=args.reference,
                field="reference",
                suggestions=nearest(args.reference, sorted(footprints)),
            )
        wanted = args.library_item or placed.get(0) or ""
        if args.library_item is None and ":" not in wanted:
            return _Compared(wanted, None, f"{args.reference} does not name a library.")
        try:
            root = parse_file(libs.footprint_file(wanted)).root
        except OkmError as exc:
            return _missing(wanted, exc)
        mine = library_form(placed, doc)
        theirs = library_form(root, doc)
        linked = placed.find("path") is not None

        def pictures() -> tuple[Document, Document]:
            frame = frame_around([mine, theirs])
            drawn = [library_document(n, "item", doc, reset_texts=True) for n in (mine, theirs)]
            return footprint_picture(drawn[0], frame), footprint_picture(drawn[1], frame)

        found = compare_footprints(mine, theirs, doc.layers, linked=linked)
        return _Compared(wanted, found, pictures=pictures)

    return await work(LibraryScope(project=args.project or board_project(read.path)), ctx)


async def _draw(compared: _Compared, folder: Path, ctx: ToolContext) -> VisualPaths | None:
    if compared.pictures is None:
        return None
    targets = [folder / f"{name}.svg" for name in ("placed", "library", "diff")]
    for target in targets:
        if target.exists() and MARKER.encode() not in read_bytes(target):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{target} exists and is not from an earlier comparison.",
                reason="exists",
                field="visual.output_dir",
                paths=[str(target)],
            )
    runner = ctx.kicad.cli_runner()
    placed, library = [await draw(runner, document) for document in compared.pictures()]
    folder.mkdir(parents=True, exist_ok=True)
    for target, text in zip(targets, (placed, library, overlay(placed, library)), strict=True):
        atomic_write(target, text.encode())
    return VisualPaths(placed=str(targets[0]), library=str(targets[1]), diff=str(targets[2]))


async def compare_with_library(args: CompareInput, ctx: ToolContext) -> CompareOutput:
    symbol = args.kind == "symbol"
    needed, other = ("schematic", "board") if symbol else ("board", "schematic")
    path = getattr(args, needed)
    if path is None:
        raise invalid(f"A {args.kind} is compared in a {needed}.", needed, "missing")
    if getattr(args, other) is not None:
        raise invalid(f"A {args.kind} does not use {other}.", other, "unused")
    folder = resolve_path(args.visual.output_dir, ctx.settings) if args.visual else None
    compared = await (_compare_symbol if symbol else _compare_footprint)(args, ctx, path)
    visual = await _draw(compared, folder, ctx) if folder is not None else None
    if compared.differences is None:
        record = DifferenceRecord(
            category="library_missing",
            id=compared.lib_id,
            change="added",
            placed=None,
            library=None,
        )
        ctx.warn("library_missing", compared.missing)
        records = [record]
    else:
        records = [
            DifferenceRecord(
                category=d.category, id=d.id, change=d.change, placed=d.placed, library=d.library
            )
            for d in compared.differences
        ]
    return CompareOutput(
        reference=args.reference,
        lib_id=compared.lib_id,
        library_found=compared.differences is not None,
        identical=not records,
        differences=records,
        summary=dict(Counter(r.category for r in records)),
        visual=visual,
        coordinate_space="symbol_local_y_up" if symbol else "footprint_local_y_down",
    )


COMPARE_TOOL = ToolSpec(
    name="compare_with_library",
    description="Compare a symbol in a schematic, or a footprint on a board, with the current "
    "version in its library, and list every difference. Placement, nets and the texts of a "
    "footprint's reference and value do not count. Can also draw both.",
    input=CompareInput,
    output=CompareOutput,
    handler=compare_with_library,
)
