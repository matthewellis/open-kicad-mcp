# SPDX-License-Identifier: Apache-2.0
"""Standard resistor values, colour code, regulator dividers and attenuators (A-CALC-04 to 06)."""

from __future__ import annotations

import math
from decimal import Decimal
from itertools import product
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from . import eseries
from .common import CalcOutput, NonNegative, Positive, calculator, invalid, use

Series = Literal["E1", "E3", "E6", "E12", "E24", "E48", "E96", "E192"]
Decade = Annotated[int, Field(ge=-6, le=12)]


class Decades(ToolInput):
    min: Decade = 0
    max: Decade = 6

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.min > self.max:
            raise ValueError("min must not be above max")
        return self


class ResistorInput(ToolInput):
    action: Literal["nearest", "eseries_combo", "divider", "color_code_encode", "color_code_decode"]
    target: Annotated[
        Positive | None, Field(description="Ohm. For nearest, eseries_combo, color_code_encode.")
    ] = None
    series: Series = "E24"
    decades: Annotated[
        Decades, Field(description="Values from 10^min to just under 10^(max+1) ohm.")
    ] = Decades()
    max_parts: Annotated[int, Field(ge=1, le=4, description="For eseries_combo.")] = 2
    topologies: Annotated[
        list[Literal["series", "parallel", "mixed"]],
        Field(min_length=1, description="mixed is series-parallel, for 3 and 4 parts."),
    ] = ["series", "parallel", "mixed"]
    exclude: Annotated[list[float], Field(description="Values not to use, ohm.")] = []
    vin: Annotated[Positive | None, Field(description="V, for divider.")] = None
    vout: Annotated[Positive | None, Field(description="V, for divider.")] = None
    ratio: Annotated[
        float | None, Field(gt=0, lt=1, description="vout / vin, instead of vout.")
    ] = None
    total_min: Annotated[Positive, Field(description="Least R1 + R2, ohm.")] = 1e3
    total_max: Annotated[Positive, Field(description="Greatest R1 + R2, ohm.")] = 1e6
    limit: Annotated[int, Field(ge=1, le=50, description="Solutions to return.")] = 5
    tolerance_percent: Annotated[float, Field(description="For color_code_encode.")] = 5
    bands: Annotated[Literal[4, 5, 6], Field(description="For color_code_encode.")] = 4
    temperature_coefficient_ppm: Annotated[
        int, Field(description="For color_code_encode with 6 bands.")
    ] = 100
    colors: Annotated[
        list[str] | None,
        Field(
            min_length=3,
            max_length=6,
            description="Left to right, for example brown, black, orange, gold.",
        ),
    ] = None


class Combination(Record):
    parts: list[float]
    topology: Literal["single", "series", "parallel", "mixed"]
    expression: str
    value: float
    error_percent: float


class Divider(Record):
    r1: Annotated[float, Field(description="Top resistor.")]
    r2: Annotated[float, Field(description="Bottom resistor.")]
    vout: float | None
    ratio: float
    error_percent: float
    total: float


class ResistorOutput(CalcOutput):
    value: Annotated[float | None, Field(description="Ohm")] = None
    lower: Annotated[float | None, Field(description="Series value at or below target.")] = None
    upper: Annotated[float | None, Field(description="Series value at or above target.")] = None
    error_percent: float | None = None
    solutions: list[Combination] | list[Divider] | None = None
    bands: list[str] | None = None
    tolerance_percent: float | None = None
    temperature_coefficient_ppm: int | None = None
    in_series: list[str] | None = None


ACTIONS: dict[str, tuple[list[str], list[str]]] = {
    "nearest": (["target"], ["series", "decades", "exclude"]),
    "eseries_combo": (
        ["target"],
        ["series", "decades", "exclude", "max_parts", "topologies", "limit"],
    ),
    "divider": (
        [],
        ["vin", "vout", "ratio", "series", "decades", "exclude", "total_min", "total_max", "limit"],
    ),
    "color_code_encode": (["target"], ["tolerance_percent", "bands"]),
    "color_code_decode": (["colors"], []),
}


