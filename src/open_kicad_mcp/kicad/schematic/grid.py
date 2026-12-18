# SPDX-License-Identifier: Apache-2.0
"""Finds what is off the grid, and puts it back (A-SCH-61).

Points that belong together round to the same node as long as each is less than half a step off,
so small offsets can be corrected one by one. Callers must still compare the connections.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal, TypeAlias, get_args

from ..sexpr import Node
from .symbols import mm, node_point, to_units

GridKind: TypeAlias = Literal[
    "wire_endpoint",
    "bus_endpoint",
    "symbol_origin",
    "label",
    "junction",
    "no_connect",
    "bus_entry",
    "sheet",
    "sheet_pin",
]
GRID_KINDS: tuple[GridKind, ...] = get_args(GridKind)

_AT: dict[str, GridKind] = {
    "symbol": "symbol_origin",
    "label": "label",
    "global_label": "label",
    "hierarchical_label": "label",
    "netclass_flag": "label",
    "directive_label": "label",
    "junction": "junction",
    "no_connect": "no_connect",
    "bus_entry": "bus_entry",
    "sheet": "sheet",
}
_LINES: dict[str, GridKind] = {"wire": "wire_endpoint", "bus": "bus_endpoint"}


@dataclass(frozen=True)
class OffGrid:
    """A point that is not on the grid. Positions are in mm."""

    kind: GridKind
    node: Node
    x: float
    y: float
    snapped: tuple[float, float]
    #: Write this point's share of a correction.
    move: Callable[[], None]

    @property
    def offset(self) -> float:
        return round(max(abs(self.x - self.snapped[0]), abs(self.y - self.snapped[1])), 6)


def off_grid(sheet: Node, grid: float, kinds: Iterable[GridKind] = GRID_KINDS) -> list[OffGrid]:
    """Every point that is off, in file order. Fields and the sheet's library are left out."""
    wanted = set(kinds)
    return [p for p in _points(sheet, grid) if p.kind in wanted and p.offset > 0.0001]


def _points(sheet: Node, grid: float) -> Iterator[OffGrid]:
    def snap(value: float) -> float:
        return round(round(value / grid) * grid, 4)

    def point(
        kind: GridKind, node: Node, at: Node, move: Callable[[float, float], None] | None = None
    ) -> OffGrid:
        x, y = (mm(v) for v in node_point(at))
        snapped = snap(x), snap(y)

        def write() -> None:
            at.set(0, snapped[0])
            at.set(1, snapped[1])
            if move is not None:
                move(snapped[0] - x, snapped[1] - y)

        return OffGrid(kind, node, x, y, snapped, write)

    for node in sheet.nodes():
        if node.head in _LINES:
            pts = node.find("pts")
            for corner in pts.find_all("xy") if pts is not None else ():
                yield point(
                    "wire_endpoint" if node.head == "wire" else "bus_endpoint", node, corner
                )
            continue
        kind, at = _AT.get(node.head), node.find("at")
        if kind is None or at is None:
            continue
        size = node.find("size") if kind == "sheet" else None
        if size is not None:
            yield from _sheet(node, at, size, snap)
        else:
            yield point(kind, node, at, _fields_of(node) if kind == "symbol_origin" else None)
        if kind == "sheet":
            for pin in node.find_all("pin"):
                if (place := pin.find("at")) is not None:
                    yield point("sheet_pin", pin, place)


def _fields_of(node: Node) -> Callable[[float, float], None]:
    """Moves the fields along with their symbol or sheet."""

    def move(dx: float, dy: float) -> None:
        for field in node.find_all("property"):
            if (at := field.find("at")) is not None:
                x, y = node_point(at)
                at.set(0, mm(x + to_units(dx)))
                at.set(1, mm(y + to_units(dy)))

    return move


def _sheet(node: Node, at: Node, size: Node, snap: Callable[[float], float]) -> Iterator[OffGrid]:
    """Both corners of a sheet box. The size changes when only one of them moves."""
    (left, top), (width, height) = node_point(at), node_point(size)
    x, y, right, bottom = mm(left), mm(top), mm(left + width), mm(top + height)
    near, far = (snap(x), snap(y)), (snap(right), snap(bottom))

    def origin() -> None:
        (old_x, old_y), (w, h) = node_point(at), node_point(size)
        at.set(0, near[0])
        at.set(1, near[1])
        size.set(0, mm(old_x + w - to_units(near[0])))
        size.set(1, mm(old_y + h - to_units(near[1])))
        _fields_of(node)(near[0] - x, near[1] - y)

    def corner() -> None:
        now_x, now_y = node_point(at)
        size.set(0, mm(to_units(far[0]) - now_x))
        size.set(1, mm(to_units(far[1]) - now_y))

    yield OffGrid("sheet", node, x, y, near, origin)
    yield OffGrid("sheet", node, right, bottom, far, corner)
