# SPDX-License-Identifier: Apache-2.0
"""Track current, via properties and fusing current (A-CALC-01, 02 and 07)."""

from __future__ import annotations

import math
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

from .common import (
    COPPER_RESISTIVITY,
    COPPER_TEMPERATURE_COEFFICIENT,
    MM2_PER_CMIL,
    MM_PER_MIL,
    UM_PER_OZ,
    AtLeastOne,
    CalcOutput,
    Finite,
    Layer,
    NonNegative,
    Positive,
    Resistivity,
    TemperatureCoefficient,
    calculator,
    check_range,
    copper_resistance,
    invalid,
    use,
)
from .tables import awg_diameter

IPC2221_K = {"external": 0.048, "internal": 0.024}


def ipc2221_current(area_mil2: float, rise: float, layer: Layer = "external") -> float:
    return IPC2221_K[layer] * rise**0.44 * area_mil2**0.725


def ipc2221_area(current: float, rise: float, layer: Layer = "external") -> float:
    return (current / (IPC2221_K[layer] * rise**0.44)) ** (1 / 0.725)


# Brooks and Adam's fit to the external curves of IPC-2152 (equation 5 of their article):
# rise = 215.3 I^2 / (w^1.15 t), in K, A and mil.


def ipc2152_current(width_mil: float, thickness_mil: float, rise: float) -> float:
    return math.sqrt(rise * width_mil**1.15 * thickness_mil / 215.3)


def ipc2152_width(current: float, thickness_mil: float, rise: float) -> float:
    return (215.3 * current**2 / (rise * thickness_mil)) ** (1 / 1.15)


class TrackCurrentInput(ToolInput):
    mode: Literal["width_for_current", "current_for_width"]
    current: Annotated[Positive | None, Field(description="A, for width_for_current.")] = None
    width: Annotated[Positive | None, Field(description="mm, for current_for_width.")] = None
    copper_thickness_um: Annotated[Positive, Field(description="Or give copper_oz.")] = 35
    copper_oz: Annotated[Positive | None, Field(description="Taken as 34.8 um per oz.")] = None
    temperature_rise: Annotated[Positive, Field(description="K above ambient.")] = 10
    ambient: Annotated[Finite, Field(description="degC")] = 25
    layer: Layer = "external"
    length: Annotated[
        Positive | None, Field(description="mm. Adds resistance, voltage drop and power loss.")
    ] = None
    resistivity: Resistivity = COPPER_RESISTIVITY
    temperature_coefficient: TemperatureCoefficient = COPPER_TEMPERATURE_COEFFICIENT
    standard: Annotated[
        Literal["ipc2221", "ipc2152"],
        Field(description="ipc2152 uses a published curve fit, for external tracks only."),
    ] = "ipc2221"


class TrackCurrentOutput(CalcOutput):
    width: Annotated[float, Field(description="mm")]
    current: Annotated[float, Field(description="A")]
    cross_section_mm2: float
    cross_section_mil2: float
    conductor_temperature: Annotated[float, Field(description="degC")]
    resistance: Annotated[float | None, Field(description="Ohm, when hot.")] = None
    voltage_drop: Annotated[float | None, Field(description="V")] = None
    power_loss: Annotated[float | None, Field(description="W")] = None