@calculator
async def calc_resistor(args: ResistorInput, ctx: ToolContext) -> ResistorOutput:
    needed, optional = ACTIONS[args.action]
    if args.action == "color_code_encode" and args.bands == 6:
        optional = [*optional, "temperature_coefficient_ppm"]
    inputs = use(args, ctx, needed=[*needed, "action"], optional=optional)
    if args.action == "color_code_encode":
        fields: dict[str, Any] = _encode(args)
    elif args.action == "color_code_decode":
        fields = _decode(args.colors or [])
        if args.colors and args.colors[-1] == "grey" and len(args.colors) < 6:
            ctx.warn("tolerance_ambiguous", "Grey was also used for 0.05 % before IEC 60062:2016.")
    else:
        values = eseries.values(args.series, args.decades.min, args.decades.max, args.exclude)
        if not values:
            raise invalid("Every candidate is excluded.", field="exclude", reason="no_candidates")
        if args.action == "divider":
            fields = _divider(args, values)
        elif args.action == "nearest":
            assert args.target is not None
            fields = eseries.nearest(args.target, values)
        else:
            assert args.target is not None
            found, narrowed = eseries.combinations(
                args.target, values, args.max_parts, set(args.topologies), args.limit
            )
            if narrowed:
                ctx.warn(
                    "search_narrowed", "Searched only the 3 decades around the target, for speed."
                )
            fields = {"solutions": [Combination(**item) for item in found]}
    standard = "IEC 60062:2016" if args.action.startswith("color") else "IEC 60063:2015"
    return ResistorOutput(
        **fields,
        inputs=inputs,
        assumptions={"standard": standard},
        method=f"A-CALC-04: {standard}",
    )


def _divider(args: ResistorInput, values: list[float]) -> dict[str, Any]:
    ratio = args.ratio
    if ratio is None:
        if args.vin is None or args.vout is None:
            raise invalid("Give vin and vout, or ratio.", field="vin", reason="missing")
        ratio = args.vout / args.vin
        if ratio >= 1:
            raise invalid("vout must be below vin.", field="vout")
    elif args.vout is not None:
        raise invalid("Give vout or ratio, not both.", field="ratio", reason="conflicting_inputs")
    if args.total_min > args.total_max:
        raise invalid("total_min is above total_max.", field="total_min")
    pairs = eseries.dividers(ratio, values, args.total_min, args.total_max, args.limit)
    if not pairs:
        raise invalid("No pair has a total in this range.", field="total_min", reason="no_pairs")
    return {
        "solutions": [
            Divider(
                r1=r1,
                r2=r2,
                vout=None if args.vin is None else args.vin * r2 / (r1 + r2),
                ratio=r2 / (r1 + r2),
                error_percent=(r2 / (r1 + r2) / ratio - 1) * 100,
                total=r1 + r2,
            )
            for r1, r2 in pairs
        ]
    }


# Colour code: IEC 60062:2016. The colours are in digit order.

DIGITS = ["black", "brown", "red", "orange", "yellow", "green", "blue", "violet", "grey", "white"]
MULTIPLIERS = {color: power for power, color in enumerate(DIGITS)} | {
    "gold": -1,
    "silver": -2,
    "pink": -3,
}
TOLERANCES = {
    "brown": 1,
    "red": 2,
    "orange": 0.05,
    "yellow": 0.02,
    "green": 0.5,
    "blue": 0.25,
    "violet": 0.1,
    "grey": 0.01,
    "gold": 5,
    "silver": 10,
    "none": 20,
}
COEFFICIENTS = {
    "black": 250,
    "brown": 100,
    "red": 50,
    "orange": 15,
    "yellow": 25,
    "green": 20,
    "blue": 10,
    "violet": 5,
    "grey": 1,
}


def _color_of(table: dict[str, Any], value: float, field: str) -> str:
    for color, listed in table.items():
        if listed == value:
            return color
    raise invalid(
        f"No colour stands for {field} {value:g}.",
        field=field,
        reason="not_representable",
        candidates=sorted(table.values()),
    )


