# SPDX-License-Identifier: Apache-2.0
"""The calculator scenarios (SC-INV-CALC-001 to 025) and the edges around them."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from open_kicad_mcp import standards
from tests.helpers import Tools


@pytest.fixture
def tools(tmp_path: Path) -> Iterator[Tools]:
    """A server whose calculators must leave no file behind; a test may install tables itself."""

    def files() -> list[Path]:
        return [p for p in tmp_path.rglob("*") if p.is_file() and p.parent.name != "standards"]

    tools = Tools(tmp_path)
    before = files()
    yield tools
    assert files() == before


def near(value: float, percent: float) -> Any:
    return pytest.approx(value, rel=percent / 100)  # pyright: ignore[reportUnknownMemberType]


def codes(result: dict[str, Any]) -> list[str]:
    return [w["code"] for w in result["warnings"]]


async def refused(
    tools: Tools, tool: str, reason: str | None = None, **args: Any
) -> dict[str, Any]:
    error = await tools.fail(tool, **args)
    assert error["kind"] == "invalid_argument", error
    assert reason in (None, error.get("reason")), error
    return error


# Tracks, vias and fusing

TRACK: dict[str, Any] = {"mode": "width_for_current", "current": 1, "temperature_rise": 10}


async def test_scn_sc_inv_calc_001(tools: Tools) -> None:
    for layer, area, width in (("external", 16.296, 0.3004), ("internal", 42.393, 0.7814)):
        result = await tools.ok("calc_track_current", **TRACK, copper_thickness_um=35, layer=layer)
        assert result["cross_section_mil2"] == near(area, 0.1)
        assert result["width"] == near(width, 0.1)
        assert result["conductor_temperature"] == 35
        assert result["assumptions"]["standard"] == "IPC-2221B"
        assert result["warnings"] == []
        assert result["method"].startswith("A-CALC-01")
        assert result["inputs"]["current"] == 1
        assert result["display"]["width"] == float(f"{result['width']:.4g}")


async def test_scn_sc_inv_calc_002(tools: Tools) -> None:
    result = await tools.ok(
        "calc_track_current", mode="current_for_width", width=0.5, temperature_rise=20
    )
    assert result["current"] == near(1.9629, 0.1)
    assert result["resistance"] is None
    result = await tools.ok("calc_track_current", **TRACK, length=100)
    expected = 1.7241e-8 * 0.1 / (result["width"] * 1e-3 * 35e-6) * (1 + 0.00393 * 15)
    assert result["resistance"] == near(expected, 0.1)
    assert result["voltage_drop"] == result["power_loss"] == result["resistance"]
    both = {"copper_oz": 1, "copper_thickness_um": 35}
    await refused(tools, "calc_track_current", "conflicting_inputs", **TRACK, **both)
    result = await tools.ok("calc_track_current", **TRACK, copper_oz=2)
    assert result["inputs"]["copper_thickness_um"] == 69.6


async def test_scn_sc_inv_calc_003(tools: Tools) -> None:
    result = await tools.ok(
        "calc_track_current", mode="width_for_current", current=50, temperature_rise=10
    )
    warning = next(w["message"] for w in result["warnings"] if "current" in w["message"])
    assert result["width"] > 0
    assert "0 to 35 A" in warning
    assert set(codes(result)) == {"outside_validity_range"}
    await refused(tools, "calc_track_current", **{**TRACK, "temperature_rise": 0})


async def test_track_inputs_and_the_ipc_2152_fit(tools: Tools) -> None:
    await refused(tools, "calc_track_current", "missing", mode="width_for_current")
    result = await tools.ok("calc_track_current", **TRACK, width=1)
    assert codes(result) == ["input_ignored"]
    assert "width" not in result["inputs"]
    fit = {**TRACK, "current": 5, "copper_thickness_um": 2.7 * 25.4, "standard": "ipc2152"}
    result = await tools.ok("calc_track_current", **fit)
    width = result["width"] / 0.0254
    assert 215.3 * 25 * width**-1.15 / 2.7 == near(10, 1e-6)
    assert result["assumptions"]["standard"] == "IPC-2152"
    assert "curve_fit" in codes(result)
    back = {**fit, "mode": "current_for_width", "width": result["width"]}
    del back["current"]
    assert (await tools.ok("calc_track_current", **back))["current"] == near(5, 1e-6)
    await refused(tools, "calc_track_current", "unsupported", **fit, layer="internal")


async def test_scn_sc_inv_calc_004(tools: Tools) -> None:
    geometry = {"hole_diameter": 0.3, "pad_diameter": 0.6, "antipad_diameter": 1.0}
    result = await tools.ok("calc_via", **geometry, ambient=10)
    expected = {
        "barrel_cross_section_mm2": 0.025525,
        "resistance": 1.0807e-3,
        "thermal_resistance": 156.3,
        "capacitance_pf": 0.5995,
        "inductance_nh": 1.2993,
        "impedance": 46.55,
        "rise_time_degradation_ps": 32.97,
        "estimated_max_current": 1.902,
    }
    for name, value in expected.items():
        assert result[name] == near(value, 0.5), name
    assert result["barrel_cross_section_mm2"] == near(0.025525, 0.1)
    assert result["assumptions"]["accuracy"] == "first_order"
    assert result["warnings"] == []


async def test_scn_sc_inv_calc_005(tools: Tools) -> None:
    await refused(tools, "calc_via", hole_diameter=0.3, pad_diameter=0.6, antipad_diameter=0.5)
    await refused(tools, "calc_via", hole_diameter=0.3, pad_diameter=0.3, antipad_diameter=1.0)
    result = await tools.ok("calc_via", hole_diameter=0.3)
    for name in ("capacitance_pf", "inductance_nh", "impedance", "rise_time_degradation_ps"):
        assert result[name] is None
    wide = {"hole_diameter": 5, "length": 0.4, "pad_diameter": 6, "antipad_diameter": 7}
    result = await tools.ok("calc_via", **wide)
    assert "outside_validity_range" in codes(result)
    assert result["impedance"] is None


async def test_scn_sc_inv_calc_019(tools: Tools) -> None:
    result = await tools.ok("calc_fusing_current", awg=24, time=1)
    assert result["cross_section_cmil"] == near(404.04, 0.05)
    assert result["current"] == near(59.11, 0.1)
    assert result["assumptions"]["adiabatic"] is True
    result = await tools.ok("calc_fusing_current", awg=24, time=10)
    assert result["current"] == near(18.69, 0.1)
    result = await tools.ok("calc_fusing_current", awg=24, solve="time", current=59.11)
    assert result["time"] == near(1, 0.2)


async def test_scn_sc_inv_calc_020(tools: Tools) -> None:
    track = {"width": 0.25, "thickness_um": 35}
    result = await tools.ok("calc_fusing_current", **track, time=1)
    assert result["cross_section_cmil"] == near(17.27, 0.2)
    assert result["current"] == near(2.526, 0.2)
    assert result["warnings"] == []
    result = await tools.ok("calc_fusing_current", **track, time=60)
    assert codes(result) == ["outside_validity_range"]
    await refused(tools, "calc_fusing_current", awg=24, cross_section_mm2=0.2)
    await refused(tools, "calc_fusing_current")
    await refused(tools, "calc_fusing_current", "missing", width=0.25)
    await refused(tools, "calc_fusing_current", awg=24, melting_point=20)


# Transmission lines

MICROSTRIP: dict[str, Any] = {"type": "microstrip", "width": 0.35, "height": 0.2, "er": 4.3}


async def test_scn_sc_inv_calc_006(tools: Tools) -> None:
    result = await tools.ok("calc_transmission_line", **MICROSTRIP, thickness_um=35)
    assert result["z0"] == near(50.71, 0.2)
    assert result["er_eff"] == near(3.116, 0.2)
    assert result["delay_ps_per_mm"] == near(5.889, 0.2)
    result = await tools.ok("calc_transmission_line", **MICROSTRIP, thickness_um=0)
    assert result["z0"] == near(53.27, 0.2)
    assert result["er_eff"] == near(3.239, 0.2)
    for height, er, width in ((1.6, 4.5, 2.966), (0.2, 4.3, 0.359)):
        line = {"type": "microstrip", "height": height, "er": er}
        result = await tools.ok(
            "calc_transmission_line", **line, mode="synthesize", target_impedance=50
        )
        assert result["width"] == near(width, 0.3)
        again = await tools.ok("calc_transmission_line", **line, width=result["width"])
        assert abs(again["z0"] - 50) < 0.01


async def test_scn_sc_inv_calc_007(tools: Tools) -> None:
    pair = {"type": "coupled_microstrip", "er": 4.3, "thickness_um": 0}
    result = await tools.ok("calc_transmission_line", **pair, width=0.15, gap=0.15, height=0.1)
    expected = {"z_even": 63.14, "z_odd": 52.96, "z_diff": 105.9}
    for name, value in (expected | {"er_eff_even": 3.402, "er_eff_odd": 2.959}).items():
        assert result[name] == near(value, 0.5), name
    assert result["modes"]["odd"]["delay_ps_per_mm"] < result["modes"]["even"]["delay_ps_per_mm"]
    result = await tools.ok("calc_transmission_line", **pair, width=0.3, gap=5.0, height=0.2)
    assert result["z_even"] == near(result["z_odd"], 0.5)
    assert result["z_even"] == near(58.15, 0.5)
    assert result["z0"] == near(58.15, 0.5)
    goal = {"mode": "synthesize", "target_kind": "differential", "target_impedance": 100}
    size = {"width": 0.15, "height": 0.1}
    result = await tools.ok("calc_transmission_line", **pair, **goal, **size, solve_for="gap")
    assert result["gap"] < 0.15
    assert abs(result["z_diff"] - 100) < 0.05


async def test_scn_sc_inv_calc_008(tools: Tools) -> None:
    line = {"type": "stripline", "width": 0.2, "ground_spacing": 0.5, "er": 4.3}
    result = await tools.ok("calc_transmission_line", **line, thickness_um=0)
    assert result["z0"] == near(54.42, 0.2)
    assert result["er_eff"] == 4.3
    # The scenario says 46.39, but Wheeler's equation in A-CALC-03 gives 46.77. The published
    # check in test_published_values.py (46.60) sides with the equation.
    result = await tools.ok("calc_transmission_line", **line, thickness_um=35)
    assert result["z0"] == near(46.77, 0.1)
    pair = {**line, "type": "coupled_stripline", "width": 0.15, "gap": 0.2}
    for thickness in (0, 35):
        result = await tools.ok("calc_transmission_line", **pair, thickness_um=thickness)
        for name, value in (("z_even", 69.37), ("z_odd", 54.93), ("z_diff", 109.86)):
            assert result[name] == near(value, 0.2)
        assert codes(result) == (["thickness_ignored"] if thickness else [])
    await refused(tools, "calc_transmission_line", **line, thickness_um=500)


async def test_scn_sc_inv_calc_009(tools: Tools) -> None:
    coax = {"type": "coax", "inner_diameter": 0.9, "outer_diameter": 2.95, "er": 2.25}
    cpw = {"width": 1.0, "gap": 0.2, "height": 1.6, "er": 4.5}
    pair = {"conductor_diameter": 0.5, "center_spacing": 1.0, "er": 3.5, "twists_angle_deg": 30}
    for line, z0, er_eff in (
        ({"type": "cpw", **cpw}, 56.91, 2.692),
        ({"type": "grounded_cpw", **cpw}, 53.87, 2.808),
        (coax, 47.45, 2.25),
        ({"type": "twisted_pair", **pair}, 99.39, 2.525),
    ):
        result = await tools.ok("calc_transmission_line", **line)
        assert result["z0"] == near(z0, 0.5)
        assert result["er_eff"] == near(er_eff, 0.5)
    await refused(tools, "calc_transmission_line", **{**coax, "inner_diameter": 2.95})


async def test_scn_sc_inv_calc_010(tools: Tools) -> None:
    guide = {"type": "rect_waveguide", "waveguide_a": 22.86, "waveguide_b": 10.16, "er": 1}
    result = await tools.ok("calc_transmission_line", **guide, frequency=10e9, length=100)
    assert result["cutoff_frequency_hz"] == near(6.557e9, 0.1)
    assert result["propagating"] is True
    assert result["z_te10"] == near(499.0, 0.2)
    assert result["loss_conductor_db_per_m"] > 0
    phase = 36000 / result["guide_wavelength_mm"]
    assert result["electrical_length_deg"] == near(phase, 1e-6)
    result = await tools.ok("calc_transmission_line", **guide, frequency=5e9)
    assert result["propagating"] is False
    assert result["z_te10"] is None
    assert codes(result) == ["below_cutoff"]
    result = await tools.ok(
        "calc_transmission_line", **MICROSTRIP, frequency=1e9, loss_tangent=0.02, length=100
    )
    assert result["skin_depth_um"] == near(2.090, 0.5)
    assert result["loss_conductor_db_per_m"] == near(4.04, 1)
    assert result["loss_dielectric_db_per_m"] == near(2.84, 1)
    assert result["loss_db"] == near(0.1 * result["loss_total_db_per_m"], 1e-6)
    assert result["electrical_length_deg"] == near(211.99, 0.3)
    rough = await tools.ok("calc_transmission_line", **MICROSTRIP, roughness_um=100)
    assert rough["loss_conductor_db_per_m"] == near(2 * result["loss_conductor_db_per_m"], 0.1)


async def test_line_refusals(tools: Tools) -> None:
    goal = {"mode": "synthesize", "target_impedance": 50}
    call = "calc_transmission_line"
    await refused(tools, call, "missing", type="stripline", width=1, er=4)
    error = await refused(
        tools,
        call,
        "target_unreachable",
        type="microstrip",
        height=1,
        er=4,
        **{**goal, "target_impedance": 900},
    )
    assert 0 < error["reachable"]["min"] < error["reachable"]["max"] < 900
    strip = {"type": "microstrip", "height": 1, "er": 4}
    await refused(tools, call, "unsupported", **strip, **goal, solve_for="gap", width=1)
    await refused(tools, call, "unsupported", **strip, **goal, target_kind="odd")
    pair = {"type": "coupled_stripline", "ground_spacing": 1, "er": 4, "width": 0.3}
    await refused(tools, call, "unsupported", **pair, **goal, solve_for="gap")
    await refused(
        tools, call, "unsupported", type="coax", inner_diameter=1, outer_diameter=2, er=1, **goal
    )
    await refused(tools, call, type="rect_waveguide", waveguide_a=1, waveguide_b=2, er=1)
    for er, width in ((0.9, 1), (4, math.inf), (4, 0)):
        await refused(tools, call, type="microstrip", width=width, height=1, er=er)


@pytest.mark.parametrize("size", [1e-200, 1e-9, 1e9, 1e200])
async def test_extreme_sizes_never_crash(tools: Tools, size: float) -> None:
    from open_kicad_mcp.tools.calculators.lines import GEOMETRY

    for kind, names in GEOMETRY.items():
        for name in names:
            line = {**dict.fromkeys(names, 1), name: size}
            failed, body = await tools.raw("calc_transmission_line", type=kind, er=4, **line)
            assert not failed or body["error"]["kind"] == "invalid_argument", (kind, name, body)
            json.dumps(body, allow_nan=False)


# Resistors, regulators and attenuators


async def test_scn_sc_inv_calc_011(tools: Tools) -> None:
    result = await tools.ok("calc_resistor", action="nearest", target=5000, series="E24")
    assert (result["value"], result["lower"], result["upper"]) == (5100, 4700, 5100)
    assert result["error_percent"] == near(2, 1e-6)
    result = await tools.ok("calc_resistor", action="nearest", target=4900, exclude=[4700])
    assert (result["value"], result["lower"]) == (5100, 4300)
    few = {"series": "E1", "decades": {"min": 0, "max": 0}, "exclude": [1]}
    await refused(tools, "calc_resistor", "no_candidates", action="nearest", target=1, **few)


async def test_scn_sc_inv_calc_012(tools: Tools) -> None:
    search = {"action": "eseries_combo", "target": 1234}
    result = await tools.ok("calc_resistor", **search, max_parts=2, limit=2)
    first, second = result["solutions"]
    assert first["topology"] == "parallel"
    assert first["parts"] == [1300, 24000]
    assert first["expression"] == "1.3k ∥ 24k"
    assert abs(first["value"] - 1233.20) < 0.01
    assert abs(first["error_percent"] + 0.0647) < 0.001
    assert second["topology"] == "series"
    assert second["parts"] == [33, 1200]
    assert second["value"] == 1233
    result = await tools.ok("calc_resistor", **search, max_parts=4, series="E192")
    assert codes(result) == ["search_narrowed"]
    assert result["solutions"][0]["error_percent"] == 0
    result = await tools.ok("calc_resistor", **search, max_parts=3, topologies=["mixed"])
    assert {s["topology"] for s in result["solutions"]} == {"mixed"}


async def test_scn_sc_inv_calc_013(tools: Tools) -> None:
    search = {"action": "divider", "total_min": 10000, "total_max": 20000, "limit": 2}
    result = await tools.ok("calc_resistor", **search, vin=5, vout=3.3)
    first, second = result["solutions"]
    assert (first["r1"], first["r2"]) == (4700, 9100)
    assert abs(first["vout"] - 3.2971) < 1e-5
    # The scenario's -0.290 and -0.330 are the errors in volts x 100. A-CALC-04 defines the error
    # relative to the target, and that is what is returned.
    assert abs(first["error_percent"] + 0.0878) < 0.001
    assert (second["r1"], second["r2"]) == (6200, 12000)
    assert abs(second["error_percent"] + 0.0999) < 0.001
    result = await tools.ok("calc_resistor", **search, ratio=0.66)
    assert result["solutions"][0]["r1"] == 4700
    assert result["solutions"][0]["vout"] is None
    await refused(tools, "calc_resistor", action="divider", ratio=1.2)
    await refused(tools, "calc_resistor", "missing", action="divider", vin=5)
    await refused(tools, "calc_resistor", action="divider", vin=3, vout=5)


async def test_scn_sc_inv_calc_014(tools: Tools) -> None:
    async def encode(**args: Any) -> list[str]:
        return (await tools.ok("calc_resistor", action="color_code_encode", **args))["bands"]

    async def decode(*colors: str) -> dict[str, Any]:
        return await tools.ok("calc_resistor", action="color_code_decode", colors=list(colors))

    bands = await encode(target=4700, tolerance_percent=5, bands=4)
    assert bands == ["yellow", "violet", "red", "gold"]
    result = await decode("brown", "black", "orange", "gold")
    assert (result["value"], result["tolerance_percent"]) == (10000, 5)
    assert {"E3", "E6", "E12", "E24"} <= set(result["in_series"])
    result = await decode("brown", "black", "black", "red", "brown")
    assert (result["value"], result["tolerance_percent"]) == (10000, 1)
    encode_4 = {"action": "color_code_encode", "bands": 4}
    await refused(tools, "calc_resistor", "not_representable", **encode_4, target=4750)
    await refused(
        tools, "calc_resistor", "not_representable", **encode_4, target=47, tolerance_percent=3
    )

    for target, count in ((0.47, 4), (1, 4), (4.75, 5), (91e9, 4), (988e3, 6)):
        result = await decode(*await encode(target=target, bands=count))
        assert result["value"] == target
        assert result["temperature_coefficient_ppm"] == (100 if count == 6 else None)
    assert (await decode("red", "red", "red"))["tolerance_percent"] == 20
    for colors in (["mauve", "red", "red"], ["gold", "red", "red"]):
        error = await tools.fail("calc_resistor", action="color_code_decode", colors=colors)
        assert (error["reason"], error["field"]) == ("unknown_color", "colors.0")


THREE: dict[str, Any] = {"type": "three_terminal", "vref": 1.25, "iadj": 50e-6}


async def test_scn_sc_inv_calc_015(tools: Tools) -> None:
    result = await tools.ok("calc_regulator", **THREE, solve="vout", r1=240, r2=720)
    assert result["vout"] == near(5.0360, 0.01)
    assert result["snapped"] is False
    result = await tools.ok("calc_regulator", **THREE, solve="r2", vout=3.3, r1=240)
    assert result["r2"] == near(389.857, 0.01)
    assert result["vout"] == near(3.3, 1e-6)
    result = await tools.ok("calc_regulator", **THREE, solve="r2", vout=3.3, r1=240, series="E24")
    assert result["r2"] == 390
    assert result["snapped"] is True
    assert result["vout"] == near(3.30075, 0.001)
    assert abs(result["error_percent"] - 0.0227) < 0.001
    result = await tools.ok("calc_regulator", **THREE, solve="r1", vout=3.3, r2=389.8568)
    assert result["r1"] == near(240, 0.001)


async def test_scn_sc_inv_calc_016(tools: Tools) -> None:
    tolerances = {"vref_tolerance_percent": 1, "resistor_tolerance_percent": 1}
    result = await tools.ok("calc_regulator", solve="vout", vref=1.25, r1=240, r2=390, **tolerances)
    assert result["vout"] == near(3.28125, 0.01)
    assert result["vout_min"] == near(3.20862, 0.01)
    assert result["vout_max"] == near(3.35551, 0.01)
    await refused(tools, "calc_regulator", solve="r1", vout=1.0, vref=1.25, r2=1000)
    await refused(tools, "calc_regulator", "missing", solve="r1", vout=5, vref=1.25)
    await refused(
        tools, "calc_regulator", "target_unreachable", **THREE, solve="r1", vout=1.3, r2=10000
    )


async def attenuator(tools: Tools, topology: str, **args: Any) -> tuple[dict[str, Any], list[Any]]:
    result = await tools.ok("calc_attenuator", topology=topology, **args)
    return result, [r["value"] for r in result["resistors"]]


async def test_scn_sc_inv_calc_017(tools: Tools) -> None:
    for topology, expected in (
        ("pi", [96.25, 96.25, 71.15]),
        ("tee", [25.97, 25.97, 35.14]),
        ("bridged_tee", [50, 50, 108.11, 23.12]),
    ):
        result, values = await attenuator(tools, topology, attenuation_db=10, z_in=50)
        assert values == near_all(expected, 0.05)
        assert result["actual_attenuation_db"] == near(10, 1e-6)
    result, values = await attenuator(tools, "resistive_splitter", z_in=50)
    assert values == near_all([50 / 3] * 3, 0.05)
    assert result["actual_attenuation_db"] == near(6.021, 0.05)


def near_all(values: list[float], percent: float) -> Any:
    return pytest.approx(values, rel=percent / 100)  # pyright: ignore[reportUnknownMemberType]


async def test_scn_sc_inv_calc_018(tools: Tools) -> None:
    step = {"z_in": 75, "z_out": 50}
    result, values = await attenuator(tools, "pi", attenuation_db=10, **step)
    assert result["min_attenuation_db"] == near(5.719, 0.05)
    assert values == near_all([207.43, 77.11, 87.14], 0.05)
    assert result["actual_attenuation_db"] == near(10, 1e-6)
    error = await refused(
        tools, "calc_attenuator", "target_unreachable", topology="pi", attenuation_db=3, **step
    )
    assert "5.72" in error["message"] or "5.719" in error["message"]
    await refused(
        tools, "calc_attenuator", topology="bridged_tee", attenuation_db=10, z_in=50, z_out=75
    )


async def test_attenuator_at_the_minimum_loss_and_its_power(tools: Tools) -> None:
    least = 20 * math.log10(math.sqrt(1.5) + math.sqrt(0.5))
    for z_in, z_out in ((75, 50), (50, 75)):
        ends = {"z_in": z_in, "z_out": z_out, "attenuation_db": least}
        result, values = await attenuator(tools, "pi", **ends, input_power_w=1)
        assert codes(result) == ["resistor_open"]
        assert values.count(None) == 1
        assert result["actual_attenuation_db"] == near(least, 1e-4)
        result, _ = await attenuator(tools, "tee", **ends)
        assert result["actual_attenuation_db"] == near(least, 1e-4)
    for topology in ("pi", "tee", "bridged_tee"):
        result, _ = await attenuator(tools, topology, attenuation_db=10, input_power_w=2)
        lost = sum(r["dissipation_w"] for r in result["resistors"])
        assert lost == near(2 * 0.9, 1e-6)  # a tenth of the power reaches the load
    result, _ = await attenuator(tools, "resistive_splitter", input_power_w=1)
    assert sum(r["dissipation_w"] for r in result["resistors"]) == near(0.5, 1e-6)


# Propagation and tables


async def test_scn_sc_inv_calc_021(tools: Tools) -> None:
    async def wave(**args: Any) -> dict[str, Any]:
        return await tools.ok("calc_propagation", mode="wavelength", **args)

    result = await wave(frequency=1e9, er=4)
    assert result["wavelength_mm"] == near(149.896, 0.01)
    assert result["delay_ps_per_mm"] == near(6.6713, 0.01)
    result = await wave(frequency=2.4e9, er=1)
    assert result["wavelength_mm"] == near(124.914, 0.01)
    assert result["quarter_wavelength_mm"] == near(31.228, 0.01)
    assert result["period_ps"] == near(416.67, 0.01)
    result = await wave(frequency=1e9, velocity_factor=0.66, er=4)
    assert result["wavelength_mm"] == near(197.863, 0.01)
    assert codes(result) == ["input_ignored"]
    await refused(tools, "calc_propagation", mode="wavelength", frequency=1e9, velocity_factor=1.1)
    await refused(tools, "calc_propagation", "missing", mode="wavelength")


async def test_scn_sc_inv_calc_022(tools: Tools) -> None:
    er_eff = (await tools.ok("calc_transmission_line", **MICROSTRIP))["er_eff"]
    line = {"er_eff": er_eff, "frequency": 1e9}
    result = await tools.ok("calc_propagation", mode="delay", length=100, **line)
    assert result["delay_ps"] == near(588.86, 0.1)
    assert result["electrical_length_deg"] == near(211.99, 0.1)
    result = await tools.ok("calc_propagation", mode="length", delay_ps=588.86, **line)
    assert result["length"] == near(100, 0.1)


async def lookup(tools: Tools, table: str, **args: Any) -> dict[str, Any]:
    return await tools.ok("lookup_reference_table", table=table, **args)


async def test_scn_sc_inv_calc_023(tools: Tools) -> None:
    row = (await lookup(tools, "wire_gauge", gauge=24))["result"]
    expected = {"diameter_mm": 0.51056, "area_mm2": 0.20473, "area_cmil": 404.04}
    for name, value in (expected | {"resistance_ohm_per_km_20c": 84.21}).items():
        assert row[name] == near(value, 0.05), name
    rows = (await lookup(tools, "wire_gauge", gauge={"min": -3, "max": 0}))["rows"]
    assert [r["label"] for r in rows] == ["0000", "000", "00", "0"]
    assert rows[0]["diameter_mm"] == near(11.684, 0.01)
    assert rows[3]["diameter_mm"] == near(8.2515, 0.01)
    rows = (await lookup(tools, "wire_gauge"))["rows"]
    assert [r["awg"] for r in rows] == list(range(-3, 41))
    assert abs(rows[39]["diameter_mm"] - 0.127) < 1e-9


def install(tools: Tools, name: str, rows: list[dict[str, Any]]) -> Path:
    """Put a synthetic table in the user's folder, where it replaces the packaged one."""
    folder = tools.data_dir / "standards"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    source = {"standard": "IPC-2221B", "table": "Table 6-1"}
    path.write_text(json.dumps({"source": source, "rows": rows}))
    return path