@calculator
async def calc_track_current(args: TrackCurrentInput, ctx: ToolContext) -> TrackCurrentOutput:
    if args.copper_oz is not None and "copper_thickness_um" in args.model_fields_set:
        raise invalid(
            "Give copper_thickness_um or copper_oz, not both.",
            field="copper_oz",
            reason="conflicting_inputs",
        )
    solve_width = args.mode == "width_for_current"
    inputs = use(
        args,
        ctx,
        needed=["mode", "current" if solve_width else "width"],
        optional=set(type(args).model_fields) - {"current", "width"},
    )
    thickness = args.copper_thickness_um if args.copper_oz is None else args.copper_oz * UM_PER_OZ
    inputs["copper_thickness_um"] = thickness
    thickness_mil, rise = thickness / 1000 / MM_PER_MIL, args.temperature_rise
    fitted = args.standard == "ipc2152"
    if fitted and args.layer == "internal":
        raise invalid(
            "The IPC-2152 fit covers external tracks only.", field="layer", reason="unsupported"
        )

    if args.current is not None and solve_width:
        current = args.current
        width_mil = (
            ipc2152_width(current, thickness_mil, rise)
            if fitted
            else ipc2221_area(current, rise, args.layer) / thickness_mil
        )
    else:
        assert args.width is not None
        width_mil = args.width / MM_PER_MIL
        current = (
            ipc2152_current(width_mil, thickness_mil, rise)
            if fitted
            else ipc2221_current(width_mil * thickness_mil, rise, args.layer)
        )
    width, area_mil2 = width_mil * MM_PER_MIL, width_mil * thickness_mil
    area = width * thickness / 1000
    if fitted:
        ctx.warn("curve_fit", "IPC-2152 is approximated by a fit that was shown for 2 oz copper.")
    else:
        check_range(ctx, "current", current, 0, 35, "A")
        check_range(ctx, "temperature_rise", rise, 10, 100, "K")
        check_range(ctx, "cross_section_mil2", area_mil2, 0, 700, "mil^2")
        check_range(ctx, "copper_thickness_um", thickness, 17, 105, "um")

    temperature = args.ambient + rise
    resistance = None
    if args.length is not None:
        resistance = copper_resistance(
            args.length, area, temperature, args.resistivity, args.temperature_coefficient
        )
    return TrackCurrentOutput(
        width=width,
        current=current,
        cross_section_mm2=area,
        cross_section_mil2=area_mil2,
        conductor_temperature=temperature,
        resistance=resistance,
        voltage_drop=None if resistance is None else current * resistance,
        power_loss=None if resistance is None else current**2 * resistance,
        inputs=inputs,
        assumptions={
            "standard": "IPC-2152" if fitted else "IPC-2221B",
            "resistivity": args.resistivity,
            "temperature_coefficient": args.temperature_coefficient,
        },
        method="A-CALC-01: "
        + (
            "fit to IPC-2152 by D. Brooks and J. Adam, Trace Current/Temperature Relationships, "
            "Printed Circuit Design & Fab, 2015, equation 5"
            if fitted
            else "IPC-2221B section 6.2, conductor sizing chart equation"
        ),
    )


class ViaInput(ToolInput):
    hole_diameter: Annotated[Positive, Field(description="Finished hole, mm.")]
    plating_thickness_um: Positive = 25
    length: Annotated[Positive, Field(description="Usually the board thickness, mm.")] = 1.6
    pad_diameter: Annotated[Positive | None, Field(description="mm")] = None
    antipad_diameter: Annotated[
        Positive | None,
        Field(description="Clearance hole in the planes, mm. Adds capacitance and impedance."),
    ] = None
    er: Annotated[AtLeastOne, Field(description="Relative permittivity of the board.")] = 4.5
    current: Annotated[NonNegative, Field(description="A")] = 1
    temperature_rise: Annotated[Positive, Field(description="K")] = 10
    ambient: Annotated[Finite, Field(description="degC")] = 25
    source_impedance: Annotated[Positive, Field(description="Ohm, for the rise time.")] = 50
    resistivity: Resistivity = COPPER_RESISTIVITY
    temperature_coefficient: TemperatureCoefficient = COPPER_TEMPERATURE_COEFFICIENT
    thermal_conductivity: Annotated[Positive, Field(description="W/(m K)")] = 401


class ViaOutput(CalcOutput):
    barrel_cross_section_mm2: float
    resistance: Annotated[float, Field(description="Ohm")]
    voltage_drop: Annotated[float, Field(description="V")]
    power: Annotated[float, Field(description="W")]
    thermal_resistance: Annotated[float, Field(description="K/W")]
    estimated_max_current: Annotated[float, Field(description="A, for temperature_rise.")]
    capacitance_pf: float | None = None
    inductance_nh: float | None = None
    impedance: Annotated[float | None, Field(description="Ohm")] = None
    rise_time_degradation_ps: Annotated[float | None, Field(description="10-90 %.")] = None


