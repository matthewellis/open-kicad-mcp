# SPDX-License-Identifier: Apache-2.0
"""``check_bom_health``: what the parts in the bill of materials lack (A-REV-06)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Annotated, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.providers.catalogue import Part as Stocked
from open_kicad_mcp.providers.catalogue import age_in_days, normalise_lcsc, open_catalogue
from open_kicad_mcp.server import ToolContext

from . import classify
from .model import Audit, AuditOutput, Design, Part, ScopedInput, load_design, set_text

Required: TypeAlias = Literal["all", "ics", "none"]
PART_NUMBER_FIELDS = (
    "MPN",
    "Manufacturer Part Number",
    "Manufacturer_Part_Number",
    "MANUFACTURER_PART_NUMBER",
    "LCSC",
    "LCSC Part",
    "LCSC Part #",
    "JLCPCB Part #",
)
#: The fields that hold a JLCPCB (LCSC) part number, in the order they are read.
LCSC_FIELDS = ("LCSC", "LCSC Part", "LCSC Part #", "JLCPCB Part #")


@dataclass
class Sourcing:
    """What the local JLCPCB catalogue says about the design's LCSC numbers.

    ``reason`` says why there is no catalogue to ask; ``parts`` maps each number asked for to
    its catalogue entry, or None when the catalogue does not list it.
    """

    reason: str | None = None
    parts: dict[int, Stocked | None] = field(default_factory=dict[int, "Stocked | None"])
    age_days: float | None = None


def lcsc_of(part: Part) -> tuple[str, str] | None:
    """The first LCSC field of a part that is set: (field name, text)."""
    for name in LCSC_FIELDS:
        if text := set_text(part.fields.get(name, "")):
            return name, text
    return None


def lcsc_number(text: str) -> int | None:
    try:
        return normalise_lcsc(text)
    except OkmError:
        return None


def read_sourcing(design: Design, ctx: ToolContext) -> Sourcing:
    """Look up the design's LCSC numbers in the local catalogue. It never fetches anything."""
    path = ctx.settings.jlcpcb_catalogue
    if not path.exists():
        return Sourcing(
            reason=f"There is no local JLCPCB catalogue at {path}. download_jlcpcb_database "
            "builds one; this check never goes online."
        )
    numbers = {
        n
        for part in design.subjects
        if (found := lcsc_of(part)) and (n := lcsc_number(found[1])) is not None
    }
    try:
        with open_catalogue(path) as catalogue:
            age = age_in_days(catalogue.observed_at)
            parts = {n: catalogue.get(n) for n in sorted(numbers)}
    except OkmError as exc:
        return Sourcing(reason=f"The local JLCPCB catalogue cannot be used: {exc.message}")
    if age is not None and age >= ctx.settings.jlcpcb_stale_days:
        ctx.warn(
            "stale_snapshot",
            f"The parts data is {age:g} days old; stock may have changed. "
            "download_jlcpcb_database refreshes it.",
        )
    return Sourcing(parts=parts, age_days=age)


class BomHealthInput(ScopedInput):
    require_part_number: Required = Field(
        "all", description="Parts that need a part number. ics: references U... and IC..."
    )
    part_number_fields: Annotated[
        list[str],
        Field(min_length=1, description="Any of these fields gives the part number; exact names."),
    ] = list(PART_NUMBER_FIELDS)


class BomHealthOutput(AuditOutput):
    total_parts: int
    missing_value: int
    missing_footprint: int
    missing_part_number: int


