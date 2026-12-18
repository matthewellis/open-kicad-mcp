# SPDX-License-Identifier: Apache-2.0
"""digikey_test_connection, digikey_search_parts, digikey_check_library_availability."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.to_thread
from anyio.from_thread import check_cancelled
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.libraries import (
    MPN_KEYS,
    Kind,
    Libraries,
    find_paths,
    first_property,
    load_symbols,
)
from open_kicad_mcp.providers import digikey
from open_kicad_mcp.providers.gate import require_provider
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import in_thread, invalid

#: A fixed, common part that Digi-Key always lists.
PROBE = "CRCW060310K0FKEA"
DISTRIBUTOR_KEYS = (
    "DIGIKEY",
    "DIGIKEYPARTNUMBER",
    "DIGIKEYPN",
    "SUPPLIERPARTNUMBER1",
    "SUPPLIERPARTNUMBER",
)
MAX_ERROR_STREAK = 5
Packaging = Literal["TR", "CT", "DKR"]
LocaleCode = Annotated[str, Field(pattern=r"^[A-Za-z]{2,3}([_-][A-Za-z]{2,4})?$")]


class LocaleInput(ToolInput):
    site: Annotated[LocaleCode | None, Field(description="Such as US, UK, DE.")] = None
    language: Annotated[LocaleCode | None, Field(description="Such as en, de.")] = None
    currency: Annotated[LocaleCode | None, Field(description="Such as USD, EUR.")] = None


LocaleArg = Annotated[
    LocaleInput | None,
    Field(description="Missing fields come from OKM_DIGIKEY_LOCALE_*, then US, en, USD."),
]
PreferArg = Annotated[
    Packaging | None,
    Field(description="Choose the packaging variation: tape and reel, cut tape or Digi-Reel."),
]


class LocaleRecord(Record):
    site: str
    language: str
    currency: str


def _client(settings: Any, given: LocaleInput | None) -> digikey.Client:
    require_provider(settings, "digikey")
    chosen = digikey.locale(settings, given.model_dump() if given else None)
    return digikey.client(settings, chosen)


def _locale(client: digikey.Client) -> LocaleRecord:
    return LocaleRecord(**client.locale.as_dict())


# digikey_test_connection ------------------------------------------------------------------------


class TestConnectionInput(ToolInput):
    locale: LocaleArg = None


class TestConnectionOutput(ToolOutput):
    ok: bool
    locale: LocaleRecord
    products_returned: int
    token_expires_in_s: int


@in_thread
def digikey_test_connection(args: TestConnectionInput, ctx: ToolContext) -> TestConnectionOutput:
    client = _client(ctx.settings, args.locale)
    answer = client.search(PROBE, 1, 0, check_cancelled)
    return TestConnectionOutput(
        ok=True,
        locale=_locale(client),
        products_returned=len(digikey.products(answer)),
        token_expires_in_s=client.expires_in,
    )


# digikey_search_parts ---------------------------------------------------------------------------


class PriceBreak(Record):
    quantity: int | None
    unit_price: float | None


class Variation(Record):
    digikey_part_number: str | None
    packaging: str | None
    minimum_order_quantity: int | None
    pricing: list[PriceBreak]


class Parameter(Record):
    name: str
    value: str


class Product(Record):
    mpn: str | None
    manufacturer: str | None
    digikey_part_number: str | None
    packaging: str | None
    description: str | None
    status_id: int | None
    status: str | None
    active: Annotated[bool, Field(description="From the status id; id 0 is taken as active.")]
    quantity_available: int
    unit_price: float | None
    marketplace: bool
    datasheet_url: str | None
    product_url: str | None
    parameters: list[Parameter]
    variations: list[Variation]


class SearchPartsInput(ToolInput):
    keywords: Annotated[
        str, Field(description="Digi-Key number, manufacturer part number or a phrase.")
    ]
    limit: Annotated[int, Field(description="Clamped to 1..50.")] = 10
    offset: Annotated[int, Field(ge=0)] = 0
    prefer_packaging: PreferArg = None
    locale: LocaleArg = None


class SearchPartsOutput(ToolOutput):
    keywords: str
    exact_matches: Annotated[int, Field(description="How many products matched exactly.")]
    products_count: int
    products: list[Product]
    locale: LocaleRecord


@in_thread
def digikey_search_parts(args: SearchPartsInput, ctx: ToolContext) -> SearchPartsOutput:
    keywords = args.keywords.strip()
    if not keywords:
        raise invalid("The keywords are empty.", "keywords", "empty")
    client = _client(ctx.settings, args.locale)
    answer = client.search(keywords, min(max(args.limit, 1), 50), args.offset, check_cancelled)
    exact = answer.get("ExactMatches")
    count = answer.get("ProductsCount")
    return SearchPartsOutput(
        keywords=keywords,
        exact_matches=len(exact) if isinstance(exact, list) else 0,  # pyright: ignore[reportUnknownArgumentType]
        products_count=count if isinstance(count, int) else 0,
        products=[
            Product.model_validate(digikey.flatten(p, args.prefer_packaging))
            for p in digikey.products(answer)
        ],
        locale=_locale(client),
    )


# digikey_check_library_availability -------------------------------------------------------------

State = Literal[
    "available", "inactive", "no_stock", "not_orderable", "not_found", "no_part_number", "error"
]


class CheckLibraryInput(ToolInput):
    library: Annotated[str, Field(description=".kicad_sym file, .kicad_symdir folder or nickname.")]
    project: Annotated[
        str | None, Field(description="Project folder or file, for nicknames in its table.")
    ] = None
    symbols: Annotated[list[str] | None, Field(description="Only these symbol names.")] = None
    max_symbols: Annotated[int, Field(ge=1, le=500)] = 25
    search_by_mpn_first: Annotated[
        bool, Field(description="Search the manufacturer part number before the Digi-Key number.")
    ] = False
    prefer_packaging: PreferArg = None
    locale: LocaleArg = None


class Availability(Record):
    symbol: str
    state: State
    search_term: str | None
    searched_by: Literal["mpn", "supplier_part_number", "both"] | None
    message: str | None = None
    digikey_part_number: str | None = None
    mpn: str | None = None
    manufacturer: str | None = None
    status: str | None = None
    status_id: int | None = None
    quantity_available: int | None = None
    unit_price: float | None = None


class CheckLibraryOutput(ToolOutput):
    library: str
    checked: int
    truncated: bool
    aborted: str | None
    errors: int
    counts: dict[str, int]
    needs_attention: list[str]
    results: list[Availability]
    outcome: Literal["complete", "partial", "failed"]


def _is_path(raw: str) -> bool:
    return "/" in raw or "\\" in raw or raw.endswith((".kicad_sym", ".kicad_symdir"))


def _library_path(
    args: CheckLibraryInput, ctx: ToolContext, cli: str | None, major: int | None
) -> Path:
    raw = args.library.strip()
    if not raw:
        raise invalid("The library is empty.", "library", "empty")
    if _is_path(raw):
        path = resolve_path(raw, ctx.settings)
        if not path.exists():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"No such library: {path}",
                what="library",
                name=path.name,
                path=str(path),
            )
        return path
    folder = None
    if args.project is not None:
        folder = resolve_path(args.project, ctx.settings)
        folder = folder if folder.is_dir() else folder.parent
    paths = find_paths(cli, major)
    return Libraries(paths, folder, ctx.warn).library_path(Kind.SYMBOL, raw)


def _root_of(path: Path) -> str:
    file = path if path.is_file() else next(iter(sorted(path.glob("*.kicad_sym"))), None)
    if file is None:
        return "nothing"
    with file.open("rb") as stream:
        head = stream.read(4096).decode("utf-8", "replace")
    match = re.match(r"\s*\(\s*([^\s()]+)", head)
    return match[1] if match else "nothing"


def _terms(properties: dict[str, str], mpn_first: bool) -> list[tuple[str, str]]:
    mpn = first_property(properties, MPN_KEYS)
    supplier = first_property(properties, DISTRIBUTOR_KEYS)
    found = [("supplier_part_number", supplier[1] if supplier else "")]
    found.append(("mpn", mpn[1] if mpn else ""))
    if mpn_first:
        found.reverse()
    found = [(by, term) for by, term in found if term]
    if len(found) == 2 and found[0][1] == found[1][1]:
        return [("both", found[0][1])]
    return found


def _check(
    name: str, terms: list[tuple[str, str]], args: CheckLibraryInput, client: digikey.Client
) -> Availability:
    for by, term in terms:
        answer = client.search(term, 1, 0, check_cancelled)
        hits = digikey.products(answer)
        if not hits:
            continue
        product = digikey.flatten(hits[0], args.prefer_packaging)
        if not product["active"]:
            state: State = "inactive"
        elif product["quantity_available"] <= 0:
            state = "no_stock"
        elif not product["digikey_part_number"]:
            state = "not_orderable"
        else:
            state = "available"
        return Availability(
            symbol=name,
            state=state,
            search_term=term,
            searched_by=by,  # pyright: ignore[reportArgumentType]
            **{
                k: product[k]
                for k in (
                    "digikey_part_number",
                    "mpn",
                    "manufacturer",
                    "status",
                    "status_id",
                    "quantity_available",
                    "unit_price",
                )
            },
        )
    by, term = terms[-1]
    return Availability(symbol=name, state="not_found", search_term=term, searched_by=by)  # pyright: ignore[reportArgumentType]


async def digikey_check_library_availability(
    args: CheckLibraryInput, ctx: ToolContext
) -> CheckLibraryOutput:
    cli, major = None, None
    if not _is_path(args.library.strip()):
        # Only a nickname needs KiCad's folders, which depend on its version.
        cli = ctx.kicad.cli().path
        version = (await ctx.kicad.cli_version() or "").partition(".")[0]
        major = int(version) if version.isdigit() else None

    def run() -> CheckLibraryOutput:
        client = _client(ctx.settings, args.locale)
        path = _library_path(args, ctx, cli, major)
        try:
            library = load_symbols(path)
        except OkmError as exc:
            if exc.reason != "wrong_file_type":
                raise
            root = _root_of(path)
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{path.name} is not a symbol library: its root is {root}, not kicad_symbol_lib.",
                reason="wrong_file_type",
                field="library",
                root=root,
            ) from exc
        names = library.names
        if args.symbols is not None:
            wanted = set(args.symbols)
            names = [n for n in names if n in wanted]
        chosen = names[: args.max_symbols]
        results: list[Availability] = []
        streak, aborted = 0, None
        for index, name in enumerate(chosen):
            terms = _terms(library.properties(name), args.search_by_mpn_first)
            if not terms:
                results.append(
                    Availability(
                        symbol=name, state="no_part_number", search_term=None, searched_by=None
                    )
                )
                continue
            try:
                results.append(_check(name, terms, args, client))
                streak = 0
            except OkmError as exc:
                if exc.kind is ErrorKind.CREDENTIALS_MISSING:
                    raise
                streak += 1
                by, term = terms[0]
                results.append(
                    Availability(
                        symbol=name,
                        state="error",
                        search_term=term,
                        searched_by=by,  # pyright: ignore[reportArgumentType]
                        message=client.scrub(exc.message),
                    )
                )
                if streak >= MAX_ERROR_STREAK:
                    left = len(chosen) - index - 1
                    aborted = f"Stopped after {streak} errors in a row; {left} symbols not checked."
                    break
        errors = sum(r.state == "error" for r in results)
        searched = sum(r.state != "no_part_number" for r in results)
        if searched and errors == searched:
            first = next(r.message for r in results if r.state == "error")
            raise OkmError(
                ErrorKind.NETWORK_ERROR,
                f"Every Digi-Key lookup failed; the first said: {first}",
                service=digikey.SETTING,
                outcome="failed",
                errors=errors,
            )
        counts: dict[str, int] = {}
        for result in results:
            counts[result.state] = counts.get(result.state, 0) + 1
        return CheckLibraryOutput(
            library=str(path),
            checked=len(results),
            truncated=len(names) > len(chosen),
            aborted=aborted,
            errors=errors,
            counts=counts,
            needs_attention=[r.symbol for r in results if r.state != "available"],
            results=results,
            outcome="partial" if errors else "complete",
        )

    return await anyio.to_thread.run_sync(run)
