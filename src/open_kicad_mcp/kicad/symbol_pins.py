# SPDX-License-Identifier: Apache-2.0
"""The pin table of a symbol: edits, numbering, stacked numbers and CSV (A-INV-LIB-05, 06)."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorKind, OkmError
from .documents import new_uuid
from .libraries import Pin, natural_key, nearest, read_pin
from .library_edit import effects_node, pin_node
from .sexpr import Node, build, format_number, sym, to_atom
from .symbol_edit import SymbolBody, invalid

T = TypeVar("T")
PIN_TYPES = (
    *("input", "output", "bidirectional", "tri_state", "passive", "free", "unspecified"),
    *("power_in", "power_out", "open_collector", "open_emitter", "no_connect"),
)
PIN_STYLES = (
    *("line", "inverted", "clock", "inverted_clock", "input_low", "clock_low", "output_low"),
    *("edge_clock_high", "non_logic"),
)
MAX_STACK = 1000
TEXT_SIZE = 1.27


# Stacked numbers


def expand(number: str, where: str = "number") -> list[str]:
    """The pad numbers that a pin number stands for: ``[1-3,7]`` is 1, 2, 3 and 7."""

    def malformed(why: str) -> OkmError:
        return invalid(
            f"{number!r} is not a valid pin number: {why}",
            where,
            "malformed_stacked_number",
            hint="Write stacked pins as [1-3], [1,4,7] or [1-3,7].",
        )

    if not number.startswith("[") and not number.endswith("]"):
        return [number]
    if not re.fullmatch(r"\[[^\[\]]+\]", number):
        raise malformed("a list is in one pair of brackets.")
    found: list[str] = []
    for written in number[1:-1].split(","):
        part = written.strip()
        if span := re.fullmatch(r"([0-9]{1,9})-([0-9]{1,9})", part):
            first, last = int(span[1]), int(span[2])
            if first > last:
                raise malformed(f"the range {part} runs backwards.")
            if last - first >= MAX_STACK:
                raise malformed(f"a range holds at most {MAX_STACK} numbers.")
            found += map(str, range(first, last + 1))
        elif re.fullmatch(r"\w+", part):
            found.append(part)
        else:
            raise malformed(f"{part!r} is not a number or a range.")
    if len(set(found)) != len(found):
        raise malformed("a number is listed twice.")
    if len(found) > MAX_STACK:
        raise malformed(f"it holds more than {MAX_STACK} numbers.")
    return found


def numbers_of(number: str) -> list[str]:
    """As :func:`expand`, but a malformed number in a file just stands for itself."""
    try:
        return expand(number)
    except OkmError:
        return [number]


def stack(numbers: Iterable[str]) -> str:
    """One pin number for several; runs of three or more become a range."""
    found = sorted(dict.fromkeys(numbers), key=natural_key)
    if len(found) == 1:
        return found[0]
    runs: list[list[str]] = []
    for number in found:
        last = runs[-1][-1] if runs else ""
        plain = re.fullmatch(r"0|[1-9][0-9]*", number) and re.fullmatch(r"0|[1-9][0-9]*", last)
        if plain and int(number) == int(last) + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    parts = [f"{r[0]}-{r[-1]}" if len(r) > 2 else ",".join(r) for r in runs]
    return f"[{','.join(parts)}]"


# Reading


@dataclass(frozen=True)
class PinRow:
    """One row of the pin table."""

    pin: Pin
    name_size: float
    number_size: float

    def has(self, values: Values) -> bool:
        """Whether the pin has all of these values already."""
        return all(
            getattr(self if name.endswith("_size") else self.pin, name) == value
            for name, value in values.items()
        )


class OwnPin:
    """A pin and the unit and body style it is in."""

    def __init__(self, node: Node, holder: Node, unit: int, style: int) -> None:
        self.node = node
        self.holder = holder
        self.unit = unit
        self.style = style

    @property
    def row(self) -> PinRow:
        name, number = (_text_size(self.node.find(head)) for head in ("name", "number"))
        return PinRow(read_pin(self.node, self.unit, self.style), name, number)

    @property
    def number(self) -> str:
        return self.node.value_of("number", "") or ""

    @property
    def label(self) -> str:
        return self.node.value_of("name", "") or ""


def _text_size(node: Node | None) -> float:
    for head in ("effects", "font", "size"):
        node = node.find(head) if node is not None else None
    return (node.get_float(0) if node is not None else None) or TEXT_SIZE


def read_pins(body: SymbolBody) -> list[OwnPin]:
    return [
        OwnPin(node, holder, unit, style)
        for unit, style, holder in body.holders()
        for node in holder.find_all("pin")
    ]


def table(body: SymbolBody) -> list[PinRow]:
    """The pin table, by unit, body style and number."""

    def key(row: PinRow) -> Any:
        pin = row.pin
        return pin.unit, pin.body_style, natural_key(pin.number), pin.name

    return sorted((pin.row for pin in read_pins(body)), key=key)


# Arguments

Token = Annotated[str, Field(json_schema_extra={"enum": list(PIN_TYPES)})]
StyleToken = Annotated[str, Field(json_schema_extra={"enum": list(PIN_STYLES)})]
Mm = Annotated[float, Field(ge=-2000, le=2000)]
TextSize = Annotated[float, Field(ge=0, le=100)]


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class AlternateSpec(_Item):
    name: Annotated[str, Field(min_length=1)]
    type: Token
    style: StyleToken = "line"


class PinSpec(_Item):
    """A new pin, or the pin to change and its new values."""

    number: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Pin number. [1-3] or [1,4,7] is one pin for several pads (KiCad 10).",
        ),
    ] = None
    name: Annotated[str | None, Field(description="~ or empty for a pin without a name.")] = None
    type: Token | None = None
    style: StyleToken | None = None
    length: Annotated[float | None, Field(ge=0, le=2000, description="New pin: 2.54.")] = None
    angle: Annotated[
        Literal[0, 90, 180, 270] | None,
        Field(description="From the connection point to the body: 0 is a pin on the left side."),
    ] = None
    x: Annotated[Mm | None, Field(description="Connection point, +Y up.")] = None
    y: Mm | None = None
    unit: Annotated[
        int | None, Field(ge=0, description="0: all units. New pin: 1. Otherwise it selects.")
    ] = None
    body_style: Annotated[
        int | None,
        Field(
            ge=0,
            description="0: all styles. New pin: 1, or 0 when there are more. Otherwise selects.",
        ),
    ] = None
    name_size: TextSize | None = None
    number_size: TextSize | None = None
    hidden: bool | None = None
    alternates: list[AlternateSpec] | None = None
    new_number: Annotated[str | None, Field(min_length=1, description="For update.")] = None
    new_name: Annotated[str | None, Field(description="For update; the same as name.")] = None
    dx: Annotated[Mm | None, Field(description="For move.")] = None
    dy: Mm | None = None


class PinMatch(_Item):
    """Selects every pin that has all of these."""

    number: str | None = None
    name: str | None = None
    unit: Annotated[int | None, Field(ge=0)] = None
    body_style: Annotated[int | None, Field(ge=0)] = None


class RenumberSpec(_Item):
    start: Annotated[int, Field(ge=0)] = 1
    step: Annotated[int, Field(ge=1)] = 1
    order: Annotated[
        Literal["position_ccw", "current_number", "name"],
        Field(description="position_ccw: from top left, down, and around the body."),
    ] = "position_ccw"
    prefix: str = ""


PushProperty = Literal["length", "name_size", "number_size", "type", "style"]


class PushSpec(_Item):
    from_pin: str
    properties: Annotated[list[PushProperty], Field(min_length=1)]
    to: Literal["all", "same_side", "same_unit"] = "all"


#: Checked new values of a pin: the fields of :class:`PinRow`, by name.
Values = Mapping[str, Any]
_VALUE_FIELDS = (
    *("name", "type", "style", "length", "angle", "x", "y", "hidden"),
    *("name_size", "number_size", "alternates"),
)


def token(value: str, allowed: Sequence[str], what: str, where: str) -> str:
    if value == "falling_edge_clock" and what == "style":
        return "edge_clock_high"
    if value not in allowed:
        raise invalid(
            f"{value!r} is not a pin {what}.",
            where,
            f"invalid_pin_{what}",
            valid=list(allowed),
        )
    return value


def values_of(spec: PinSpec, where: str) -> dict[str, Any]:
    """The new values that the caller gave, checked."""
    found = {name: v for name in _VALUE_FIELDS if (v := getattr(spec, name)) is not None}
    if spec.new_name is not None:
        if found.get("name", spec.new_name) != spec.new_name:
            raise invalid("Give name or new_name, not both.", f"{where}.new_name", "conflict")
        found["name"] = spec.new_name
    if "name" in found:
        found["name"] = "" if found["name"] == "~" else found["name"]
    if spec.type is not None:
        token(spec.type, PIN_TYPES, "type", f"{where}.type")
    if spec.style is not None:
        found["style"] = token(spec.style, PIN_STYLES, "style", f"{where}.style")
    if spec.alternates is not None:
        found["alternates"] = tuple(
            (
                a.name,
                token(a.type, PIN_TYPES, "type", f"{where}.alternates[{i}].type"),
                token(a.style, PIN_STYLES, "style", f"{where}.alternates[{i}].style"),
            )
            for i, a in enumerate(spec.alternates)
        )
    return found


# Editing


class PinEditor:
    """Edits of one symbol's pins. ``touched`` holds the pins that the action was about."""

    def __init__(
        self, body: SymbolBody, warn: Callable[[str, str], None], *, allow_duplicates: bool = False
    ) -> None:
        self.body = body
        self.warn = warn
        self.allow_duplicates = allow_duplicates
        self.touched: list[OwnPin] = []
        self.added = self.updated = self.deleted = 0
        #: Old number to new number, for what refers to pins from outside.
        self.renamed: dict[str, str] = {}
        self._renumbered = False
        self._unchecked: list[tuple[OwnPin, str]] = []

    def pins(self) -> list[OwnPin]:
        return read_pins(self.body)

    # Choosing pins

    def find(self, match: PinMatch, where: str, *, sync: bool, unique: bool) -> list[OwnPin]:
        """The pins that match. With ``unique`` they must be in one unit and body style."""
        pins = self.pins()
        style = match.body_style
        found = [
            p
            for p in pins
            if match.number in (None, p.number)
            and match.name in (None, p.label)
            and match.unit in (None, p.unit)
            and (style is None or self.body.same_style(style, p.style))
        ]
        if not found:
            given = ", ".join(f"{k} {v}" for k, v in match.model_dump(exclude_none=True).items())
            known = [p.number for p in pins]
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{self.body.name} has no pin with {given}.",
                what="pin",
                name=match.number or match.name or "",
                field=where,
                suggestions=nearest(match.number or "", known),
            )
        places = sorted({(p.unit, p.style) for p in found})
        if unique and not sync and len(places) > 1:
            raise invalid(
                f"Pin {match.number} is in {len(places)} places. Say which unit and body_style, "
                "or set sync_units to edit them all.",
                where,
                "ambiguous_pin",
                places=[{"unit": u, "body_style": s} for u, s in places],
            )
        if not sync:
            return found
        linked = self.body.interchangeable
        if not linked and self.body.unit_count > 1:
            self.warn(
                "units_not_interchangeable",
                "The units of this symbol are different, so only body styles are kept in step.",
            )
        own = {(p.number, p.unit) for p in found}
        wanted = {number for number, _ in own}
        return [p for p in pins if (p.number in wanted if linked else (p.number, p.unit) in own)]

    # Actions

    def add(self, spec: PinSpec, where: str, *, sync: bool) -> None:
        for name in ("number", "type", "x", "y"):
            if getattr(spec, name) is None:
                raise invalid(f"A new pin needs {name}.", f"{where}.{name}", "missing")
        assert spec.number is not None
        values = values_of(spec, where)
        style = spec.body_style
        if style is None:
            style = 0 if self.body.style_count > 1 else 1
        unit = 1 if spec.unit is None else spec.unit
        self.body.check_place(unit, style, f"{where}.")
        places = [(unit, style)]
        if sync:
            linked = self.body.interchangeable and unit
            units = range(1, self.body.unit_count + 1) if linked else [unit]
            styles = range(1, self.body.style_count + 1) if style else [style]
            places = [(u, s) for u in units for s in styles]
        for place in places:
            self._add(spec.number, values, *place, f"{where}.number")

    def _add(self, number: str, values: Values, unit: int, style: int, where: str) -> None:
        pin = Pin(
            number=number,
            name="",
            type="passive",
            style="line",
            unit=unit,
            body_style=style,
            x=0,
            y=0,
            angle=0,
            length=2.54,
            hidden=False,
        )
        holder = self.body.place(unit, style)
        # KiCad writes the pins of a unit after its graphics.
        own = OwnPin(holder.append(pin_node(pin)), holder, unit, style)
        _apply(own.node, values)
        self.touched.append(own)
        self.added += 1
        self._unchecked.append((own, where))

    def update(
        self, pins: Sequence[OwnPin], values: Values, number: str | None, where: str
    ) -> None:
        for pin in pins:
            before = pin.row
            _apply(pin.node, values)
            if number is not None and number != pin.number:
                self.renamed[pin.number] = number
                _child(pin.node, "number").set(0, number)
                self._unchecked.append((pin, where))
            self.updated += pin.row != before
            self.touched.append(pin)
        if number is not None:
            left = {pin.number for pin in self.pins()}
            self._rename_jumpers({a: b for a, b in self.renamed.items() if a not in left})

    def move(self, pins: Sequence[OwnPin], dx: float, dy: float) -> None:
        for pin in pins:
            at = pin.row.pin
            self.update([pin], {"x": at.x + dx, "y": at.y + dy}, None, "")

    def delete(self, pins: Sequence[OwnPin]) -> None:
        for pin in pins:
            pin.holder.remove(pin.node)
        self.deleted += len(pins)

    def renumber(self, spec: RenumberSpec) -> None:
        """Number all pins anew. Pins that share a number, as in two body styles, still do."""
        self._renumbered = True
        rows = [(pin, pin.row.pin) for pin in self.pins()]
        sides = {0: 0, 90: 1, 180: 2, 270: 3}  # left, bottom, right, top

        def key(entry: tuple[OwnPin, Pin]) -> Any:
            pin = entry[1]
            if spec.order == "current_number":
                return natural_key(pin.number)
            if spec.order == "name":
                return natural_key(pin.name), natural_key(pin.number)
            side = sides.get(round(pin.angle) % 360, 0)
            along = (-pin.y, pin.x, pin.y, -pin.x)[side]
            return pin.unit, pin.body_style, side, along, natural_key(pin.number)

        new: dict[str, str] = {}
        following = spec.start
        for pin, _ in sorted(rows, key=key):
            if pin.number not in new:
                count = len(numbers_of(pin.number))
                numbers = [f"{spec.prefix}{following + i * spec.step}" for i in range(count)]
                new[pin.number] = stack(numbers) if count > 1 else numbers[0]
                following += count * spec.step
        for pin, _ in rows:
            old = pin.number
            if new[old] != old:
                _child(pin.node, "number").set(0, new[old])
                self.updated += 1
                self.renamed[old] = new[old]
            self.touched.append(pin)
        self._rename_jumpers(new)

    def _rename_jumpers(self, new: Mapping[str, str]) -> None:
        groups = self.body.node.find("jumper_pin_groups")
        for group in groups.nodes() if groups is not None else ():
            for atom in [c for c in group.children if not isinstance(c, Node)]:
                if atom.value in new:
                    group.replace(atom, to_atom(new[atom.value]))

    def push(self, spec: PushSpec) -> None:
        """Copy values of one pin to others (KiCad's push pin length and text size)."""
        source = self.find(
            PinMatch(number=spec.from_pin), "push.from_pin", sync=False, unique=False
        )
        row = source[0].row
        pin = row.pin
        values: dict[str, Any] = {
            "length": pin.length,
            "type": pin.type,
            "style": pin.style,
            "name_size": row.name_size,
            "number_size": row.number_size,
        }
        values = {name: values[name] for name in spec.properties}
        targets = [
            p
            for p in self.pins()
            if spec.to == "all"
            or (p.unit == pin.unit and (spec.to == "same_unit" or p.row.pin.angle == pin.angle))
        ]
        self.update(targets, values, None, "push")

    # Stacks

    def explode(self) -> None:
        """One pin for each number, all in the same place."""
        touched: list[OwnPin] = []
        count = 0
        for pin in self.touched:
            numbers = numbers_of(pin.number)
            if len(numbers) == 1 and not pin.number.startswith("["):
                touched.append(pin)
                continue
            count += 1
            anchor = pin.node
            for number in numbers:
                twin = pin.node.copy()
                _child(twin, "number").set(0, number)
                anchor = pin.holder.insert_after(anchor, twin)
                touched.append(OwnPin(twin, pin.holder, pin.unit, pin.style))
            pin.holder.remove(pin.node)
            self.added += len(numbers) - 1
        self.touched = touched
        if count:
            self.warn("stacked_pins_exploded", f"{count} stacked pins became one pin per number.")

    def collapse(self) -> None:
        """Merge the touched pins with others of the same name, place, type and unit."""

        def spot(pin: OwnPin) -> tuple[Any, ...]:
            p = pin.row.pin
            return pin.unit, pin.style, p.name, p.type, p.x, p.y, p.angle, p.length

        wanted = {spot(pin) for pin in self.touched}
        groups: dict[tuple[Any, ...], list[OwnPin]] = {}
        for pin in self.pins():
            if (where := spot(pin)) in wanted:
                groups.setdefault(where, []).append(pin)
        touched: list[OwnPin] = []
        count = 0
        for group in groups.values():
            first = group[0]
            touched.append(first)
            if len(group) == 1:
                continue
            count += len(group)
            _child(first.node, "number").set(
                0, stack(n for p in group for n in numbers_of(p.number))
            )
            if not all(p.row.pin.hidden for p in group):
                _set_hidden(first.node, False)
            for other in group[1:]:
                other.holder.remove(other.node)
            self.deleted += len(group) - 1
        self.touched = touched
        if count:
            self.warn("stacked_pins_collapsed", f"{count} pins became {len(groups)} stacked pins.")

    # CSV

    def load_csv(self, rows: Sequence[CsvRow], *, replace_all: bool) -> None:
        """Change, add and (with ``replace_all``) delete pins so that they match the rows."""
        left: dict[str, list[OwnPin]] = {}
        for pin in self.pins():
            left.setdefault(pin.number, []).append(pin)

        def take(row: CsvRow, *, same: bool) -> OwnPin | None:
            for pin in left.get(row.number, ()):
                here = row.unit in (None, pin.unit) and (
                    row.style is None or self.body.same_style(row.style, pin.style)
                )
                if here and (not same or pin.row.has(row.values)):
                    left[row.number].remove(pin)
                    return pin
            return None

        # Pins can share a number, so rows first take the pins that they describe exactly.
        found = [take(row, same=True) for row in rows]
        plan = [(r, p or take(r, same=False)) for r, p in zip(rows, found, strict=True)]
        for row, match in plan:
            if match is not None:
                continue
            for name in ("type", "x", "y"):
                if name not in row.values:
                    raise invalid(
                        f"Line {row.line}: the new pin {row.number} needs {name}.",
                        "csv",
                        "missing",
                        line=row.line,
                    )
            self.body.check_place(*self._new_place(row), f"csv[line {row.line}].")
        for row, match in plan:
            if match is None:
                self._add(row.number, row.values, *self._new_place(row), "csv")
            else:
                self.update([match], row.values, None, "csv")
        if replace_all:
            self.delete([pin for pins in left.values() for pin in pins])

    def _new_place(self, row: CsvRow) -> tuple[int, int]:
        fallback = 0 if self.body.style_count > 1 else 1
        return 1 if row.unit is None else row.unit, fallback if row.style is None else row.style

    # Checks

    def _check_numbers(self) -> None:
        """Refuse new numbers that another pin of the same unit and body style has."""
        holders: dict[str, list[OwnPin]] = {}
        for pin in self.pins() if self._unchecked else ():
            for number in numbers_of(pin.number):
                holders.setdefault(number, []).append(pin)
        for pin, where in self._unchecked:
            for number in expand(pin.number, where):
                if not any(self._together(pin, other) for other in holders.get(number, ())):
                    continue
                message = f"Unit {pin.unit} has more than one pin numbered {number}."
                if not self.allow_duplicates:
                    raise invalid(
                        message,
                        where,
                        "duplicate_pin_number",
                        hint="Set allow_duplicate_number if pins share a number on purpose.",
                    )
                self.warn("duplicate_pin_number", message)
                break

    def _together(self, a: OwnPin, b: OwnPin) -> bool:
        """Whether two different pins can be seen at once."""
        units = a.unit == b.unit or 0 in (a.unit, b.unit)
        styles = self.body.same_style(a.style, b.style) or 0 in (a.style, b.style)
        return a.node is not b.node and units and styles

    def finish(self, grid: float, stacked: Literal["collapse", "explode"] | None) -> None:
        """Apply ``stacked``, then check what the touched pins hold now."""
        self._check_numbers()
        if stacked == "explode":
            self.explode()
        elif stacked == "collapse":
            self.collapse()
        if any(p.number.startswith("[") for p in self.touched):
            self.body.info.require("fmt_stacked_pins")
        off = [p.number for p in self.touched if not _on_grid(p.row.pin, grid)]
        if off:
            listed = ", ".join(off[:10]) + (", ..." if len(off) > 10 else "")
            self.warn(
                "pin_off_grid", f"Not on the {grid:g} mm grid: {listed}. Wires may miss them."
            )

    def refresh_placed(self, sheet: Node) -> None:
        """Give the placed copies of an embedded symbol the pin entries of its new pins."""
        pins = self.pins()
        for placed in sheet.find_all("symbol"):
            if (placed.value_of("lib_name") or placed.value_of("lib_id")) != self.body.name:
                continue
            unit = placed.value_of("unit") or "1"
            valid = {pin.number for pin in pins if str(pin.unit) in ("0", unit)}
            entries = list(placed.find_all("pin"))
            for entry in entries:
                number = entry.get(0) or ""
                if number in self.renamed and (self._renumbered or number not in valid):
                    entry.set(0, self.renamed[number])
                if entry.get(0) not in valid:
                    placed.remove(entry)
            last = [n for n in placed.nodes() if n.head in ("property", "pin")]
            present = {entry.get(0) for entry in placed.find_all("pin")}
            for number in sorted(valid - present, key=natural_key):
                entry = build("pin", number, build("uuid", new_uuid()))
                last.append(placed.insert_after(last[-1], entry) if last else placed.append(entry))


