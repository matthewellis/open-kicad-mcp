# SPDX-License-Identifier: Apache-2.0
"""Pins that a change of definition, unit or style moves (A-SCH-18)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..documents import new_uuid
from ..sexpr import Node, build
from .checks import flagged, point_dict, touched
from .connectivity import NoConnect, Pin, SheetGraph
from .symbols import PlacedSymbol, Point, mm


def _dict(point: Point | None) -> dict[str, float] | None:
    return point_dict(point) if point is not None else None


@dataclass(frozen=True)
class PinChange:
    """A pin that is not where it was, or is new or gone."""

    reference: str
    number: str
    unit: int
    old: Point | None
    new: Point | None
    #: Something besides the pin itself, or a no-connect flag, was at the old place.
    connected: bool
    #: Only a no-connect flag was there.
    flag_only: bool
    #: Something is at the new place.
    meets: bool


@dataclass
class PinMoves:
    changes: list[PinChange] = field(default_factory=list[PinChange])

    @property
    def broken(self) -> list[PinChange]:
        return [c for c in self.changes if c.connected and not c.flag_only]

    def reasons(self, *, allow: bool, code: str = "connected_pin_moved") -> list[dict[str, Any]]:
        """Why the change must not be made, as reasons of a ``plan_blocked`` error."""
        found: list[dict[str, Any]] = []
        for change in self.changes:
            where = {"reference": change.reference, "pin": change.number, "unit": change.unit}
            pin = f"Pin {change.number} of {change.reference}"
            if change.flag_only and change.new is None:
                found.append(
                    {
                        "code": "no_connect_unmappable",
                        "message": f"{pin} has a no-connect flag and would be gone.",
                        **where,
                        "at": _dict(change.old),
                    }
                )
            elif change.connected and not change.flag_only and not allow:
                what = "would be gone" if change.new is None else "would move"
                found.append(
                    {
                        "code": code,
                        "message": f"{pin} is connected and {what}.",
                        **where,
                        "from": _dict(change.old),
                        "to": _dict(change.new),
                    }
                )
            elif change.meets and not allow:
                found.append(
                    {
                        "code": "net_merge",
                        "message": f"{pin} would land on another connection.",
                        **where,
                        "at": _dict(change.new),
                        "nets": [],
                    }
                )
        return found


def pin_moves(before: SheetGraph, after: SheetGraph, symbols: Iterable[str]) -> PinMoves:
    """Compare the pins of some symbols, given by UUID. Unknown definitions are left out."""
    wanted = set(symbols)
    old = {s.uuid: s for s in before.symbols if s.uuid in wanted and s.definition is not None}
    new = {s.uuid: s for s in after.symbols if s.uuid in wanted and s.definition is not None}
    moves = PinMoves()
    for uuid in old.keys() & new.keys():
        was, now = _by_number(old[uuid]), _by_number(new[uuid])
        reference, unit = new[uuid].stored_reference, new[uuid].unit
        for number in dict.fromkeys([*was, *now]):
            earlier, later = was.get(number, []), now.get(number, [])
            kept = {p.at for p in earlier} & {p.at for p in later}
            lost = [p for p in earlier if p.at not in kept]
            gained = [p for p in later if p.at not in kept]
            for i in range(max(len(lost), len(gained))):
                a = lost[i] if i < len(lost) else None
                b = gained[i] if i < len(gained) else None
                joined = a is not None and touched(before, a)
                flag = a is not None and flagged(before, a)
                meets = b is not None and _meets(after, b)
                moves.changes.append(
                    PinChange(
                        reference,
                        number,
                        unit,
                        a.at if a else None,
                        b.at if b else None,
                        joined or flag,
                        flag and not joined,
                        meets,
                    )
                )
    moves.changes.sort(key=lambda c: (c.reference, c.unit, c.number))
    return moves


def _by_number(symbol: PlacedSymbol) -> dict[str, list[Pin]]:
    found: dict[str, list[Pin]] = {}
    for pin in symbol.pins:
        found.setdefault(pin.number, []).append(Pin(symbol, pin))
    return found


def _meets(graph: SheetGraph, pin: Pin) -> bool:
    return touched(graph, pin) or flagged(graph, pin) or bool(graph.wires_through(pin.at))


def carry_flags(graph: SheetGraph, moves: PinMoves) -> list[tuple[str, Point, Point]]:
    """Move no-connect flags with their pins. ``graph`` holds the nodes being edited."""
    moved: list[tuple[str, Point, Point]] = []
    for change in moves.changes:
        if change.flag_only and change.old is not None and change.new is not None:
            for item in graph.at(change.old):
                if isinstance(item, NoConnect):
                    put(item.node, change.new)
                    moved.append((item.uuid, change.old, change.new))
    return moved


def put(node: Node, at: Point) -> None:
    """Set the position in ``(at x y ...)`` and keep the angle."""
    spot = node.find("at")
    assert spot is not None
    spot.set(0, mm(at[0]))
    spot.set(1, mm(at[1]))


def renew_pin_entries(symbol: Node, numbers: Iterable[str]) -> None:
    """One ``(pin ...)`` entry for each pin of the placed unit; known pins keep theirs."""
    wanted = sorted(set(numbers))
    old = {p.get(0): p for p in symbol.find_all("pin")}
    for number, node in old.items():
        if number not in wanted:
            symbol.remove(node)
    anchor = list(symbol.find_all("property"))[-1]
    for number in wanted:
        if number in old:
            anchor = old[number]
        else:
            anchor = symbol.insert_after(anchor, build("pin", number, build("uuid", new_uuid())))
