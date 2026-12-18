# SPDX-License-Identifier: Apache-2.0
"""Symbols: search, listing, description and pins."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import (
    Box,
    Kind,
    Libraries,
    NamePattern,
    Pin,
    Symbol,
    SymbolFields,
    SymbolLibrary,
    load_symbols,
    nearest,
    split_lib_id,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import Bounds, ProjectPath, SymbolLibraryArg, lib_id, library_tool, locate
from .external_search import ExternalPart, search_external

PIN_MARGIN = 1.27


class SearchSymbolsInput(ToolInput):
    query: Annotated[
        str, Field(description="Text to find in names, values, part numbers, keywords, ...")
    ]
    library: Annotated[
        str | None, Field(description="Search only libraries whose nickname contains this.")
    ] = None
    project: ProjectPath = None
    fields: Annotated[
        Literal["name", "all"], Field(description="`name` matches symbol names only.")
    ] = "all"
    include_external: Annotated[
        bool, Field(description="Also search database and HTTP libraries, where enabled.")
    ] = False
    limit: Annotated[int, Field(ge=1, le=500)] = 20


class Metadata(Record):
    value: str
    description: str
    keywords: str
    footprint: str
    datasheet: str
    lcsc: str
    mpn: str
    manufacturer: str


class SymbolMatch(Metadata):
    source: Annotated[
        Literal["library", "database", "http"],
        Field(description="database and http: found in an external library."),
    ] = "library"
    lib_id: str
    library: str
    name: str
    score: int
    matched_fields: list[str]
    category: str
    extends: str | None


class SearchSymbolsOutput(ToolOutput):
    query: str
    count: int
    total_matches: int
    truncated: bool
    results: list[SymbolMatch]


def _lcsc_id(text: str) -> str | None:
    match = re.fullmatch(r"c?0*([1-9][0-9]{0,9})", text.strip(), re.IGNORECASE)
    return match[1] if match else None


def _score(
    query: str, lcsc: str | None, name: str, fields: SymbolFields | None
) -> tuple[int, list[str]]:
    """Points and matching fields (A-LIB-04). Without ``fields`` only the name counts."""
    rules = [("name", name, 100, 500)]
    if fields is not None:
        rules += [
            ("value", fields.value, 80, 400),
            ("mpn", fields.mpn, 70, 0),
            ("keywords", fields.keywords, 60, 0),
            ("description", fields.description, 50, 0),
            ("manufacturer", fields.manufacturer, 30, 0),
            ("category", fields.category, 20, 0),
        ]
    total, matched = 0, list[str]()
    if fields is not None and fields.lcsc:
        number = _lcsc_id(fields.lcsc)
        if (number is not None and number == lcsc) or fields.lcsc.lower() == query:
            total, matched = 1000, ["lcsc"]
    for label, written, contains, equals in rules:
        text = written.lower()
        if query in text:
            total += contains + (equals if text == query else 0)
            matched.append(label)
    return total, matched


def _search_libraries(
    args: SearchSymbolsInput, ctx: ToolContext, libs: Libraries, query: str
) -> Iterator[tuple[str, SymbolLibrary | list[ExternalPart]]]:
    wanted = (args.library or "").strip().lower()
    for entry in libs.effective(Kind.SYMBOL):
        if wanted not in entry.nickname.lower():
            continue
        if entry.row.type.lower() in {"database", "http"}:
            if args.include_external:
                yield entry.nickname, list(search_external(entry, query, ctx))
        elif (library := libs.open_symbols(entry)) is not None:
            yield entry.nickname, library


@library_tool
def search_symbols(
    args: SearchSymbolsInput, ctx: ToolContext, libs: Libraries
) -> SearchSymbolsOutput:
    query = args.query.strip().lower()
    if not query:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "The query is empty.", field="query", reason="empty"
        )
    # A plain number is not treated as an LCSC id: it is more likely a part or pin count.
    lcsc = _lcsc_id(query) if query.startswith("c") else None
    found: list[tuple[int, int, str, str, SymbolLibrary, list[str]]] = []
    external: list[tuple[int, int, str, str, ExternalPart, list[str]]] = []
    for order, (nickname, library) in enumerate(_search_libraries(args, ctx, libs, query)):
        if isinstance(library, list):
            for part in library:
                fields = SymbolFields(part.properties) if args.fields == "all" else None
                score, matched = _score(query, lcsc, part.name, fields)
                if score:
                    external.append((-score, order, part.name, nickname, part, matched))
            continue
        for name in library.names:
            fields = library.fields(name) if args.fields == "all" else None
            score, matched = _score(query, lcsc, name, fields)
            if score:
                found.append((-score, order, name, nickname, library, matched))
    every = [*found, *external]
    every.sort(key=lambda m: (m[0], m[1], m[2].lower(), m[2]))
    results: list[SymbolMatch] = []
    for score, _, name, nickname, library, matched in every[: args.limit]:
        if isinstance(library, ExternalPart):
            source, extends, fields = library.source, None, SymbolFields(library.properties)
        else:
            source, extends, fields = "library", library.extends(name), library.fields(name)
        results.append(
            SymbolMatch(
                source=source,
                lib_id=f"{nickname}:{name}",
                library=nickname,
                name=name,
                score=-score,
                matched_fields=matched,
                extends=extends,
                **fields.as_dict(),
            )
        )
    return SearchSymbolsOutput(
        query=args.query,
        count=len(results),
        total_matches=len(every),
        truncated=len(every) > args.limit,
        results=results,
    )


class ListLibrarySymbolsInput(ToolInput):
    library: SymbolLibraryArg
    project: ProjectPath = None
    filter: Annotated[
        str | None, Field(description="Part of the name. * matches anything; case is ignored.")
    ] = None
    include_metadata: bool = False
    limit: Annotated[int, Field(ge=1)] = 100


class SymbolSummary(Metadata):
    name: str
    extends: str | None
    unit_count: int
    pin_count: int
    power: bool


class ListLibrarySymbolsOutput(ToolOutput):
    library: str | None
    path: str
    layout: Literal["file", "directory"]
    format_version: int | None
    count: int
    total: int
    truncated: bool
    symbols: list[str] | list[SymbolSummary]


def _metadata(library: SymbolLibrary, name: str) -> dict[str, str]:
    fields = library.fields(name).as_dict()
    return {key: fields[key] for key in Metadata.model_fields}


@library_tool
def list_library_symbols(
    args: ListLibrarySymbolsInput, ctx: ToolContext, libs: Libraries
) -> ListLibrarySymbolsOutput:
    nickname, path = locate(args.library, Kind.SYMBOL, ctx, libs)
    library = load_symbols(path)
    pattern = NamePattern(args.filter or "")
    names = sorted(filter(pattern.found_in, library.names), key=lambda n: (n.lower(), n))
    shown = names[: args.limit]
    return ListLibrarySymbolsOutput(
        library=nickname,
        path=str(path),
        layout=library.layout,
        format_version=library.format_version,
        count=len(shown),
        total=len(names),
        truncated=len(names) > len(shown),
        symbols=[
            SymbolSummary(
                name=name,
                extends=library.extends(name),
                unit_count=symbol.unit_count,
                pin_count=len(symbol.pins()),
                power=symbol.is_power,
                **_metadata(library, name),
            )
            for name, symbol in library.symbols(shown).items()
        ]
        if args.include_metadata
        else shown,
    )


# Pins


class Alternate(Record):
    name: str
    type: str
    style: str


class CompactPin(Record):
    number: str
    name: str
    type: str


class PinInfo(CompactPin):
    style: str
    unit: Annotated[int, Field(description="0 is common to all units.")]
    body_style: Annotated[int, Field(description="0 is common to all body styles.")]
    x: float
    y: float
    angle: Annotated[float, Field(description="From the connection point towards the body.")]
    length: float
    hidden: bool
    alternates: list[Alternate]


def _pin_info(pin: Pin) -> PinInfo:
    return PinInfo(
        number=pin.number,
        name=pin.name,
        type=pin.type,
        style=pin.style,
        unit=pin.unit,
        body_style=pin.body_style,
        x=pin.x,
        y=pin.y,
        angle=pin.angle,
        length=pin.length,
        hidden=pin.hidden,
        alternates=[Alternate(name=n, type=t, style=s) for n, t, s in pin.alternates],
    )


class SymbolPins(Record):
    lib_id: str
    pin_count: int
    pins: list[PinInfo] | list[CompactPin]
    pin_envelope: Bounds | None
    body_bbox: Bounds | None
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"


class PinError(Record):
    kind: str
    message: str
    suggestions: list[str]


class FailedPins(Record):
    error: PinError


class ListSymbolPinsInput(ToolInput):
    symbol: Annotated[str | None, Field(description="Library:Name of one symbol.")] = None
    symbols: Annotated[
        list[str] | None,
        Field(min_length=1, max_length=200, description="Library:Name of several symbols."),
    ] = None
    project: ProjectPath = None
    compact: Annotated[
        bool,
        Field(description="Leave out pin positions for parts with two passive pins."),
    ] = False


class ListSymbolPinsOutput(ToolOutput):
    """One symbol fills the first fields; ``symbols`` fills ``results`` and ``outcome``."""

    lib_id: str | None = None
    pin_count: int | None = None
    pins: list[PinInfo] | list[CompactPin] | None = None
    pin_envelope: Bounds | None = None
    body_bbox: Bounds | None = None
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"
    results: dict[str, SymbolPins | FailedPins] | None = None
    outcome: Literal["complete", "partial"] | None = None


def _symbol_pins(identifier: str, compact: bool, libs: Libraries) -> SymbolPins:
    symbol = libs.symbol(identifier)
    pins = symbol.pins()
    passive_pair = len(pins) == 2 and all(p.type == "passive" for p in pins)
    return SymbolPins(
        lib_id=identifier,
        pin_count=len(pins),
        pins=[CompactPin(number=p.number, name=p.name, type=p.type) for p in pins]
        if compact and passive_pair
        else [_pin_info(p) for p in pins],
        pin_envelope=Bounds.of(Box.around([(p.x, p.y) for p in pins], PIN_MARGIN)),
        body_bbox=Bounds.of(symbol.body_box()),
    )


@library_tool
def list_symbol_pins(
    args: ListSymbolPinsInput, ctx: ToolContext, libs: Libraries
) -> ListSymbolPinsOutput:
    if (args.symbol is None) == (args.symbols is None):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give either `symbol` or `symbols`.",
            field="symbol",
            reason="exactly_one_of",
        )
    if args.symbol is not None:
        one = _symbol_pins(args.symbol, args.compact, libs)
        return ListSymbolPinsOutput.model_validate(one.model_dump())
    results: dict[str, SymbolPins | FailedPins] = {}
    for identifier in args.symbols or []:
        try:
            results[identifier] = _symbol_pins(identifier, args.compact, libs)
        except OkmError as exc:
            results[identifier] = FailedPins(
                error=PinError(
                    kind=exc.kind.value,
                    message=exc.message,
                    suggestions=exc.fields.get("suggestions", []),
                )
            )
    failed = {k: r.error.model_dump() for k, r in results.items() if isinstance(r, FailedPins)}
    if len(failed) == len(results):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            "None of the symbols could be read.",
            what="symbol",
            errors=failed,
        )
    return ListSymbolPinsOutput(results=results, outcome="partial" if failed else "complete")


# One symbol


class SymbolInfoInput(ToolInput):
    symbol: Annotated[
        str, Field(description="Library:Name, or a bare name to look for in every library.")
    ]
    library: Annotated[
        str | None,
        Field(description="Look in this library only: a nickname, or the library's path."),
    ] = None
    project: ProjectPath = None
    include_pins: bool = True


class PropertyInfo(Record):
    name: str
    value: str
    x: float
    y: float
    angle: float
    hidden: bool


class SymbolInfoOutput(Metadata, ToolOutput):
    lib_id: str | None
    name: str
    library: str | None
    path: str
    extends_chain: list[str]
    properties: dict[str, str]
    property_details: list[PropertyInfo]
    footprint_filters: list[str]
    reference_prefix: str
    unit_count: int
    body_styles: int
    power: bool
    in_bom: bool
    on_board: bool
    pin_count: int
    pins: list[PinInfo] | None
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"
    also_found_in: list[str]


def _everywhere(libs: Libraries) -> Iterator[tuple[str, SymbolLibrary]]:
    """Registered libraries, then KiCad's own libraries that no table mentions."""
    yield from libs.symbol_libraries()
    stock = libs.paths.stock.get(Kind.SYMBOL.variable)
    registered = {entry.nickname for entry in libs.effective(Kind.SYMBOL)}
    for path in sorted(stock.glob("*.kicad_sym*")) if stock is not None else ():
        if path.suffix in {".kicad_sym", ".kicad_symdir"} and path.stem not in registered:
            try:
                yield path.stem, load_symbols(path)
            except OkmError as exc:
                libs.warn("library_skipped", f"{path.stem}: {exc.message}")


