# SPDX-License-Identifier: Apache-2.0
"""Drawing wires on one sheet (A-SCH-05, A-SCH-10, A-SCH-11, A-SCH-13).

An edit changes the sheet's tree, then calls ``settle_wiring`` with the graph from before the
edit. That breaks wires and keeps junctions the way Eeschema does, and returns the new graph.
``Obstacles`` tells what planned geometry would touch before it is drawn.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Node, build, sym
from .checks import needs_junction, point_dict
from .connectivity import (
    BusEntry,
    Item,
    Junction,
    Label,
    NoConnect,
    Pin,
    SheetGraph,
    SheetPin,
    Wire,
    distance,
    points_of,
    segments,
    strictly_inside,
)
from .symbols import Point, mm, stacked_numbers

Route: TypeAlias = Literal["auto", "hv", "vh"]
RouteShape: TypeAlias = Literal["straight", "hv", "vh"]

#: One step on the sheet for each outward direction of a pin.
STEPS: dict[int, Point] = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}


def step(point: Point, direction: int, length: int) -> Point:
    """The point ``length`` away in a pin's outward direction."""
    dx, dy = STEPS[direction]
    return (point[0] + dx * length, point[1] + dy * length)


def find_pin(
    graph: SheetGraph, reference: str, pin: str, *, pins: Sequence[Pin] | None = None
) -> Pin:
    """A pin by number, or else by a name that only one pin of the part has (C.8).

    ``pins`` are the pins of the part if its reference does not tell, as with ``R?``.
    """
    if pins is None and not any(s.stored_reference == reference for s in graph.symbols):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no {reference} on this sheet.",
            what="reference",
            name=reference,
        )
    if pins is None:
        pins = [p for p in graph.pins if p.symbol.stored_reference == reference]
    if found := [p for p in pins if pin in (p.pin.number, *stacked_numbers(p.pin.number))]:
        # A pin that is drawn twice connects at the longer one.
        return max(found, key=lambda p: p.pin.length)
    found = [p for p in pins if p.pin.name == pin]
    if len({p.pin.number for p in found}) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"Several pins of {reference} are named {pin}. Use a pin number.",
            target=f"{reference}.{pin}",
            candidates=[p.pin.number for p in found],
        )
    if not found:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference} has no pin {pin} on this sheet.",
            what="pin",
            name=f"{reference}.{pin}",
            available_pins=[{"number": p.pin.number, "name": p.pin.name} for p in pins],
        )
    return found[0]


# New items


def wire_node(start: Point, end: Point, *, head: Literal["wire", "bus"] = "wire") -> Node:
    return build(head, _pts((start, end)), _stroke(), build("uuid", new_uuid()))


def bus_entry_node(wire_side: Point, bus_side: Point) -> Node:
    (x, y), (bx, by) = wire_side, bus_side
    size = build("size", mm(bx - x), mm(by - y))
    return build("bus_entry", build("at", mm(x), mm(y)), size, _stroke(), build("uuid", new_uuid()))


def junction_node(at: Point) -> Node:
    return build(
        "junction",
        build("at", mm(at[0]), mm(at[1])),
        build("diameter", 0),
        build("color", 0, 0, 0, 0),
        build("uuid", new_uuid()),
    )


def _pts(points: Iterable[Point]) -> Node:
    return build("pts", *(build("xy", mm(x), mm(y)) for x, y in points))


def _stroke() -> Node:
    return build("stroke", build("width", 0), build("type", sym("default")))


# Splits and junctions


@dataclass
class Settled:
    """The sheet after an edit, and what was changed to keep its wiring in order."""

    graph: SheetGraph
    junctions_added: list[Point] = field(default_factory=list[Point])
    junctions_removed: list[Point] = field(default_factory=list[Point])
    wires_split: int = 0


