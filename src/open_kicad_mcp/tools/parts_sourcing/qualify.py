# SPDX-License-Identifier: Apache-2.0
"""qualify_part, and the checks that set_part_selection shares with it (A-PRT-07)."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from open_kicad_mcp.providers.catalogue import Part, normalise_lcsc, open_catalogue
from open_kicad_mcp.providers.packages import Package, parse_package
from open_kicad_mcp.providers.values import PRIMARY, Quantity, Unit, parse_value
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import (
    PartRecord,
    Price,
    PriceTierRecord,
    Tier,
    extended_price,
    in_thread,
    invalid,
    part_record,
    tier_record,
)

Outcome = Literal["pass", "fail", "unknown"]
UNITS: dict[str, Unit] = {
    "voltage": "V",
    "current": "A",
    "power": "W",
    "tolerance": "%",
    "temperature": "°C",
    "capacitance": "F",
    "resistance": "Ω",
    "inductance": "H",
    "frequency": "Hz",
}
Number = Annotated[float, Field(allow_inf_nan=False)]


class Limit(ToolInput):
    parameter: Literal[
        "voltage",
        "current",
        "power",
        "tolerance",
        "temperature",
        "capacitance",
        "resistance",
        "inductance",
        "frequency",
    ]
    min: Number | None = None
    max: Number | None = None

    @model_validator(mode="after")
    def bounded(self) -> Self:
        if self.min is None and self.max is None:
            raise ValueError("a limit needs min or max")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min must not be above max")
        return self


class QualifyInput(ToolInput):
    candidates: Annotated[
        list[str],
        Field(min_length=1, max_length=50, description="LCSC numbers, the preferred one first."),
    ]
    package: Annotated[str, Field(description="Package such as SOT-23-5, or a KiCad footprint.")]
    quantity: Annotated[int, Field(ge=1, description="Parts needed for the build.")]
    value: Annotated[str | None, Field(description="Required value, such as 100nF.")] = None
    limits: Annotated[
        list[Limit] | None,
        Field(description="On ratings in the description: V, A, W, %, °C, F, ohm, H, Hz."),
    ] = None
    max_unit_price: Annotated[Price | None, Field(description="USD, at the quantity.")] = None
    allowed_tiers: Annotated[list[Tier] | None, Field(min_length=1)] = None
    stock_margin: Annotated[
        float, Field(ge=1, allow_inf_nan=False, description="Stock needed per part used.")
    ] = 1.0


class Check(Record):
    check: str
    outcome: Outcome
    expected: str
    actual: str


class Qualified(Record):
    lcsc: str
    part: PartRecord
    applicable_tier: PriceTierRecord | None
    extended_price: float | None


class CandidateResult(Record):
    lcsc: str
    status: Literal["qualified", "rejected", "uncheckable", "not_found"]
    checks: list[Check]
    reasons: list[str]


class QualifyOutput(ToolOutput):
    qualified: Qualified | None
    results: list[CandidateResult]
    snapshot_observed_at: str | None


def check_exists(lcsc: str, part: Part | None) -> Check:
    found = "in the catalogue" if part else "not in the catalogue"
    return Check(check="exists", outcome=_passed(part), expected=lcsc, actual=found)


def check_package(wanted: Package, part: Part) -> Check:
    """Both sides must state the same. A detail that only one states leaves the fit unproven."""
    outcome: Outcome = "unknown"
    if part.package_key:
        match = part.package_key.compare(wanted)
        outcome = {"equal": "pass", "partial": "unknown", "different": "fail"}[match]  # pyright: ignore
    actual = part.package_key.key if part.package_key else f"{part.package} (not recognised)"
    return Check(check="package", outcome=outcome, expected=wanted.key, actual=actual)


def check_value(wanted: Quantity, part: Part) -> Check:
    stated = part.ratings.value
    return Check(
        check="value",
        outcome=_passed(stated.agrees(wanted)) if stated else "unknown",
        expected=f"{wanted.magnitude:g} {wanted.unit}",
        actual=f"{stated.magnitude:g} {stated.unit}" if stated else "not stated",
    )


def check_stock(needed: float, part: Part) -> Check:
    return Check(
        check="stock",
        outcome=_passed(part.stock >= needed),
        expected=f">= {needed:g}",
        actual=str(part.stock),
    )


def _check_limit(limit: Limit, part: Part) -> Check:
    unit = UNITS[limit.parameter]
    ratings = part.ratings
    if unit in PRIMARY and ratings.value and ratings.value.unit == unit:
        figures = (ratings.value.magnitude,)
    else:
        figures = ratings.figures.get(unit, ())
    inside = [
        (limit.min is None or f >= limit.min) and (limit.max is None or f <= limit.max)
        for f in figures
    ]
    # With several figures, the text does not say which one is the rating.
    outcome = _passed(inside[0]) if inside and len(set(inside)) == 1 else "unknown"
    bounds = [
        f"{sign} {bound:g}"
        for sign, bound in ((">=", limit.min), ("<=", limit.max))
        if bound is not None
    ]
    return Check(
        check=f"limit:{limit.parameter}",
        outcome=outcome,
        expected=f"{' and '.join(bounds)} {unit}",
        actual=", ".join(f"{f:g} {unit}" for f in figures) or "not stated",
    )


def _check_price(limit: float, quantity: int, part: Part) -> Check:
    tier = part.price_at(quantity)
    if tier:
        outcome, actual = _passed(tier.unit_price <= limit), f"{tier.unit_price:g} USD"
    elif part.prices:
        outcome, actual = "fail", f"sold from {part.prices[0].min_qty}"
    else:
        outcome, actual = "unknown", "no price"
    return Check(check="price", outcome=outcome, expected=f"<= {limit:g} USD", actual=actual)


def _passed(ok: object) -> Outcome:
    return "pass" if ok else "fail"


@in_thread
def qualify_part(args: QualifyInput, ctx: ToolContext) -> QualifyOutput:
    numbers = [normalise_lcsc(c, f"candidates[{i}]") for i, c in enumerate(args.candidates)]
    package = parse_package(args.package)
    if package is None:
        raise invalid(f"{args.package!r} names no known package.", "package", "unknown_package")
    value = None
    if args.value is not None:
        value = parse_value(args.value)
        if value is None:
            raise invalid(
                f"{args.value!r} is not a capacitance, inductance or resistance.",
                "value",
                "unparseable_value",
                hint="Use limits for voltage, current, power or frequency.",
            )

    def checks(part: Part) -> list[Check]:
        found = [check_package(package, part)]
        if value:
            found.append(check_value(value, part))
        found += [_check_limit(limit, part) for limit in args.limits or []]
        if args.allowed_tiers is not None:
            found.append(
                Check(
                    check="tier",
                    outcome=_passed(part.library_tier in args.allowed_tiers),
                    expected=" or ".join(args.allowed_tiers),
                    actual=part.library_tier,
                )
            )
        found.append(check_stock(args.quantity * args.stock_margin, part))
        if args.max_unit_price is not None:
            found.append(_check_price(args.max_unit_price, args.quantity, part))
        return found

    results: list[CandidateResult] = []
    chosen: Qualified | None = None
    with open_catalogue(ctx.settings.jlcpcb_catalogue) as catalogue:
        for number in numbers:
            lcsc, part = f"C{number}", catalogue.get(number)
            done = [check_exists(lcsc, part), *(checks(part) if part else [])]
            outcomes = {c.outcome for c in done}
            status = (
                "not_found"
                if part is None
                else "rejected"
                if "fail" in outcomes
                else "uncheckable"
                if "unknown" in outcomes
                else "qualified"
            )
            results.append(
                CandidateResult(
                    lcsc=lcsc, status=status, checks=done, reasons=failure_reasons(done)
                )
            )
            if part and status == "qualified" and chosen is None:
                tier = part.price_at(args.quantity)
                chosen = Qualified(
                    lcsc=lcsc,
                    part=part_record(part, catalogue),
                    applicable_tier=tier_record(tier) if tier else None,
                    extended_price=extended_price(tier, args.quantity),
                )
        return QualifyOutput(
            qualified=chosen, results=results, snapshot_observed_at=catalogue.observed_at
        )


def failure_reasons(checks: list[Check]) -> list[str]:
    return [
        f"{c.check}: needs {c.expected}, found {c.actual}" for c in checks if c.outcome != "pass"
    ]
