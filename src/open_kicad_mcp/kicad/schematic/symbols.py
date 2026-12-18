# SPDX-License-Identifier: Apache-2.0
"""Placed symbols and where their pins are on the sheet (A-SCH-04).

Sheet points are exact integers in KiCad's schematic unit, 0.0001 mm. ``mm`` converts back.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from functools import cached_property
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..sexpr import Atom, Node
from .hierarchy import node_property, unescape

#: x and y in units of 0.0001 mm.
Point: TypeAlias = tuple[int, int]
UNITS_PER_MM = 10_000

_STACKED = re.compile(r"\[([^\[\]]+)\]")
_RANGE = re.compile(r"(.*?)(\d+)-(?:\1)?(\d+)")
_MAX_STACKED = 1000
_SUB_UNIT = re.compile(r"_(\d+)_(\d+)\Z")


def to_units(text: str | float) -> int:
    try:
        value = Decimal(str(text)) * UNITS_PER_MM
        return int(value.to_integral_value(rounding=ROUND_HALF_EVEN))
    except (InvalidOperation, OverflowError, ValueError) as exc:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Expected a coordinate, found {text!r}.",
            reason="parse_failed",
        ) from exc


def mm(value: float) -> float:
    return value / UNITS_PER_MM


def node_point(node: Node | None, index: int = 0) -> Point:
    """The point in ``(at x y ...)``, ``(xy x y)`` and the like; (0, 0) when it is absent."""
    if node is None:
        return (0, 0)
    return (to_units(node.get(index, "0") or "0"), to_units(node.get(index + 1, "0") or "0"))


def is_set(node: Node, head: str) -> bool:
    """A flag such as ``(hide yes)`` or ``(hide)``, or the bare ``hide`` of older files."""
    flag = node.find(head)
    if flag is not None:
        return flag.get(0, "yes") != "no"
    return any(not a.quoted and a.value == head for a in node.atoms()[1:])


@dataclass(frozen=True)
class LibraryPin:
    """A pin as the symbol defines it. ``x`` and ``y`` are sheet units with +Y up."""

    number: str
    name: str
    type: str
    x: int
    y: int
    #: Points from the connection point toward the body.
    angle: int
    length: int
    hidden: bool
    unit: int
    style: int
    alternates: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True)
class SymbolDefinition:
    """An entry of ``lib_symbols``. Unit 0 and style 0 are shared by all units and styles."""

    name: str
    power: Literal["global", "local"] | None
    pins: tuple[LibraryPin, ...]
    #: Sets of pin numbers that the part joins inside (KiCad 10).
    jumpers: tuple[frozenset[str], ...] = ()


def read_definitions(sheet: Node) -> dict[str, SymbolDefinition]:
    library = sheet.find("lib_symbols")
    found: dict[str, SymbolDefinition] = {}
    for node in library.find_all("symbol") if library else ():
        name = node.get(0) or ""
        marker = node.find("power")
        power: Literal["global", "local"] | None = None
        if marker is not None:
            power = "local" if marker.get(0) == "local" else "global"
        pins: list[LibraryPin] = []
        for body in node.find_all("symbol"):
            match = _SUB_UNIT.search(body.get(0) or "")
            if match is not None:
                unit, style = int(match[1]), int(match[2])
                pins.extend(_library_pin(p, unit, style) for p in body.find_all("pin"))
        found[name] = SymbolDefinition(name, power, tuple(pins), _jumpers(node, pins))
    return found


def _jumpers(node: Node, pins: list[LibraryPin]) -> tuple[frozenset[str], ...]:
    groups = node.find("jumper_pin_groups")
    found = [
        # A group is a list of quoted numbers, so the first one is where a head would be.
        frozenset(c.value for c in group.children if isinstance(c, Atom))
        for group in (groups.nodes() if groups else ())
    ]
    if is_set(node, "duplicate_pin_numbers_are_jumpers"):
        counted = Counter(p.number for p in pins)
        found += [frozenset({number}) for number, count in counted.items() if count > 1]
    return tuple(found)


def _library_pin(node: Node, unit: int, style: int) -> LibraryPin:
    at = node.find("at")
    x, y = node_point(at)
    return LibraryPin(
        number=node.value_of("number") or "",
        name=_pin_name(node.value_of("name")),
        type=node.get(0) or "",
        x=x,
        y=y,
        angle=round(at.get_float(2, 0) or 0) % 360 if at else 0,
        length=to_units(node.value_of("length") or "0"),
        hidden=is_set(node, "hide"),
        unit=unit,
        style=style,
        alternates={a.get(0) or "": a.get(1) or "" for a in node.find_all("alternate")},
    )


def _pin_name(name: str | None) -> str:
    return "" if name is None or name == "~" else unescape(name)


def stacked_numbers(number: str) -> tuple[str, ...]:
    """Every pin that KiCad 10's ``[1,3-5]`` stands for, or just the number itself."""
    match = _STACKED.fullmatch(number)
    if match is None:
        return (number,)
    found: list[str] = []
    for written in match[1].split(","):
        part = written.strip()
        span = _RANGE.fullmatch(part)
        if span is None:
            found.append(part)
            continue
        first, last = int(span[2]), int(span[3])
        if not 0 <= last - first < _MAX_STACKED:
            return (number,)
        found.extend(f"{span[1]}{n}" for n in range(first, last + 1))
    return tuple(found)