def _find_symbol(
    args: SymbolInfoInput, ctx: ToolContext, libs: Libraries
) -> tuple[str | None, Symbol, list[str]]:
    """The symbol, its library's nickname, and other libraries with the same bare name."""
    text = args.symbol
    parts = split_lib_id(text)
    if parts is None and (not text.strip() or re.search(r"[:/\\]", text)):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{text!r} is neither Library:Name nor a symbol name.",
            field="symbol",
            reason="malformed_lib_id",
        )
    if args.library is not None:
        nickname, path = locate(args.library, Kind.SYMBOL, ctx, libs)
        if parts is not None and parts[0] not in {nickname, path.stem}:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{text} is not in the library {args.library}.",
                field="library",
                reason="library_mismatch",
            )
        name = parts[1] if parts else text
        return nickname, libs.symbol_in(load_symbols(path), name), []
    if parts is not None:
        return parts[0], libs.symbol(text), []
    libraries = list(_everywhere(libs))
    holders = [(nickname, library) for nickname, library in libraries if text in library]
    if not holders:
        names = dict.fromkeys(name for _, library in libraries for name in library.names)
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No library has a symbol called {text}.",
            what="symbol",
            name=text,
            suggestions=nearest(text, names),
        )
    nickname, library = holders[0]
    return nickname, libs.symbol_in(library, text), [other for other, _ in holders[1:]]


