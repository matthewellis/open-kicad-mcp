# SPDX-License-Identifier: Apache-2.0
"""What the parts tools share: part records, price tiers, and running off the event loop."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, TypeVar

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.providers.catalogue import TIERS, Catalogue, Part, PriceTier
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

Tier = Literal["basic", "preferred", "extended"]
LcscNumber = Annotated[str, Field(description="LCSC part number, such as C25804 or 25804.")]
Price = Annotated[float, Field(ge=0, allow_inf_nan=False, description="USD.")]
TIER_NOTES: dict[str, str] = {
    "basic": "Basic part: no per-part assembly setup fee.",
    "preferred": "Preferred part: an Extended part that JLCPCB recommends.",
    "extended": "Extended part: may carry a per-part setup fee.",
}
In = TypeVar("In", bound=ToolInput)
Out = TypeVar("Out")


def in_thread(
    run: Callable[[In, ToolContext], Out],
) -> Callable[[In, ToolContext], Awaitable[Out]]:
    """Make a handler from a function that blocks."""

    @functools.wraps(run)
    async def handler(args: In, ctx: ToolContext) -> Out:
        return await anyio.to_thread.run_sync(run, args, ctx)

    return handler


class PriceTierRecord(Record):
    min_qty: int
    unit_price: float


class PartRecord(Record):
    lcsc: str
    mpn: str
    manufacturer: str
    package: str
    category: str
    subcategory: str
    library_tier: Tier
    description: str
    datasheet_url: str | None
    stock: int
    unit_price: float | None
    price_tiers: list[PriceTierRecord]
    solder_joints: int | None
    snapshot_observed_at: str | None


def part_record(part: Part, catalogue: Catalogue) -> PartRecord:
    return PartRecord(
        lcsc=part.lcsc,
        mpn=part.mpn,
        manufacturer=part.manufacturer,
        package=part.package,
        category=part.category,
        subcategory=part.subcategory,
        library_tier=part.library_tier,  # pyright: ignore[reportArgumentType]
        description=part.description,
        datasheet_url=part.datasheet_url,
        stock=part.stock,
        unit_price=part.unit_price,
        price_tiers=[tier_record(t) for t in part.prices],
        solder_joints=part.solder_joints,
        snapshot_observed_at=catalogue.observed_at,
    )


def tier_record(tier: PriceTier) -> PriceTierRecord:
    return PriceTierRecord(min_qty=tier.min_qty, unit_price=tier.unit_price)


def extended_price(tier: PriceTier | None, quantity: int) -> float | None:
    return round(tier.unit_price * quantity, 6) if tier else None


def tier_numbers(tiers: list[Tier] | None) -> tuple[int, ...] | None:
    return None if tiers is None else tuple(TIERS.index(t) for t in tiers)


def part_not_found(lcsc: str) -> OkmError:
    return OkmError(
        ErrorKind.NOT_FOUND,
        f"{lcsc} is not in the local parts catalogue.",
        what="lcsc_part",
        name=lcsc,
    )


def invalid(message: str, field: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)
