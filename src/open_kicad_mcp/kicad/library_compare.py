# SPDX-License-Identifier: Apache-2.0
"""Differences between a placed symbol or footprint and its library (A-INV-LIB-10).

Each part is read as facts: ``{"at": [0, 1.27], "effects.font.size": [1.27, 1.27]}``. Values that
are KiCad's defaults are left out, so it does not matter whether a file spells them out.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

from .board.geometry import Point
from .board.items import point_of
from .board.layers import LayerTable
from .formats import FormatInfo
from .schematic.embedding import is_private, property_name
from .sexpr import Atom, Node
from .symbol_edit import DEFAULT_NAME_OFFSET, GRAPHICS, SymbolBody
from .symbol_pins import read_pins

Category = Literal["pin", "graphic", "field", "pad", "layer", "attribute", "model", "property"]
Change = Literal["added", "removed", "changed"]
Scalar: TypeAlias = str | float | bool
Facts: TypeAlias = dict[str, list[Scalar]]

#: 1 nm, and a little more for rounding.
TOLERANCE = 1.5e-6
_IDS = frozenset({"uuid", "tstamp", "render_cache", "embedded_fonts", "embedded_files"})
_DEFAULTS: dict[str, Scalar] = {
    **dict.fromkeys(("hide", "locked", "unlocked", "bold", "italic", "knockout"), False),
    **dict.fromkeys(("show_name", "do_not_autoplace", "exclude_from_sim"), False),
    **dict.fromkeys(("remove_unused_layers", "keep_end_layers"), False),
    **dict.fromkeys(("duplicate_pin_numbers_are_jumpers",), False),
    **dict.fromkeys(("duplicate_pad_numbers_are_jumpers",), False),
    "angle": 0.0,
    **dict.fromkeys(("in_bom", "on_board", "in_pos_files"), True),
}
_UNORDERED = frozenset({"layers", "attr", "justify"})


@dataclass(frozen=True)
class Difference:
    category: Category
    id: str
    change: Change
    #: The facts that differ, or all of them for a part that only one side has.
    placed: dict[str, Any] | None
    library: dict[str, Any] | None


def _scalar(atom: Atom) -> Scalar:
    if atom.quoted:
        return "" if atom.value == "~" else atom.value
    try:
        return float(atom.raw)
    except ValueError:
        return {"yes": True, "no": False}.get(atom.raw, atom.raw)


def facts(node: Node, skip: Collection[str] = ()) -> Facts:
    """Everything a list says, by the path to each value."""
    found: Facts = {}

    def read(part: Node, path: str) -> None:
        for child in part.nodes():
            if child.head in _IDS or (part is node and child.head in skip):
                continue
            # Older files hide a text in its effects, or with a bare word.
            name = "hide" if child.head == "hide" else f"{path}{child.head}"
            values = [_scalar(a) for a in child.atoms()]
            if child.head == "effects" and "hide" in values:
                values.remove("hide")
                found["hide"] = [True]
            if child.head == "at" and len(values) == 3 and isinstance(values[2], float):
                angle = round(values[2], 6) % 360
                values = [*values[:2], angle] if angle else values[:2]
            elif child.head in _UNORDERED:
                values = sorted(values, key=str)
            elif child.head in _DEFAULTS:
                values = values or [True]
                if values == [_DEFAULTS[child.head]]:
                    continue
            if values:
                found.setdefault(name, []).extend(values)
            read(child, f"{name}.")

    own = [_scalar(a) for a in node.atoms()]
    if "hide" in own:
        own.remove("hide")
        found["hide"] = [True]
    if own:
        found["values"] = own
    read(node, "")
    if found.get("pin_names.offset") == [DEFAULT_NAME_OFFSET]:
        del found["pin_names.offset"]
    return found


def _close(a: Scalar, b: Scalar) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= TOLERANCE
    return a == b


def equal(a: Sequence[Scalar] | None, b: Sequence[Scalar] | None) -> bool:
    if a is None or b is None:
        return a is b
    return len(a) == len(b) and all(map(_close, a, b))


def _plain(found: Facts, keys: Iterable[str]) -> dict[str, Any]:
    chosen = {key: found[key] for key in keys if key in found}
    return {key: v[0] if len(v) == 1 else v for key, v in chosen.items()}


@dataclass
class _Part:
    category: Category
    id: str
    key: tuple[Any, ...]
    facts: Facts
    at: Point = (0, 0)


def _differences(placed: Sequence[_Part], library: Sequence[_Part]) -> list[Difference]:
    """Pair the parts of both sides by key, the equal ones first and then the nearest."""
    found: list[Difference] = []
    there: dict[tuple[Any, ...], list[_Part]] = {}
    for part in library:
        there.setdefault(part.key, []).append(part)
    left: list[_Part] = []

    def same(a: _Part, b: _Part) -> bool:
        return all(equal(a.facts.get(k), b.facts.get(k)) for k in a.facts.keys() | b.facts.keys())

    for part in placed:
        others = there.get(part.key, [])
        match = next((other for other in others if same(part, other)), None)
        if match is None:
            left.append(part)
        else:
            others.remove(match)
    for part in left:
        others = there.get(part.key, [])
        if not others:
            whole = _plain(part.facts, part.facts)
            found.append(Difference(part.category, part.id, "added", whole, None))
            continue
        x, y = part.at
        match = min(others, key=lambda o: (o.at[0] - x) ** 2 + (o.at[1] - y) ** 2)
        others.remove(match)
        keys = [
            k
            for k in dict.fromkeys([*part.facts, *match.facts])
            if not equal(part.facts.get(k), match.facts.get(k))
        ]
        mine, theirs = _plain(part.facts, keys), _plain(match.facts, keys)
        found.append(Difference(part.category, part.id, "changed", mine, theirs))
    for part in (p for others in there.values() for p in others):
        whole = _plain(part.facts, part.facts)
        found.append(Difference(part.category, part.id, "removed", None, whole))
    return sorted(found, key=lambda d: (d.category, d.id, d.change))


# Geometry decides which graphics are the same one; a change of line width is then a change.
_GEOMETRY = re.compile(
    r"(values|at|(.+\.)?(start|mid|end|center|radius|xy|size|angle|arc|column_widths|row_heights))\Z"
)


def _graphic(node: Node, place: tuple[Any, ...], label: str) -> _Part:
    found = facts(node)
    shape = tuple(
        (key, *(round(v, 4) if isinstance(v, float) else v for v in values))
        for key, values in sorted(found.items())
        if _GEOMETRY.match(key) and not key.startswith("effects")
    )
    return _Part("graphic", label, ("graphic", node.head, *place, shape), found)


def _grouped(symbol: Node, heads: dict[str, tuple[Category, str]], rest: Category) -> list[_Part]:
    """One part for each setting of the item itself."""
    parts: list[_Part] = []
    for node in symbol.nodes():
        category, label = heads.get(node.head, (rest, node.head))
        found = facts(node)
        if node.head in _UNORDERED and "values" in found:
            found["values"].sort(key=str)
        wrapped = {node.head if k == "values" else f"{node.head}.{k}": v for k, v in found.items()}
        default = _DEFAULTS.get(node.head)
        flag = wrapped.get(node.head, [True])
        if node.head in _IDS or (default is not None and flag == [default]):
            continue
        if node.head == "pin_names" and wrapped.get("pin_names.offset") == [DEFAULT_NAME_OFFSET]:
            del wrapped["pin_names.offset"]
        if node.head == "power" and not wrapped:
            wrapped["power"] = ["global"]  # how KiCad 10 writes it
        if wrapped:
            parts.append(_Part(category, label, (category, label), wrapped))
    return parts


# Symbols

_WORDS = {"ki_keywords", "ki_fp_filters", "ki_description", "ki_locked", "Description"}


def _symbol_parts(symbol: Node, info: FormatInfo) -> list[_Part]:
    body = SymbolBody(symbol, info)
    inside = {"property", "symbol", *GRAPHICS, "pin", *_IDS}
    settings = Node()
    for child in symbol.nodes():
        if child.head not in inside:
            settings.append(child.copy())
    parts = _grouped(settings, {}, "attribute")
    for node in symbol.find_all("property"):
        name = property_name(node)
        category: Category = "property" if name in _WORDS else "field"
        skip = {"at", "effects", "hide"} if name in _WORDS else ()
        found = facts(node, skip)
        found["private"] = [is_private(node)]
        found["values"] = [v for v in found.get("values", []) if v not in (name, "private")]
        parts.append(_Part(category, name, (category, name), found))
    for pin in read_pins(body):
        style = 1 if body.same_style(pin.style, 1) else pin.style
        row = pin.row.pin
        key = ("pin", pin.number, pin.unit, style)
        found = facts(pin.node)
        parts.append(_Part("pin", pin.number, key, found, (row.x, row.y)))
    for unit, own_style, holder in body.holders():
        style = 1 if body.same_style(own_style, 1) else own_style
        if name := holder.value_of("unit_name"):
            label = f"unit {unit} name"
            parts.append(_Part("attribute", label, ("unit_name", unit, style), {"name": [name]}))
        for node in holder.nodes():
            if node.head in GRAPHICS:
                label = f"{node.head} in unit {unit}, body style {style}"
                parts.append(_graphic(node, (unit, style), label))
    return parts


def compare_symbols(placed: Node, library: Node, info: FormatInfo) -> list[Difference]:
    """Compare an embedded symbol with what the sheet would embed now."""
    return _differences(_symbol_parts(placed, info), _symbol_parts(library, info))


# Footprints

_FOOTPRINT_PARTS: dict[str, tuple[Category, str]] = {
    "descr": ("property", "description"),
    "tags": ("property", "keywords"),
    "stackup": ("layer", "copper layers"),
    "private_layers": ("layer", "private layers"),
    "layer": ("layer", "side"),
}
_NOT_COMPARED = frozenset(
    {"version", "generator", "generator_version", "group", "property", "pad", "model", "tedit"}
)
#: Texts of these come from the schematic.
_FROM_SYMBOL = frozenset({"Reference", "Value", "Datasheet", "Description"})


def _footprint_parts(root: Node, layers: LayerTable) -> list[_Part]:
    settings = Node()
    parts: list[_Part] = []
    for node in root.nodes():
        if node.head == "property":
            name = node.get(0) or ""
            found = facts(node, {"at"} if name in _FROM_SYMBOL else ())
            found["values"] = [] if name in _FROM_SYMBOL else found.get("values", [])[1:]
            parts.append(_Part("field", name, ("field", name), found))
        elif node.head == "pad":
            number = node.get(0) or ""
            parts.append(_Part("pad", number, ("pad", number), facts(node), point_of(node, "at")))
        elif node.head == "model":
            path = node.get(0) or ""
            parts.append(_Part("model", path, ("model", path), facts(node)))
        elif node.head == "zone" or node.head.startswith("fp_") or node.head in _DRAWN:
            part = _graphic(node, (), "")
            names = part.facts.get("layer") or part.facts.get("layers") or []
            if node.head == "zone" and "layers" in part.facts:
                # A board keeps only the layers that it has.
                names = [n for n in names if "*" in str(n) or str(n) in layers]
                part.facts["layers"] = names
            where = ", ".join(map(str, names))
            part.id = f"{node.head.removeprefix('fp_')} on {where}"
            part.key = (*part.key, where)
            parts.append(part)
        elif node.head not in _NOT_COMPARED:
            settings.append(node.copy())
    return parts + _grouped(settings, _FOOTPRINT_PARTS, "attribute")


_DRAWN = frozenset({"dimension", "table", "barcode", "image", "point"})


def compare_footprints(
    placed: Node, library: Node, layers: LayerTable, *, linked: bool
) -> list[Difference]:
    """Compare a placed footprint in library form with the library's.

    ``linked`` is for a footprint that belongs to a schematic symbol, which adds its own fields.
    """
    found = _differences(_footprint_parts(placed, layers), _footprint_parts(library, layers))
    if not linked:
        return found
    return [d for d in found if (d.category, d.change) != ("field", "added")]