def _on_grid(pin: Pin, grid: float) -> bool:
    return all(abs(v / grid - round(v / grid)) * grid < 1e-4 for v in (pin.x, pin.y))


def _child(node: Node, head: str) -> Node:
    return node.find(head) or node.append(build(head, "", effects_node()))


def _set_hidden(node: Node, hidden: bool) -> None:
    present = [c for c in node.children[1:] if (c.head if isinstance(c, Node) else c.raw) == "hide"]
    if hidden == any(not isinstance(c, Node) or c.get(0, "yes") != "no" for c in present):
        return
    for child in present:
        node.remove(child)
    if hidden:
        node.insert_after(node.find("length") or next(node.nodes()), build("hide", True))


def _set_size(holder: Node, size: float) -> None:
    effects = holder.find("effects") or holder.append(effects_node())
    font = effects.find("font") or effects.append(build("font"))
    font.set_child("size", size, size)


def _apply(node: Node, values: Values) -> None:
    """Write new values into a pin. An equal value leaves the text alone."""
    for index, name in enumerate(("type", "style")):
        if name in values:
            node.set(index, values[name])
    at = node.find("at") or node.append(build("at", 0, 0, 0))
    for index, name in enumerate(("x", "y", "angle")):
        if name in values:
            while len(at.atoms()) < index:
                at.set(len(at.atoms()), 0)
            at.set(index, round(values[name], 4))
    if "length" in values:
        node.set_child("length", round(values["length"], 4))
    if "hidden" in values:
        _set_hidden(node, values["hidden"])
    if "name" in values:
        _child(node, "name").set(0, values["name"])
    for name in ("name_size", "number_size"):
        if name in values:
            holder = _child(node, name.removesuffix("_size"))
            if _text_size(holder) != values[name]:
                _set_size(holder, values[name])
    if "alternates" in values and values["alternates"] != read_pin(node, 0, 0).alternates:
        for old in list(node.find_all("alternate")):
            node.remove(old)
        for name, kind, style in values["alternates"]:
            node.append(build("alternate", name, sym(kind), sym(style)))