def bom_health(
    design: Design,
    *,
    require: Required = "all",
    part_number_fields: list[str] | None = None,
    nets: int | None = None,
    sourcing: Sourcing | None = None,
) -> Audit:
    audit = Audit("check_bom_health", design, nets)
    names = part_number_fields or list(PART_NUMBER_FIELDS)
    listed = [p for p in design.subjects if p.in_bom and not p.dnp]
    for part in listed:
        if not part.value:
            audit.add(
                "warning",
                "missing_value",
                f"{part.reference} has no value.",
                "Give the part a value.",
                part=part,
            )
        if part.on_board and not part.footprint:
            audit.add(
                "error",
                "missing_footprint",
                f"{part.reference} goes on the board but has no footprint.",
                "Assign a footprint, or exclude the part from the board.",
                part=part,
            )
        wanted = require == "all" or (require == "ics" and classify.is_ic(part.reference))
        if wanted and not any(set_text(part.fields.get(name, "")) for name in names):
            audit.add(
                "warning",
                "missing_part_number",
                f"{part.reference} has no part number.",
                f"Fill in a field such as {names[0]}.",
                part=part,
            )
    codes = [f.code for f in audit.findings]
    audit.extra = {
        "total_parts": len(listed),
        **{
            c: codes.count(c) for c in ("missing_value", "missing_footprint", "missing_part_number")
        },
    }
    audit.skip(
        "lifecycle",
        "The local catalogue has no lifecycle data. qualify_part looks it up from a distributor.",
    )
    audit.skip(
        "preferred_distributor",
        "This needs data from a distributor. qualify_part and get_jlcpcb_part look it up.",
    )
    _stock(audit, listed, sourcing)
    if require != "all":
        who = "no part" if require == "none" else "ICs only"
        audit.skip("part_number_of_other_parts", f"require_part_number asks for {who}.")
    if design.subjects and not listed:
        audit.skip("bom_parts", "Every part is left out of the BOM or not fitted.")
    return audit


def _stock(audit: Audit, listed: list[Part], sourcing: Sourcing | None) -> None:
    """JLCPCB stock and library tier of the parts with an LCSC number."""
    if sourcing is None or sourcing.reason is not None:
        reason = sourcing.reason if sourcing else "No catalogue was asked."
        audit.skip("stock", reason or "")
        return
    numbered: list[tuple[Part, int]] = []
    without: list[str] = []
    for part in listed:
        found = lcsc_of(part)
        number = lcsc_number(found[1]) if found else None
        if found and number is None:
            audit.add(
                "warning",
                "invalid_lcsc_number",
                f"{part.reference} has {found[0]} {found[1]!r}, which is not an LCSC number.",
                "An LCSC number is C followed by digits, such as C1525.",
                part=part,
            )
        if number is None:
            without.append(part.reference)
        else:
            numbered.append((part, number))
    needed = Counter(number for _, number in numbered)
    for part, number in numbered:
        entry = sourcing.parts.get(number)
        if entry is None:
            audit.add(
                "warning",
                "lcsc_part_unknown",
                f"{part.reference}: C{number} is not in the local JLCPCB catalogue.",
                "Check the number, or choose a part with search_jlcpcb_parts.",
                part=part,
            )
        elif entry.stock < needed[number]:
            stock = "out of stock" if entry.stock <= 0 else f"only {entry.stock} in stock"
            audit.add(
                "warning",
                "out_of_stock" if entry.stock <= 0 else "low_stock",
                f"{part.reference}: C{number} ({entry.mpn}) is {stock}; one board needs "
                f"{needed[number]}.",
                "Choose an alternative with search_jlcpcb_parts, or source it elsewhere.",
                part=part,
            )
        if entry is not None and entry.library_tier == "extended":
            audit.add(
                "info",
                "extended_part",
                f"{part.reference}: C{number} ({entry.mpn}) is an extended part, which JLCPCB "
                "charges a loading fee for.",
                "A basic or preferred part avoids the fee.",
                part=part,
            )
    if without:
        audit.skip(
            "stock_of_parts_without_lcsc",
            f"These parts have no LCSC number: {', '.join(without[:20])}"
            + (f" and {len(without) - 20} more." if len(without) > 20 else "."),
        )


async def check_bom_health(args: BomHealthInput, ctx: ToolContext) -> BomHealthOutput:
    design = load_design(args.schematic, args.schematic_scope, ctx)
    audit = bom_health(
        design,
        require=args.require_part_number,
        part_number_fields=args.part_number_fields,
        sourcing=read_sourcing(design, ctx),
    )
    return BomHealthOutput(**audit.fields())
