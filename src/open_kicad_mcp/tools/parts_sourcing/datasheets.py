# SPDX-License-Identifier: Apache-2.0
"""get_datasheet_url and the lookup behind enrich_datasheets (A-PRT-08)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal

from anyio.from_thread import check_cancelled
from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.providers import lcsc
from open_kicad_mcp.providers.catalogue import normalise_lcsc, open_catalogue
from open_kicad_mcp.providers.gate import require_provider, scrub
from open_kicad_mcp.providers.http import HttpClient
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import in_thread, invalid

Source = Literal["catalogue", "lcsc_pattern", "lcsc_api"]
Sources = Annotated[
    list[Source],
    Field(
        min_length=1,
        description="Tried in this order. lcsc_pattern builds LCSC's usual address without "
        "checking it. lcsc_api asks LCSC over the network (needs OKM_ENABLE_LCSC=1).",
    ),
]
DEFAULT_SOURCES: list[Source] = ["catalogue", "lcsc_pattern"]


Outcome = Literal["hit", "miss", "error", "skipped"]


class Attempt(Record):
    source: Source
    outcome: Outcome
    note: str


@dataclass
class Lookup:
    number: int | None
    mpn: str | None = None
    url: str | None = None
    source: Source | None = None
    tried: list[Attempt] = field(default_factory=list[Attempt])


def check_sources(sources: list[Source], ctx: ToolContext) -> None:
    if "lcsc_api" in sources:
        require_provider(ctx.settings, "lcsc")


def find_datasheet(
    number: int | None, mpn: str | None, sources: list[Source], ctx: ToolContext
) -> Lookup:
    found = Lookup(number, mpn)
    for source in dict.fromkeys(sources):
        outcome: Outcome | None = None
        if source == "catalogue":
            url, note = _from_catalogue(found, ctx)
        elif source == "lcsc_pattern":
            url, note = _from_pattern(found.number)
        else:
            url, note, outcome = _from_api(found.number, ctx)
        outcome = outcome or ("hit" if url else "skipped" if source != "catalogue" else "miss")
        found.tried.append(Attempt(source=source, outcome=outcome, note=note))
        if url:
            found.url, found.source = url, source
            break
    return found


def _from_catalogue(found: Lookup, ctx: ToolContext) -> tuple[str | None, str]:
    """Also fills in the LCSC number or the MPN that was not given."""
    try:
        with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
            if found.number is not None:
                part = catalogue.get(found.number)
            else:
                part = catalogue.by_mpn((found.mpn or "").strip())
    except OkmError as exc:
        return None, exc.message
    if part is None:
        return None, "The part is not in the local catalogue."
    found.number, found.mpn = part.number, part.mpn
    if part.datasheet_url is None:
        return None, "The catalogue has no datasheet for this part."
    return part.datasheet_url, f"From the catalogue entry {part.lcsc}."


def _from_api(number: int | None, ctx: ToolContext) -> tuple[str | None, str, Outcome | None]:
    if number is None:
        return None, "This source needs an LCSC number.", "skipped"
    client = HttpClient(
        ctx.settings,
        "OKM_LCSC_API_URL",
        checkpoint=check_cancelled,
        read_timeout=lcsc.READ_TIMEOUT_S,
    )
    try:
        url = lcsc.datasheet_url(client, ctx.settings.lcsc_api_url, number)
    except OkmError as exc:
        return None, scrub(exc.message, ctx.settings), "error"
    if url is None:
        return None, "LCSC gave no datasheet for this part.", "miss"
    return url, f"From LCSC's product record for C{number}.", None


def _from_pattern(number: int | None) -> tuple[str | None, str]:
    if number is None:
        return None, "This source needs an LCSC number."
    url = f"https://www.lcsc.com/datasheet/C{number}.pdf"
    return url, "Built from LCSC's usual address; not checked."


class DatasheetInput(ToolInput):
    lcsc: Annotated[str | None, Field(description="LCSC number. Give this or mpn.")] = None
    mpn: Annotated[str | None, Field(description="Exact manufacturer part number.")] = None
    sources: Sources = DEFAULT_SOURCES


class DatasheetOutput(ToolOutput):
    datasheet_url: str | None
    source: Source | None
    lcsc: str | None
    mpn: str | None
    product_url: str | None
    verified: Annotated[
        bool, Field(description="False when the address was built, or none was found.")
    ]
    tried: list[Attempt]


@in_thread
def get_datasheet_url(args: DatasheetInput, ctx: ToolContext) -> DatasheetOutput:
    if (args.lcsc is None) == (not (args.mpn or "").strip()):
        raise invalid("Give either lcsc or mpn.", "lcsc", "one_of")
    number = normalise_lcsc(args.lcsc) if args.lcsc is not None else None
    check_sources(args.sources, ctx)
    found = find_datasheet(number, args.mpn, args.sources, ctx)
    lcsc = f"C{found.number}" if found.number is not None else None
    return DatasheetOutput(
        datasheet_url=found.url,
        source=found.source,
        lcsc=lcsc,
        mpn=found.mpn,
        product_url=f"https://www.lcsc.com/product-detail/{lcsc}.html" if lcsc else None,
        verified=found.source in ("catalogue", "lcsc_api"),
        tried=found.tried,
    )