@calculator
async def calc_via(args: ViaInput, ctx: ToolContext) -> ViaOutput:
    hole, plating, pad = args.hole_diameter, args.plating_thickness_um / 1000, args.pad_diameter
    antipad = args.antipad_diameter
    if pad is not None and pad <= hole + 2 * plating:
        raise invalid("The pad must be larger than the plated hole.", field="pad_diameter")
    if pad is not None and antipad is not None and antipad <= pad:
        raise invalid("The antipad must be larger than the pad.", field="antipad_diameter")

    area = math.pi * plating * (hole + plating)
    resistance = copper_resistance(
        args.length,
        area,
        args.ambient + args.temperature_rise,
        args.resistivity,
        args.temperature_coefficient,
    )
    output = ViaOutput(
        barrel_cross_section_mm2=area,
        resistance=resistance,
        voltage_drop=args.current * resistance,
        power=args.current**2 * resistance,
        thermal_resistance=args.length * 1e-3 / (args.thermal_conductivity * area * 1e-6),
        estimated_max_current=ipc2221_current(area / MM_PER_MIL**2, args.temperature_rise),
        inputs=args.model_dump(exclude_none=True),
        assumptions={
            "accuracy": "first_order",
            "ampacity_model": "ipc2221_external_barrel",
            "resistivity": args.resistivity,
            "temperature_coefficient": args.temperature_coefficient,
            "thermal_conductivity": args.thermal_conductivity,
        },
        method="A-CALC-02: conductor equations with IEC 60028 copper; IPC-2221B; Johnson and "
        "Graham, High-Speed Digital Design, 1993, chapter 7",
    )
    if pad is None or antipad is None:
        if pad is not None or antipad is not None:
            ctx.warn("input_ignored", "Capacitance needs both pad_diameter and antipad_diameter.")
        return output

    inches = args.length / 25.4
    if args.length < 2 * hole:
        ctx.warn(
            "outside_validity_range",
            f"length = {args.length:g} mm is below 2 x hole_diameter = {2 * hole:g} mm; the "
            "inductance formula needs a long, thin via.",
        )
    capacitance = 1.41 * args.er * inches * pad / (antipad - pad)
    output.capacitance_pf = capacitance
    output.rise_time_degradation_ps = 2.2 * capacitance * args.source_impedance / 2
    inductance = 5.08 * inches * (math.log(4 * args.length / hole) + 1)
    if inductance > 0:  # the formula goes negative for a via much wider than it is long
        output.inductance_nh = inductance
        output.impedance = math.sqrt(inductance / capacitance * 1000)
    return output


class FusingCurrentInput(ToolInput):
    solve: Literal["current", "time"] = "current"
    cross_section_mm2: Annotated[
        Positive | None, Field(description="Give this, width with thickness_um, or awg.")
    ] = None
    width: Annotated[Positive | None, Field(description="Track width, mm.")] = None
    thickness_um: Annotated[Positive | None, Field(description="Copper thickness.")] = None
    awg: Annotated[int | None, Field(ge=-3, le=40, description="-3 is 0000, 0 is 0.")] = None
    time: Annotated[Positive, Field(description="s, when solving for the current.")] = 1
    current: Annotated[Positive | None, Field(description="A, when solving for the time.")] = None
    ambient: Annotated[float, Field(gt=-234, allow_inf_nan=False, description="degC")] = 25
    melting_point: Annotated[Finite, Field(description="degC")] = 1083


class FusingCurrentOutput(CalcOutput):
    current: Annotated[float, Field(description="A")]
    time: Annotated[float, Field(description="s")]
    cross_section_mm2: float
    cross_section_cmil: Annotated[float, Field(description="Circular mils.")]


@calculator
async def calc_fusing_current(args: FusingCurrentInput, ctx: ToolContext) -> FusingCurrentOutput:
    track = args.width is not None or args.thickness_um is not None
    if [args.cross_section_mm2 is not None, track, args.awg is not None].count(True) != 1:
        raise invalid(
            "Give exactly one of cross_section_mm2, width with thickness_um, or awg.",
            field="cross_section_mm2",
            reason="conflicting_inputs" if track or args.awg is not None else "missing",
        )
    if args.melting_point <= args.ambient:
        raise invalid("melting_point must be above ambient.", field="melting_point")
    for_current = args.solve == "current"
    size = ["width", "thickness_um"] if track else ["cross_section_mm2", "awg"]
    inputs = use(
        args,
        ctx,
        needed=["time" if for_current else "current", *(size if track else [])],
        optional=["solve", "ambient", "melting_point", *size],
    )
    if args.width is not None and args.thickness_um is not None:
        area = args.width * args.thickness_um / 1000
    elif args.awg is not None:
        area = math.pi / 4 * awg_diameter(args.awg) ** 2
    else:
        assert args.cross_section_mm2 is not None
        area = args.cross_section_mm2
    cmil = area / MM2_PER_CMIL
    heat = math.log10((args.melting_point - args.ambient) / (234 + args.ambient) + 1) / 33
    if for_current:
        time, current = args.time, cmil * math.sqrt(heat / args.time)
    else:
        assert args.current is not None
        time, current = cmil**2 * heat / args.current**2, args.current
    check_range(ctx, "time", time, 0.01, 10, "s")
    return FusingCurrentOutput(
        current=current,
        time=time,
        cross_section_mm2=area,
        cross_section_cmil=cmil,
        inputs=inputs,
        assumptions={"adiabatic": True, "material": "copper", "melting_point": args.melting_point},
        method="A-CALC-07: Onderdonk's equation, after E. R. Stauffacher, General Electric "
        "Review 31, 1928",
    )