async def test_scn_sc_inv_calc_024(
    tools: Tools, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"band": "0-300", "max_v": 300, "B2": 1.0},
        {"band": "301-500", "max_v": 500, "B2": 2.5},
    ]
    rows.append({"band": ">500", "max_v": None, "B2": 0.005})
    path = install(tools, "ipc2221b_spacing", rows)
    result = await lookup(tools, "electrical_spacing", voltage=400, category="B2")
    assert (result["result"]["band"], result["result"]["min_spacing_mm"]) == ("301-500", 2.5)
    assert (result["source"]["standard"], result["source"]["table"]) == ("IPC-2221B", "Table 6-1")
    result = await lookup(tools, "electrical_spacing", voltage=700, category="B2")
    assert result["result"]["min_spacing_mm"] == near(3.5, 1e-6)
    path.write_text("[")
    error = await tools.fail("lookup_reference_table", table="electrical_spacing")
    assert (error["kind"], error["reason"]) == ("invalid_configuration", "malformed_json")
    path.unlink()
    monkeypatch.setattr(standards, "PACKAGED", tmp_path / "standards")
    result = await lookup(tools, "electrical_spacing", voltage=400, category="B2")
    assert result["rows"] == []
    assert codes(result) == ["table_data_missing"]


async def test_scn_sc_inv_calc_025(tools: Tools) -> None:
    metals = (("gold", 0.0), ("nickel", 0.30), ("zinc", 1.25))
    install(tools, "galvanic_series", [{"metal": m, "anodic_index_v": v} for m, v in metals])
    install(tools, "board_classes", [{"class": c, "key_minima": {"ring": int(c)}} for c in "123"])
    result = await lookup(tools, "galvanic_series", metals=["gold", "nickel"], environment="normal")
    pair = result["result"]
    assert (pair["delta_v"], pair["limit_v"], pair["compatible"]) == (0.30, 0.25, False)
    result = await lookup(
        tools, "galvanic_series", metals=["nickel", "zinc"], environment="controlled"
    )
    pair = result["result"]
    assert (pair["delta_v"], pair["limit_v"], pair["compatible"]) == (0.95, 0.50, False)
    error = await refused(
        tools, "lookup_reference_table", table="galvanic_series", metals=["gold", "unobtainium"]
    )
    assert "unobtainium" in error["message"]
    result = await lookup(tools, "board_classes", **{"class": "3"})
    assert result["rows"] == [{"class": "3", "key_minima": {"ring": 3}}]