# CSV

COLUMNS = (
    *("Number", "Name", "Type", "Style", "Length", "Orientation", "X", "Y"),
    *("Unit", "BodyStyle", "Visible", "NameSize", "NumberSize", "Alternates"),
)


@dataclass(frozen=True)
class CsvRow:
    line: int
    number: str
    unit: int | None
    style: int | None
    values: dict[str, Any]


def _escape(text: str) -> str:
    """Alternate names may hold the characters that separate them."""
    return re.sub(r"([\\;:])", r"\\\1", text)


def to_csv(rows: Iterable[PinRow], delimiter: str) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter=delimiter, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in rows:
        pin = row.pin
        alternates = ";".join(f"{_escape(n)}:{t}:{s}" for n, t, s in pin.alternates)
        writer.writerow(
            [
                *(pin.number, pin.name, pin.type, pin.style, _number(pin.length)),
                *(_number(pin.angle), _number(pin.x), _number(pin.y), pin.unit, pin.body_style),
                *("no" if pin.hidden else "yes", _number(row.name_size)),
                *(_number(row.number_size), alternates),
            ]
        )
    return out.getvalue()


def _number(value: float) -> str:
    return format_number(float(value))


def is_pin_table(text: str, delimiter: str) -> bool:
    """Whether a file starts with our header, so that it may be replaced."""
    header = next(csv.reader(io.StringIO(text), delimiter=delimiter), [])
    return "Number" in header and set(header) <= set(COLUMNS)


