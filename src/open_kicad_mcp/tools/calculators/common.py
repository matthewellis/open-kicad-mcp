# SPDX-License-Identifier: Apache-2.0
"""Shared parts of the calculators: the output base, input checks, warnings and bisection."""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Iterable
from functools import wraps
from typing import Annotated, Any, Literal, TypeVar

from pydantic import Field, ValidationError

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput, ToolOutput

Finite = Annotated[float, Field(allow_inf_nan=False)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]
AtLeastOne = Annotated[float, Field(ge=1, allow_inf_nan=False)]

COPPER_RESISTIVITY = 1.7241e-8  # ohm m at 20 degC, IEC 60028
COPPER_TEMPERATURE_COEFFICIENT = 0.00393  # 1/K, IEC 60028
UM_PER_OZ = 34.8
MM_PER_MIL = 0.0254
MM2_PER_CMIL = math.pi / 4 * MM_PER_MIL**2

Resistivity = Annotated[float, Field(gt=0, allow_inf_nan=False, description="Ohm m at 20 degC.")]
TemperatureCoefficient = Annotated[float, Field(allow_inf_nan=False, description="Per K.")]


class CalcOutput(ToolOutput):
    """The fields every calculator returns (calculators.md K2). Absent quantities are null."""

    inputs: Annotated[dict[str, Any], Field(description="The inputs used, with defaults.")]
    assumptions: dict[str, Any]
    method: str
    display: Annotated[
        dict[str, float], Field(description="Main quantities, to 4 significant figures.")
    ] = {}


In = TypeVar("In", bound=ToolInput)
Out = TypeVar("Out", bound=CalcOutput)
Handler = Callable[[In, ToolContext], Awaitable[Out]]


def calculator(handler: Handler[In, Out]) -> Handler[In, Out]:
    """Add ``display``, and refuse inputs so extreme that the arithmetic breaks down."""

    @wraps(handler)
    async def run(args: In, ctx: ToolContext) -> Out:
        try:
            output = await handler(args, ctx)
        except (ArithmeticError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                raise
            raise _out_of_range() from exc
        own = {name: getattr(output, name) for name in type(output).model_fields}
        for name, value in own.items():
            if name not in CalcOutput.model_fields and isinstance(value, float):
                if not math.isfinite(value):
                    raise _out_of_range()
                output.display[name] = float(f"{value:.4g}")
        return output

    return run


def _out_of_range() -> OkmError:
    return invalid("The inputs are too extreme to compute a result.", reason="out_of_range")


def invalid(
    message: str, *, field: str | None = None, reason: str | None = None, **fields: Any
) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, reason=reason, field=field, **fields)


def use(args: ToolInput, ctx: ToolContext, *, needed: Iterable[str], optional: Iterable[str]):
    """The inputs this calculation uses. Missing ones fail; given but unused ones are warned of."""
    needed = list(needed)
    for name in needed:
        if getattr(args, name) is None:
            raise invalid(f"{name} is needed for this calculation.", field=name, reason="missing")
    names = {*needed, *optional}
    for name in sorted(args.model_fields_set - names):
        if getattr(args, name) is not None:
            ctx.warn("input_ignored", f"{name} is not used by this calculation.")
    values = args.model_dump(exclude_none=True)
    return {name: value for name, value in values.items() if name in names}


def check_range(
    ctx: ToolContext, name: str, value: float, low: float, high: float, unit: str = ""
) -> None:
    if not low <= value <= high:
        text = f"{name} = {value:.6g} is outside the validity range {low:g} to {high:g} {unit}"
        ctx.warn("outside_validity_range", text.rstrip() + ".")


def copper_resistance(
    length_mm: float, area_mm2: float, temperature: float, rho: float, alpha: float
) -> float:
    """Resistance of a uniform conductor at a temperature in degC."""
    resistance = rho * length_mm * 1e-3 / (area_mm2 * 1e-6) * (1 + alpha * (temperature - 20))
    if resistance <= 0:
        raise invalid("The resistivity is not positive at this temperature.", field="ambient")
    return resistance


def solve(
    function: Callable[[float], float], target: float, low: float, high: float, *, field: str
) -> float:
    """Bisect a monotonic function on a positive interval (calculators.md K4)."""
    at_low, at_high = function(low), function(high)
    reachable = sorted((at_low, at_high))
    if not reachable[0] <= target <= reachable[1]:
        raise invalid(
            f"The target {target:g} cannot be reached; possible values are "
            f"{reachable[0]:.4g} to {reachable[1]:.4g}.",
            field=field,
            reason="target_unreachable",
            reachable={"min": reachable[0], "max": reachable[1]},
        )
    rising = at_high > at_low
    for _ in range(200):
        middle = math.sqrt(low * high)
        if (function(middle) < target) == rising:
            low = middle
        else:
            high = middle
        if high - low <= 1e-9 * low:
            break
    return math.sqrt(low * high)


Layer = Literal["external", "internal"]
