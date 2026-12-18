# SPDX-License-Identifier: Apache-2.0
"""Component values and ratings in text such as ``100nF 50V X7R`` (A-PRT-05)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

Unit = Literal["F", "H", "Ω", "V", "A", "W", "Hz", "%", "°C"]
#: Two values agree when they differ by less than this fraction.
AGREEMENT = 0.001

_PREFIX = {"p": -12, "n": -9, "u": -6, "m": -3, "": 0, "k": 3, "M": 6, "G": 9}
_SPELLING = str.maketrans({"µ": "u", "μ": "u", "Ω": "Ω", "℃": "°C"})
_UPPER = {"P": "p", "N": "n", "U": "u", "K": "k"}

# A value does not start inside a word or a number, nor after "@", which marks a test condition.
_START = r"(?<![\w.@])"
_END = r"(?![\w.])"
_PREFIXES = "[pnumkMGPNUK]"
_UNITS = r"(?:Hz|[Oo]hms?|OHMS?|[FHΩRVAW])"
_NUMBER = r"(?:(?:0|[1-9]\d*)(?:\.\d+)?|\.\d+)"
_VALUE = re.compile(
    rf"{_START}(?:"
    rf"(?P<over>\d+)/(?P<under>[1-9]\d*)W"
    # 4k7, 2R2, 0R01: the letter stands for the decimal point
    rf"|(?P<whole>0|[1-9]\d*)(?P<point>[pnumkMGKR])(?P<part>\d{{1,3}})(?P<unit2>{_UNITS})?"
    rf"|(?P<number>{_NUMBER})"
    rf"(?:\ ?(?P<prefix>{_PREFIXES}?)(?P<unit>{_UNITS})|(?P<bare>{_PREFIXES}?))"
    rf"){_END}(?!%)"
)
_TOLERANCE = re.compile(r"(?:±|\+/-)\s?(\d+(?:\.\d+)?)%")
_TEMPERATURE = re.compile(r"(?<![\w.])([-+]?\d+(?:\.\d+)?)\s?°C(?!\w)")
PRIMARY: tuple[Unit, ...] = ("F", "H", "Ω")


@dataclass(frozen=True)
class Quantity:
    magnitude: float
    unit: Unit

    def agrees(self, other: Quantity) -> bool:
        largest = max(abs(self.magnitude), abs(other.magnitude))
        difference = abs(self.magnitude - other.magnitude)
        return self.unit == other.unit and (largest == 0 or difference < AGREEMENT * largest)


@dataclass(frozen=True)
class Ratings:
    """What a catalogue description states."""

    #: The capacitance, inductance or resistance.
    value: Quantity | None = None
    #: Every distinct figure per unit. Several figures mean the text does not say which applies.
    figures: dict[Unit, tuple[float, ...]] = field(default_factory=dict[Unit, tuple[float, ...]])


def parse_value(text: str, assume: Unit | None = None) -> Quantity | None:
    """The capacitance, inductance or resistance a person wrote, such as ``4k7`` or ``0.1uF``.

    ``assume`` is the unit of a number without one; ``10k`` and ``1M`` are ohms regardless.
    """
    for quantity in _quantities(text, assume, bare=True):
        if quantity.unit in PRIMARY:
            return quantity
    return None


def parse_description(text: str, category: str = "") -> Ratings:
    # Only resistors leave the unit out: "128M" in a memory's description is not a resistance.
    resistor = "resistor" in category.lower()
    found: dict[Unit, list[float]] = {}
    for quantity in _quantities(text, None, bare=resistor):
        found.setdefault(quantity.unit, []).append(quantity.magnitude)
    spelled = text.translate(_SPELLING)
    found["%"] = [float(m[1]) for m in _TOLERANCE.finditer(spelled)]
    if temperatures := [float(m[1]) for m in _TEMPERATURE.finditer(spelled)]:
        # "-55°C~+125°C" is a range: the rating is its upper end.
        found["°C"] = [max(temperatures)]
    value = next((Quantity(found[u][0], u) for u in PRIMARY if u in found), None)
    return Ratings(value, {u: tuple(dict.fromkeys(v)) for u, v in found.items() if v})


def _quantities(text: str, assume: Unit | None, *, bare: bool) -> Iterator[Quantity]:
    for match in _VALUE.finditer(text.translate(_SPELLING)):
        part = match.groupdict()
        if part["over"]:
            yield Quantity(int(part["over"]) / int(part["under"]), "W")
            continue
        if part["whole"]:
            letter = part["point"]
            number = f"{part['whole']}.{part['part']}"
            prefix, unit = ("", "R") if letter == "R" else (letter, part["unit2"])
        else:
            number, unit = part["number"], part["unit"]
            prefix = (part["prefix"] if unit else part["bare"]) or ""
        prefix = _UPPER.get(prefix, prefix)
        resolved = _unit(unit) if unit else _bare_unit(prefix, assume) if bare else None
        if resolved:
            yield Quantity(float(f"{number}e{_PREFIX[prefix]}"), resolved)


def _unit(text: str) -> Unit:
    if text == "R" or text.lower().startswith("ohm"):
        return "Ω"
    return text  # pyright: ignore[reportReturnType]


def _bare_unit(prefix: str, assume: Unit | None) -> Unit | None:
    return "Ω" if prefix in ("k", "M") else assume
