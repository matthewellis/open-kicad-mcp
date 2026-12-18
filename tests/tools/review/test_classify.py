# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import pytest

from open_kicad_mcp.tools.review import classify


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("10u", 10),
        ("10uF", 10),
        ("10µF 16V", 10),
        ("10 uF", 10),
        ("100nF/50V", 0.1),
        ("4u7", 4.7),
        ("4u7 16V", 4.7),
        ("n47", 0.00047),
        ("22p", 0.000022),
        ("1F", 1e6),
        ("2.2uF_0603", 2.2),
        # Nothing says what these mean.
        ("0.1", None),
        ("100", None),
        ("4M7", None),
        ("big", None),
        ("", None),
        ("10k", None),
        ("16V 10uF", None),
    ],
)
def test_microfarads(text: str, expected: float | None) -> None:
    found = classify.microfarads(text)
    assert found == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize("net", ["GND", "/PSU/AGND", "GNDREF", "VSS", "vssa", "0", "Earth"])
def test_ground(net: str) -> None:
    assert classify.is_ground(net)
    assert not classify.is_power_name(net)


@pytest.mark.parametrize("net", ["+3V3", "/PSU/VDD_IO", "VBUS", "3V3", "5V", "1V8", "V+", "+12V"])
def test_power(net: str) -> None:
    assert classify.is_power_name(net)


@pytest.mark.parametrize("net", ["SDA", "/CTRL/EN", "Net-(U1-VDD)", "3V3_EN", "RESET", "10K"])
def test_not_power(net: str) -> None:
    assert not classify.is_power_name(net)


def test_references() -> None:
    assert classify.is_capacitor("C12")
    assert not any(map(classify.is_capacitor, ["CN1", "CON2", "TC1", "U1"]))
    assert all(map(classify.is_resistor, ["R1", "RN4"]))
    assert not classify.is_resistor("RV1")
    assert classify.is_test_point("TP3", "")
    assert classify.is_test_point("J1", "TestPoint")
    assert not classify.is_test_point("T1", "1uF")


@pytest.mark.parametrize(
    "pin", ["RESET", "~{RESET}", "nRESET", "NRST", "/RST", "RST_N", "RSTN", "~{MCLR}/VPP", "XRES"]
)
def test_reset_pins(pin: str) -> None:
    assert classify.is_reset(pin)


@pytest.mark.parametrize("pin", ["RESET_OUT", "~{RESETOUT}", "BURST", "FIRST", "PRESET", "SDA"])
def test_other_pins(pin: str) -> None:
    assert not classify.is_reset(pin)


def test_active_low() -> None:
    assert all(map(classify.is_active_low, ["~{RST}", "nRESET", "RST_N", "/RESET", "NRST"]))
    assert not any(map(classify.is_active_low, ["RESET", "RST"]))