def settle_wiring(
    before: SheetGraph, sheet: Node, variables: Mapping[str, str] | None = None
) -> Settled:
    """Break wires and maintain junctions around everything that changed since ``before``.

    A wire is broken where a wire end, pin, sheet pin, junction or bus entry was added on its
    span, and where a new or moved wire passes over one. Junctions that the edit itself added
    stay; others beside a change are added or removed as needed. The rest of the sheet is left
    as it is.
    """
    graph = SheetGraph(sheet, variables)
    old, new = _drawing(before), _drawing(graph)
    changed = [item for key, item in new.items() if key not in old]
    ends = [(p, _layers(item)) for item in new.values() for p in points_of(item)]
    fresh = {p for item in changed for p in points_of(item)}
    for wire in changed:
        if isinstance(wire, Wire):
            fresh.update(p for p, layers in ends if wire.node.head in layers and wire.passes(p))
    gone = {p for key, item in old.items() if key not in new for p in points_of(item)}

    fresh_ends = [(p, layers) for p, layers in ends if p in fresh]
    split = 0
    for wire in (*graph.wires, *graph.buses):
        stops = {p for p, layers in fresh_ends if wire.node.head in layers and wire.passes(p)}
        if stops:
            # Break it at older junctions too, as Eeschema would. KiCad 9.0.6 was seen not to join
            # the wire at a junction that was left on its span.
            stops.update(j.at for j in graph.junctions if wire.passes(j.at))
            split += split_wire(sheet, wire, stops)
    if split:
        graph = SheetGraph(sheet, variables)
    if _drop_repeats(sheet, graph, {wire.uuid for wire in (*before.wires, *before.buses)}):
        graph = SheetGraph(sheet, variables)
    settled = Settled(graph, wires_split=split)
    requested = {item.uuid for item in changed if isinstance(item, Junction)}
    for point in sorted(fresh | gone):
        here = [item for item in graph.at(point) if isinstance(item, Junction)]
        needed = needs_junction(graph, point) or _bus_arms(graph, point) >= 3
        if needed and not here and point in fresh:
            _add_junction(sheet, point)
            settled.junctions_added.append(point)
        elif here and not needed and not any(j.uuid in requested for j in here):
            for junction in here:
                sheet.remove(junction.node)
            settled.junctions_removed.append(point)
    if settled.junctions_added or settled.junctions_removed:
        settled.graph = SheetGraph(sheet, variables)
    return settled


def _drop_repeats(sheet: Node, graph: SheetGraph, old: set[str]) -> bool:
    """Remove new wires that lie exactly on another wire."""
    dropped = False
    for layer in (graph.wires, graph.buses):
        seen: set[frozenset[Point]] = set()
        for wire in sorted(layer, key=lambda w: w.uuid not in old):
            place = frozenset(wire.points)
            if place in seen and wire.uuid not in old:
                sheet.remove(wire.node)
                dropped = True
            seen.add(place)
    return dropped


def wires_along(wires: Iterable[Wire], start: Point, end: Point) -> list[Wire]:
    """The wires that lie on a straight line between two points, from ``start`` on."""
    on_line = [
        wire
        for wire in wires
        if all(p in (start, end) or strictly_inside(p, start, end) for p in wire.points)
    ]
    return sorted(on_line, key=lambda w: min(distance(start, p) for p in w.ends))


def split_wire(sheet: Node, wire: Wire, stops: set[Point]) -> int:
    """Break a wire or bus at points on its span; returns how many pieces that added.

    The first piece keeps the UUID.
    """
    runs: list[list[Point]] = [[wire.points[0]]]
    for start, end in segments(wire):
        inside = [p for p in stops if strictly_inside(p, start, end)]
        inside.sort(key=lambda p: abs(p[0] - start[0]) + abs(p[1] - start[1]))
        for point in (*inside, end):
            runs[-1].append(point)
            if point in stops and point != wire.ends[1]:
                runs.append([point])
    last = wire.node
    for run in runs[1:]:
        piece = wire.node.copy()
        _redraw(piece, run)
        piece.set_child("uuid", new_uuid())
        last = sheet.insert_after(last, piece)
    _redraw(wire.node, runs[0])
    return len(runs) - 1


def _redraw(wire: Node, points: Sequence[Point]) -> None:
    pts = wire.find("pts")
    assert pts is not None
    old = list(pts.find_all("xy"))
    for node, (x, y) in zip(old, points, strict=False):
        node.set(0, mm(x))
        node.set(1, mm(y))
    for node in old[len(points) :]:
        pts.remove(node)


def _drawing(graph: SheetGraph) -> dict[tuple[Any, ...], Item]:
    """Everything that can end or break a wire, by what and where it is."""
    found: dict[tuple[Any, ...], Item] = {}
    for item in (*graph.wires, *graph.buses, *graph.sheet_pins, *graph.entries, *graph.junctions):
        found[(item.uuid, *points_of(item))] = item
    for pin in graph.pins:
        found[(pin.symbol.uuid, pin.pin.number, pin.at)] = pin
    return found


def _layers(item: Item) -> tuple[str, ...]:
    """Whether an item's points break wires, buses or both."""
    match item:
        case Wire():
            return (item.node.head,)
        case Junction():
            return ("wire", "bus")
        case SheetPin():
            return ("bus",) if item.is_bus else ("wire",)
        case _:
            return ("wire",)


def _bus_arms(graph: SheetGraph, point: Point) -> int:
    return sum(bus.ends.count(point) + 2 * bus.passes(point) for bus in graph.buses)


