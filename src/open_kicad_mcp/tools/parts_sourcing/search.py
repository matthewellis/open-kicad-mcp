# SPDX-License-Identifier: Apache-2.0
"""search_jlcpcb_parts, get_jlcpcb_part and suggest_jlcpcb_alternatives."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.providers.catalogue import (
    TOTAL_CAP,
    Catalogue,
    Filters,
    Part,
    normalise_lcsc,
    open_catalogue,
)
from open_kicad_mcp.providers.packages import (
    Package,
    footprint_hints,
    footprint_unit,
    parse_package,
)
from open_kicad_mcp.providers.values import Quantity, parse_value
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import (
    TIER_NOTES,
    LcscNumber,
    PartRecord,
    Price,
    PriceTierRecord,
    Tier,
    extended_price,
    in_thread,
    invalid,
    part_not_found,
    part_record,
    tier_numbers,
    tier_record,
)

MAX_EXCLUDED = 20


class SearchInput(ToolInput):
    query: Annotated[
        str | None,
        Field(
            description="Words that must all occur in the LCSC number, part number, manufacturer, "
            "package, description or category. Every character is literal."
        ),
    ] = None
    category: Annotated[str | None, Field(description="Part of a category name.")] = None
    package: Annotated[str | None, Field(description="Part of a package name, e.g. 0603.")] = None
    manufacturer: Annotated[str | None, Field(description="Part of the name.")] = None
    library_tier: Annotated[list[Tier] | None, Field(min_length=1)] = None
    in_stock: Annotated[bool, Field(description="Only parts with stock.")] = True
    min_stock: Annotated[int | None, Field(ge=0, description="Overrides in_stock.")] = None
    max_unit_price: Annotated[Price | None, Field(description="USD, at the lowest quantity.")] = (
        None
    )
    limit: Annotated[int, Field(ge=1, le=200)] = 20


class SearchOutput(ToolOutput):
    query: str | None
    tokens: list[str]
    count: int
    total_matches: Annotated[int, Field(description=f"Counted up to {TOTAL_CAP}.")]
    total_capped: bool
    results: list[PartRecord]
    snapshot_observed_at: str | None


@in_thread
def search_jlcpcb_parts(args: SearchInput, ctx: ToolContext) -> SearchOutput:
    tokens = (args.query or "").split()
    filters = Filters(
        tokens=tuple(tokens),
        query=(args.query or "").strip(),
        category=args.category,
        package=args.package,
        manufacturer=args.manufacturer,
        tiers=tier_numbers(args.library_tier),
        min_stock=args.min_stock if args.min_stock is not None else int(args.in_stock),
        max_unit_price=args.max_unit_price,
    )
    with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
        parts, total = catalogue.search(filters, args.limit)
        return SearchOutput(
            query=args.query,
            tokens=tokens,
            count=len(parts),
            total_matches=min(total, TOTAL_CAP),
            total_capped=total > TOTAL_CAP,
            results=[part_record(p, catalogue) for p in parts],
            snapshot_observed_at=catalogue.observed_at,
        )


class GetPartInput(ToolInput):
    lcsc: LcscNumber
    quantity: Annotated[int | None, Field(ge=1, description="Parts needed.")] = None


class GetPartOutput(ToolOutput):
    part: PartRecord
    applicable_tier: PriceTierRecord | None
    extended_price: Annotated[float | None, Field(description="USD for the whole quantity.")]
    stock_covers_quantity: bool | None
    package_key: str | None
    footprint_hints: list[str]
    tier_note: str


@in_thread
def get_jlcpcb_part(args: GetPartInput, ctx: ToolContext) -> GetPartOutput:
    number, quantity = normalise_lcsc(args.lcsc), args.quantity
    with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
        part = catalogue.get(number)
        if part is None:
            raise part_not_found(f"C{number}")
        tier = part.price_at(quantity) if quantity else None
        if quantity and part.prices and tier is None:
            ctx.warn(
                "below_minimum_order",
                f"{quantity} is below the smallest order, {part.prices[0].min_qty}.",
            )
        return GetPartOutput(
            part=part_record(part, catalogue),
            applicable_tier=tier_record(tier) if tier else None,
            extended_price=extended_price(tier, quantity) if quantity else None,
            stock_covers_quantity=part.stock >= quantity if quantity else None,
            package_key=part.package_key.key if part.package_key else None,
            footprint_hints=footprint_hints(
                part.package_key, f"{part.category} {part.subcategory}"
            ),
            tier_note=TIER_NOTES[part.library_tier],
        )


class AlternativesInput(ToolInput):
    lcsc: Annotated[
        str | None, Field(description="LCSC number of the part to replace. Or give value.")
    ] = None
    value: Annotated[str | None, Field(description="100nF, 10k or 4.7uH. Needs footprint.")] = None
    footprint: Annotated[
        str | None, Field(description="KiCad footprint, e.g. Capacitor_SMD:C_0402_1005Metric.")
    ] = None
    min_stock: Annotated[int, Field(ge=0)] = 1
    max_unit_price: Annotated[Price | None, Field(description="USD, at the lowest quantity.")] = (
        None
    )
    limit: Annotated[int, Field(ge=1, le=50)] = 5


class ParsedValue(Record):
    magnitude: float
    unit: str


class Alternative(Record):
    part: PartRecord
    rank: int
    saving_percent: Annotated[
        float | None, Field(description="Against the reference part. Negative: more expensive.")
    ]
    more_expensive: bool | None


class Excluded(Record):
    lcsc: str
    reason: Literal["low_stock", "over_price"]


class AlternativesOutput(ToolOutput):
    reference: PartRecord | None
    value_parsed: ParsedValue | None
    package_key: str
    matched_packages: list[str]
    alternatives: list[Alternative]
    excluded: Annotated[list[Excluded], Field(description=f"At most {MAX_EXCLUDED}.")]
    ranking: str = "tier, unit_price asc, stock desc"


def _wanted(
    args: AlternativesInput, catalogue: Catalogue
) -> tuple[Part | None, Package, Quantity | None]:
    """The reference part, the package and the value to look for."""
    if args.lcsc is not None:
        number = normalise_lcsc(args.lcsc)
        reference = catalogue.get(number)
        if reference is None:
            raise part_not_found(f"C{number}")
        if reference.package_key is None:
            raise invalid(
                f"The package {reference.package!r} of {reference.lcsc} is not recognised.",
                "lcsc",
                "unknown_package",
            )
        return reference, reference.package_key, reference.ratings.value
    assert args.value is not None
    assert args.footprint is not None
    package = parse_package(args.footprint)
    if package is None:
        raise invalid(
            f"No known package in the footprint name {args.footprint!r}.",
            "footprint",
            "unknown_package",
        )
    value = parse_value(args.value, footprint_unit(args.footprint))
    if value is None:
        raise invalid(
            f"{args.value!r} is not a capacitance, inductance or resistance.",
            "value",
            "unparseable_value",
        )
    return None, package, value


@in_thread
def suggest_jlcpcb_alternatives(args: AlternativesInput, ctx: ToolContext) -> AlternativesOutput:
    by_value = args.value is not None and args.footprint is not None
    if (args.lcsc is None) != by_value or (
        args.lcsc is not None and (args.value is not None or args.footprint is not None)
    ):
        raise invalid("Give either lcsc, or both value and footprint.", "lcsc", "one_of")
    with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
        reference, package, value = _wanted(args, catalogue)
        group = None
        if reference is not None:
            column = "subcategory" if reference.subcategory else "category"
            group = (column, getattr(reference, column))
        packages = catalogue.packages_like(package)
        found: list[Part] = []
        excluded: list[Excluded] = []
        own = reference.number if reference else 0
        for part in catalogue.alternatives(list(packages), value, group, own):
            price = part.unit_price
            if part.stock < args.min_stock:
                reason = "low_stock"
            elif args.max_unit_price is not None and (price is None or price > args.max_unit_price):
                reason = "over_price"
            else:
                if len(found) < args.limit:
                    found.append(part)
                reason = None
            if reason and len(excluded) < MAX_EXCLUDED:
                excluded.append(Excluded(lcsc=part.lcsc, reason=reason))
            if len(found) == args.limit and len(excluded) == MAX_EXCLUDED:
                break
        base = reference.unit_price if reference else None
        alternatives: list[Alternative] = []
        for rank, part in enumerate(found, 1):
            price = part.unit_price
            saving = None if not base or price is None else round((1 - price / base) * 100, 1)
            alternatives.append(
                Alternative(
                    part=part_record(part, catalogue),
                    rank=rank,
                    saving_percent=saving,
                    more_expensive=None if saving is None else saving < 0,
                )
            )
        return AlternativesOutput(
            reference=part_record(reference, catalogue) if reference else None,
            value_parsed=ParsedValue(magnitude=value.magnitude, unit=value.unit) if value else None,
            package_key=package.key,
            matched_packages=sorted({name for names in packages.values() for name in names}),
            alternatives=alternatives,
            excluded=excluded,
        )
