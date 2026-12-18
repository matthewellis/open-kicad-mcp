# SPDX-License-Identifier: Apache-2.0
"""Edits inside one symbol: where its pins and graphics are, and its own settings.

A :class:`SymbolBody` wraps a symbol of a library, or the copy that a schematic embeds::

    body = SymbolBody(node, info)
    body.place(unit, style).append(pin)
    write_settings(body, {"keywords": "res"})

``symbol_pins`` and ``symbol_graphics`` hold the edits of pins and drawings.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from ..errors import ErrorKind, OkmError
from .footprint_items import string_list
from .formats import FormatInfo
from .library_edit import (
    DRAWABLES,
    add_property,
    find_property,
    property_node,
    property_value,
    set_property_value,
    symbol_name,
)
from .schematic.embedding import body_styles
from .sexpr import Node, build, sym

_PLACE = re.compile(r"_(\d+)_(\d+)\Z")
GRAPHICS = DRAWABLES - {"pin"}
#: KiCad leaves this out of the file.
DEFAULT_NAME_OFFSET = 0.508


def invalid(message: str, field: str, reason: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **fields)


class SymbolBody:
    """A symbol that has units of its own. A derived symbol is refused."""

    def __init__(self, node: Node, info: FormatInfo) -> None:
        self.node = node
        self.info = info
        self.name = symbol_name(node)
        if (parent := node.value_of("extends")) is not None:
            raise invalid(
                f"{self.name} is derived from {parent}, so it has no pins or graphics of its own.",
                "symbol",
                "derived_symbol",
                parent=parent,
                hint=f"Edit {parent}, or use derive_library_symbol with the action flatten.",
            )

    def holders(self) -> Iterator[tuple[int, int, Node]]:
        """Unit, body style and list of every part. Items outside a unit are in unit 1."""
        yield 1, 1, self.node
        for node in self.node.find_all("symbol"):
            if match := _PLACE.search(symbol_name(node)):
                yield int(match[1]), int(match[2]), node

    @property
    def unit_count(self) -> int:
        return max(unit for unit, _, _ in self.holders())

    @property
    def style_names(self) -> list[str]:
        return body_styles(self.node)

    @property
    def style_count(self) -> int:
        return len(self.style_names)

    @property
    def interchangeable(self) -> bool:
        return find_property(self.node, "ki_locked") is None

    def same_style(self, a: int, b: int) -> bool:
        """With one body style, 0 (all styles) and 1 mean the same."""
        return a == b or (self.style_count == 1 and {a, b} == {0, 1})

    def check_place(self, unit: int, style: int, where: str = "") -> None:
        if style > 2:
            self.info.require("fmt_body_styles")
        for name, value, count in (
            ("unit", unit, self.unit_count),
            ("body_style", style, self.style_count),
        ):
            if not 0 <= value <= count:
                raise invalid(
                    f"{self.name} has {count} {name.replace('_', ' ')}{'s' if count > 1 else ''}, "
                    f"so {value} is out of range.",
                    where + name,
                    "out_of_range",
                    count=count,
                )

    def place(self, unit: int, style: int) -> Node:
        """The list for the items of a unit and body style, made when it is missing."""
        for u, s, node in self.holders():
            if node is not self.node and u == unit and self.same_style(s, style):
                return node
        parts = [p for p in self.holders() if p[2] is not self.node]
        base = _PLACE.sub("", symbol_name(parts[0][2])) if parts else self.name.rpartition(":")[2]
        made = build("symbol", f"{base}_{unit}_{style}")
        later = next((n for u, s, n in parts if (u, s) > (unit, style)), None)
        if later is not None:
            return self.node.insert_before(later, made)
        if parts:
            return self.node.insert_after(parts[-1][2], made)
        end = self.node.find("embedded_fonts")
        return self.node.insert_before(end, made) if end is not None else self.node.append(made)

    def move_anchor(self, dx: float, dy: float) -> None:
        """Shift everything by (-dx, -dy), which puts the anchor at the old (dx, dy)."""
        for _, _, holder in self.holders():
            for item in holder.nodes():
                if item.head == "property" or item.head in DRAWABLES:
                    for node in item.walk():
                        if node.head in {"at", "start", "mid", "end", "center", "xy"}:
                            node.set(0, round((node.get_float(0) or 0) - dx, 6))
                            node.set(1, round((node.get_float(1) or 0) - dy, 6))


# Symbol settings

_ORDER = (
    *("extends", "power", "body_styles", "pin_numbers", "pin_names", "exclude_from_sim"),
    *("in_bom", "on_board", "in_pos_files", "duplicate_pin_numbers_are_jumpers"),
    "jumper_pin_groups",
)
_FLAG_DEFAULTS = {
    "exclude_from_sim": False,
    "in_bom": True,
    "on_board": True,
    "in_pos_files": True,
    "duplicate_pin_numbers_are_jumpers": False,
}
#: The only settings that KiCad stores for a derived symbol.
OWN_WHEN_DERIVED = frozenset({"keywords", "description", "footprint_filters"})


def _insert(symbol: Node, node: Node) -> None:
    """Add a setting where KiCad writes it."""
    rank = _ORDER.index(node.head)
    before = [n for n in symbol.nodes() if n.head in _ORDER[: rank + 1]]
    first = next(symbol.nodes(), None)
    if before:
        symbol.insert_after(before[-1], node)
    elif first is not None:
        symbol.insert_before(first, node)
    else:
        symbol.append(node)


def _put(symbol: Node, node: Node | None, head: str) -> None:
    """Replace the setting ``head``; None removes it."""
    old = symbol.find(head)
    if old is not None and node is not None:
        symbol.replace(old, node)
    elif node is not None:
        _insert(symbol, node)
    elif old is not None:
        symbol.remove(old)


def _flag(node: Node | None, default: bool) -> bool:
    return default if node is None else node.get(0, "yes") != "no"


def _hides(node: Node | None) -> bool:
    return node is not None and (
        any(a.raw == "hide" for a in node.atoms()) or _flag(node.find("hide"), False)
    )


def _set_shown(symbol: Node, head: str, shown: bool) -> None:
    node = symbol.find(head)
    if _hides(node) != shown:
        return
    if node is None:
        _insert(symbol, build(head, build("hide", True)))
        return
    if not shown:
        node.append(build("hide", True))
        return
    for child in node.children[1:]:
        if (child.head if isinstance(child, Node) else child.raw) == "hide":
            node.remove(child)
    if len(node.children) == 1:
        symbol.remove(node)


def set_text_property(symbol: Node, info: FormatInfo, name: str, value: str | None) -> None:
    """Set, add or (with None) remove a hidden property."""
    found = find_property(symbol, name)
    if value is None:
        if found is not None:
            symbol.remove(found)
    elif found is None:
        add_property(symbol, property_node(info, name, value, 0, 0, hidden=True))
    else:
        set_property_value(found, value)


def read_settings(symbol: Node) -> dict[str, Any]:
    """Every setting that :func:`write_settings` takes, of a symbol that is not derived."""

    def text(name: str) -> str:
        found = find_property(symbol, name)
        return property_value(found) if found is not None else ""

    names = symbol.find("pin_names")
    offset = names.find("offset") if names is not None else None
    power = symbol.find("power")
    groups = symbol.find("jumper_pin_groups")
    flags = {name: _flag(symbol.find(name), default) for name, default in _FLAG_DEFAULTS.items()}
    duplicates = flags.pop("duplicate_pin_numbers_are_jumpers")
    styles = symbol.find("body_styles")
    units: dict[str, str] = {}
    for node in symbol.find_all("symbol"):
        match, name = _PLACE.search(symbol_name(node)), node.value_of("unit_name")
        if match and name:
            units[match[1]] = name
    return {
        "keywords": text("ki_keywords"),
        "description": text("Description"),
        "show_pin_names": not _hides(names),
        "show_pin_numbers": not _hides(symbol.find("pin_numbers")),
        "pin_name_offset": DEFAULT_NAME_OFFSET if offset is None else offset.get_float(0, 0),
        "exclusions": flags,
        "units_interchangeable": find_property(symbol, "ki_locked") is None,
        "unit_names": units,
        "body_style_names": body_styles(symbol) if styles is not None else [],
        "footprint_filters": text("ki_fp_filters").split(),
        "jumper_pin_groups": [
            [n.head, *(a.value for a in n.atoms())] for n in (groups.nodes() if groups else ())
        ],
        "duplicate_pin_numbers_are_jumpers": duplicates,
        "power": "none" if power is None else power.get(0) or "global",
    }


def write_settings(
    symbol: Node, info: FormatInfo, wanted: Mapping[str, Any], *, delete_orphans: bool = False
) -> None:
    """Apply settings, named as :func:`read_settings` returns them. Equal ones stay as they are."""
    if (parent := symbol.value_of("extends")) is not None:
        if extra := [name for name in wanted if name not in OWN_WHEN_DERIVED]:
            raise invalid(
                f"{symbol_name(symbol)} is derived from {parent}, which decides its {extra[0]}.",
                extra[0],
                "derived_symbol",
                parent=parent,
                hint=f"Change {parent}, or use derive_library_symbol with the action flatten.",
            )
        body = None
    else:
        body = SymbolBody(symbol, info)
    _check_settings(wanted, info, body)
    now = read_settings(symbol)
    for name, value in wanted.items():
        if name == "exclusions":
            for flag, on in value.items():
                if now["exclusions"][flag] != on:
                    _put(symbol, build(flag, on), flag)
        elif now[name] == value:
            continue
        elif name in {"keywords", "description"}:
            key = "ki_keywords" if name == "keywords" else "Description"
            # KiCad leaves out empty keywords, but every symbol has a Description.
            set_text_property(symbol, info, key, value or ("" if name == "description" else None))
        elif name == "footprint_filters":
            set_text_property(symbol, info, "ki_fp_filters", " ".join(value) or None)
        elif name in {"show_pin_names", "show_pin_numbers"}:
            _set_shown(symbol, name.removeprefix("show_"), value)
        elif name == "pin_name_offset":
            _set_offset(symbol, value)
        elif name == "units_interchangeable":
            _set_interchangeable(symbol, info, value)
        elif name == "jumper_pin_groups":
            groups = build("jumper_pin_groups", *map(string_list, value)) if value else None
            _put(symbol, groups, name)
        elif name == "duplicate_pin_numbers_are_jumpers":
            _put(symbol, build(name, value), name)
        elif name == "power":
            scoped = info.supports("fmt_local_power")
            marker = build("power", sym(value)) if scoped else build("power")
            _put(symbol, None if value == "none" else marker, "power")
        elif body is not None and name == "unit_names":
            _set_unit_names(body, value)
        elif body is not None and name == "body_style_names":
            _set_styles(body, value, delete_orphans)


def _check_settings(wanted: Mapping[str, Any], info: FormatInfo, body: SymbolBody | None) -> None:
    for i, pattern in enumerate(wanted.get("footprint_filters", ())):
        if not pattern or re.search(r"\s", pattern):
            raise invalid(
                "A footprint filter is one word without spaces.",
                f"footprint_filters[{i}]",
                "invalid_filter",
            )
    seen: set[str] = set()
    for i, group in enumerate(wanted.get("jumper_pin_groups", ())):
        where = f"jumper_pin_groups[{i}]"
        if len(set(group)) < 2 or not all(group):
            raise invalid("A jumper group joins two or more pins.", where, "jumper_group_too_small")
        if both := seen & set(group):
            raise invalid(f"Pin {min(both)} is in two groups.", where, "pin_in_two_groups")
        seen |= set(group)
    styles: Sequence[str] = wanted.get("body_style_names", ())
    if len(set(styles)) != len(styles) or not all(s.strip() for s in styles):
        raise invalid("Body styles have different names.", "body_style_names", "invalid_name")
    for number, name in wanted.get("unit_names", {}).items():
        count = body.unit_count if body else 1
        if not re.fullmatch(r"[1-9][0-9]{0,3}", number) or int(number) > count:
            raise invalid(
                f"There is no unit {number}; the units are 1 to {count}.",
                f"unit_names.{number}",
                "out_of_range",
            )
        if re.search(r"[\x00-\x1f]", name):
            raise invalid("A unit name is one line.", f"unit_names.{number}", "invalid_name")
    needs = {
        "jumper_pin_groups": "fmt_jumper_pins",
        "duplicate_pin_numbers_are_jumpers": "fmt_jumper_pins",
        "unit_names": "fmt_unit_names",
    }
    for name, capability in needs.items():
        if name in wanted:
            info.require(capability)
    if len(styles) > 1:
        info.require("fmt_body_styles")
    if wanted.get("power") == "local":
        info.require("fmt_local_power")
    if "in_pos_files" in wanted.get("exclusions", {}):
        info.require("fmt_in_pos_files")


def _set_offset(symbol: Node, value: float) -> None:
    names = symbol.find("pin_names")
    if names is None:
        _insert(symbol, build("pin_names", build("offset", value)))
    elif (offset := names.find("offset")) is not None:
        offset.set(0, value)
    elif (first := next(names.nodes(), None)) is not None:
        names.insert_before(first, build("offset", value))
    else:
        names.append(build("offset", value))


def _set_interchangeable(symbol: Node, info: FormatInfo, value: bool) -> None:
    if value:
        set_text_property(symbol, info, "ki_locked", None)
    else:  # KiCad writes this one as if it were visible
        add_property(symbol, property_node(info, "ki_locked", "", 0, 0, hidden=False))


def _set_unit_names(body: SymbolBody, names: Mapping[str, str]) -> None:
    """KiCad repeats the name in every body style of the unit."""
    for number, name in names.items():
        if name and all(unit != int(number) or n is body.node for unit, _, n in body.holders()):
            body.place(int(number), 1)
        for unit, _, holder in body.holders():
            if unit != int(number) or holder is body.node:
                continue
            old = holder.find("unit_name")
            if old is not None and name:
                old.set(0, name)
            elif old is not None:
                holder.remove(old)
            elif name:
                first = next(holder.nodes(), None)
                new = build("unit_name", name)
                holder.append(new) if first is None else holder.insert_before(first, new)


def _set_styles(body: SymbolBody, names: Sequence[str], delete_orphans: bool) -> None:
    extra = [n for _, s, n in body.holders() if s > max(len(names), 1)]
    used = [n for n in extra if any(c.head in DRAWABLES for c in n.nodes())]
    if used and not delete_orphans:
        raise invalid(
            f"{len(used)} parts of the symbol are drawn in a body style that would go away.",
            "body_style_names",
            "body_style_in_use",
            hint="Set delete_orphaned_items to delete their pins and graphics.",
            items=[symbol_name(n) for n in used],
        )
    for node in extra:
        body.node.remove(node)
    _put(body.node, build("body_styles", *names) if len(names) > 1 else None, "body_styles")