def _add_junction(sheet: Node, at: Point) -> None:
    anchor = sheet.find("junction") or sheet.find("wire") or sheet.find("bus")
    assert anchor is not None
    sheet.insert_before(anchor, junction_node(at))


# What planned geometry touches


@dataclass(frozen=True)
class Contact:
    item: Item
    at: Point


class Obstacles:
    """What a new wire or label on a sheet could touch. Planned items can be added."""

    def __init__(self, graph: SheetGraph) -> None:
        self._graph = graph
        self._points: list[tuple[Point, Item]] = []
        self._wires: list[Wire] = []
        for item in (
            *graph.wires,
            *graph.pins,
            *(label for label in graph.labels if not label.is_bus and label.type != "directive"),
            *(pin for pin in graph.sheet_pins if not pin.is_bus),
            *graph.entries,
            *(junction for junction in graph.junctions if not graph.on_bus(junction.at)),
            *graph.no_connects,
        ):
            self.add(item)

    def add(self, item: Item) -> None:
        self._points.extend((point, item) for point in points_of(item))
        if isinstance(item, Wire):
            self._wires.append(item)

    def contacts(self, path: Sequence[Point], *, allowed: Iterable[Point] = ()) -> list[Contact]:
        """What a wire along ``path`` touches. A path of one point is the anchor of a label.

        Crossing a wire is no contact. Whatever is at an ``allowed`` point is left out.
        """
        allowed = set(allowed)
        runs = list(itertools.pairwise(path))
        found = [
            Contact(item, point)
            for point, item in self._points
            if point not in allowed
            and (point in path or any(strictly_inside(point, *run) for run in runs))
        ]
        for point in path:
            if point not in allowed:
                found += (Contact(wire, point) for wire in self._wires if wire.passes(point))
        return found

    def reasons(self, contacts: Iterable[Contact], **extra: Any) -> list[dict[str, Any]]:
        """``unintended_contact`` reasons of a ``plan_blocked`` error, one for each item."""
        first: dict[int, Contact] = {}
        for contact in contacts:
            first.setdefault(id(contact.item), contact)
        return [{**self._reason(contact), **extra} for contact in first.values()]

    def _reason(self, contact: Contact) -> dict[str, Any]:
        item, at = contact.item, contact.at
        group = self._graph.group_of(item)
        where = f"({mm(at[0])}, {mm(at[1])})"
        return {
            "code": "unintended_contact",
            "message": f"The connection would touch {item_text(item)} at {where}.",
            "item": item_dict(item),
            "at": point_dict(at),
            "net": group.name if group else item.text if isinstance(item, Label) else None,
        }


def item_dict(item: Item) -> dict[str, str]:
    match item:
        case Pin():
            reference = item.symbol.stored_reference
            return {"kind": "pin", "reference": reference, "pin": item.pin.number}
        case Label():
            return {"kind": f"{item.type}_label", "uuid": item.uuid, "text": item.text}
        case SheetPin():
            return {"kind": "sheet_pin", "uuid": item.uuid, "text": item.name}
        case Wire() | BusEntry() | Junction() | NoConnect():
            return {"kind": item.node.head, "uuid": item.uuid}


def item_text(item: Item) -> str:
    match item:
        case Pin():
            return f"pin {item.pin.number} of {item.symbol.stored_reference}"
        case Label():
            return f"the label {item.text}"
        case SheetPin():
            return f"the sheet pin {item.name}"
        case _:
            return f"a {item.node.head.replace('_', ' ')}"


# Routing


def routes(
    start: Point, end: Point, route: Route = "auto"
) -> Iterator[tuple[RouteShape, list[Point]]]:
    """The routes to try between two points, best first."""
    if start[0] == end[0] or start[1] == end[1]:
        yield "straight", [start, end]
        return
    if route != "vh":
        yield "hv", [start, (end[0], start[1]), end]
    if route != "hv":
        yield "vh", [start, (start[0], end[1]), end]


@dataclass(frozen=True)
class FoundRoute:
    shape: RouteShape
    path: list[Point]


def find_route(
    obstacles: Obstacles, start: Point, end: Point, route: Route = "auto"
) -> FoundRoute | list[dict[str, Any]]:
    """The first route that touches nothing between its ends, or what every candidate touched."""
    reasons: list[dict[str, Any]] = []
    for shape, path in routes(start, end, route):
        contacts = obstacles.contacts(path, allowed=(start, end))
        if not contacts:
            return FoundRoute(shape, path)
        reasons += obstacles.reasons(contacts, route=shape)
    return reasons
