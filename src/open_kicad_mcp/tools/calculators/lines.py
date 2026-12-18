# SPDX-License-Identifier: Apache-2.0
"""calc_transmission_line: analysis and synthesis over the models of line_models (A-CALC-03)."""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from . import line_models as models
from .common import (
    AtLeastOne,
    CalcOutput,
    NonNegative,
    Positive,
    calculator,
    check_range,
    invalid,
    solve,
    use,
)

LineType = Literal[
    "microstrip",
    "coupled_microstrip",
    "stripline",
    "coupled_stripline",
    "cpw",
    "grounded_cpw",
    "coax",
    "twisted_pair",
    "rect_waveguide",
]
GEOMETRY: dict[str, tuple[str, ...]] = {
    "microstrip": ("width", "height"),
    "coupled_microstrip": ("width", "gap", "height"),
    "stripline": ("width", "ground_spacing"),
    "coupled_stripline": ("width", "gap", "ground_spacing"),
    "cpw": ("width", "gap", "height"),
    "grounded_cpw": ("width", "gap", "height"),
    "coax": ("inner_diameter", "outer_diameter"),
    "twisted_pair": ("conductor_diameter", "center_spacing"),
    "rect_waveguide": ("waveguide_a", "waveguide_b"),
}
KIRSCHNING = "Kirschning and Jansen, IEEE Trans. MTT-32, 1984"
SIMONS = "Wen, 1969; Ghione and Naldi, 1987; after Simons, 2001"
MODELS = {
    "microstrip": ("hammerstad_jensen_1980", "Hammerstad and Jensen, IEEE MTT-S, 1980"),
    "coupled_microstrip": ("kirschning_jansen_1984", KIRSCHNING),
    "stripline": ("wheeler_1978", "Wheeler, IEEE Trans. MTT-26, 1978"),
    "coupled_stripline": ("cohn_1955", "Cohn, IRE Trans. MTT-3, 1955"),
    "cpw": ("conformal_mapping", SIMONS),
    "grounded_cpw": ("conformal_mapping", SIMONS),
    "coax": ("tem_exact", "Pozar, Microwave Engineering, 2012"),
    "twisted_pair": ("lefferson_1971", "Lefferson, IEEE Trans. PHP-7, 1971"),
    "rect_waveguide": ("te10_exact", "Pozar, Microwave Engineering, 2012"),
}


class TransmissionLineInput(ToolInput):
    type: LineType
    mode: Literal["analyze", "synthesize"] = "analyze"
    width: Annotated[Positive | None, Field(description="Trace width, mm.")] = None
    gap: Annotated[
        Positive | None,
        Field(description="Edge-to-edge spacing of coupled lines, or slot width of a CPW, mm."),
    ] = None
    height: Annotated[
        Positive | None, Field(description="Dielectric height (microstrip, CPW), mm.")
    ] = None
    ground_spacing: Annotated[
        Positive | None, Field(description="Stripline: distance between the planes, mm.")
    ] = None
    thickness_um: Annotated[NonNegative, Field(description="Conductor thickness.")] = 35
    inner_diameter: Annotated[Positive | None, Field(description="Coax, mm.")] = None
    outer_diameter: Annotated[Positive | None, Field(description="Coax, mm.")] = None
    conductor_diameter: Annotated[Positive | None, Field(description="Twisted pair, mm.")] = None
    center_spacing: Annotated[Positive | None, Field(description="Twisted pair, mm.")] = None
    twists_angle_deg: Annotated[NonNegative, Field(description="Twist angle of the pair.")] = 0
    waveguide_a: Annotated[Positive | None, Field(description="Broad inner side, mm.")] = None
    waveguide_b: Annotated[Positive | None, Field(description="Narrow inner side, mm.")] = None
    er: Annotated[AtLeastOne, Field(description="Relative permittivity.")]
    loss_tangent: NonNegative = 0
    conductivity: Annotated[Positive, Field(description="S/m")] = 5.8e7
    roughness_um: Annotated[NonNegative, Field(description="RMS surface roughness.")] = 0
    frequency: Annotated[Positive, Field(description="Hz")] = 1e9
    length: Annotated[
        Positive | None, Field(description="mm. Adds total loss, delay and electrical length.")
    ] = None
    target_impedance: Annotated[Positive | None, Field(description="Ohm, to synthesize.")] = None
    target_kind: Annotated[
        Literal["single", "differential", "even", "odd"],
        Field(description="All but single are for coupled lines."),
    ] = "single"
    solve_for: Annotated[
        Literal["width", "gap"], Field(description="gap is for coupled lines and CPW.")
    ] = "width"


