# SPDX-License-Identifier: Apache-2.0
"""What is joined on one sheet, read from its file (A-SCH-51, A-SCH-08).

The rules follow KiCad, checked against kicad-cli netlists:

- Connection points join only when they are at exactly the same place.
- On the span of a wire, a junction joins it, and a wire end or a pin does not. A label joins it
  too, unless a pin or a no-connect flag is there as well and no other wire is.
- Labels and power symbols with equal names join within the sheet, whatever their type.
- A pin of type ``no_connect`` joins nothing, even with a wire or a label on it. What else meets
  there is joined as usual, so a label on such a pin still names the wires.
- Pins that a symbol declares as jumpered (KiCad 10) are joined.
- Buses join nothing here; ``Label.is_bus`` marks names that stand for several nets.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import Literal, TypeAlias

from ..sexpr import Node
from .hierarchy import known_escapes, node_property, unescape
from .symbols import PlacedPin, PlacedSymbol, Point, node_point, read_symbols

LabelType: TypeAlias = Literal["local", "global", "hierarchical", "directive"]
NameSource: TypeAlias = Literal[
    "global_label", "power_symbol", "local_power", "local_label", "hierarchical_label"
]

#: Strongest first. The strongest name on a net is the one KiCad gives it.
NAME_PRIORITY: tuple[NameSource, ...] = (
    "global_label",
    "power_symbol",
    "local_power",
    "local_label",
    "hierarchical_label",
)
#: Names that mean the same net on every sheet.
GLOBAL_SOURCES: frozenset[NameSource] = frozenset({"global_label", "power_symbol"})

_LABELS: dict[str, LabelType] = {
    "label": "local",
    "global_label": "global",
    "hierarchical_label": "hierarchical",
    "netclass_flag": "directive",
    "directive_label": "directive",
}
_LABEL_SOURCE: dict[LabelType, NameSource] = {
    "local": "local_label",
    "global": "global_label",
    "hierarchical": "hierarchical_label",
}
_VARIABLE = re.compile(r"\$\{([^{}]+)\}")
# "D[0..7]", or "USB{DP DM}" where the brace is not text formatting as in "~{RST}" or "V_{IN}".
_BUS = re.compile(r"\[\d+\.\.\d+\]|(?<![_^~$])\{")


def is_bus_name(stored: str) -> bool:
    """Whether a name, as stored in the file, stands for several nets."""
    return _BUS.search(known_escapes("", stored)) is not None


def resolve_name(stored: str, variables: Mapping[str, str]) -> str:
    """A name as KiCad shows it: project text variables filled in and escapes removed."""
    if "${" in stored:
        stored = _VARIABLE.sub(lambda m: variables.get(m[1], m[0]), stored)
    return unescape(stored)


# Items are compared by identity: two wires with equal points are two wires.


@dataclass(frozen=True, eq=False)
class Wire:
    node: Node
    uuid: str
    #: KiCad writes two points. More are read as a chain of segments.
    points: tuple[Point, ...]

    @property
    def ends(self) -> tuple[Point, Point]:
        return self.points[0], self.points[-1]

    def passes(self, point: Point) -> bool:
        """Whether the point lies on the wire but not at one of its ends."""
        return point in self.points[1:-1] or any(
            strictly_inside(point, *segment) for segment in segments(self)
        )


@dataclass(frozen=True, eq=False)
class Label:
    node: Node
    uuid: str
    type: LabelType
    text: str
    at: Point
    rotation: int
    shape: str | None
    is_bus: bool


@dataclass(frozen=True, eq=False)
class SheetPin:
    """A pin on a sheet box. It joins the hierarchical labels of that name inside the sheet."""

    node: Node
    uuid: str
    box_uuid: str
    sheet_name: str
    name: str
    at: Point
    is_bus: bool


@dataclass(frozen=True, eq=False)
class BusEntry:
    node: Node
    uuid: str
    ends: tuple[Point, Point]


@dataclass(frozen=True, eq=False)
class Junction:
    node: Node
    uuid: str
    at: Point


@dataclass(frozen=True, eq=False)
class NoConnect:
    node: Node
    uuid: str
    at: Point


@dataclass(frozen=True, eq=False)
class Pin:
    """A pin of a placed symbol, including power symbols."""

    symbol: PlacedSymbol
    pin: PlacedPin

    @property
    def at(self) -> Point:
        return self.pin.at

    @property
    def is_component(self) -> bool:
        """False for power symbols, PWR_FLAG and other symbols that are only drawn."""
        symbol = self.symbol
        return not symbol.is_power and not symbol.stored_reference.startswith("#")


Item: TypeAlias = "Wire | Label | SheetPin | BusEntry | Junction | NoConnect | Pin"


#: What keeps a label from reaching a wire that only passes its anchor.
_HIDES_WIRE = (Pin, SheetPin, NoConnect)


def _stays_open(item: Item) -> bool:
    return isinstance(item, Pin) and item.pin.type == "no_connect"


@dataclass(frozen=True)
class NetName:
    source: NameSource
    text: str
    item: Label | Pin


@dataclass(eq=False)
class Group:
    """Items that are joined on this sheet."""

    wires: list[Wire] = field(default_factory=list[Wire])
    labels: list[Label] = field(default_factory=list[Label])
    pins: list[Pin] = field(default_factory=list[Pin])
    sheet_pins: list[SheetPin] = field(default_factory=list[SheetPin])
    junctions: list[Junction] = field(default_factory=list[Junction])
    entries: list[BusEntry] = field(default_factory=list[BusEntry])
    names: list[NetName] = field(default_factory=list[NetName])
    #: The separately drawn pieces that equal names join; empty for a piece itself.
    pieces: list[Group] = field(default_factory=list["Group"])

    @property
    def component_pins(self) -> list[Pin]:
        return [p for p in self.pins if p.is_component]

    @cached_property
    def best_name(self) -> NetName | None:
        return min(self.names, key=lambda n: (NAME_PRIORITY.index(n.source), n.text), default=None)

    @property
    def name(self) -> str | None:
        return self.best_name.text if self.best_name else None

    @property
    def texts(self) -> set[str]:
        return {n.text for n in self.names}

    @property
    def leaves_sheet(self) -> bool:
        """More may be connected on other sheets."""
        return bool(self.sheet_pins) or any(
            n.source in GLOBAL_SOURCES or n.source == "hierarchical_label" for n in self.names
        )

    def _add(self, other: Group) -> None:
        for mine, theirs in (
            (self.wires, other.wires),
            (self.labels, other.labels),
            (self.pins, other.pins),
            (self.sheet_pins, other.sheet_pins),
            (self.junctions, other.junctions),
            (self.entries, other.entries),
            (self.names, other.names),
        ):
            mine.extend(theirs)  # pyright: ignore[reportArgumentType]


class DisjointSet:
    def __init__(self, size: int) -> None:
        self._parent = list(range(size))

    def find(self, item: int) -> int:
        parent = self._parent
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    def union(self, a: int, b: int) -> None:
        # The lower index wins, so results keep file order.
        a, b = sorted((self.find(a), self.find(b)))
        self._parent[b] = a

    def classes(self) -> list[list[int]]:
        found: dict[int, list[int]] = {}
        for item in range(len(self._parent)):
            found.setdefault(self.find(item), []).append(item)
        return list(found.values())


class SheetGraph:
    """The connectable items of one sheet file and how they are joined."""

    def __init__(self, sheet: Node, variables: Mapping[str, str] | None = None) -> None:
        self._variables = variables or {}
        self.wires: list[Wire] = []
        self.buses: list[Wire] = []
        self.labels: list[Label] = []
        self.sheet_pins: list[SheetPin] = []
        self.entries: list[BusEntry] = []
        self.junctions: list[Junction] = []
        self.no_connects: list[NoConnect] = []
        self._read(sheet)
        self.symbols = read_symbols(sheet)
        self.pins = [Pin(symbol, pin) for symbol in self.symbols for pin in symbol.pins]
        self._at: dict[Point, list[Item]] = defaultdict(list)
        for item in self._items():
            for point in dict.fromkeys(points_of(item)):
                self._at[point].append(item)
        self._spans = _SpanIndex(self.wires)
        #: Places on the middle of a wire where KiCad's answer depends on its version or on the
        #: order of the file: every junction, and a label where wires meet without a junction.
        #: KiCad 10 joins all the wires there, and so does this graph; KiCad 9 does not always.
        #: Eeschema splits the wires, so callers should warn about what it would never save.
        self.unclear_points: list[Point] = []
        #: Joined by drawing alone, and after equal names are joined too.
        self.pieces: list[Group] = self._join_drawn()
        self.groups: list[Group] = self._join_names()
        self._group_of: dict[Item, Group] = {
            item: group
            for group in self.groups
            for item in (
                *group.wires,
                *group.labels,
                *group.pins,
                *group.sheet_pins,
                *group.junctions,
                *group.entries,
            )
        }

    # Queries

    def at(self, point: Point) -> list[Item]:
        """Items with a connection point exactly here. Wires count at their ends only."""
        return list(self._at.get(point, ()))

    def wires_through(self, point: Point) -> list[Wire]:
        """Wires that pass this point strictly between their ends."""
        return list(self._spans.through(point))

    def junction_at(self, point: Point) -> bool:
        return any(isinstance(item, Junction) for item in self._at.get(point, ()))

    def on_bus(self, point: Point) -> bool:
        return any(
            point in bus.ends or any(strictly_inside(point, *s) for s in segments(bus))
            for bus in self.buses
        )

    def group_of(self, item: Item) -> Group | None:
        """None for no-connect flags, buses and bus labels, which belong to no net."""
        return self._group_of.get(item)

    def named(self, text: str) -> Group | None:
        """The group that carries this name on this sheet. Equal names are always joined."""
        return next((g for g in self.groups if text in g.texts), None)

    def net_name(self, pin: Pin) -> NetName | None:
        """The name a pin gives its net: power symbols, and invisible power input pins."""
        symbol, power = pin.symbol, pin.symbol.definition and pin.symbol.definition.power
        if pin.pin.type != "power_in" or not (power or pin.pin.hidden):
            return None
        text = resolve_name(symbol.stored_value, self._variables) if power else pin.pin.name
        return (
            NetName("local_power" if power == "local" else "power_symbol", text, pin)
            if text
            else None
        )

    # Building

    def _read(self, sheet: Node) -> None:
        for node in sheet.nodes():
            head, uuid = node.head, node.value_of("uuid") or ""
            if head in ("wire", "bus"):
                pts = node.find("pts")
                points = tuple(node_point(xy) for xy in pts.find_all("xy")) if pts else ()
                if len(points) > 1:
                    (self.wires if head == "wire" else self.buses).append(Wire(node, uuid, points))
            elif head in _LABELS:
                stored, at = node.get(0) or "", node.find("at")
                self.labels.append(
                    Label(
                        node=node,
                        uuid=uuid,
                        type=_LABELS[head],
                        text=resolve_name(stored, self._variables),
                        at=node_point(at),
                        rotation=round((at.get_float(2, 0) if at else 0) or 0) % 360,
                        shape=node.value_of("shape"),
                        is_bus=is_bus_name(stored),
                    )
                )
            elif head == "junction":
                self.junctions.append(Junction(node, uuid, node_point(node.find("at"))))
            elif head == "no_connect":
                self.no_connects.append(NoConnect(node, uuid, node_point(node.find("at"))))
            elif head == "bus_entry":
                (x, y), (dx, dy) = node_point(node.find("at")), node_point(node.find("size"))
                self.entries.append(BusEntry(node, uuid, ((x, y), (x + dx, y + dy))))
            elif head == "sheet":
                box = unescape(node_property(node, "Sheetname", "Sheet name"))
                for pin in node.find_all("pin"):
                    stored = pin.get(0) or ""
                    self.sheet_pins.append(
                        SheetPin(
                            node=pin,
                            uuid=pin.value_of("uuid") or "",
                            box_uuid=uuid,
                            sheet_name=box,
                            name=resolve_name(stored, self._variables),
                            at=node_point(pin.find("at")),
                            is_bus=is_bus_name(stored),
                        )
                    )

    def _items(self) -> Iterator[Item]:
        yield from self.wires
        yield from self.pins
        yield from self.labels
        yield from self.sheet_pins
        yield from self.junctions
        yield from self.entries
        yield from self.no_connects

    def _join_drawn(self) -> list[Group]:
        items = [i for i in self._items() if not isinstance(i, NoConnect)]
        index = {item: i for i, item in enumerate(items)}
        joined = DisjointSet(len(items))
        for point, here in self._at.items():
            members: list[int] = []
            entries: list[int] = []
            for i in here:
                if isinstance(i, BusEntry):
                    entries.append(index[i])
                elif not isinstance(i, NoConnect) and not _stays_open(i):
                    members.append(index[i])
            if entries and self.on_bus(point):
                # The entries of one bus may share a point and stay apart. KiCad 10 also keeps
                # apart whatever else is there; KiCad 9 joins a wire to one of them.
                if members:
                    self.unclear_points.append(point)
            elif members:
                # Entries join what they touch, but not each other.
                members += entries
            for other in members[1:]:
                joined.union(members[0], other)
            through = list(self._spans.through(point))
            if not through:
                continue
            labels = [index[i] for i in here if isinstance(i, Label)]
            junction = next((index[i] for i in here if isinstance(i, Junction)), None)
            meeting = len(through) > 1 or any(isinstance(i, Wire) for i in here)
            if junction is not None:
                holder = junction
            elif labels and (meeting or not any(isinstance(i, _HIDES_WIRE) for i in here)):
                holder = labels[0]
            else:
                continue
            if junction is not None or meeting or len(labels) > 1:
                self.unclear_points.append(point)
            for wire in through:
                joined.union(holder, index[wire])
        for pins in self._jumpered():
            for other in pins[1:]:
                joined.union(index[pins[0]], index[other])
        pieces: list[Group] = []
        for members in joined.classes():
            group = Group()
            for i in members:
                self._put(group, items[i])
            pieces.append(group)
        return pieces

    def _jumpered(self) -> Iterator[list[Pin]]:
        """Pins that a symbol joins inside, per placed unit."""
        of_symbol: dict[str, list[Pin]] = defaultdict(list)
        for pin in self.pins:
            if pin.symbol.definition and pin.symbol.definition.jumpers:
                of_symbol[pin.symbol.uuid].append(pin)
        for pins in of_symbol.values():
            definition = pins[0].symbol.definition
            for numbers in definition.jumpers if definition else ():
                if joined := [p for p in pins if p.pin.number in numbers]:
                    yield joined

    def _put(self, group: Group, item: Item) -> None:
        match item:
            case Wire():
                group.wires.append(item)
            case Pin():
                group.pins.append(item)
                if name := self.net_name(item):
                    group.names.append(name)
            case Label():
                group.labels.append(item)
                source = _LABEL_SOURCE.get(item.type)
                if source is not None and not item.is_bus and item.text:
                    group.names.append(NetName(source, item.text, item))
            case SheetPin():
                group.sheet_pins.append(item)
            case Junction():
                group.junctions.append(item)
            case BusEntry():
                group.entries.append(item)
            case NoConnect():
                pass

    def _join_names(self) -> list[Group]:
        joined = DisjointSet(len(self.pieces))
        first: dict[str, int] = {}
        for i, piece in enumerate(self.pieces):
            for text in piece.texts:
                joined.union(first.setdefault(text, i), i)
        groups: list[Group] = []
        for members in joined.classes():
            group = Group()
            for i in members:
                group._add(self.pieces[i])  # pyright: ignore[reportPrivateUsage]
                group.pieces.append(self.pieces[i])
            groups.append(group)
        return groups


def points_of(item: Item) -> tuple[Point, ...]:
    """The connection points of an item."""
    match item:
        case Wire() | BusEntry():
            return item.ends
        case _:
            return (item.at,)


def segments(wire: Wire) -> Iterator[tuple[Point, Point]]:
    return zip(wire.points, wire.points[1:], strict=False)


def distance(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def strictly_inside(point: Point, start: Point, end: Point) -> bool:
    """Whether a point lies on the segment but not at one of its ends."""
    (px, py), (ax, ay), (bx, by) = point, start, end
    if point in (start, end) or (bx - ax) * (py - ay) != (by - ay) * (px - ax):
        return False
    return min(ax, bx) <= px <= max(ax, bx) and min(ay, by) <= py <= max(ay, by)


class _SpanIndex:
    """Finds the wires that pass through a point."""

    def __init__(self, wires: Iterable[Wire]) -> None:
        self._rows: dict[int, list[tuple[Point, Point, Wire]]] = defaultdict(list)
        self._columns: dict[int, list[tuple[Point, Point, Wire]]] = defaultdict(list)
        self._diagonal: list[tuple[Point, Point, Wire]] = []
        self._corners: dict[Point, list[Wire]] = defaultdict(list)
        for wire in wires:
            for corner in wire.points[1:-1]:
                self._corners[corner].append(wire)
            for start, end in segments(wire):
                if start[1] == end[1]:
                    self._rows[start[1]].append((start, end, wire))
                elif start[0] == end[0]:
                    self._columns[start[0]].append((start, end, wire))
                else:
                    self._diagonal.append((start, end, wire))

    def through(self, point: Point) -> Iterator[Wire]:
        yield from self._corners.get(point, ())
        for segments in (
            self._rows.get(point[1], ()),
            self._columns.get(point[0], ()),
            self._diagonal,
        ):
            for start, end, wire in segments:
                if strictly_inside(point, start, end):
                    yield wire
