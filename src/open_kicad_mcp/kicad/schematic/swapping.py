# SPDX-License-Identifier: Apache-2.0
"""Giving placed symbols another definition (A-SCH-18, A-SCH-19, A-SCH-20)."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeAlias

from ...errors import ErrorKind, OkmError
from ..formats import FormatInfo
from ..libraries import split_lib_id
from ..sexpr import Node
from .checks import refuse
from .embedding import (
    body_styles,
    cache,
    definition,
    embed,
    embedded,
    find_property,
    relaid,
    to_format,
    unit_count,
)
from .fields import definition_of, set_style, style_of, unit_number
from .hierarchy import node_property
from .moving import Pose, set_pose
from .pins import PinMoves, carry_flags, pin_moves, renew_pin_entries
from .symbols import Point, read_symbols
from .wiring import Settled

if TYPE_CHECKING:
    from .edit import SheetEdit

#: Fields that follow the library as long as nobody changed them.
FOLLOWING = ("Value", "Datasheet", "Description")
_MIRROR_SUFFIX = re.compile(r"__m(0|90|180|270)(?:_\d+)?\Z")


@dataclass
class Swap:
    """One placed unit that gets another symbol."""

    symbol: Node
    lib_id: str
    unit: int | None = None
    rotation: int | None = None


@dataclass
class Swapped:
    fields_taken: list[str]
    moves: PinMoves
    flags_moved: list[tuple[str, Point, Point]]
    settled: Settled


def swap_symbols(
    edit: SheetEdit, swaps: Iterable[Swap], *, allow_pin_moves: bool, take_fields: bool
) -> Swapped:
    """Replace what is behind placed units. Identity, position and the user's fields stay."""
    swaps = list(swaps)
    taken: dict[str, None] = {}
    missing: list[dict[str, object]] = []
    for swap in swaps:
        new = embed(edit, swap.lib_id)
        symbol = swap.symbol
        unit = swap.unit or unit_number(symbol)
        if unit > unit_count(new):
            reference = node_property(symbol, "Reference")
            missing.append(
                {
                    "code": "unit_missing",
                    "message": f"{swap.lib_id} has no unit {unit}, which {reference} uses.",
                    "reference": reference,
                    "unit": unit,
                }
            )
            continue
        if take_fields:
            taken |= dict.fromkeys(_take_fields(symbol, definition_of(edit.root, symbol), new))
        _point_at(symbol, swap.lib_id)
        if unit != unit_number(symbol):
            _set_unit(symbol, unit)
        if style_of(symbol) > len(body_styles(new)):
            set_style(symbol, 1, edit.info)
    refuse(missing, path=str(edit.path))
    placed = {s.uuid: s for s in read_symbols(edit.root)}
    for swap in swaps:
        now = placed[swap.symbol.value_of("uuid") or ""]
        if swap.rotation is not None and swap.rotation != now.rotation:
            if take_fields:
                set_pose(swap.symbol, Pose.of(now), Pose(now.at, swap.rotation, now.mirror))
            elif (at := swap.symbol.find("at")) is not None:
                at.set(2, swap.rotation)
    moves, flags, settled = accept_pin_moves(edit, [s.symbol for s in swaps], allow=allow_pin_moves)
    return Swapped(list(taken), moves, flags, settled)


def accept_pin_moves(
    edit: SheetEdit, symbols: Iterable[Node], *, allow: bool, code: str = "connected_pin_moved"
) -> tuple[PinMoves, list[tuple[str, Point, Point]], Settled]:
    """After a change of definition: refuse or report moved pins, and settle the wiring."""
    nodes = {n.value_of("uuid") or "": n for n in symbols}
    graph = edit.graph()
    moves = pin_moves(edit.before, graph, nodes)
    refuse(moves.reasons(allow=allow, code=code), path=str(edit.path))
    for symbol in graph.symbols:
        if symbol.uuid in nodes and symbol.definition is not None:
            renew_pin_entries(symbol.node, [p.number for p in symbol.pins])
    flags = carry_flags(graph, moves)
    return moves, flags, edit.settle()


def _point_at(symbol: Node, lib_id: str) -> None:
    symbol.set_child("lib_id", lib_id)
    if (local := symbol.find("lib_name")) is not None:
        symbol.remove(local)


def _set_unit(symbol: Node, unit: int) -> None:
    symbol.set_child("unit", unit)
    instances = symbol.find("instances")
    for project in instances.find_all("project") if instances is not None else ():
        for path in project.find_all("path"):
            path.set_child("unit", unit)


def _take_fields(symbol: Node, old: Node | None, new: Node) -> list[str]:
    """Follow the new symbol where the value is still the one of the old symbol."""
    if old is None:
        return []
    taken: list[str] = []
    for name in FOLLOWING:
        mine = find_property(symbol, name)
        before, after = _library_text(old, name), _library_text(new, name)
        if mine is not None and mine.get(1) == before and before != after:
            mine.set(1, after)
            taken.append(name)
    return taken


