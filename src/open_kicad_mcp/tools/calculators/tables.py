# SPDX-License-Identifier: Apache-2.0
"""Reference tables, wavelength and delay (A-CALC-08 and 09)."""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.standards import load_table
from open_kicad_mcp.toolsets import ToolInput

from .common import (
    COPPER_RESISTIVITY,
    MM2_PER_CMIL,
    AtLeastOne,
    CalcOutput,
    NonNegative,
    Positive,
    calculator,
    invalid,
    use,
)
from .line_models import C0


def awg_diameter(gauge: int) -> float:
    """Diameter in mm of an American wire gauge (ASTM B258); -3 is 0000."""
    return 0.127 * 92 ** ((36 - gauge) / 39)


Gauge = Annotated[int, Field(ge=-3, le=40)]
Category = Literal["B1", "B2", "B3", "B4", "A5", "A6", "A7"]


class GaugeRange(ToolInput):
    min: Gauge
    max: Gauge

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.min > self.max:
            raise ValueError("min must not be above max")
        return self


class ReferenceTableInput(ToolInput):
    table: Literal["electrical_spacing", "board_classes", "wire_gauge", "galvanic_series"]
    voltage: Annotated[
        NonNegative | None, Field(description="V, DC or AC peak. For electrical_spacing.")
    ] = None
    category: Annotated[
        Category | None,
        Field(
            description="For electrical_spacing. Bare board: B1 internal, B2 external uncoated up "
            "to 3050 m, B3 the same above 3050 m, B4 external with polymer coating. Assembly: A5 "
            "external with conformal coating, A6 component leads uncoated, A7 leads coated."
        ),
    ] = None
    class_: Annotated[
        Literal["1", "2", "3"] | None, Field(alias="class", description="For board_classes.")
    ] = None
    gauge: Annotated[
        Gauge | GaugeRange | None,
        Field(description="For wire_gauge: one gauge or a range. -3 is 0000; default all."),
    ] = None
    metals: Annotated[
        list[str] | None,
        Field(min_length=2, max_length=2, description="For galvanic_series: a pair to compare."),
    ] = None
    environment: Annotated[
        Literal["harsh", "normal", "controlled"],
        Field(description="Where the pair of metals is used."),
    ] = "normal"


class ReferenceTableOutput(CalcOutput):
    table: str
    source: dict[str, Any]
    columns: list[dict[str, str | None]]
    rows: list[dict[str, Any]]
    result: Annotated[dict[str, Any] | None, Field(description="The single entry asked for.")] = (
        None
    )


FILES = {
    "electrical_spacing": "ipc2221b_spacing",
    "board_classes": "board_classes",
    "galvanic_series": "galvanic_series",
}
SOURCES = {
    "electrical_spacing": {"standard": "IPC-2221B", "table": "Table 6-1"},
    "board_classes": {"standard": "IPC-6011 and IPC-6012"},
    "galvanic_series": {"standard": "MIL-STD-889"},
}
FILTERS = {
    "electrical_spacing": ["voltage", "category"],
    "board_classes": ["class_"],
    "wire_gauge": ["gauge"],
    "galvanic_series": ["metals", "environment"],
}
ANODIC_LIMIT_V = {"harsh": 0.15, "normal": 0.25, "controlled": 0.50}
Rows = list[dict[str, Any]]


@calculator
async def lookup_reference_table(
    args: ReferenceTableInput, ctx: ToolContext
) -> ReferenceTableOutput:
    inputs = use(args, ctx, needed=["table"], optional=FILTERS[args.table])
    if "class_" in inputs:
        inputs["class"] = inputs.pop("class_")
    if args.table == "wire_gauge":
        return _wire_gauge(args, inputs)

    data = load_table(FILES[args.table], ctx.settings)
    if data is None:
        ctx.warn("table_data_missing", f"The data file for {args.table} is not installed.")
        data = {"rows": [], "source": SOURCES[args.table]}
    verification = data.get("verification", {})
    if verification.get("complete") is False:
        notes = " ".join([verification.get("method", ""), *verification.get("notes", [])])
        ctx.warn("table_incomplete", f"Not every value could be verified. {notes}".strip())
    rows: Rows = data["rows"]
    result = None
    if args.table == "electrical_spacing":
        categories = [args.category] if args.category else list(Category.__args__)
        if rows and args.voltage is not None:
            result = _spacing(rows, args.voltage, categories)
            if args.category:
                spacing = result.pop("min_spacing_by_category_mm")[args.category]
                result |= {"category": args.category, "min_spacing_mm": spacing}
        keys = ["band", "max_v", "unit", *categories]
        rows = [{key: row.get(key) for key in keys} for row in rows]
        columns = _columns(band="V", max_v="V", unit=None, **dict.fromkeys(categories))
    elif args.table == "board_classes":
        if args.class_:
            rows = [row for row in rows if row["class"] == args.class_]
            result = rows[0] if rows else None
        columns = _columns(**{"class": None}, name=None, description=None, key_minima=None)
    else:
        if rows and args.metals:
            result = _galvanic_pair(rows, args.metals, args.environment)
        columns = _columns(metal=None, anodic_index_v="V", sources=None)
    return ReferenceTableOutput(
        table=args.table,
        source=data["source"],
        columns=columns,
        rows=rows,
        result=result,
        inputs=inputs,
        assumptions={"verification": verification},
        method=f"A-CALC-09: {data['source'].get('standard')}",
    )


def _columns(**units: str | None) -> list[dict[str, str | None]]:
    return [{"name": name, "unit": unit} for name, unit in units.items()]


