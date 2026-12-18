# SPDX-License-Identifier: Apache-2.0
"""Swapping the labels on pins, the connections of pins, and units (A-INV-SCH-08).

Each swap knows which pins should change places in the netlist. ``check_partition`` refuses the
result unless that is exactly what happened.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...errors import ErrorKind, OkmError
from ..app_settings import config_dir
from ..json_file import get_at
from ..sexpr import Node
from .checks import NetMerge, conflicting_names, merge_reasons, point_dict, refuse
from .connectivity import Junction, Label, NoConnect, Pin, SheetGraph, Wire, points_of
from .embedding import find_property
from .fields import definition_of
from .labels import move as move_label
from .labels import turn as turn_label
from .moving import Pose, set_pose
from .pins import put
from .symbols import LibraryPin, Point, mm
from .wiring import Obstacles, wire_node

if TYPE_CHECKING:
    from .edit import SheetEdit

PinKey = tuple[str, str]
_SETTING = ("input", "allow_unconstrained_pin_swaps")


def key_of(pin: Pin) -> PinKey:
    return pin.symbol.stored_reference, pin.pin.number


def partition(graph: SheetGraph) -> set[frozenset[PinKey]]:
    """Which component pins share a net."""
    return {
        frozenset(key_of(p) for p in group.pins if not p.symbol.is_power)
        for group in graph.groups
        if any(not p.symbol.is_power for p in group.pins)
    }


def net_names(graph: SheetGraph) -> dict[PinKey, str | None]:
    return {
        key_of(p): group.name for group in graph.groups for p in group.pins if not p.symbol.is_power
    }


def check_partition(edit: SheetEdit, swapped: Mapping[PinKey, PinKey]) -> None:
    """Refuse unless the nets are those before with the swapped pins exchanged."""
    after = edit.graph()
    old = {n for g in edit.before.groups for n in conflicting_names(g)}
    merges = [
        NetMerge(names, points_of(g.names[0].item)[0])
        for g in after.groups
        if (names := conflicting_names(g)) and not set(names) <= old
    ]
    refuse(merge_reasons(merges), path=str(edit.path))
    expected = {frozenset(swapped.get(k, k) for k in net) for net in partition(edit.before)}
    if partition(after) != expected:
        refuse(
            [
                {
                    "code": "unintended_contact",
                    "message": "The swap would also change other connections.",
                }
            ],
            path=str(edit.path),
            hint="Tidy the wiring at these pins so that each has its own stub, and retry.",
        )


def both_ways(pairs: Iterable[tuple[PinKey, PinKey]]) -> dict[PinKey, PinKey]:
    found: dict[PinKey, PinKey] = {}
    for a, b in pairs:
        found[a], found[b] = b, a
    return found


# Labels on pins ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Naming:
    """What names the net of a pin: a label or a power symbol, at the pin or one wire away."""

    item: Label | Pin
    at: Point

    def describe(self) -> str:
        if isinstance(self.item, Label):
            return f"label {self.item.text}"
        return f"power symbol {self.item.symbol.stored_value}"


def naming_of(graph: SheetGraph, pin: Pin) -> Naming | None:
    def namer(point: Point, *, but: Iterable[object]) -> Naming | None:
        here = [i for i in graph.at(point) if i not in but]
        names = [
            i
            for i in here
            if (isinstance(i, Label) and not i.is_bus and i.type != "directive")
            or (isinstance(i, Pin) and i.symbol.is_power)
        ]
        others = [i for i in here if i not in names and not isinstance(i, Junction)]
        if len(names) == 1 and not others and not graph.wires_through(point):
            return Naming(names[0], point)
        return None

    here = [i for i in graph.at(pin.at) if i is not pin]
    wires = [i for i in here if isinstance(i, Wire)]
    if found := namer(pin.at, but=[pin]):
        return found
    if len(wires) == 1 and len(here) == 1 and not graph.wires_through(pin.at):
        wire = wires[0]
        far = wire.ends[1] if wire.ends[0] == pin.at else wire.ends[0]
        return namer(far, but=[wire])
    return None


def require_naming(graph: SheetGraph, pin: Pin) -> Naming:
    found = naming_of(graph, pin)
    if found is None:
        refuse(
            [
                {
                    "code": "no_label_on_pin",
                    "message": f"Pin {pin.pin.number} of {pin.symbol.stored_reference} has no "
                    "label or power symbol of its own, at the pin or at the end of one wire.",
                    "reference": pin.symbol.stored_reference,
                    "pin": pin.pin.number,
                }
            ]
        )
    assert found is not None
    return found


def exchange_names(a: Naming, b: Naming) -> None:
    """Each name goes where the other was. Labels keep their own turn; power symbols too."""
    for item, goal, other in ((a.item, b.at, b.item), (b.item, a.at, a.item)):
        if isinstance(item, Label):
            move_label(item.node, goal)
            if isinstance(other, Label):
                turn_label(item.node, other.rotation)
        else:
            symbol = item.symbol
            old = Pose.of(symbol)
            new = Pose(
                (old.at[0] + goal[0] - item.at[0], old.at[1] + goal[1] - item.at[1]),
                old.rotation,
                old.mirror,
            )
            if isinstance(other, Pin):
                theirs = Pose.of(other.symbol)
                new = Pose(new.at, theirs.rotation, theirs.mirror)
            set_pose(symbol.node, old, new)


# Pins -------------------------------------------------------------------------------------------


def swap_connections(edit: SheetEdit, a: Pin, b: Pin) -> list[str]:
    """Take what is at each pin to the other pin. Returns UUIDs of wires left diagonal."""
    graph = edit.graph()
    moves: list[tuple[Any, Point, Point]] = []
    for pin, goal in ((a, b.at), (b, a.at)):
        if graph.wires_through(pin.at):
            _refuse_pin(pin, "pin_on_wire", "a wire passes over it")
        for item in graph.at(pin.at):
            if isinstance(item, Pin):
                if item.symbol.uuid != pin.symbol.uuid:
                    _refuse_pin(pin, "pin_on_pin", "another pin touches it")
                continue
            moves.append((item, pin.at, goal))
    bent: list[tuple[Wire, int, Point, Point]] = []
    for item, old, new in moves:
        if isinstance(item, Wire):
            index = 0 if item.ends[0] == old else len(item.points) - 1
            pts = item.node.find("pts")
            assert pts is not None
            corner = list(pts.find_all("xy"))[index]
            corner.set(0, mm(new[0]))
            corner.set(1, mm(new[1]))
            far = item.points[1] if index == 0 else item.points[-2]
            if far[0] != new[0] and far[1] != new[1]:
                bent.append((item, index, far, new))
        elif isinstance(item, Label):
            move_label(item.node, new)
        elif isinstance(item, (NoConnect, Junction)):
            put(item.node, new)
    return _straighten(edit, bent)


def _straighten(edit: SheetEdit, bent: list[tuple[Wire, int, Point, Point]]) -> list[str]:
    """Give a wire that became diagonal a corner, where the corner touches nothing."""
    obstacles = Obstacles(edit.graph())
    left: list[str] = []
    for wire, index, far, new in bent:
        for corner in ((new[0], far[1]), (far[0], new[1])):
            if not obstacles.contacts([far, corner, new], allowed=[far, new]):
                pts = wire.node.find("pts")
                assert pts is not None
                end = list(pts.find_all("xy"))[index]
                end.set(0, mm(corner[0]))
                end.set(1, mm(corner[1]))
                edit.place(wire_node(corner, new))
                break
        else:
            left.append(wire.uuid)
    return left


def _refuse_pin(pin: Pin, code: str, why: str) -> None:
    refuse(
        [
            {
                "code": code,
                "message": f"Pin {pin.pin.number} of {pin.symbol.stored_reference} cannot swap: "
                f"{why}.",
                "at": point_dict(pin.at),
            }
        ]
    )


def same_role(a: Pin, b: Pin) -> bool:
    """KiCad files do not mark pins as swappable. Pins of one type and name are alike."""
    return a.pin.type == b.pin.type and a.pin.name == b.pin.name


# Units ------------------------------------------------------------------------------------------


def unit_pins(symbol: Node, unit: int, pins: Iterable[LibraryPin]) -> list[LibraryPin]:
    style = int(symbol.value_of("body_style") or symbol.value_of("convert") or 1)
    return [p for p in pins if p.unit == unit and p.style in (0, style)]


def units_alike(a: list[LibraryPin], b: list[LibraryPin]) -> tuple[bool, bool]:
    """Whether the pins of two units sit alike, and whether they are also of one kind."""
    if len(a) != len(b):
        return False, False
    placed = all((p.x, p.y, p.angle) == (q.x, q.y, q.angle) for p, q in zip(a, b, strict=True))
    kind = all((p.type, p.name) == (q.type, q.name) for p, q in zip(a, b, strict=True))
    return placed, kind


def locked_units(sheet: Node, symbol: Node) -> bool:
    """A symbol whose units are not interchangeable carries ki_locked."""
    definition = definition_of(sheet, symbol)
    return definition is not None and find_property(definition, "ki_locked") is not None


def exchange_units(a: Node, b: Node) -> None:
    """The two placed units take each other's unit number, in every use, and pin entries."""
    numbers = (int(a.value_of("unit") or 1), int(b.value_of("unit") or 1))
    pins = [list(a.find_all("pin")), list(b.find_all("pin"))]
    for node, number, own in ((a, numbers[1], pins[0]), (b, numbers[0], pins[1])):
        node.set_child("unit", number)
        for path in node.walk():
            if path.head == "path" and path.find("unit") is not None:
                path.set_child("unit", number)
        for pin in own:
            node.remove(pin)
    for node, theirs in ((a, pins[1]), (b, pins[0])):
        end = node.find("instances")
        for pin in theirs:
            node.insert_before(end, pin) if end is not None else node.append(pin)


def unconstrained_allowed(cli: str | None) -> bool:
    """KiCad 10 keeps the permission in its own preferences, not in the project."""
    path, _ = config_dir(10, cli).file("eeschema")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return get_at(data, _SETTING) is True


def not_allowed(what: str, hint: str) -> OkmError:
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"{what} Nothing was written.",
        reason="swap_not_allowed",
        hint=hint,
        reasons=[{"code": "swap_not_allowed", "message": what}],
    )