async def test_packaged_tables(tools: Tools) -> None:
    result = await lookup(tools, "electrical_spacing")
    assert len(result["rows"]) == 10
    assert result["warnings"] == []
    assert [c["name"] for c in result["columns"]] == list(result["rows"][0])
    for voltage, band in ((0, "0-15"), (15, "0-15"), (15.5, "16-30"), (500, "301-500")):
        result = await lookup(tools, "electrical_spacing", voltage=voltage)
        assert result["result"]["band"] == band
    result = await lookup(tools, "electrical_spacing", voltage=600, category="B1")
    assert result["result"]["min_spacing_mm"] == near(0.5, 1e-6)
    await refused(tools, "lookup_reference_table", table="electrical_spacing", voltage=-1)

    result = await lookup(
        tools, "galvanic_series", metals=["Gold", "aluminum, 2000 series wrought"]
    )
    assert result["result"]["delta_v"] == 0.75
    assert codes(result) == ["table_incomplete"]
    result = await lookup(tools, "board_classes")
    assert [r["class"] for r in result["rows"]] == ["1", "2", "3"]
    assert codes(result) == ["table_incomplete"]


def test_every_packaged_table_states_its_source_and_checks() -> None:
    for path in standards.PACKAGED.glob("*.json"):
        data = json.loads(path.read_text("utf-8"))
        assert {"standard", "edition", "table"} <= set(data["source"]), path.name
        assert data["verification"]["method"], path.name
        assert data["verification"]["consulted"], path.name