@library_tool
def get_symbol_info(args: SymbolInfoInput, ctx: ToolContext, libs: Libraries) -> SymbolInfoOutput:
    nickname, symbol, others = _find_symbol(args, ctx, libs)
    properties = symbol.properties
    values = {p.name: p.value for p in properties}
    pins = symbol.pins()
    info: dict[str, Any] = _metadata(symbol.library, symbol.name)
    return SymbolInfoOutput(
        **info,
        lib_id=lib_id(nickname, symbol.name),
        name=symbol.name,
        library=nickname,
        path=str(symbol.library.file_of(symbol.name)),
        extends_chain=list(symbol.chain.names[1:]),
        properties=values,
        property_details=[
            PropertyInfo(name=p.name, value=p.value, x=p.x, y=p.y, angle=p.angle, hidden=p.hidden)
            for p in properties
        ],
        footprint_filters=values.get("ki_fp_filters", "").split(),
        reference_prefix=values.get("Reference", ""),
        unit_count=symbol.unit_count,
        body_styles=symbol.body_styles,
        power=symbol.is_power,
        in_bom=symbol.flag("in_bom"),
        on_board=symbol.flag("on_board"),
        pin_count=len(pins),
        pins=[_pin_info(p) for p in pins] if args.include_pins else None,
        also_found_in=others,
    )
