# SPDX-License-Identifier: Apache-2.0
"""Package keys: one spelling for KiCad footprint names and catalogue packages (A-PRT-05)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from .values import Unit

CHIP_METRIC = {
    "0201": "0603",
    "0402": "1005",
    "0603": "1608",
    "0805": "2012",
    "1206": "3216",
    "1210": "3225",
    "1812": "4532",
    "2010": "5025",
    "2512": "6332",
}
_FROM_METRIC = {metric: code for code, metric in CHIP_METRIC.items()}

_METRIC = re.compile(r"(?<!\d)(\d{4})METRIC(?![A-Z0-9])")
# "4X0402" and "0603X4" are arrays, which do not fit a single part's pads.
_CHIP = re.compile(
    r"(?:(?<![A-Z0-9])|(?<![A-Z0-9])(?:LED|FB|[RCLDF]))(" + "|".join(CHIP_METRIC) + r")(?![A-Z0-9])"
)
_NAMED = re.compile(r"(?<![A-Z0-9])(SOT|SOD|TO)-?(\d+)(FL|HE|F|W)?(?![A-Z])(?:-(\d+)L?(?![\dX.]))?")
_LEADED = re.compile(
    r"(?<![A-Z0-9])([A-Z]{0,3}(?:SOIC|SOP|QFP|QFN|DFN|BGA))(?![A-Z])-?(?:(\d+)L?(?![\dX.]))?"
)
# SMA is also a coaxial connector, so only the diode spellings count.
_DIODE = re.compile(r"(?:^|[(,\s])(?:D_)?(SM[ABC])(?=$|[(),\s]|_HANDSOLDERING)")
_EXPOSED = re.compile(r"-\d*EP(?![A-Z0-9.])")
_SIZE = re.compile(
    r"(?<![A-Z0-9.])(\d+(?:\.\d+)?)X(\d+(?:\.\d+)?)(?:X(\d+(?:\.\d+)?)P)?(?:X[\d.]+)?(?:MM)?(?![A-Z\d])"
)
_PITCH = re.compile(r"(?<![A-Z0-9])P(\d+(?:\.\d+)?)(?:MM)?(?![A-Z\d])")
_NO_LEADS = ("QFN", "DFN", "BGA")

Match = Literal["equal", "partial", "different"]


@dataclass(frozen=True)
class Package:
    family: str
    pins: int | None = None
    #: A heat pad. Left out for leadless packages, which nearly always have one.
    exposed: bool = False
    size: tuple[float, float] | None = None
    pitch: float | None = None

    @property
    def key(self) -> str:
        parts = [self.family]
        if self.pins is not None:
            parts.append(str(self.pins))
        if self.exposed:
            parts.append("ep")
        if self.size:
            parts.append(f"{self.size[0]:g}x{self.size[1]:g}mm")
        if self.pitch:
            parts.append(f"p{self.pitch:g}mm")
        return "-".join(parts)

    def compare(self, other: Package) -> Match:
        """``partial`` when nothing contradicts, but only one of the two states a detail."""
        if self == other:
            return "equal"
        if self.family != other.family or self.exposed != other.exposed:
            return "different"
        for mine, theirs in (
            (self.pins, other.pins),
            (self.size, other.size),
            (self.pitch, other.pitch),
        ):
            if mine is not None and theirs is not None and mine != theirs:
                return "different"
        return "partial"


@lru_cache(maxsize=16384)
def parse_package(text: str) -> Package | None:
    """Read a footprint lib id, a catalogue package or a package key."""
    name = text.rpartition(":")[2].strip().upper()
    if match := _NAMED.search(name):
        family = f"{match[1]}-{match[2]}{match[3] or ''}".lower()
        pins = int(match[4]) if match[4] else 3 if family == "sot-23" else None
        return Package(family, pins)
    if match := _DIODE.search(name):
        return Package(match[1].lower())
    if match := _LEADED.search(name):
        rest = name[match.end() :]
        size = _SIZE.search(rest)
        pitch = _PITCH.search(rest)
        pitch_text = pitch[1] if pitch else size[3] if size else None
        return Package(
            family=match[1].lower(),
            pins=int(match[2]) if match[2] else None,
            exposed=not match[1].endswith(_NO_LEADS) and bool(_EXPOSED.search(rest)),
            # The two sources disagree on which side comes first.
            size=_sides(size[1], size[2]) if size else None,
            pitch=float(pitch_text) if pitch_text else None,
        )
    if "ARRAY" in name:
        return None
    if (match := _METRIC.search(name)) and (code := _FROM_METRIC.get(match[1])):
        return None if re.search(r"\dX" + code, name) else Package(f"chip-{code}")
    if match := _CHIP.search(name):
        return Package(f"chip-{match[1]}")
    return None


def _sides(a: str, b: str) -> tuple[float, float]:
    short, long = sorted((float(a), float(b)))
    return short, long


def footprint_unit(footprint: str) -> Unit | None:
    """What a number without a unit means for a chip footprint, such as ``R_0402_1005Metric``."""
    match = re.match(r"([RCL])_", footprint.rpartition(":")[2])
    units: dict[str, Unit] = {"R": "Ω", "C": "F", "L": "H"}
    return units[match[1]] if match else None


#: Footprints in KiCad's own libraries, checked against KiCad 9 and 10 by the tests.
STOCK_FOOTPRINTS = (
    *(
        f"Package_TO_SOT_SMD:{name}"
        for name in (
            *("SOT-23", "SOT-23-5", "SOT-23-6", "SOT-23-8", "SOT-223", "SOT-89-3", "SOT-89-5"),
            *("TO-252-2", "TO-263-2"),
        )
    ),
    *(
        f"Package_SO:{name}"
        for name in (
            "SOIC-8_3.9x4.9mm_P1.27mm",
            "SOIC-8_5.3x5.3mm_P1.27mm",
            "SOIC-14_3.9x8.7mm_P1.27mm",
            "SOIC-16_3.9x9.9mm_P1.27mm",
            "MSOP-8_3x3mm_P0.65mm",
            "MSOP-10_3x3mm_P0.5mm",
            "SSOP-16_3.9x4.9mm_P0.635mm",
            "SSOP-20_5.3x7.2mm_P0.65mm",
            "SSOP-28_5.3x10.2mm_P0.65mm",
            "TSSOP-8_4.4x3mm_P0.65mm",
            "TSSOP-14_4.4x5mm_P0.65mm",
            "TSSOP-16_4.4x5mm_P0.65mm",
            "TSSOP-20_4.4x6.5mm_P0.65mm",
            "TSSOP-28_4.4x9.7mm_P0.65mm",
        )
    ),
)
_BY_KEY = {p.key: name for name in STOCK_FOOTPRINTS if (p := parse_package(name))}


def footprint_hints(package: Package | None, category: str) -> list[str]:
    if package is None:
        return []
    if not package.family.startswith("chip-"):
        hint = _BY_KEY.get(package.key)
        return [hint] if hint else []
    code = package.family.removeprefix("chip-")
    text = category.lower()
    if "resistor" in text:
        library, letter = "Resistor_SMD", "R"
    elif "capacitor" in text and code not in ("2010", "2512"):
        library, letter = "Capacitor_SMD", "C"
    elif re.search(r"\bled\b|light emitting", text):
        library, letter = "LED_SMD", "LED"
    else:
        return []
    return [f"{library}:{letter}_{code}_{CHIP_METRIC[code]}Metric"]
