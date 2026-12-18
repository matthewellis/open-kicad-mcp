# SPDX-License-Identifier: Apache-2.0
"""Moving and turning symbols with their wiring (A-SCH-14, A-SCH-15)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeAlias

from ..sexpr import Node, build, sym
from .checks import new_joins, point_dict, refuse
from .connectivity import (
    BusEntry,
    Junction,
    Label,
    NoConnect,
    Pin,
    SheetGraph,
    SheetPin,
    Wire,
    strictly_inside,
)
from .labels import move as move_label
from .pins import put
from .sheet_boxes import boxes, move_box
from .symbols import PlacedSymbol, Point, mm, node_point, transform
from .wiring import Settled, split_wire, wire_node

if TYPE_CHECKING:
    from .edit import SheetEdit

#: What can travel with symbols as a whole.
Loose: TypeAlias = "Wire | Label | Junction | NoConnect"


@dataclass(frozen=True)
class Pose:
    at: Point
    rotation: int
    mirror: str | None

    @classmethod
    def of(cls, symbol: PlacedSymbol) -> Pose:
        return cls(symbol.at, symbol.rotation, symbol.mirror)


@dataclass
class Moved:
    """What went along with the symbols."""

    wires_moved: int = 0
    wires_removed: int = 0
    wires_added: int = 0
    wires_straightened: int = 0
    left_diagonal: list[tuple[str, str]] = field(default_factory=list["tuple[str, str]"])
    labels_moved: int = 0
    flags_moved: list[tuple[str, Point, Point]] = field(
        default_factory=list["tuple[str, Point, Point]"]
    )
    detached: list[tuple[str, str, Point]] = field(default_factory=list["tuple[str, str, Point]"])
    settled: Settled | None = None


def set_pose(symbol: Node, old: Pose, new: Pose) -> None:
    """Write a new position and keep every field where it is in the frame of the body."""
    at = symbol.find("at")
    assert at is not None
    put(symbol, new.at)
    at.set(2, new.rotation)
    mirror = symbol.find("mirror")
    if new.mirror is None:
        if mirror is not None:
            symbol.remove(mirror)
    elif mirror is not None:
        mirror.set(0, sym(new.mirror))
    else:
        symbol.insert_after(at, build("mirror", sym(new.mirror)))
    for prop in symbol.find_all("property"):
        if (spot := prop.find("at")) is None:
            continue
        x, y = node_point(spot)
        # Undo the old pose: first the mirror, then the rotation.
        offset = transform((x - old.at[0], y - old.at[1]), 0, old.mirror)
        offset = transform(offset, (360 - old.rotation) % 360, None)
        dx, dy = transform(offset, new.rotation, new.mirror)
        put(prop, (new.at[0] + dx, new.at[1] + dy))


def travelling(graph: SheetGraph, symbols: Iterable[str]) -> set[Loose]:
    """Wiring that touches nothing but the pins of these symbols, so that it can go with them."""
    moved = set(symbols)
    found: set[Loose] = set()
    for piece in graph.pieces:
        if not piece.pins or piece.sheet_pins or piece.entries:
            continue
        if all(p.symbol.uuid in moved for p in piece.pins):
            found.update((*piece.wires, *piece.labels, *piece.junctions))
    return found


def move_symbols(
    edit: SheetEdit,
    poses: Mapping[str, Pose],
    *,
    drag: bool = True,
    straighten: bool = True,
    rigid: Iterable[Loose] = (),
    offset: Point = (0, 0),
    shifts: Mapping[str, Point] | None = None,
) -> Moved:
    """Give symbols new poses, by UUID, and take along what is attached to their pins.

    ``rigid`` are items of ``edit.before`` that shift by ``offset`` as they are. ``shifts`` move
    labels and sheet boxes, by UUID, with the wiring at their anchors and sheet pins.
    """
    shifts = dict(shifts or {})
    _split_at_junctions(edit, poses, shifts)
    graph = edit.graph()
    fixed = {item.uuid for item in rigid}
    job = _Job(graph, set(poses), fixed, offset, shifts)
    for symbol in graph.symbols:
        if symbol.uuid in poses:
            set_pose(symbol.node, Pose.of(symbol), poses[symbol.uuid])
    after = {s.uuid: s for s in edit.graph().symbols}
    job.find_moving_points(after)
    moved = job.run(drag=drag, straighten=straighten)
    for box in boxes(edit.root):
        if (by := shifts.get(box.uuid)) is not None:
            move_box(box, (box.at[0] + by[0], box.at[1] + by[1]))
    for start, end in job.bridges:
        edit.place(wire_node(start, end))
    for wire in job.empty:
        edit.remove(wire.node)
    moved.settled = edit.settle()
    if drag:
        _check_nets(edit, moved.settled, job.new_pins)
    return moved


def _split_at_junctions(
    edit: SheetEdit, poses: Mapping[str, Pose], shifts: Mapping[str, Point]
) -> None:
    """Eeschema leaves no junction on the span of a wire. Older files can have one."""
    graph = edit.graph()
    ends = {p.at for p in graph.pins if p.symbol.uuid in poses}
    ends |= {i.at for i in (*graph.labels, *graph.sheet_pins) if _shifted(i, shifts)}
    for wire in graph.wires:
        if ends.intersection(wire.ends):
            stops = {j.at for j in graph.junctions if wire.passes(j.at)}
            if stops:
                split_wire(edit.root, wire, stops)


def _check_nets(edit: SheetEdit, settled: Settled, new_pins: set[Point]) -> None:
    """Wiring that was dragged may touch only what it touched before, and must not come off."""
    reasons = [
        {
            "code": "unintended_contact",
            "message": "The wiring that follows would touch another connection at "
            f"({mm(join.at[0])}, {mm(join.at[1])}).",
            "at": point_dict(join.at),
            "nets": sorted({g.name for g in join.groups if g.name}),
        }
        for join in new_joins(edit.before, settled.graph)
        if join.at not in new_pins and sum(bool(g.names) for g in join.groups) < 2
    ]
    reasons += [
        {
            "code": "connection_lost",
            "message": f"The connection at ({mm(gap.at[0])}, {mm(gap.at[1])}) cannot follow.",
            "at": point_dict(gap.at),
            "nets": sorted({g.name for g in gap.groups if g.name}),
        }
        for gap in new_joins(settled.graph, edit.before)
    ]
    refuse(
        reasons,
        path=str(edit.path),
        hint="Move by another distance, or use wire_mode detach and redraw the wiring.",
    )


def _shifted(item: Label | SheetPin, shifts: Mapping[str, Point]) -> Point | None:
    return shifts.get(item.box_uuid if isinstance(item, SheetPin) else item.uuid)


class _Job:
    """Works out new positions from the graph before the move, then writes them."""

    def __init__(
        self,
        graph: SheetGraph,
        symbols: set[str],
        rigid: set[str],
        offset: Point,
        shifts: Mapping[str, Point] | None = None,
    ) -> None:
        self.graph, self.symbols, self.offset = graph, symbols, offset
        self.shifts = dict(shifts or {})
        self.rigid = {
            i
            for i in (*graph.wires, *graph.labels, *graph.junctions, *graph.no_connects)
            if i.uuid in rigid
        }
        #: Where each point that moves goes. Several pins at one point can part.
        self.moving: dict[Point, list[Point]] = {}
        self.old_pins: set[Point] = set()
        self.new_pins: set[Point] = set()
        self.ends: dict[Wire, list[Point]] = {w: list(w.ends) for w in graph.wires}
        self.dragged: dict[Wire, set[int]] = defaultdict(set)
        self.spots: dict[Label | Junction | NoConnect, Point] = {}
        self.bridges: list[tuple[Point, Point]] = []
        self.empty: list[Wire] = []

    def _shift(self, point: Point) -> Point:
        return (point[0] + self.offset[0], point[1] + self.offset[1])

    def find_moving_points(self, after: Mapping[str, PlacedSymbol]) -> None:
        for symbol in self.graph.symbols:
            if symbol.uuid in self.symbols:
                for old, new in zip(symbol.pins, after[symbol.uuid].pins, strict=True):
                    self.old_pins.add(old.at)
                    self.new_pins.add(new.at)
                    goals = self.moving.setdefault(old.at, [])
                    if new.at not in goals:
                        goals.append(new.at)
        for item in self.rigid:
            for point in item.ends if isinstance(item, Wire) else (item.at,):
                self.moving.setdefault(point, [self._shift(point)])
        for item in (*self.graph.labels, *self.graph.sheet_pins):
            if (by := _shifted(item, self.shifts)) is not None:
                goal = (item.at[0] + by[0], item.at[1] + by[1])
                self.old_pins.add(item.at)
                self.new_pins.add(goal)
                goals = self.moving.setdefault(item.at, [])
                if goal not in goals:
                    goals.append(goal)
                if isinstance(item, Label):
                    self.spots[item] = goal
        self.moving = {p: goals for p, goals in self.moving.items() if goals != [p]}

    def run(self, *, drag: bool, straighten: bool) -> Moved:
        moved = Moved()
        for item in self.rigid:
            if isinstance(item, Wire):
                self.ends[item] = [self._shift(p) for p in item.ends]
                self.dragged[item] = {0, 1}
            else:
                self.spots[item] = self._shift(item.at)
        for point, goals in self.moving.items():
            self._carry(point, goals, drag, moved)
        if drag:
            if straighten:
                moved.wires_straightened = self._straighten()
            self._list_diagonals(moved, straighten)
            self._labels_on_spans()
        self._write(moved)
        return moved

    def _carry(self, point: Point, goals: list[Point], drag: bool, moved: Moved) -> None:
        goal = goals[0]
        stays = False
        for item in self.graph.at(point):
            if item in self.rigid:
                continue
            match item:
                case NoConnect():
                    self.spots[item] = goal
                case Pin():
                    stays = stays or item.symbol.uuid not in self.symbols
                case SheetPin():
                    stays = stays or item.box_uuid not in self.shifts
                case BusEntry():
                    stays = True
                case Wire() | Label():
                    if not drag:
                        moved.detached.append((item.node.head, item.uuid, point))
                    elif isinstance(item, Label):
                        self.spots.setdefault(item, goal)
                    else:
                        for i, end in enumerate(item.ends):
                            if end == point:
                                self.ends[item][i] = goal
                                self.dragged[item].add(i)
                case Junction():
                    if drag:
                        self.spots[item] = goal
        if self.graph.wires_through(point) and self.graph.junction_at(point):
            stays = True
        if not drag:
            return
        if stays and not self._stationary_pin(goal):
            self.bridges.append((point, goal))
        self.bridges += ((goal, other) for other in goals[1:])

    def _stationary_pin(self, point: Point) -> bool:
        return any(
            (isinstance(i, Pin) and i.symbol.uuid not in self.symbols)
            or (isinstance(i, SheetPin) and i.box_uuid not in self.shifts)
            for i in self.graph.at(point)
        )

    # Straightening

    def _straighten(self) -> int:
        """Keep wires that were horizontal or vertical so, by moving the end that was free."""
        count = 0
        for _ in range(8):
            before = count
            for wire in self.graph.wires:
                if self._is_bent(wire) and len(self.dragged[wire]) == 1:
                    free = 1 - next(iter(self.dragged[wire]))
                    if self._blocked(wire, free) is None:
                        self._pull(wire, free)
                        count += 1
            if count == before:
                break
        return count

    def _is_bent(self, wire: Wire) -> bool:
        (ax, ay), (bx, by) = wire.ends
        (cx, cy), (dx, dy) = self.ends[wire]
        straight = len(wire.points) == 2 and (ax == bx or ay == by)
        return straight and cx != dx and cy != dy

    def _pull(self, wire: Wire, free: int) -> None:
        old = self.ends[wire][free]
        held = self.ends[wire][1 - free]
        horizontal = wire.ends[0][1] == wire.ends[1][1]
        new = (old[0], held[1]) if horizontal else (held[0], old[1])
        for other, ends in self.ends.items():
            for i, end in enumerate(ends):
                if end == old:
                    ends[i] = new
                    self.dragged[other].add(i)
        for item in (*self.graph.labels, *self.graph.no_connects):
            if self.spots.get(item, item.at) == old:
                self.spots[item] = new

    def _blocked(self, wire: Wire, free: int) -> str | None:
        """Why the free end of a wire must stay where it is."""
        point = self.ends[wire][free]
        if any(self.spots.get(j, j.at) == point for j in self.graph.junctions):
            return "junction"
        if point in self.new_pins:
            return "moved_pin"
        here = self.graph.at(point)
        if self._stationary_pin(point):
            return "pin"
        if any(isinstance(i, (SheetPin, BusEntry)) for i in here):
            return "sheet_pin_or_bus"
        if sum(end == point for ends in self.ends.values() for end in ends) > 2:
            return "wires"
        if any(strictly_inside(point, *ends) for ends in self.ends.values()):
            return "on_wire"
        return None

    def _list_diagonals(self, moved: Moved, straighten: bool) -> None:
        for wire in self.graph.wires:
            if self._is_bent(wire):
                both = len(self.dragged[wire]) == 2
                reason = "both_ends_moved" if both else "straighten_off"
                if not both and straighten:
                    free = 1 - next(iter(self.dragged[wire]))
                    reason = self._blocked(wire, free) or "not_settled"
                moved.left_diagonal.append((wire.uuid, reason))

    def _labels_on_spans(self) -> None:
        """A label between the ends of a wire stays on it."""
        for wire, ends in self.ends.items():
            if tuple(ends) == wire.ends:
                continue
            for label in self.graph.labels:
                if label in self.spots or label.is_bus or not wire.passes(label.at):
                    continue
                if label.at not in ends and not strictly_inside(label.at, ends[0], ends[1]):
                    self.spots[label] = _nearest_on(label.at, ends)

    # Writing

    def _write(self, moved: Moved) -> None:
        for wire, ends in self.ends.items():
            if tuple(ends) == wire.ends:
                continue
            if ends[0] == ends[1] and len(wire.points) == 2:
                self.empty.append(wire)
                moved.wires_removed += 1
                continue
            pts = wire.node.find("pts")
            assert pts is not None
            corners = list(pts.find_all("xy"))
            new = [ends[0], *wire.points[1:-1], ends[1]]
            if wire in self.rigid:
                new = [self._shift(p) for p in wire.points]
            for node, (x, y) in zip(corners, new, strict=True):
                node.set(0, mm(x))
                node.set(1, mm(y))
            moved.wires_moved += 1
        for item, point in self.spots.items():
            if point == item.at:
                continue
            if isinstance(item, Label):
                move_label(item.node, point)
            else:
                put(item.node, point)
            if isinstance(item, Label):
                moved.labels_moved += 1
            elif isinstance(item, NoConnect):
                moved.flags_moved.append((item.uuid, item.at, point))
        moved.wires_added = len(self.bridges)


def _nearest_on(point: Point, ends: list[Point]) -> Point:
    """The nearest point of a wire; on a diagonal one, the nearest end."""
    (ax, ay), (bx, by) = ends
    if ay == by:
        return (min(max(point[0], min(ax, bx)), max(ax, bx)), ay)
    if ax == bx:
        return (ax, min(max(point[1], min(ay, by)), max(ay, by)))
    return min(ends, key=lambda e: abs(e[0] - point[0]) + abs(e[1] - point[1]))
