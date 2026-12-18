# SPDX-License-Identifier: Apache-2.0
"""Placing symbols (A-SCH-05, A-SCH-07, A-SCH-15, A-SCH-17)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..formats import FormatInfo
from ..libraries import is_hidden
from ..sexpr import Node, build, sym
from .embedding import (
    body_styles,
    embed,
    is_private,
    new_property,
    property_name,
    relaid,
    unit_count,
)
from .instances import (
    Numbers,
    SheetUses,
    check_instances,
    instance_data,
    references,
    references_for,
)
from .symbols import UNITS_PER_MM, Point, mm, node_point, read_definitions, to_units, transform

if TYPE_CHECKING:
    from .edit import SheetEdit

Mirror = Literal["none", "x", "y"]

#: The connection grid, 1.27 mm.
GRID = 12_700
#: Library properties that describe the symbol and are not fields of placed ones.
_LIBRARY_ONLY = frozenset({"ki_keywords", "ki_fp_filters", "ki_locked", "ki_description"})
#: Where a field goes when the definition has no position for it, with +Y down.
_FALLBACK = {"Reference": (to_units(2.032), 0), "Value": (0, to_units(2.54))}
_AUTOMATIC = frozenset({"#PWR", "#PWR?", "#FLG", "#FLG?"})


def snap(value: float) -> int:
    """A length in mm as sheet units on the connection grid."""
    return round(value * UNITS_PER_MM / GRID) * GRID


def snap_point(x: float, y: float) -> Point:
    return snap(x), snap(y)


@dataclass(frozen=True)
class NewSymbol:
    lib_id: str
    at: Point
    reference: str | None = None
    value: str | None = None
    footprint: str | None = None
    fields: Mapping[str, str] = field(default_factory=dict[str, str])
    rotation: int = 0
    mirror: Mirror = "none"
    unit: int = 1
    body_style: int = 1


class Placer:
    """Adds symbols to one sheet. Make one per call, so that numbers are not given out twice."""

    def __init__(self, edit: SheetEdit) -> None:
        self.edit = edit
        self.uses: SheetUses = check_instances(edit)
        self.numbers = Numbers(references(edit.hierarchy))

    def place(self, new: NewSymbol) -> Node:
        """Embed the definition if needed and add the symbol. Wires are not changed."""
        edit, info = self.edit, self.edit.info
        definition = embed(edit, new.lib_id)
        self._check(new, definition)
        reference = self._reference(new, definition)
        modern = info.supports("property_show_name")
        x, y = new.at
        node = build(
            "symbol",
            build("lib_id", new.lib_id),
            build("at", mm(x), mm(y), new.rotation),
            build("mirror", sym(new.mirror)) if new.mirror != "none" else None,
            build("unit", new.unit),
        )
        if modern:
            node.append(build("body_style", new.body_style))
        elif new.body_style > 1:
            node.append(build("convert", new.body_style))
        # A symbol that its library keeps out of the BOM, such as a logo, stays out of it.
        for head in ("exclude_from_sim", "in_bom", "on_board", "in_pos_files"):
            if modern or head != "in_pos_files":
                value = definition.value_of(head, "no" if head == "exclude_from_sim" else "yes")
                node.append(build(head, value != "no"))
        node.append(build("dnp", False))
        node.append(build("uuid", new_uuid()))
        self._add_fields(node, new, definition, reference)
        for number in sorted(self._pin_numbers(new)):
            node.append(build("pin", number, build("uuid", new_uuid())))
        names = references_for(edit, self.uses, self.numbers, reference, new.lib_id)
        node.append(instance_data(self.uses, names, new.unit))
        return place_symbol_node(edit.root, node)

    def _check(self, new: NewSymbol, definition: Node) -> None:
        units = unit_count(definition)
        if not 1 <= new.unit <= units:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{new.lib_id} has no unit {new.unit}; valid units are 1..{units}.",
                field="unit",
                reason="out_of_range",
                minimum=1,
                maximum=units,
            )
        check_style(new.lib_id, definition, new.body_style, self.edit.info)

    def _reference(self, new: NewSymbol, definition: Node) -> str:
        library = next(
            (p.get(1) for p in definition.find_all("property") if p.get(0) == "Reference"), None
        )
        prefix = (library or "U").rstrip("?")
        if definition.find("power") is None:
            return new.reference or f"{prefix}?"
        if new.reference and new.reference not in _AUTOMATIC:
            return new.reference
        return self.numbers.next((new.reference or prefix).rstrip("?"))

    def _pin_numbers(self, new: NewSymbol) -> set[str]:
        pins = read_definitions(self.edit.root)[new.lib_id].pins
        return {p.number for p in pins if p.unit in (0, new.unit)}

    def _add_fields(self, node: Node, new: NewSymbol, definition: Node, reference: str) -> None:
        given = {"Reference": reference, "Value": new.value, "Footprint": new.footprint}
        given |= new.fields
        info, (x, y) = self.edit.info, new.at
        names = ["Reference", "Value", "Footprint", "Datasheet", "Description"]
        library: dict[str, Node] = {}
        for item in definition.find_all("property"):
            name = property_name(item)
            if name not in _LIBRARY_ONLY and not is_private(item):
                library[name] = item
        for name in dict.fromkeys([*names, *library, *new.fields]):
            item = library.get(name)
            text = given.get(name)
            if text is None:
                text = (item.get(1) if item is not None else None) or ""
                if name == "Datasheet" and text == "~":
                    text = ""
            at = item.find("at") if item is not None else None
            if at is not None:
                px, py = node_point(at)
                offset, angle = (px, -py), round(at.get_float(2, 0) or 0) % 180
            else:
                offset, angle = _FALLBACK.get(name, (0, 0)), 0
            dx, dy = transform(offset, new.rotation, new.mirror)
            hidden = name not in ("Reference", "Value")
            if not hidden and item is not None:
                hidden = is_hidden(item)
            effects = item.find("effects") if item is not None else None
            copied = None
            if effects is not None:
                copied = relaid(effects)
                for flag in list(copied.find_all("hide")):
                    copied.remove(flag)
            # The stored angle is relative to the symbol: KiCad turns the text with it.
            spot = (mm(x + dx), mm(y + dy), angle)
            node.append(new_property(name, text, spot, info, hidden=hidden, effects=copied))


def check_style(lib_id: str, definition: Node, style: int, info: FormatInfo) -> None:
    """Refuse a body style that the symbol does not have, or the format cannot hold."""
    styles = body_styles(definition)
    if style > 2:
        info.require("fmt_body_styles")
    if not 1 <= style <= len(styles):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{lib_id} has no body style {style}; valid styles are "
            f"1..{len(styles)}: {', '.join(styles)}.",
            field="body_style",
            reason="out_of_range",
            minimum=1,
            maximum=len(styles),
            names=styles,
        )


#: Top-level items that KiCad writes before the symbols.
_DRAWN = frozenset(
    {"junction", "no_connect", "bus_entry", "wire", "bus", "label", "global_label"}
    | {"hierarchical_label", "netclass_flag", "directive_label"}
)


def place_symbol_node(sheet: Node, node: Node) -> Node:
    """Insert after the last symbol, or before the first wiring item, or where items end."""
    symbols = list(sheet.find_all("symbol"))
    if symbols:
        return sheet.insert_after(symbols[-1], node)
    stop = _DRAWN | {"sheet", "sheet_instances", "embedded_fonts", "embedded_files"}
    anchor = next((n for n in sheet.nodes() if n.head in stop), None)
    return sheet.append(node) if anchor is None else sheet.insert_before(anchor, node)