def _encode(args: ResistorInput) -> dict[str, Any]:
    sign, digits, exponent = Decimal(repr(args.target)).normalize().as_tuple()
    assert sign == 0
    assert isinstance(exponent, int)
    count = 2 if args.bands == 4 else 3
    power = exponent - (count - len(digits))
    if len(digits) > count or not -3 <= power <= 9:
        raise invalid(
            f"{args.target:g} ohm cannot be shown with {args.bands} bands.",
            field="target",
            reason="not_representable",
        )
    padded = [*digits, *[0] * (count - len(digits))]
    colors = [DIGITS[d] for d in padded]
    colors.append(next(c for c, p in MULTIPLIERS.items() if p == power))
    colors.append(_color_of(TOLERANCES, args.tolerance_percent, "tolerance_percent"))
    coefficient = args.temperature_coefficient_ppm if args.bands == 6 else None
    if coefficient is not None:
        colors.append(_color_of(COEFFICIENTS, coefficient, "temperature_coefficient_ppm"))
    return {
        "bands": colors,
        "value": args.target,
        "tolerance_percent": args.tolerance_percent,
        "temperature_coefficient_ppm": coefficient,
    }


def _decode(colors: list[str]) -> dict[str, Any]:
    def read(index: int, table: dict[str, Any], what: str) -> Any:
        if colors[index] not in table:
            raise invalid(
                f"{colors[index]!r} is not a colour for the {what} band.",
                field=f"colors.{index}",
                reason="unknown_color",
                candidates=list(table),
            )
        return table[colors[index]]

    count = 2 if len(colors) <= 4 else 3
    digit = {color: value for value, color in enumerate(DIGITS)}
    mantissa = 0
    for index in range(count):
        mantissa = 10 * mantissa + read(index, digit, "digit")
    power = read(count, MULTIPLIERS, "multiplier")
    tolerance = read(count + 1, TOLERANCES, "tolerance") if len(colors) > 3 else 20
    coefficient = read(5, COEFFICIENTS, "temperature coefficient") if len(colors) == 6 else None
    value = float(Decimal(mantissa).scaleb(power))
    return {
        "bands": colors,
        "value": value,
        "tolerance_percent": tolerance,
        "temperature_coefficient_ppm": coefficient,
        "in_series": eseries.containing(value),
    }


class RegulatorInput(ToolInput):
    type: Annotated[
        Literal["standard", "three_terminal"],
        Field(description="three_terminal adds the current out of the adjust pin, iadj."),
    ] = "standard"
    solve: Literal["vout", "r1", "r2"]
    vref: Annotated[Positive, Field(description="V")]
    iadj: Annotated[NonNegative, Field(description="A, for three_terminal.")] = 0
    vout: Annotated[Positive | None, Field(description="V, to solve for r1 or r2.")] = None
    r1: Annotated[
        Positive | None,
        Field(
            description="Ohm. The resistor that carries vref: OUT to ADJ on a three-terminal "
            "regulator, FB to ground on one with a feedback pin."
        ),
    ] = None
    r2: Annotated[Positive | None, Field(description="Ohm. The other resistor.")] = None
    series: Annotated[
        Series | Literal["none"], Field(description="Round the solved resistor to this series.")
    ] = "none"
    vref_tolerance_percent: Annotated[float, Field(ge=0, lt=100)] = 0
    resistor_tolerance_percent: Annotated[float, Field(ge=0, lt=100)] = 0
    iadj_max: Annotated[
        NonNegative | None, Field(description="A, for the worst case. Default iadj.")
    ] = None


class RegulatorOutput(CalcOutput):
    vout: float
    r1: float
    r2: float
    snapped: bool
    vout_min: float
    vout_max: float
    error_percent: Annotated[float | None, Field(description="vout against the request.")] = None


