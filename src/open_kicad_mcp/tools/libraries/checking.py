# SPDX-License-Identifier: Apache-2.0
"""check_library_item: KiCad-style symbol and footprint checker rules (A-INV-LIB-03)."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.access import read_board
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.schemas import ReadSource
from open_kicad_mcp.kicad.libraries import Chain, Kind, Libraries, Symbol, load_symbols, nearest
from open_kicad_mcp.kicad.library_check import (
    FOOTPRINT_RULES,
    SYMBOL_RULES,
    Finding,
    check_footprint,
    check_symbol,
)
from open_kicad_mcp.kicad.library_form import library_form
from open_kicad_mcp.kicad.schematic.embedding import embedded
from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy
from open_kicad_mcp.kicad.sexpr import Node, parse_file
from open_kicad_mcp.kicad.symbol_edit import invalid
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .common import ProjectPath, library_tool, locate
from .comparing import _find_symbol  # pyright: ignore[reportPrivateUsage]
from .managing_footprints import LibraryScope, board_project

MAX_ITEMS = 20000


class CheckInput(ToolInput):
    kind: Literal["symbol", "footprint"]
    library: Annotated[
        str | None,
        Field(description="Nickname or path. With `name` one item, alone every item."),
    ] = None
    name: str | None = None
    schematic: Annotated[
        str | None, Field(description="Check the copy placed in this schematic (with reference).")
    ] = None
    board: Annotated[
        str | None, Field(description="Check the footprint placed on this board (with reference).")
    ] = None
    board_source: ReadSource = "auto"
    reference: str | None = None
    checks: Annotated[
        list[str] | None, Field(description="Rule ids to run. Default: every rule of the kind.")
    ] = None
    grid: Annotated[float, Field(gt=0, description="mm; the symbol pin grid.")] = 1.27
    limit: Annotated[int, Field(ge=1, le=10000)] = 500
    project: ProjectPath = None


class Location(Record):
    x: float
    y: float


class CheckFinding(Record):
    item: str
    rule: str
    severity: Literal["error", "warning", "info"]
    message: str
    location: Location | None
    pins: list[str]
    pads: list[str]


class CheckOutput(ToolOutput):
    items_checked: int
    findings: list[CheckFinding]
    counts: dict[str, int]
    truncated: bool
    coordinate_space: Literal["symbol_local_y_up", "footprint_local"]


def _rules(args: CheckInput) -> set[str]:
    known = SYMBOL_RULES if args.kind == "symbol" else FOOTPRINT_RULES
    if args.checks is None:
        return set(known)
    unknown = [c for c in args.checks if c not in known]
    if unknown:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Unknown check {unknown[0]!r} for a {args.kind}.",
            field="checks",
            reason="unknown_check",
            valid_checks=sorted(known),
        )
    return set(args.checks)


def _where(args: CheckInput) -> str:
    given = [n for n in ("library", "schematic", "board") if getattr(args, n) is not None]
    if len(given) != 1:
        raise invalid("Give exactly one of library, schematic and board.", "library", "missing")
    where = given[0]
    if where != "library" and not args.reference:
        raise invalid(
            f"Checking a placed copy needs `reference` with `{where}`.", "reference", "missing"
        )
    if (where, args.kind) in (("schematic", "footprint"), ("board", "symbol")):
        raise invalid(f"A {where} holds no placed {args.kind}s to check.", where, "wrong_kind")
    return where


def _symbols(
    args: CheckInput, ctx: ToolContext, libs: Libraries, rules: set[str]
) -> tuple[int, list[Finding]]:
    _, path = locate(args.library or "", Kind.SYMBOL, ctx, libs)
    library = load_symbols(path)
    names = library.names
    if args.name is not None:
        if args.name not in library:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{path.name} has no symbol {args.name}.",
                what="symbol",
                name=args.name,
                suggestions=nearest(args.name, names),
            )
        names = [args.name]
    found: list[Finding] = []
    for name, symbol in library.symbols(names[:MAX_ITEMS]).items():
        found += check_symbol(symbol, args.grid, rules, name)
    return len(names[:MAX_ITEMS]), found


def _footprints(
    args: CheckInput, ctx: ToolContext, libs: Libraries, rules: set[str]
) -> tuple[int, list[Finding]]:
    _, folder = locate(args.library or "", Kind.FOOTPRINT, ctx, libs)
    files = sorted(folder.glob("*.kicad_mod"))
    if args.name is not None:
        files = [f for f in files if f.stem == args.name]
        if not files:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{folder.name} has no footprint {args.name}.",
                what="footprint",
                name=args.name,
                suggestions=nearest(args.name, [p.stem for p in folder.glob("*.kicad_mod")]),
            )
    found: list[Finding] = []
    for file in files[:MAX_ITEMS]:
        found += check_footprint(parse_file(file).root, rules, file.stem)
    return len(files[:MAX_ITEMS]), found


def _placed_symbol(args: CheckInput, ctx: ToolContext, rules: set[str]) -> list[Finding]:
    path = resolve_path(args.schematic or "", ctx.settings).resolve()
    if path.suffix != ".kicad_sch":
        raise invalid("Name a .kicad_sch file.", "schematic", "unsupported_extension")
    hierarchy = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    sheet, placed = _find_symbol(hierarchy, path, args.reference or "")
    name = placed.node.value_of("lib_name") or placed.node.value_of("lib_id") or ""
    copy = embedded(hierarchy.files[sheet].document.root, name)
    if copy is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{sheet.name} does not hold the definition of {name}.",
            what="embedded_symbol",
            name=name,
            path=str(sheet),
        )
    # An embedded copy is already flattened, so it needs neither its library nor ancestors.
    symbol = Symbol(name, cast(Any, None), Chain((name,)), (copy,))
    return check_symbol(symbol, args.grid, rules, args.reference or name)


def _finish(args: CheckInput, checked: int, found: list[Finding]) -> CheckOutput:
    shown = found[: args.limit]
    symbol = args.kind == "symbol"
    return CheckOutput(
        items_checked=checked,
        findings=[
            CheckFinding(
                item=f.item,
                rule=f.rule,
                severity=f.severity,
                message=f.message,
                location=None if f.location is None else Location(x=f.location[0], y=f.location[1]),
                pins=f.members if symbol else [],
                pads=[] if symbol else f.members,
            )
            for f in shown
        ],
        counts=dict(sorted(Counter(f.rule for f in found).items())),
        truncated=len(found) > len(shown),
        coordinate_space="symbol_local_y_up" if symbol else "footprint_local",
    )


async def check_library_item(args: CheckInput, ctx: ToolContext) -> CheckOutput:
    rules = _rules(args)
    where = _where(args)
    if where == "board":
        read = await read_board(ctx, args.board or "", args.board_source)
        doc = read.board
        footprints = {reference_of(f): f for f in reversed(doc.footprints())}
        placed = footprints.get(args.reference or "")
        if placed is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no footprint {args.reference}.",
                what="footprint",
                name=args.reference,
                field="reference",
                suggestions=nearest(args.reference or "", sorted(footprints)),
            )
        root: Node = library_form(placed, doc)
        return _finish(args, 1, check_footprint(root, rules, args.reference or ""))

    @library_tool
    def work(scope: LibraryScope, ctx: ToolContext, libs: Libraries) -> CheckOutput:
        if where == "schematic":
            return _finish(args, 1, _placed_symbol(args, ctx, rules))
        run = _symbols if args.kind == "symbol" else _footprints
        checked, found = run(args, ctx, libs, rules)
        return _finish(args, checked, found)

    project = args.project
    if project is None and args.schematic is not None:
        project = board_project(Path(resolve_path(args.schematic, ctx.settings)))
    return await work(LibraryScope(project=project), ctx)


CHECK_TOOL = ToolSpec(
    name="check_library_item",
    description="Run KiCad-style symbol or footprint checker rules on a library item, a whole "
    "library, or a copy placed in a schematic or on a board: pins off grid, duplicate numbers, "
    "missing courtyard, overlapping pads and more.",
    input=CheckInput,
    output=CheckOutput,
    handler=check_library_item,
)