class ModeValues(Record):
    """Delay and loss of one mode."""

    delay_ps_per_mm: float | None = None
    loss_conductor_db_per_m: float | None = None
    loss_dielectric_db_per_m: float | None = None
    loss_total_db_per_m: float | None = None
    delay_ps: float | None = None
    loss_db: float | None = None
    electrical_length_deg: float | None = None


class TransmissionLineOutput(CalcOutput, ModeValues):
    z0: Annotated[
        float | None, Field(description="Ohm. For coupled lines, of one line on its own.")
    ] = None
    er_eff: float | None = None
    width: Annotated[float | None, Field(description="mm")] = None
    gap: Annotated[float | None, Field(description="mm")] = None
    z_even: float | None = None
    z_odd: float | None = None
    z_diff: float | None = None
    z_common: float | None = None
    er_eff_even: float | None = None
    er_eff_odd: float | None = None
    modes: Annotated[
        dict[str, ModeValues] | None,
        Field(description="Coupled lines: delay and loss of the even and odd modes."),
    ] = None
    skin_depth_um: float
    cutoff_frequency_hz: Annotated[float | None, Field(description="Of TE10.")] = None
    z_te10: Annotated[float | None, Field(description="Ohm")] = None
    guide_wavelength_mm: float | None = None
    propagating: bool | None = None


def _need(value: float | None) -> float:
    assert value is not None  # checked by use()
    return value


def _line(args: TransmissionLineInput) -> models.Mode | models.Coupled:
    """The quasi-static model of any type but the waveguide."""
    t, er = args.thickness_um / 1000, args.er
    if args.type == "coax":
        return models.coax(_need(args.inner_diameter), _need(args.outer_diameter), er)
    if args.type == "twisted_pair":
        d, spacing = _need(args.conductor_diameter), _need(args.center_spacing)
        return models.twisted_pair(d, spacing, args.twists_angle_deg, er)
    w = _need(args.width)
    if args.type == "microstrip":
        return models.microstrip(w, _need(args.height), t, er)
    if args.type == "stripline":
        return models.stripline(w, _need(args.ground_spacing), t, er)
    s = _need(args.gap)
    if args.type == "coupled_stripline":
        return models.coupled_stripline(w, s, _need(args.ground_spacing), er)
    if args.type == "coupled_microstrip":
        return models.coupled_microstrip(w, s, _need(args.height), t, er)
    return models.cpw(w, s, _need(args.height), er, grounded=args.type == "grounded_cpw")


def _impedance(line: models.Mode | models.Coupled, kind: str) -> float:
    if isinstance(line, models.Mode):
        return line.z
    if kind == "differential":
        return 2 * line.odd.z
    return {"single": line.single, "even": line.even, "odd": line.odd}[kind].z


def _check_geometry(args: TransmissionLineInput) -> None:
    spacing = args.ground_spacing
    if "stripline" in args.type and spacing is not None and args.thickness_um / 1000 >= spacing:
        raise invalid("The conductor must be thinner than ground_spacing.", field="thickness_um")
    for smaller, larger in (
        ("inner_diameter", "outer_diameter"),
        ("conductor_diameter", "center_spacing"),
    ):
        if smaller in GEOMETRY[args.type] and getattr(args, smaller) >= getattr(args, larger):
            raise invalid(f"{smaller} must be smaller than {larger}.", field=smaller)
    if args.type == "rect_waveguide" and _need(args.waveguide_b) > _need(args.waveguide_a):
        raise invalid("waveguide_a is the broad side.", field="waveguide_a")


