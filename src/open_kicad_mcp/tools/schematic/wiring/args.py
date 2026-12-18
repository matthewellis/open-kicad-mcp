# SPDX-License-Identifier: Apache-2.0
"""Argument forms, targets and batches that the wiring tools share."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Annotated, Any, NoReturn, TypeVar

from pydantic import ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.connectivity import Pin, SheetGraph, distance
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.kicad.schematic.wiring import find_pin
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import FailedItem, failed_item, refuse_batch

T = TypeVar("T")
I = TypeVar("I")  # noqa: E741

#: KiCad's coordinates are 32-bit; this keeps clear of their end.
Mm = Annotated[float, Field(ge=-100_000, le=100_000, allow_inf_nan=False)]
MatchTolerance = Annotated[
    float, Field(ge=0, le=0.635, description="mm, for finding items by position.")
]
AllowNetMerge = Annotated[bool, Field(description="Allow joining nets that have different names.")]
#: Positions that name an item may be this far off (C.8).
NEAR = 100
#: For results with a field ``from``, which Python cannot name so.
ALIASED = ConfigDict(extra="forbid", serialize_by_alias=True)


class PointInput(ToolInput):
    x: Mm
    y: Mm

    def units(self) -> Point:
        return to_units(self.x), to_units(self.y)


class PinInput(ToolInput):
    reference: str
    pin: str


class TargetInput(ToolInput):
    """A point, or a pin by its part and number or name."""

    x: Mm | None = None
    y: Mm | None = None
    reference: str | None = None
    pin: Annotated[str | None, Field(description="Pin number, or a unique pin name.")] = None


class PinRef(Record):
    reference: str
    pin: str

    @classmethod
    def of(cls, pin: Pin) -> PinRef:
        return cls(reference=pin.symbol.stored_reference, pin=pin.pin.number)


def bad_argument(message: str, field: str, reason: str, **fields: Any) -> NoReturn:
    raise OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


def one_form(args: ToolInput, *forms: Sequence[str], at: str = "") -> tuple[str, ...]:
    """The one form of which every field is given. Forms must not overlap."""
    given = [tuple(form) for form in forms if any(getattr(args, f) is not None for f in form)]
    choices = " or ".join(", ".join(form) for form in forms)
    if len(given) != 1:
        bad_argument(f"Give exactly one of: {choices}.", at + forms[0][0], "one_form_required")
    for name in given[0]:
        if getattr(args, name) is None:
            bad_argument(
                f"{', '.join(given[0])} belong together, and {name} is missing.",
                at + name,
                "missing",
            )
    return given[0]


def pin_near(graph: SheetGraph, point: Point, reach: int = NEAR) -> Pin | None:
    """The closest pin within ``reach``."""
    pins = [(distance(p.at, point), p) for p in graph.pins]
    found = min((d for d, _ in pins), default=math.inf)
    return next(p for d, p in pins if d == found) if found <= reach else None


def locate(graph: SheetGraph, target: TargetInput, *, at: str = "") -> tuple[Point, Pin | None]:
    """Where a target is, and the pin there. A point that all but touches a pin means the pin."""
    if one_form(target, ("x", "y"), ("reference", "pin"), at=at)[0] == "reference":
        pin = find_pin(graph, target.reference or "", target.pin or "")
        return pin.at, pin
    point = to_units(target.x or 0), to_units(target.y or 0)
    pin = pin_near(graph, point)
    return (pin.at, pin) if pin else (point, None)


def run_items(
    items: Sequence[I],
    work: Callable[[int, I], T],
    *,
    atomic: bool = True,
    batch: bool = True,
    indices: Sequence[int] | None = None,
) -> tuple[list[T], list[FailedItem]]:
    """Run ``work`` on every item and collect what fails.

    An atomic batch fails as a whole, and any batch fails when no item succeeds. Reasons of a
    refused plan are collected from all items. A single item, not given as a list, raises its
    own error. ``indices`` are the numbers to report, if not the positions in ``items``.
    """
    done: list[T] = []
    failed: list[FailedItem] = []
    errors: list[OkmError] = []
    reasons: list[dict[str, Any]] = []
    for i, item in enumerate(items):
        try:
            done.append(work(i, item))
        except OkmError as exc:
            if not batch:
                raise
            errors.append(exc)
            shown = indices[i] if indices else i
            failed.append(failed_item(shown, exc))
            reasons += ({"index": shown, **r} for r in exc.fields.get("reasons", ()))
    if errors and (atomic or not done):
        if reasons:
            errors[0].fields["reasons"] = reasons
        raise refuse_batch(len(items), failed, errors[0])
    return done, failed


def describe_mm(point: Point) -> str:
    return f"({mm(point[0])}, {mm(point[1])})"