@calculator
async def calc_regulator(args: RegulatorInput, ctx: ToolContext) -> RegulatorOutput:
    given = {"vout": ["r1", "r2"], "r1": ["vout", "r2"], "r2": ["vout", "r1"]}[args.solve]
    optional = ["type", "solve", "vref", "vref_tolerance_percent", "resistor_tolerance_percent"]
    if args.type == "three_terminal":
        optional += ["iadj", "iadj_max"]
    if args.solve != "vout":
        optional.append("series")
    inputs = use(args, ctx, needed=given, optional=optional)
    iadj, iadj_max = args.iadj, args.iadj if args.iadj_max is None else args.iadj_max
    if args.type == "standard":
        iadj = iadj_max = 0

    r1, r2, snapped = args.r1 or 0.0, args.r2 or 0.0, False
    if args.solve != "vout":
        assert args.vout is not None
        if args.vout <= args.vref:
            raise invalid("vout must be above vref.", field="vout", reason="target_unreachable")
        if args.solve == "r2":
            resistor = r2 = (args.vout - args.vref) / (args.vref / r1 + iadj)
        else:
            drop = args.vout - args.vref - iadj * r2
            if drop <= 0:
                raise invalid(
                    "iadj through r2 alone exceeds vout - vref; use a smaller r2.",
                    field="r2",
                    reason="target_unreachable",
                )
            resistor = r1 = args.vref * r2 / drop
        if args.series != "none":
            decade = math.floor(math.log10(resistor))
            values = eseries.values(args.series, decade - 1, decade + 1)
            snapped, resistor = True, eseries.nearest(resistor, values)["value"]
            r1, r2 = (r1, resistor) if args.solve == "r2" else (resistor, r2)

    def output(vref: float, top: float, bottom: float, current: float) -> float:
        return vref * (1 + bottom / top) + current * bottom

    vout = output(args.vref, r1, r2, iadj)
    ref, res = args.vref_tolerance_percent / 100, args.resistor_tolerance_percent / 100
    corners = [
        output(args.vref * (1 + a * ref), r1 * (1 + b * res), r2 * (1 + c * res), current)
        for a, b, c, current in product((-1, 1), (-1, 1), (-1, 1), (0, iadj, iadj_max))
    ]
    return RegulatorOutput(
        vout=vout,
        r1=r1,
        r2=r2,
        snapped=snapped,
        vout_min=min(corners),
        vout_max=max(corners),
        error_percent=(vout / args.vout - 1) * 100 if args.vout and snapped else None,
        inputs=inputs,
        assumptions={
            "equation": "vout = vref (1 + r2/r1)"
            + (" + iadj r2" if args.type == "three_terminal" else ""),
            "worst_case_iadj_a": [0, max(iadj, iadj_max)],
        },
        method="A-CALC-05: P. Horowitz and W. Hill, The Art of Electronics, 2015, chapter 9",
    )


class AttenuatorInput(ToolInput):
    topology: Literal["pi", "tee", "bridged_tee", "resistive_splitter"]
    attenuation_db: Annotated[
        Positive | None, Field(description="Needed for all but the splitter.")
    ] = None
    z_in: Annotated[Positive, Field(description="Ohm")] = 50
    z_out: Annotated[Positive | None, Field(description="Ohm. Default z_in.")] = None
    input_power_w: Annotated[
        Positive | None, Field(description="Adds the power in each resistor.")
    ] = None


class AttenuatorResistor(Record):
    name: str
    role: Literal["shunt_in", "series", "shunt_out", "shunt", "bridge", "arm"]
    value: Annotated[float | None, Field(description="Ohm. Null: leave the place open.")]
    dissipation_w: float | None = None


class AttenuatorOutput(CalcOutput):
    resistors: list[AttenuatorResistor]
    min_attenuation_db: Annotated[
        float | None, Field(description="The least loss that matches unequal impedances.")
    ] = None
    actual_attenuation_db: float


#: Nodes are 0 ground, 1 input, 2 output, and 3 the inner node or the second output.
Part = tuple[str, str, float, int, int]


def _pi_or_tee(args: AttenuatorInput, z_out: float, db: float) -> list[Part]:
    power = 10 ** (db / 10)
    spread = (power + 1) / (power - 1)
    if args.topology == "pi":
        r3 = (power - 1) / 2 * math.sqrt(args.z_in * z_out / power)

        def shunt(z: float) -> float:
            conductance = spread / z - 1 / r3
            return 1 / conductance if conductance > 1e-9 / z else math.inf

        return [
            ("R1", "shunt_in", shunt(args.z_in), 1, 0),
            ("R2", "shunt_out", shunt(z_out), 2, 0),
            ("R3", "series", r3, 1, 2),
        ]
    r3 = 2 * math.sqrt(power * args.z_in * z_out) / (power - 1)
    return [
        ("R1", "series", max(args.z_in * spread - r3, 0.0), 1, 3),
        ("R2", "series", max(z_out * spread - r3, 0.0), 3, 2),
        ("R3", "shunt", r3, 3, 0),
    ]