def _spacing(rows: Rows, voltage: float, categories: list[Any]) -> dict[str, Any]:
    """Bands include their upper edge; the open band adds its value per volt above the last."""
    *bands, above = rows
    band = next((row for row in bands if voltage <= row["max_v"]), None)
    last = bands[-1]

    def spacing(category: str) -> float | None:
        if band is not None:
            return band.get(category)
        base, step = last.get(category), above.get(category)
        if base is None or step is None:
            return None
        return base + step * (voltage - last["max_v"])

    return {
        "band": (band or above)["band"],
        "min_spacing_by_category_mm": {name: spacing(name) for name in categories},
    }


def _galvanic_pair(rows: Rows, metals: list[str], environment: str) -> dict[str, Any]:
    index = {row["metal"].lower(): row["anodic_index_v"] for row in rows}
    values: list[float] = []
    for metal in metals:
        key = metal.strip().lower().replace("aluminum", "aluminium")
        if key not in index:
            raise invalid(
                f"Unknown metal: {metal}",
                field="metals",
                reason="unknown_metal",
                candidates=sorted(index),
            )
        values.append(index[key])
    delta, limit = round(abs(values[0] - values[1]), 9), ANODIC_LIMIT_V[environment]
    return {
        "metals": metals,
        "delta_v": delta,
        "limit_v": limit,
        "environment": environment,
        "compatible": delta <= limit,
    }


def _wire_gauge(args: ReferenceTableInput, inputs: dict[str, Any]) -> ReferenceTableOutput:
    if isinstance(args.gauge, int):
        low = high = args.gauge
    else:
        low, high = (args.gauge.min, args.gauge.max) if args.gauge else (-3, 40)
    rows: Rows = []
    for gauge in range(low, high + 1):
        diameter = awg_diameter(gauge)
        area = math.pi / 4 * diameter**2
        rows.append(
            {
                "awg": gauge,
                "label": "0" * (1 - gauge) if gauge <= 0 else str(gauge),
                "diameter_mm": diameter,
                "area_mm2": area,
                "area_cmil": area / MM2_PER_CMIL,
                "resistance_ohm_per_km_20c": COPPER_RESISTIVITY * 1e9 / area,
            }
        )
    return ReferenceTableOutput(
        table="wire_gauge",
        source={"standard": "ASTM B258", "note": "computed, with IEC 60028 copper"},
        columns=_columns(
            awg=None,
            label=None,
            diameter_mm="mm",
            area_mm2="mm^2",
            area_cmil="cmil",
            resistance_ohm_per_km_20c="ohm/km",
        ),
        rows=rows,
        result=rows[0] if isinstance(args.gauge, int) else None,
        inputs=inputs,
        assumptions={"resistivity": COPPER_RESISTIVITY},
        method="A-CALC-09: ASTM B258",
    )


class PropagationInput(ToolInput):
    mode: Annotated[
        Literal["wavelength", "delay", "length"],
        Field(description="wavelength needs frequency, delay needs length, length needs delay_ps."),
    ]
    frequency: Annotated[Positive | None, Field(description="Hz. Adds electrical length.")] = None
    er: Annotated[AtLeastOne, Field(description="Relative permittivity of the medium.")] = 1
    er_eff: Annotated[
        AtLeastOne | None,
        Field(description="Effective permittivity of a line, instead of er."),
    ] = None
    ur: Annotated[AtLeastOne, Field(description="Relative permeability.")] = 1
    velocity_factor: Annotated[
        float | None, Field(gt=0, le=1, description="Instead of er, er_eff and ur.")
    ] = None
    length: Annotated[Positive | None, Field(description="mm")] = None
    delay_ps: Positive | None = None


class PropagationOutput(CalcOutput):
    velocity_m_per_s: float
    velocity_factor: float
    delay_ps_per_mm: float
    wavelength_mm: float | None = None
    quarter_wavelength_mm: float | None = None
    period_ps: float | None = None
    delay_ps: float | None = None
    length: Annotated[float | None, Field(description="mm")] = None
    electrical_length_deg: float | None = None


@calculator
async def calc_propagation(args: PropagationInput, ctx: ToolContext) -> PropagationOutput:
    needed = {"wavelength": "frequency", "delay": "length", "length": "delay_ps"}[args.mode]
    if args.velocity_factor is not None:
        medium = ["velocity_factor"]
        factor = args.velocity_factor
    else:
        medium = ["er" if args.er_eff is None else "er_eff", "ur"]
        factor = 1 / math.sqrt((args.er_eff or args.er) * args.ur)
    optional = ["mode", "frequency", *medium, *(["length"] if args.mode != "length" else [])]
    inputs = use(args, ctx, needed=[needed], optional=optional)

    velocity = factor * C0
    mm_per_ps = velocity * 1e-9
    length = args.length
    if args.mode == "length" and args.delay_ps is not None:
        length = args.delay_ps * mm_per_ps
    output = PropagationOutput(
        velocity_m_per_s=velocity,
        velocity_factor=factor,
        delay_ps_per_mm=1 / mm_per_ps,
        length=length,
        delay_ps=None if length is None else length / mm_per_ps,
        inputs=inputs,
        assumptions={"dispersion": "none"},
        method="A-CALC-08: D. M. Pozar, Microwave Engineering, chapters 1 and 2",
    )
    if args.frequency is not None:
        wavelength = velocity * 1000 / args.frequency
        output.wavelength_mm = wavelength
        output.quarter_wavelength_mm = wavelength / 4
        output.period_ps = 1e12 / args.frequency
        if length is not None:
            output.electrical_length_deg = 360 * length / wavelength
    return output
