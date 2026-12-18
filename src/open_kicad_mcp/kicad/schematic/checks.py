# SPDX-License-Identifier: Apache-2.0
"""Loose ends on one sheet (A-SCH-55) and what a change of the drawing joins (A-SCH-09)."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ...errors import ErrorKind, OkmError
from .connectivity import (
    GLOBAL_SOURCES,
    BusEntry,
    DisjointSet,
    Group,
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
)
from .design import DesignTrace, SheetPart
from .hierarchy import SheetInstance
from .symbols import Point, mm

if TYPE_CHECKING:
    from .edit import SheetEdit


@dataclass(frozen=True)
class WireEnd:
    wire: Wire
    end: Literal["start", "end"]

    @property
    def at(self) -> Point:
        return self.wire.ends[0 if self.end == "start" else 1]


@dataclass(frozen=True)
class Target:
    """Something a loose end could connect to. A wire end keeps which end it is."""

    item: Pin | Label | SheetPin | WireEnd
    at: Point
    distance: float


@dataclass(frozen=True)
class TContact:
    """A wire end on the span of another wire. KiCad joins them only with a junction."""

    end: WireEnd
    span: Wire
    has_junction: bool


def wire_ends(graph: SheetGraph) -> Iterator[WireEnd]:
    for wire in graph.wires:
        yield WireEnd(wire, "start")
        yield WireEnd(wire, "end")


def t_contacts(graph: SheetGraph) -> list[TContact]:
    return [
        TContact(end, span, graph.junction_at(end.at))
        for end in wire_ends(graph)
        for span in graph.wires_through(end.at)
        if span is not end.wire
    ]


def dangling_ends(graph: SheetGraph) -> list[WireEnd]:
    """Wire ends that touch nothing, or only the span of a wire without a junction there."""
    return [
        end
        for end in wire_ends(graph)
        if not _touches(graph, end.at, (Wire, Pin, Label, SheetPin, BusEntry, NoConnect), end.wire)
    ]


def unconnected_pins(graph: SheetGraph) -> list[Pin]:
    """Pins, also of power symbols, that should be connected but touch nothing."""
    return [pin for pin in graph.pins if needs_connection(graph, pin) and not touched(graph, pin)]


def needs_connection(graph: SheetGraph, pin: Pin) -> bool:
    if pin.pin.type == "no_connect" or flagged(graph, pin):
        return False
    # An invisible power input of a component is connected by its name.
    return pin.symbol.is_power or graph.net_name(pin) is None


def flagged(graph: SheetGraph, pin: Pin) -> bool:
    """Whether a no-connect flag sits on the pin."""
    return any(isinstance(item, NoConnect) for item in graph.at(pin.at))


def touched(graph: SheetGraph, pin: Pin) -> bool:
    """Whether anything but another pin of the same symbol connects at the pin."""
    if _touches(graph, pin.at, (Wire, Label, SheetPin, BusEntry)):
        return True
    return any(isinstance(i, Pin) and i.symbol is not pin.symbol for i in graph.at(pin.at))


def _touches(
    graph: SheetGraph, point: Point, kinds: tuple[type[Item], ...], but: Item | None = None
) -> bool:
    if any(isinstance(item, kinds) and item is not but for item in graph.at(point)):
        return True
    return graph.junction_at(point) and any(w is not but for w in graph.wires_through(point))


def floating_labels(graph: SheetGraph) -> list[Label]:
    """Labels whose anchor touches no wire, bus, pin, sheet pin or bus entry."""
    return [
        label
        for label in graph.labels
        if label.type != "directive"
        and not any(isinstance(i, (Wire, Pin, SheetPin, BusEntry)) for i in graph.at(label.at))
        and not graph.wires_through(label.at)
        and not graph.on_bus(label.at)
    ]


def labels_without_pins(graph: SheetGraph) -> list[Label]:
    """Local labels whose net on this sheet reaches no component pin and no sheet pin."""
    found: list[Label] = []
    for label in graph.labels:
        group = None if label.type != "local" or label.is_bus else graph.group_of(label)
        if group is not None and not group.component_pins and not group.sheet_pins:
            found.append(label)
    return found


def near_targets(graph: SheetGraph, loose: WireEnd | Pin, radius: float) -> list[Target]:
    """What lies within ``radius`` of a loose end but not on it, nearest first.

    Items at the same point count once, a pin before a label before a wire end.
    """
    here = loose.at
    wire = loose.wire if isinstance(loose, WireEnd) else None
    symbol = loose.symbol if isinstance(loose, Pin) else None
    items: list[Pin | Label | SheetPin | WireEnd] = [
        *(p for p in graph.pins if p.symbol is not symbol),
        *(label for label in graph.labels if not label.is_bus and label.type != "directive"),
        *(p for p in graph.sheet_pins if not p.is_bus),
        *(e for e in wire_ends(graph) if e.wire is not wire),
    ]
    found: dict[Point, Target] = {}
    for item in items:
        away = distance(here, item.at)
        if 0 < away <= radius:
            found.setdefault(item.at, Target(item, item.at, away))
    return sorted(found.values(), key=lambda t: t.distance)


@dataclass(frozen=True)
class NetMerge:
    """A change that leaves one net or bus with names that none had together before."""

    names: tuple[str, ...]
    #: A place where the change joins them.
    at: Point


def net_merges(before: SheetGraph, after: SheetGraph) -> list[NetMerge]:
    """Nets of ``after`` that join named nets of ``before``, or give a named net another name.

    Both graphs must come from versions of one sheet, where items keep their UUIDs. A net without
    a name joins anything, and a net that had several names before may keep them. Buses count too,
    by their bus labels.
    """
    old = _owners(before)
    merges: list[NetMerge] = []
    for group in after.groups:
        joined = [part.texts for part in _origins(group, old) if part.names]
        if len(joined) > 1 or _is_new(group.texts, (g.texts for g in before.groups)):
            names = sorted(group.texts.union(*joined))
            merges.append(NetMerge(tuple(names), _joint(before, after, group)))
    known = [texts for texts, _ in _bus_names(before)]
    for texts, at in _bus_names(after):
        if _is_new(texts, known):
            merges.append(NetMerge(tuple(sorted(texts)), at))
    return merges


def _is_new(texts: set[str], known: Iterable[set[str]]) -> bool:
    """Whether these are several names that nothing had together before."""
    return len(texts) > 1 and not any(texts <= other for other in known)


def _bus_names(graph: SheetGraph) -> list[tuple[set[str], Point]]:
    """The labels on each run of joined buses, and where one of them is."""
    buses = graph.buses
    joined = DisjointSet(len(buses))
    first: dict[Point, int] = {}
    for i, bus in enumerate(buses):
        for point in bus.ends:
            joined.union(first.setdefault(point, i), i)
    for junction in graph.junctions:
        here = [
            i for i, bus in enumerate(buses) if junction.at in bus.ends or bus.passes(junction.at)
        ]
        for i in here[1:]:
            joined.union(here[0], i)
    found: dict[int, tuple[set[str], Point]] = {}
    for label in graph.labels:
        if label.is_bus:
            for i, bus in enumerate(buses):
                if label.at in bus.ends or bus.passes(label.at):
                    found.setdefault(joined.find(i), (set(), label.at))[0].add(label.text)
    return list(found.values())


@dataclass(frozen=True)
class NewJoin:
    """Nets of the sheet before a change, named or not, that are one net after it."""

    groups: tuple[Group, ...]
    at: Point


def new_joins(before: SheetGraph, after: SheetGraph) -> list[NewJoin]:
    """Every net of ``after`` that joins several nets of ``before``.

    With the arguments swapped this finds the nets that a change breaks apart.
    """
    old = _owners(before)
    joins: list[NewJoin] = []
    for group in after.groups:
        parts = _origins(group, old)
        if len(parts) > 1:
            joins.append(NewJoin(tuple(parts), _joint(before, after, group)))
    return joins


def keep_connections(edit: SheetEdit) -> None:
    """Make an edit refuse any change of what is connected, named or not.

    For edits that only tidy the drawing. They must not add or remove connectable items.
    """
    # The check below finds every merge too, and says what is wrong in the terms of the tool.
    edit.allow_net_merge = True
    edit.checks.append(_refuse_changes)


def _refuse_changes(edit: SheetEdit) -> None:
    before, after = edit.before, edit.graph()
    places = [("join", join.at) for join in new_joins(before, after)]
    places += [("break", join.at) for join in new_joins(after, before)]
    old, new = _loose_contacts(before), _loose_contacts(after)
    places += [("join", new[key]) for key in new.keys() - old.keys()]
    places += [("break", old[key]) for key in old.keys() - new.keys()]
    refuse(
        [
            {
                "code": "connectivity_changed",
                "message": f"This would {what} a connection at ({mm(at[0]):g}, {mm(at[1]):g}).",
                "at": point_dict(at),
            }
            for what, at in places
        ],
        path=str(edit.path),
    )


def _loose_contacts(graph: SheetGraph) -> dict[tuple[object, ...], Point]:
    """What touches a bus or a no-connect flag, which belong to no net."""
    found: dict[tuple[object, ...], Point] = {}
    for flag in graph.no_connects:
        for item in (*graph.at(flag.at), *graph.wires_through(flag.at)):
            if item is not flag:
                found[(_key(flag), _key(item))] = flag.at
    on_buses = (*graph.entries, *graph.labels, *graph.sheet_pins, *graph.buses)
    for bus in graph.buses:
        for item in on_buses:
            for side, point in enumerate(points_of(item)):
                if item is not bus and (point in bus.ends or bus.passes(point)):
                    found[(_key(bus), _key(item), side)] = point
    return found


def _origins(group: Group, old: Mapping[tuple[str, str, int], Group]) -> list[Group]:
    """The nets that the items of a net came from."""
    found = {id(g): g for item in _members(group) if (g := old.get(_key(item)))}
    return list(found.values())


def _joint(before: SheetGraph, after: SheetGraph, group: Group) -> Point:
    """The changed point of a net where most nets of ``before`` meet, or else a new name."""
    old = _owners(before)

    def here(graph: SheetGraph, point: Point) -> set[tuple[str, str, int]]:
        return {_key(i) for i in (*graph.at(point), *graph.wires_through(point))}

    best: tuple[int, Point] | None = None
    for point in dict.fromkeys(p for item in _members(group) for p in points_of(item)):
        keys = here(after, point)
        if keys == here(before, point):
            continue
        count = len({id(old[k]) for k in keys if k in old})
        if best is None or count > best[0]:
            best = (count, point)
    if best is not None:
        return best[1]
    renamed = (n.item for n in group.names if n.text not in _texts(old.get(_key(n.item))))
    return points_of(next(renamed, next(iter(_members(group)))))[0]


def _texts(group: Group | None) -> set[str]:
    return group.texts if group else set()


def _owners(graph: SheetGraph) -> dict[tuple[str, str, int], Group]:
    return {_key(item): group for group in graph.groups for item in _members(group)}


def _members(group: Group) -> Iterable[Item]:
    """What identifies a net. Junctions and bus entries only join other items."""
    return (*group.pins, *group.labels, *group.sheet_pins, *group.wires)


def _key(item: Item) -> tuple[str, str, int]:
    if isinstance(item, Pin):
        return item.symbol.uuid, item.pin.number, item.pin.repeat
    return item.uuid, "", 0


def merge_reasons(merges: Iterable[NetMerge]) -> list[dict[str, Any]]:
    """The ``net_merge`` reasons of a ``plan_blocked`` error."""
    return [
        {
            "code": "net_merge",
            "message": f"This would join the nets {', '.join(merge.names)}.",
            "nets": list(merge.names),
            "at": point_dict(merge.at),
        }
        for merge in merges
    ]


def refuse(reasons: Sequence[dict[str, Any]], *, hint: str | None = None, **fields: Any) -> None:
    """Raise ``plan_blocked`` when there are any reasons to."""
    if reasons:
        more = f" There are {len(reasons)} such problems." if len(reasons) > 1 else ""
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{reasons[0]['message']}{more} Nothing was written.",
            reason=reasons[0]["code"],
            hint=hint,
            reasons=list(reasons),
            **fields,
        )


def point_dict(point: Point) -> dict[str, float]:
    return {"x": mm(point[0]), "y": mm(point[1])}


@dataclass(frozen=True)
class Short:
    """One net with several names, and whether drawing, equal names or both join them."""

    parts: tuple[SheetPart, ...]
    texts: tuple[str, ...]
    joined_by: Literal["wire", "name", "both"]


def sheet_shorts(graph: SheetGraph, sheet: SheetInstance) -> list[Short]:
    """Nets on one sheet that carry different names (A-SCH-56, file scope)."""
    return [
        _short((SheetPart(sheet, group),), texts)
        for group in graph.groups
        if (texts := conflicting_names(group))
    ]


def design_shorts(trace: DesignTrace) -> list[Short]:
    """Nets of a design that carry different names. A name per sheet is normal hierarchy."""
    found: list[Short] = []
    for net in trace.nets:
        texts = {t for part in net.parts for t in conflicting_names(part.group)}
        names = [n for part in net.parts for n in part.group.names]
        everywhere = {n.text for n in names if n.source in GLOBAL_SOURCES}
        texts |= everywhere if len(everywhere) > 1 else set()
        if texts:
            found.append(_short(tuple(net.parts), tuple(sorted(texts))))
    return found


def conflicting_names(group: Group) -> tuple[str, ...]:
    """The names that contradict each other. One hierarchical name beside others is normal."""
    outer = {n.text for n in group.names if n.source != "hierarchical_label"}
    inner = {n.text for n in group.names if n.source == "hierarchical_label"}
    texts = (outer if len(outer) > 1 else set[str]()) | (inner if len(inner) > 1 else set[str]())
    return tuple(sorted(texts))


def _short(parts: tuple[SheetPart, ...], texts: tuple[str, ...]) -> Short:
    """What joins different pieces of a net is a name: a label's, a power symbol's, a pin's."""
    largest = max(len(piece.texts & set(texts)) for p in parts for piece in p.group.pieces)
    joined = "wire" if largest == len(texts) else "both" if largest > 1 else "name"
    return Short(parts, texts, joined)


def needs_junction(graph: SheetGraph, point: Point) -> bool:
    """Whether three or more connections meet here and one of them is a wire (A-SCH-10)."""
    here = graph.at(point)
    ends = sum(isinstance(i, Wire) for i in here)
    through = len(graph.wires_through(point))
    others = sum(isinstance(i, (Pin, BusEntry)) for i in here)
    return ends + through > 0 and ends + 2 * through + others >= 3


def junctions_at(graph: SheetGraph, point: Point) -> list[Junction]:
    return [i for i in graph.at(point) if isinstance(i, Junction)]