@calculator
async def calc_attenuator(args: AttenuatorInput, ctx: ToolContext) -> AttenuatorOutput:
    splitter = args.topology == "resistive_splitter"
    inputs = use(
        args,
        ctx,
        needed=["topology", *([] if splitter else ["attenuation_db"])],
        optional=["z_in", "z_out", "input_power_w"],
    )
    z, db = args.z_in, args.attenuation_db or 0.0
    z_out = inputs["z_out"] = args.z_out or z
    ratio = max(z, z_out) / min(z, z_out)
    least = None
    if ratio != 1:
        least = 20 * math.log10(math.sqrt(ratio) + math.sqrt(ratio - 1))
    if splitter or args.topology == "bridged_tee":
        if least is not None:
            raise invalid(f"A {args.topology} needs z_out = z_in.", field="z_out")
        if splitter:
            ends = ((1, 3), (3, 2), (3, 4))
            parts: list[Part] = [(f"R{i}", "arm", z / 3, *e) for i, e in enumerate(ends, 1)]
        else:
            k = 10 ** (db / 20)
            parts = [
                ("R1", "arm", z, 1, 3),
                ("R2", "arm", z, 3, 2),
                ("R3", "bridge", z * (k - 1), 1, 2),
                ("R4", "shunt", z / (k - 1), 3, 0),
            ]
    else:
        if least is not None and db < least - 1e-9:
            raise invalid(
                f"These impedances need at least {least:.4g} dB.",
                field="attenuation_db",
                reason="target_unreachable",
                reachable={"min": least, "max": None},
            )
        parts = _pi_or_tee(args, z_out, db)
    if any(math.isinf(part[2]) for part in parts):
        ctx.warn("resistor_open", "At the minimum loss one shunt resistor is left out.")

    loads = {2: z_out, 4: z} if splitter else {2: z_out}
    power = args.input_power_w
    volts = _solve_network(parts, loads, z, power or 1.0)

    def dissipation(value: float, a: int, b: int) -> float | None:
        if power is None:
            return None
        return (volts[a] - volts[b]) ** 2 / value if value else 0.0

    return AttenuatorOutput(
        resistors=[
            AttenuatorResistor.model_validate(
                {
                    "name": name,
                    "role": role,
                    "value": None if math.isinf(value) else value,
                    "dissipation_w": dissipation(value, a, b),
                }
            )
            for name, role, value, a, b in parts
        ],
        min_attenuation_db=least,
        actual_attenuation_db=10 * math.log10((power or 1.0) * z_out / volts[2] ** 2),
        inputs=inputs,
        assumptions={"source_and_load": "matched"},
        method="A-CALC-06: Pozar, Microwave Engineering; Reference Data for Engineers, 2002",
    )


def _solve_network(
    parts: list[Part], loads: dict[int, float], z_in: float, power: float
) -> dict[int, float]:
    """Node voltages (RMS) with a matched source of the given available power, by nodal analysis."""
    nodes = sorted({n for part in parts for n in part[3:] if n} | set(loads))
    size = len(nodes)
    matrix = [[0.0] * (size + 1) for _ in nodes]
    matrix[0][size] = 2 * math.sqrt(power / z_in)  # Norton equivalent of the source
    branches = [(value, a, b) for _, _, value, a, b in parts]
    branches += [(z_in, 1, 0), *((value, node, 0) for node, value in loads.items())]
    for value, a, b in branches:
        # A zero resistor only appears at the minimum loss; a tiny one stands in for it.
        conductance = 1 / max(value, 1e-9 * z_in)
        for row, column, sign in ((a, a, 1), (b, b, 1), (a, b, -1), (b, a, -1)):
            if row and column:
                matrix[nodes.index(row)][nodes.index(column)] += sign * conductance
    for i in range(size):  # the matrix is diagonally dominant, so it needs no pivoting
        for j in range(size):
            if i != j:
                factor = matrix[j][i] / matrix[i][i]
                matrix[j] = [x - factor * y for x, y in zip(matrix[j], matrix[i], strict=True)]
    solved = {node: matrix[i][size] / matrix[i][i] for i, node in enumerate(nodes)}
    return {0: 0.0, **solved}