def read_csv(text: str, delimiter: str) -> list[CsvRow]:
    """Read and check a pin table. Empty cells keep what the pin has."""
    reader = csv.reader(io.StringIO(text.removeprefix("﻿")), delimiter=delimiter)
    try:
        lines = [(reader.line_num, cells) for cells in reader]
    except csv.Error as exc:
        raise invalid(f"The file is not valid CSV: {exc}.", "csv", "parse_failed") from exc
    header = [cell.strip() for cell in lines[0][1]] if lines else []
    unknown = [name for name in header if name not in COLUMNS]
    if unknown or "Number" not in header or len(set(header)) != len(header):
        what = f"Unknown columns: {', '.join(unknown)}." if unknown else "The header is wrong."
        raise invalid(
            f"{what} Expected: {', '.join(COLUMNS)}. Only Number is required.",
            "csv",
            "bad_header",
            expected=list(COLUMNS),
            found=header,
        )
    rows: list[CsvRow] = []
    for line, cells in lines[1:]:
        if any(cell.strip() for cell in cells):
            if len(cells) != len(header):
                raise _bad_cell(line, "row", f"it has {len(cells)} cells, not {len(header)}")
            rows.append(_csv_row(line, dict(zip(header, cells, strict=True))))
    return rows


def _bad_cell(line: int, column: str, why: str) -> OkmError:
    return invalid(f"Line {line}, {column}: {why}.", "csv", "bad_cell", line=line, column=column)