def _library_text(definition: Node, name: str) -> str:
    text = node_property(definition, name)
    return "" if name == "Datasheet" and text == "~" else text


# Remapping --------------------------------------------------------------------------------------


def mirror_rotation(lib_id: str) -> int:
    """The turn in names such as ``C_100n__m90``, which importers give to turned copies."""
    match = _MIRROR_SUFFIX.search(lib_id)
    return int(match[1]) if match else 0


def remap(
    edit: SheetEdit,
    mapping: Mapping[str, str],
    *,
    source_library: str | None,
    turn: bool,
) -> list[Swap]:
    """The placed units whose symbol the mapping replaces."""
    swaps: list[Swap] = []
    for symbol in edit.root.find_all("symbol"):
        old = symbol.value_of("lib_id") or ""
        if old not in mapping or (source_library and old.partition(":")[0] != source_library):
            continue
        at = symbol.find("at")
        angle = round(at.get_float(2, 0) or 0) if at is not None else 0
        extra = mirror_rotation(old) if turn else 0
        swaps.append(Swap(symbol, mapping[old], rotation=(angle + extra) % 360))
    return swaps


def relabel(swap: Swap) -> None:
    """Change the library id and rotation only, without looking at the definition."""
    _point_at(swap.symbol, swap.lib_id)
    if (at := swap.symbol.find("at")) is not None and swap.rotation is not None:
        at.set(2, swap.rotation)


# Refreshing -------------------------------------------------------------------------------------

Canonical: TypeAlias = "str | tuple[Canonical, ...]"


def canonical(node: Node) -> Canonical:
    """The content of a list, whatever its layout, the order of its items or number style."""
    items: list[Canonical] = [_token(a) for a in (node.head, *(a.value for a in node.atoms()))]
    lists = [canonical(n) for n in node.nodes() if n.head != "embedded_fonts"]
    # The order of points is part of a shape.
    return (*items, *(lists if node.head == "pts" else sorted(lists, key=repr)))


def _token(text: str) -> str:
    try:
        return f"{float(text) + 0.0:.4f}"
    except ValueError:
        return text


def same_definition(cached: Node, fresh: Node, info: FormatInfo) -> bool:
    cached = relaid(cached)
    to_format(cached, info)
    return canonical(cached) == canonical(fresh)


@dataclass
class Refreshed:
    updated: list[str] = field(default_factory=list[str])
    injected: list[str] = field(default_factory=list[str])
    unchanged: list[str] = field(default_factory=list[str])
    pins_moved: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    unresolved: dict[str, str] = field(default_factory=dict[str, str])


def refresh_definitions(
    edit: SheetEdit,
    *,
    library: str | None = None,
    lib_ids: Collection[str] | None = None,
    references: Collection[str] | None = None,
    allow_pin_moves: bool = False,
) -> Refreshed:
    """Bring the definitions on a sheet up to date with the libraries."""
    result = Refreshed()
    users: dict[str, list[Node]] = {}
    for symbol in edit.root.find_all("symbol"):
        name = symbol.value_of("lib_name") or symbol.value_of("lib_id") or ""
        users.setdefault(name, []).append(symbol)
    if references is not None:
        wanted = set(references)
        names = [
            n
            for n, nodes in users.items()
            if any(node_property(s, "Reference") in wanted for s in nodes)
        ]
    else:
        cached = [n.get(0) or "" for n in cache(edit.root).find_all("symbol")]
        names = list(dict.fromkeys([*cached, *users]))
    for name in names:
        parts = split_lib_id(name)
        if library is not None and (parts is None or parts[0] != library):
            continue
        if lib_ids is not None and name not in lib_ids:
            continue
        if parts is None:
            result.unresolved[name] = "a copy that exists only on this sheet"
            continue
        try:
            fresh = definition(edit.libraries, name, edit.info)
        except OkmError as exc:
            if exc.kind not in (ErrorKind.NOT_FOUND, ErrorKind.UNSUPPORTED_CAPABILITY):
                raise
            result.unresolved[name] = exc.message
            continue
        old = embedded(edit.root, name)
        if old is None:
            cache(edit.root).append(fresh)
            result.injected.append(name)
        elif same_definition(old, fresh, edit.info):
            result.unchanged.append(name)
        else:
            cache(edit.root).replace(old, fresh)
            uuids = [s.value_of("uuid") or "" for s in users.get(name, ())]
            moves = pin_moves(edit.before, edit.graph(), uuids)
            moved = [c.number for c in moves.changes if c.connected or c.meets]
            if moved:
                result.pins_moved[name] = list(dict.fromkeys(moved))
            if moved and not allow_pin_moves:
                cache(edit.root).replace(fresh, old)
            else:
                result.updated.append(name)
    return result
