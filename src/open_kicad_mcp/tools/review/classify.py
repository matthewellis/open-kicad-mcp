# SPDX-License-Identifier: Apache-2.0
"""What nets, pins and parts are, judged by their names and values (A-REV-02)."""

from __future__ import annotations

import re

_MARKER = re.compile(r"~\{([^}]*)\}")
_GROUND = {
    *("GND", "GNDA", "GNDD", "AGND", "DGND", "PGND", "SGND", "GNDPWR"),
    *("VSS", "VSSA", "0", "EARTH"),
}
_POWER = re.compile(r"\+|V\+|VCC|VDD|VBUS|VBAT|VIN|VSYS|VREF|\d+V\d*$")
_POWER_PIN = re.compile(r"VCC|VDD|VBUS|VIN|V\+|VCAP|VREF|AVCC|AVDD|DVCC|DVDD|\dV|.*(PWR|POWER)")
_PREFIX = re.compile(r"[^\d?]*")
_TEST_POINT = re.compile(r"TEST_?POINT", re.IGNORECASE)
# 10u, 10uF, 10 µF, 1F: a plain number says nothing about its unit, so it is not read.
_PLAIN = re.compile(r"\s*(\d+(?:\.\d+)?|\.\d+)\s?(?:([pnuµμm])F?|(F))(?![^\W_]|\.)", re.IGNORECASE)
_RKM = re.compile(r"\s*(\d*)([pnuµμm])(\d+)F?(?![^\W_]|\.)", re.IGNORECASE)
_MICROFARADS = {"p": 1e-6, "n": 1e-3, "u": 1.0, "µ": 1.0, "μ": 1.0, "m": 1e3}


def plain(name: str) -> str:
    """A net or pin name in capitals, without its sheet path and overbar marks."""
    return _MARKER.sub(r"\1", name.rsplit("/", 1)[-1]).replace("~", "").strip().upper()


def is_ground(net: str) -> bool:
    name = plain(net)
    return name in _GROUND or name.startswith(("GND", "VSS"))


def is_power_name(net: str) -> bool:
    """A name that supplies have. Ground names are not among them."""
    return not is_ground(net) and _POWER.match(plain(net)) is not None


def is_power_pin_name(pin: str) -> bool:
    return _POWER_PIN.match(plain(pin)) is not None


def prefix(reference: str) -> str:
    match = _PREFIX.match(reference)
    return match[0] if match else ""


def is_capacitor(reference: str) -> bool:
    return prefix(reference) == "C"


def is_resistor(reference: str) -> bool:
    return prefix(reference) in ("R", "RN")


def is_ic(reference: str) -> bool:
    return prefix(reference).startswith(("U", "IC"))


def is_test_point(reference: str, value: str) -> bool:
    return prefix(reference) == "TP" or _TEST_POINT.search(value) is not None


def is_active_low(pin: str) -> bool:
    """Whether the name itself says that low is the active level."""
    name = plain(pin)
    return (
        "~" in pin
        or pin.lstrip().startswith(("/", "n"))
        or name.endswith(("_N", "#", "_B"))
        or name in ("NRST", "RSTN", "MCLR", "XRES")
    )


def is_reset(pin: str) -> bool:
    # A slash leads an active-low name, or separates the functions of one pin.
    functions = [plain(part).rstrip("#") for part in pin.split("/")]
    for name in functions:
        if "OUT" in name:
            return False
    return any(
        re.fullmatch(r"N?(RESET.*|RST|MCLR|XRES)(_?[NB])?", name) is not None for name in functions
    )


def microfarads(value: str) -> float | None:
    """The capacitance at the start of a value such as ``10uF 16V X5R`` or ``4u7``."""
    match = rkm = _RKM.match(value)
    if match is None and (match := _PLAIN.match(value)) is None:
        return None
    if match[2] == "M":  # mega, so not a capacitance
        return None
    if rkm:
        return float(f"{rkm[1] or 0}.{rkm[3]}") * _MICROFARADS[rkm[2].lower()]
    return float(match[1]) * (_MICROFARADS[match[2].lower()] if match[2] else 1e6)