def _csv_row(line: int, cells: Mapping[str, str]) -> CsvRow:
    def parsed(column: str, read: Callable[[str], T | None], expected: str) -> T | None:
        text = cells.get(column, "").strip()
        if not text:
            return None
        try:
            value = read(text)
        except ValueError:
            value = None
        if value is None:
            raise _bad_cell(line, column, f"{text!r} is not {expected}")
        return value

    def within(low: float, high: float) -> Callable[[str], float | None]:
        return lambda text: value if low <= (value := float(text)) <= high else None

    def one_of(allowed: Sequence[str]) -> Callable[[str], str | None]:
        return lambda text: text if text in allowed else None

    number = cells["Number"].strip()
    if not number:
        raise _bad_cell(line, "Number", "a pin needs a number")
    expand(number, "csv")
    hidden = {"yes": False, "true": False, "1": False, "no": True, "false": True, "0": True}
    angles = {"0": 0, "90": 90, "180": 180, "270": 270}
    values: dict[str, Any] = {
        "type": parsed("Type", one_of(PIN_TYPES), "a pin type"),
        "style": parsed("Style", one_of(PIN_STYLES), "a pin style"),
        "length": parsed("Length", within(0, 2000), "a length in mm"),
        "angle": parsed("Orientation", angles.get, "0, 90, 180 or 270"),
        "x": parsed("X", within(-2000, 2000), "a position in mm"),
        "y": parsed("Y", within(-2000, 2000), "a position in mm"),
        "hidden": parsed("Visible", lambda t: hidden.get(t.lower()), "yes or no"),
        "name_size": parsed("NameSize", within(0, 100), "a size in mm"),
        "number_size": parsed("NumberSize", within(0, 100), "a size in mm"),
    }
    values = {name: value for name, value in values.items() if value is not None}
    if "Name" in cells:
        values["name"] = "" if cells["Name"] == "~" else cells["Name"]
    if "Alternates" in cells:
        values["alternates"] = _alternates(line, cells["Alternates"].strip())

    def count(text: str) -> int | None:
        return int(text) if re.fullmatch(r"[0-9]{1,4}", text) else None

    unit = parsed("Unit", count, "a unit number")
    return CsvRow(line, number, unit, parsed("BodyStyle", count, "a body style number"), values)


def _alternates(line: int, text: str) -> tuple[tuple[str, str, str], ...]:
    found: list[tuple[str, str, str]] = []
    for part in re.findall(r"(?:\\.|[^\\;])+", text):
        match = re.fullmatch(r"((?:\\.|[^\\:])+):(\w+):(\w+)", part)
        if match is None or match[2] not in PIN_TYPES or match[3] not in PIN_STYLES:
            raise _bad_cell(line, "Alternates", f"{part!r} is not name:type:style")
        found.append((re.sub(r"\\(.)", r"\1", match[1]), match[2], match[3]))
    return tuple(found)