def _synthesize(args: TransmissionLineInput) -> TransmissionLineInput:
    """The same line with the solved width or gap filled in."""
    coupled = args.type.startswith("coupled")
    name = args.solve_for
    if args.type in {"coax", "twisted_pair", "rect_waveguide"}:
        raise invalid("Only planar lines can be synthesized.", field="mode", reason="unsupported")
    if name == "gap" and "gap" not in GEOMETRY[args.type]:
        raise invalid("This line type has no gap.", field="solve_for", reason="unsupported")
    if coupled and name == "gap" and args.target_kind == "single":
        raise invalid(
            "The gap does not change the impedance of a single line; set target_kind.",
            field="target_kind",
            reason="unsupported",
        )
    scale = _need(args.ground_spacing if "ground_spacing" in GEOMETRY[args.type] else args.height)
    low, high = 0.001, 100
    if args.type == "coupled_microstrip" and name == "gap":
        low, high = 0.03, 10  # beyond these the model stops being monotonic

    def impedance(value: float) -> float:
        return _impedance(_line(args.model_copy(update={name: value})), args.target_kind)

    target = _need(args.target_impedance)
    value = solve(impedance, target, low * scale, high * scale, field="target_impedance")
    return args.model_copy(update={name: value})


def _warn(args: TransmissionLineInput, ctx: ToolContext) -> None:
    if args.type in {"microstrip", "coupled_microstrip"}:
        wide, (low, high, er) = args.type == "microstrip", (0.01, 100, 128)
        if not wide:
            low, high, er = 0.1, 10, 18
            check_range(ctx, "gap/height", _need(args.gap) / _need(args.height), 0.1, 10)
        check_range(ctx, "width/height", _need(args.width) / _need(args.height), low, high)
        check_range(ctx, "er", args.er, 1, er)
    if args.thickness_um == 0:
        return
    if args.type == "coupled_microstrip":
        ctx.warn("thickness_first_order", "Thickness is corrected for as on a single line.")
    elif args.type in {"coupled_stripline", "cpw", "grounded_cpw"}:
        ctx.warn("thickness_ignored", "This model takes the conductor as infinitely thin.")
    elif args.type == "stripline":
        ratio = _need(args.width) / (_need(args.ground_spacing) - args.thickness_um / 1000)
        check_range(ctx, "width/(ground_spacing - thickness)", ratio, 0.05, math.inf)


def _values(
    args: TransmissionLineInput, er_delay: float, er_phase: float, conductor: float, diel: float
) -> dict[str, Any]:
    """Delay and loss fields, from Np/m and the permittivities that set delay and phase."""
    delay = math.sqrt(er_delay) / models.C0 * 1e9
    total = (conductor + diel) * models.DB_PER_NEPER
    values: dict[str, Any] = {
        "delay_ps_per_mm": delay,
        "loss_conductor_db_per_m": conductor * models.DB_PER_NEPER,
        "loss_dielectric_db_per_m": diel * models.DB_PER_NEPER,
        "loss_total_db_per_m": total,
    }
    if args.length is not None:
        metres = args.length / 1000
        turns = metres * math.sqrt(er_phase) * args.frequency / models.C0
        values |= {
            "delay_ps": delay * args.length,
            "loss_db": total * metres,
            "electrical_length_deg": 360 * turns,
        }
    return values


def _mode_values(args: TransmissionLineInput, mode: models.Mode, rs: float) -> dict[str, Any]:
    if args.type == "coax":
        ratio = 1 / _need(args.inner_diameter) + 1 / _need(args.outer_diameter)
        perimeter = 2 * math.pi / ratio  # Rs (1/a + 1/b) / (4 pi Z0)
    elif args.type == "twisted_pair":
        perimeter = math.pi * _need(args.conductor_diameter)
    else:
        perimeter = _need(args.width)
    conductor = rs / (mode.z * perimeter * 1e-3)
    dielectric = models.dielectric_loss(mode, args.er, args.loss_tangent, args.frequency)
    return _values(args, mode.er_eff, mode.er_eff, conductor, dielectric)


