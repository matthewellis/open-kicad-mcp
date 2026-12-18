# SPDX-License-Identifier: Apache-2.0
"""Values and package keys (A-PRT-05)."""

from __future__ import annotations

import pytest

from open_kicad_mcp.providers.packages import footprint_hints, parse_package
from open_kicad_mcp.providers.values import Quantity, Unit, parse_description, parse_value


@pytest.mark.parametrize(
    ("text", "magnitude", "unit"),
    [
        ("100nF", 1e-7, "F"),
        ("0.1uF", 1e-7, "F"),
        ("0.1 µF", 1e-7, "F"),
        ("4u7F", 4.7e-6, "F"),
        ("100nF/50V", 1e-7, "F"),
        ("10k", 1e4, "Ω"),
        ("10K", 1e4, "Ω"),
        ("4k7", 4700, "Ω"),
        ("2R2", 2.2, "Ω"),
        ("0R", 0, "Ω"),
        ("5mΩ", 0.005, "Ω"),
        ("1 kOhm", 1000, "Ω"),
        ("1M", 1e6, "Ω"),
        ("4.7uH", 4.7e-6, "H"),
    ],
)
def test_values(text: str, magnitude: float, unit: str) -> None:
    value = parse_value(text)
    assert value is not None
    assert value.unit == unit
    assert value.magnitude == pytest.approx(magnitude)


@pytest.mark.parametrize(
    "text", ["", "1N4148", "2N7002", "LM358", "0402", "100", "100n", "3.3V", "R0402", "±10%"]
)
def test_not_values(text: str) -> None:
    assert parse_value(text) is None


@pytest.mark.parametrize(("text", "unit"), [("100n", "F"), ("4u7", "F"), ("100", "Ω")])
def test_a_footprint_can_give_the_unit(text: str, unit: Unit) -> None:
    value = parse_value(text, unit)
    assert value is not None
    assert value.unit == unit


def test_agreement() -> None:
    assert Quantity(1e-7, "F").agrees(Quantity(1.0005e-7, "F"))
    assert not Quantity(1e-7, "F").agrees(Quantity(1.01e-7, "F"))
    assert not Quantity(100, "F").agrees(Quantity(100, "Ω"))
    assert Quantity(0, "Ω").agrees(Quantity(0, "Ω"))


def test_descriptions() -> None:
    resistor = parse_description(
        "62.5mW Thick Film Resistors 50V ±100ppm/℃ ±1% 10kΩ 0402 -55℃~+155℃", "Resistors"
    )
    assert resistor.value == Quantity(10_000, "Ω")
    assert resistor.figures == {
        "W": (0.0625,),
        "V": (50,),
        "Ω": (10_000,),
        "%": (1,),
        "°C": (155,),
    }
    inductor = parse_description("100mΩ 1.2A 10uH ±20%")
    assert inductor.value == Quantity(1e-5, "H")
    transistor = parse_description("30V 5.8A 35mΩ@10V 1/4W")
    assert transistor.figures["V"] == (30,)
    assert transistor.figures["W"] == (0.25,)
    assert parse_description("NOR flash 128M SPI").value is None
    assert parse_description("4.7K ±5%", "Chip Resistor").value == Quantity(4700, "Ω")


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Capacitor_SMD:C_0402_1005Metric", "chip-0402"),
        ("Resistor_SMD:R_0201_0603Metric", "chip-0201"),
        ("C_1206_3216Metric_Pad1.33x1.80mm_HandSolder", "chip-1206"),
        ("R0603", "chip-0603"),
        ("LED0603", "chip-0603"),
        ("0805", "chip-0805"),
        ("Package_TO_SOT_SMD:SOT-23", "sot-23-3"),
        ("SOT-23-3L", "sot-23-3"),
        ("SOT-23(TO-236)", "sot-23-3"),
        ("SOT-23-5", "sot-23-5"),
        ("SOT-23-5L", "sot-23-5"),
        ("SOT-223-3_TabPin2", "sot-223-3"),
        ("SOD-123FL", "sod-123fl"),
        ("Diode_SMD:D_SOD-123", "sod-123"),
        ("Diode_SMD:D_SMA", "sma"),
        ("SMA(DO-214AC)", "sma"),
        ("TO-252-2(DPAK)", "to-252-2"),
        ("SOIC-8_3.9x4.9mm_P1.27mm", "soic-8-3.9x4.9mm-p1.27mm"),
        ("SOIC-8_4.9x3.9x1.27P", "soic-8-3.9x4.9mm-p1.27mm"),
        ("SOIC-8-1EP_3.9x4.9mm_P1.27mm_EP2.29x3mm", "soic-8-ep-3.9x4.9mm-p1.27mm"),
        ("QFN-32-1EP_5x5mm_P0.5mm_EP3.45x3.45mm", "qfn-32-5x5mm-p0.5mm"),
        ("QFN-32(5x5)", "qfn-32-5x5mm"),
        ("LQFP-48_7x7mm_P0.5mm", "lqfp-48-7x7mm-p0.5mm"),
        ("BGA-256_17.0x17.0mm_Layout16x16_P1.0mm", "bga-256-17x17mm-p1mm"),
    ],
)
def test_package_keys(text: str, key: str) -> None:
    package = parse_package(text)
    assert package is not None
    assert package.key == key
    assert parse_package(key) == package


@pytest.mark.parametrize(
    "text",
    [
        "",
        "DIP-8",
        "R_Array_Convex_4x0603",
        "0603x4",
        "Connector_Coaxial:SMA_Amphenol_132203-12_Horizontal",
        "SMD,2.5x2mm",
    ],
)
def test_unknown_packages(text: str) -> None:
    assert parse_package(text) is None


@pytest.mark.parametrize(
    ("a", "b", "match"),
    [
        ("SOT-23", "SOT-23-5", "different"),
        ("SOT-23", "SOT-223", "different"),
        ("R_0402_1005Metric", "0402", "equal"),
        ("0402", "0603", "different"),
        ("SOIC-8_3.9x4.9mm_P1.27mm", "SOIC-8", "partial"),
        ("SOIC-8_3.9x4.9mm_P1.27mm", "SOIC-8_5.3x5.3mm_P1.27mm", "different"),
        ("SSOP-8", "VSSOP-8", "different"),
        ("SOIC-8-EP", "SOIC-8", "different"),
    ],
)
def test_package_comparison(a: str, b: str, match: str) -> None:
    first, second = parse_package(a), parse_package(b)
    assert first is not None
    assert second is not None
    assert first.compare(second) == second.compare(first) == match


def test_footprint_hints() -> None:
    def hints(package: str, category: str = "") -> list[str]:
        return footprint_hints(parse_package(package), category)

    assert hints("0603", "Resistors") == ["Resistor_SMD:R_0603_1608Metric"]
    assert hints("0603", "Capacitors") == ["Capacitor_SMD:C_0603_1608Metric"]
    assert hints("0603", "Light Emitting Diodes (LED)") == ["LED_SMD:LED_0603_1608Metric"]
    assert hints("0603", "Filters") == []
    assert hints("2512", "Capacitors") == []
    assert hints("SOT-23-5") == ["Package_TO_SOT_SMD:SOT-23-5"]
    assert hints("SOT-23") == ["Package_TO_SOT_SMD:SOT-23"]
    assert hints("SOIC-8") == []
    assert hints("unknown") == []
    assert hints("SOIC-8_4.9x3.9x1.27P") == ["Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"]