@dataclass(frozen=True)
class PlacedPin:
    number: str
    name: str
    type: str
    at: Point
    #: Where a wire leaves the pin, on screen: 0 right, 90 up, 180 left, 270 down.
    outward: int
    hidden: bool
    length: int = 0
    #: How many pins before this one have the same number.
    repeat: int = 0


@dataclass(frozen=True)
class PlacedSymbol:
    node: Node
    uuid: str
    lib_id: str
    #: None when the sheet has no definition for it; its pins are then unknown.
    definition: SymbolDefinition | None
    at: Point
    rotation: int
    mirror: Literal["x", "y"] | None
    unit: int
    style: int
    #: Pins of the placed unit plus the shared ones, in library order.
    pins: tuple[PlacedPin, ...]

    @property
    def is_power(self) -> bool:
        """Power symbols and PWR_FLAG. They are drawing aids, not components."""
        return self.definition is not None and self.definition.power is not None

    def reference(self, project: str, uuid_path: str) -> str:
        """The designator in one use of the sheet."""
        return self._instance(project, uuid_path)[0]

    def instance_unit(self, project: str, uuid_path: str) -> int:
        return self._instance(project, uuid_path)[1]

    def _instance(self, project: str, uuid_path: str) -> tuple[str, int]:
        instances = self.node.find("instances")
        projects = [] if instances is None else list(instances.find_all("project"))
        # The path identifies the use. KiCad renames projects without updating this name.
        projects.sort(key=lambda p: p.get(0) != project)
        for entry in projects:
            for path in entry.find_all("path"):
                if path.get(0) == uuid_path:
                    unit = path.value_of("unit") or ""
                    reference = path.value_of("reference") or ""
                    return reference, int(unit) if unit.isdigit() else self.unit
        return self.stored_reference, self.unit

    @cached_property
    def stored_reference(self) -> str:
        return node_property(self.node, "Reference")

    @cached_property
    def stored_value(self) -> str:
        return node_property(self.node, "Value")


def read_symbols(sheet: Node) -> list[PlacedSymbol]:
    """Every symbol placed on a sheet, in file order."""
    definitions = read_definitions(sheet)
    return [_placed(node, definitions) for node in sheet.find_all("symbol")]


def _placed(node: Node, definitions: Mapping[str, SymbolDefinition]) -> PlacedSymbol:
    lib_id = node.value_of("lib_id") or ""
    # lib_name is written when the sheet's copy of the symbol differs from the library's.
    definition = definitions.get(node.value_of("lib_name") or lib_id)
    at = node.find("at")
    origin = node_point(at)
    rotation = round(at.get_float(2, 0) or 0) % 360 if at else 0
    mirrored = node.value_of("mirror")
    mirror: Literal["x", "y"] | None = "x" if mirrored == "x" else "y" if mirrored == "y" else None
    unit = _positive(node.value_of("unit"))
    style = _positive(node.value_of("body_style") or node.value_of("convert"))
    chosen = {
        pin.get(0): alternate
        for pin in node.find_all("pin")
        if (alternate := pin.value_of("alternate")) is not None
    }
    pins: list[PlacedPin] = []
    seen: Counter[str] = Counter()
    for pin in definition.pins if definition else ():
        if pin.unit not in (0, unit) or pin.style not in (0, style):
            continue
        name, kind = pin.name, pin.type
        alternate = chosen.get(pin.number)
        if alternate is not None and alternate in pin.alternates:
            name, kind = _pin_name(alternate), pin.alternates[alternate]
        x, y = transform((pin.x, -pin.y), rotation, mirror)
        pins.append(
            PlacedPin(
                number=pin.number,
                name=name,
                type=kind,
                at=(origin[0] + x, origin[1] + y),
                outward=_outward(pin.angle, rotation, mirror),
                hidden=pin.hidden,
                length=pin.length,
                repeat=seen[pin.number],
            )
        )
        seen[pin.number] += 1
    return PlacedSymbol(
        node=node,
        uuid=node.value_of("uuid") or "",
        lib_id=lib_id,
        definition=definition,
        at=origin,
        rotation=rotation,
        mirror=mirror,
        unit=unit,
        style=style,
        pins=tuple(pins),
    )


def transform(offset: Point, rotation: int, mirror: str | None) -> Point:
    """Turn an offset from the symbol origin (sheet axes, +Y down) with the symbol."""
    x, y = offset
    for _ in range(rotation // 90 % 4):
        x, y = y, -x
    return (x, -y) if mirror == "x" else (-x, y) if mirror == "y" else (x, y)


def _outward(angle: int, rotation: int, mirror: str | None) -> int:
    toward_body = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}[angle // 90 * 90]
    x, y = transform((-toward_body[0], -toward_body[1]), rotation, mirror)
    return {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}[(x, y)]


def _positive(text: str | None) -> int:
    return int(text) if text and text.isdigit() and int(text) > 0 else 1