@calculator
async def calc_transmission_line(
    args: TransmissionLineInput, ctx: ToolContext
) -> TransmissionLineOutput:
    synthesis = args.mode == "synthesize"
    planar = "width" in GEOMETRY[args.type]
    needed = [name for name in GEOMETRY[args.type] if not (synthesis and name == args.solve_for)]
    optional = ["type", "mode", "er", "loss_tangent", "conductivity", "roughness_um"]
    optional += ["frequency", "length"]
    if planar:
        optional.append("thickness_um")
    if args.type == "twisted_pair":
        optional.append("twists_angle_deg")
    if synthesis:
        needed.append("target_impedance")
        optional += ["target_kind", "solve_for"]
        if args.target_kind != "single" and not args.type.startswith("coupled"):
            raise invalid(
                f"target_kind {args.target_kind} needs a coupled line.",
                field="target_kind",
                reason="unsupported",
            )
    inputs = use(args, ctx, needed=needed, optional=optional)
    _check_geometry(args)
    if synthesis:
        args = _synthesize(args)
    _warn(args, ctx)

    model, source = MODELS[args.type]
    if args.type == "stripline" and args.thickness_um == 0:
        model, source = "cohn_1954", "Cohn, IRE Trans. MTT-2, 1954"
    rs = models.surface_resistance(args.frequency, args.conductivity, args.roughness_um)
    fields: dict[str, Any] = {
        "skin_depth_um": models.skin_depth_um(args.frequency, args.conductivity),
        "inputs": inputs,
        "assumptions": {"model": model, "quasi_static": args.type != "rect_waveguide"},
        "method": f"A-CALC-03: {source}",
    }
    if synthesis:
        fields[args.solve_for] = getattr(args, args.solve_for)
    if args.type == "rect_waveguide":
        return TransmissionLineOutput(**fields, **_waveguide(args, ctx, rs))

    line = _line(args)
    single = line if isinstance(line, models.Mode) else line.single
    lowest = single.z if isinstance(line, models.Mode) else min(line.even.z, line.odd.z)
    if lowest <= 0:
        raise invalid("The model breaks down for this geometry.", reason="out_of_range")
    if isinstance(line, models.Coupled):
        fields |= {
            "z_even": line.even.z,
            "z_odd": line.odd.z,
            "z_diff": 2 * line.odd.z,
            "z_common": line.even.z / 2,
            "er_eff_even": line.even.er_eff,
            "er_eff_odd": line.odd.er_eff,
            "modes": {
                "even": ModeValues(**_mode_values(args, line.even, rs)),
                "odd": ModeValues(**_mode_values(args, line.odd, rs)),
            },
        }
    return TransmissionLineOutput(
        z0=single.z, er_eff=single.er_eff, **fields, **_mode_values(args, single, rs)
    )


def _waveguide(args: TransmissionLineInput, ctx: ToolContext, rs: float) -> dict[str, Any]:
    a, b = _need(args.waveguide_a), _need(args.waveguide_b)
    guide = models.waveguide(a, b, args.er, args.frequency, args.loss_tangent, rs)
    fields: dict[str, Any] = {
        "cutoff_frequency_hz": guide.cutoff,
        "propagating": guide.impedance is not None,
        "z_te10": guide.impedance,
        "guide_wavelength_mm": guide.guide_wavelength_mm,
    }
    if guide.impedance is None:
        ctx.warn("below_cutoff", f"TE10 does not propagate below {guide.cutoff:.4g} Hz.")
        return fields
    phase = (models.C0 * 1e3 / args.frequency / _need(guide.guide_wavelength_mm)) ** 2
    losses = (_need(guide.conductor_loss), _need(guide.dielectric_loss))
    return fields | _values(args, _need(guide.group_er), phase, *losses)
