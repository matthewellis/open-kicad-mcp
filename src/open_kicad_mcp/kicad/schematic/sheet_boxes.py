# SPDX-License-Identifier: Apache-2.0
"""Sheet boxes and their pins as drawn on the parent sheet (A-SCH-68, A-SCH-69)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..formats import FormatInfo
from ..sexpr import Node, build, sym
from .checks import dangling_ends, floating_labels
from .connectivity import SheetGraph
from .embedding import new_property
from .hierarchy import node_property, unescape
from .symbols import Point, mm, node_point, to_units

Side: TypeAlias = Literal["right", "left", "top", "bottom"]
PinType: TypeAlias = Literal["input", "output", "bidirectional", "tri_state", "passive"]

#: The angle of a pin tells KiCad which edge it belongs to.
_ANGLES: dict[Side, int] = {"right": 0, "top": 90, "left": 180, "bottom": 270}
_SIDES: dict[int, Side] = {angle: side for side, angle in _ANGLES.items()}
#: What makes the name read into the box.
_JUSTIFY: dict[Side, str] = {"right": "right", "top": "right", "left": "left", "bottom": "left"}
PIN_PITCH = to_units(2.54)
MIN_SIZE = to_units(2.54)
#: How far KiCad puts the two texts from the box.
_NAME_GAP, _FILE_GAP = to_units(0.7116), to_units(0.5846)
FLAGS = ("exclude_from_sim", "in_bom", "on_board", "dnp")


def escape_name(text: str) -> str:
    """Sheet, pin and label names cannot hold a slash: KiCad uses it in paths."""
    return text.replace("/", "{slash}")


@dataclass(frozen=True)
class BoxPin:
    node: Node

    @property
    def name(self) -> str:
        return unescape(self.node.get(0) or "")

    @property
    def type(self) -> str:
        return self.node.get(1) or ""

    @property
    def at(self) -> Point:
        return node_point(self.node.find("at"))

    @property
    def side(self) -> Side:
        at = self.node.find("at")
        angle = round((at.get_float(2, 0) if at else 0) or 0)
        return _SIDES.get(angle % 360, "right")


@dataclass(frozen=True)
class Box:
    """A view of one ``(sheet ...)`` list. It follows every change of the list."""

    node: Node

    @property
    def uuid(self) -> str:
        return self.node.value_of("uuid") or ""

    @property
    def name(self) -> str:
        return unescape(node_property(self.node, "Sheetname", "Sheet name"))

    @property
    def file(self) -> str:
        return node_property(self.node, "Sheetfile", "Sheet file")

    @property
    def at(self) -> Point:
        return node_point(self.node.find("at"))

    @property
    def size(self) -> Point:
        return node_point(self.node.find("size"))

    @property
    def pins(self) -> list[BoxPin]:
        return [BoxPin(pin) for pin in self.node.find_all("pin")]

    def edge(self, side: Side) -> int:
        """The coordinate that every point of an edge shares."""
        (x, y), (width, height) = self.at, self.size
        return {"left": x, "right": x + width, "top": y, "bottom": y + height}[side]

    def span(self, side: Side) -> tuple[int, int]:
        """Where an edge starts and ends along its other axis."""
        axis = along(side)
        return self.at[axis], self.at[axis] + self.size[axis]

    def holds(self, side: Side, point: Point) -> bool:
        """Whether a point is on an edge, strictly between the corners."""
        low, high = self.span(side)
        return point[1 - along(side)] == self.edge(side) and low < point[along(side)] < high

    def side_of(self, point: Point) -> Side | None:
        return next((side for side in _ANGLES if self.holds(side, point)), None)

    def pin(self, name: str) -> BoxPin | None:
        return next((pin for pin in self.pins if pin.name == name), None)


def along(side: Side) -> Literal[0, 1]:
    """The axis that an edge runs along: 0 for x, 1 for y."""
    return 0 if side in ("top", "bottom") else 1


def boxes(sheet: Node) -> list[Box]:
    return [Box(node) for node in sheet.find_all("sheet")]


def find_box(sheet: Node, name: str | None, uuid: str | None) -> Box:
    """The box with this name, UUID or both."""
    if name is None and uuid is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give sheet_name or sheet_uuid.",
            field="sheet_name",
            reason="missing_selector",
        )
    found = [box for box in boxes(sheet) if name in (None, box.name) and uuid in (None, box.uuid)]
    if len(found) == 1:
        return found[0]
    wanted = " and ".join(str(text) for text in (name, uuid) if text is not None)
    if not found:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"This sheet has no sheet box {wanted}.",
            what="sheet",
            name=wanted,
            available=[box.name for box in boxes(sheet)],
        )
    raise OkmError(
        ErrorKind.AMBIGUOUS_TARGET,
        f"Several sheet boxes are named {wanted}. Use sheet_uuid.",
        target=wanted,
        candidates=[box.uuid for box in found],
    )


def check_name(sheet: Node, name: str, *, but: Box | None = None) -> None:
    """Refuse a name that is empty or that another box on the sheet has."""
    if not name.strip() or not name.isprintable():
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A sheet name needs printable text.",
            field="sheet_name",
            reason="bad_name",
        )
    if any(box.name == name for box in boxes(sheet) if but is None or box.node is not but.node):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"Another sheet box here is already named {name}.",
            reason="duplicate_sheet_name",
            name=name,
        )


def unused_name(sheet: Node) -> str:
    taken = {box.name for box in boxes(sheet)}
    number = 1
    while (name := "Sheet" if number == 1 else f"Sheet{number}") in taken:
        number += 1
    return name


def new_box(name: str, file: str, at: Point, size: Point, info: FormatInfo) -> Box:
    (x, y), (width, height) = at, size
    texts = (
        ("Sheetname", escape_name(name), y - _NAME_GAP, "bottom"),
        ("Sheetfile", file, y + height + _FILE_GAP, "top"),
    )
    node = build(
        "sheet",
        build("at", mm(x), mm(y)),
        build("size", mm(width), mm(height)),
        build("exclude_from_sim", False),
        build("in_bom", True),
        build("on_board", True),
        build("dnp", False),
        build("stroke", build("width", 0.1524), build("type", sym("solid"))),
        build("fill", build("color", 0, 0, 0, 0)),
        build("uuid", new_uuid()),
        *(
            new_property(key, text, (mm(x), mm(text_y), 0), info, effects=_effects("left", edge))
            for key, text, text_y, edge in texts
        ),
    )
    return Box(node)


def _effects(*justify: str) -> Node:
    return build(
        "effects",
        build("font", build("size", 1.27, 1.27)),
        build("justify", *(sym(word) for word in justify)),
    )


def add_item(box: Box, item: Node) -> None:
    """Add a property or pin to a box, after others of its kind and before the instance data."""
    same = [node for node in box.node.nodes() if node.head == item.head]
    end = box.node.find("instances")
    if same:
        box.node.insert_after(same[-1], item)
    elif end is not None:
        box.node.insert_before(end, item)
    else:
        box.node.append(item)


def set_flag(box: Box, head: str, value: bool) -> None:
    flag = box.node.find(head)
    if flag is not None:
        if (flag.get(0, "yes") != "no") != value:
            flag.set(0, sym("yes" if value else "no"))
        return
    before = [box.node.find(h) for h in ("at", "size", *FLAGS[: FLAGS.index(head)])]
    box.node.insert_after([n for n in before if n is not None][-1], build(head, value))


# Pins -------------------------------------------------------------------------------------------


def add_pin(box: Box, name: str, type_: str, side: Side, at: Point) -> BoxPin:
    node = build(
        "pin",
        escape_name(name),
        sym(type_),
        build("at", mm(at[0]), mm(at[1]), _ANGLES[side]),
        build("uuid", new_uuid()),
        _effects(_JUSTIFY[side]),
    )
    add_item(box, node)
    return BoxPin(node)


def place_pin(pin: BoxPin, side: Side, point: Point) -> None:
    node = pin.node
    at = node.find("at")
    if at is not None and pin.side != side:
        at.set(2, _ANGLES[side])
        effects = node.find("effects") or node.append(build("effects"))
        old, new = effects.find("justify"), build("justify", sym(_JUSTIFY[side]))
        if old is not None:
            effects.replace(old, new)
        else:
            effects.append(new)
    _set_at(node, point)


def pin_side(box: Box, point: Point, side: Side | None) -> Side:
    """The edge a pin at ``point`` is on. A point on no edge, or on another one, is refused."""
    if side is not None and box.holds(side, point):
        return side
    if side is None and (found := box.side_of(point)) is not None:
        return found
    nearest = side or min(_ANGLES, key=lambda s: _distance(box, s, point))
    axis, (low, high) = along(nearest), box.span(nearest)
    fixed, free = "xy"[1 - axis], "xy"[axis]
    raise OkmError(
        ErrorKind.INVALID_ARGUMENT,
        f"({mm(point[0])}, {mm(point[1])}) is not on the {nearest} edge of {box.name}, which has "
        f"{fixed} = {mm(box.edge(nearest))} and {free} between {mm(low)} and {mm(high)}.",
        field=fixed if point[1 - axis] != box.edge(nearest) else free,
        reason="pin_not_on_edge",
        expected={fixed: mm(box.edge(nearest)), f"{free}_min": mm(low), f"{free}_max": mm(high)},
    )


def _distance(box: Box, side: Side, point: Point) -> int:
    low, high = box.span(side)
    beside = point[along(side)]
    return abs(point[1 - along(side)] - box.edge(side)) + max(low - beside, beside - high, 0)


def check_free(box: Box, point: Point, *, but: BoxPin | None = None) -> None:
    """Two pins at one place would join their nets."""
    for pin in box.pins:
        if pin.at == point and (but is None or pin.node is not but.node):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"The pin {pin.name} is already at ({mm(point[0])}, {mm(point[1])}).",
                reason="position_taken",
                name=pin.name,
            )


def next_pins(box: Box, side: Side, count: int) -> list[Point]:
    """Where ``count`` more pins go on an edge: in steps of 2.54 mm after the last one there."""
    axis, (low, high) = along(side), box.span(side)
    start = max([low, *(pin.at[axis] for pin in box.pins if pin.side == side)])
    places = [start + PIN_PITCH * (i + 1) for i in range(count)]
    if places and places[-1] >= high:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The {side} edge of {box.name} has no room for {count} more pins. "
            "Nothing was written.",
            reason="edge_overflow",
            hint="Make the sheet box larger with edit_hierarchical_sheet, or use another side.",
            reasons=[{"code": "edge_overflow", "side": side, "pins": count}],
        )
    edge = box.edge(side)
    return [(place, edge) if axis == 0 else (edge, place) for place in places]


@dataclass(frozen=True)
class PinFault:
    """A pin whose stored place is not on the edge that its angle names."""

    pin: BoxPin
    problem: Literal["off_edge", "past_corner"]
    suggested: Point


def pin_faults(box: Box) -> list[PinFault]:
    faults: list[PinFault] = []
    for pin in box.pins:
        side = pin.side
        if box.holds(side, pin.at):
            continue
        axis, (low, high) = along(side), box.span(side)
        place = pin.at[axis]
        inside = low < place < high
        if not inside:
            place = max(min(place, high - PIN_PITCH), low + PIN_PITCH)
        edge = box.edge(side)
        point = (place, edge) if axis == 0 else (edge, place)
        faults.append(PinFault(pin, "off_edge" if inside else "past_corner", point))
    return faults


# Moving and resizing ----------------------------------------------------------------------------


def _set_at(node: Node, point: Point) -> None:
    at = node.find("at")
    if at is None or node_point(at) == point:
        return
    at.set(0, mm(point[0]))
    at.set(1, mm(point[1]))


def _shift(node: Node, dx: int, dy: int) -> None:
    if (at := node.find("at")) is not None:
        x, y = node_point(at)
        _set_at(node, (x + dx, y + dy))


def move_box(box: Box, to: Point) -> None:
    """Move a box with its texts and pins."""
    dx, dy = to[0] - box.at[0], to[1] - box.at[1]
    for node in (box.node, *box.node.find_all("property"), *box.node.find_all("pin")):
        _shift(node, dx, dy)


def resize_box(box: Box, size: Point) -> None:
    """Keep the top left corner. Pins on the right and bottom edges stay on their edge."""
    node = box.node.find("size")
    if node is None or size == box.size:
        return
    grown = size[1] - box.size[1]
    node.set(0, mm(size[0]))
    node.set(1, mm(size[1]))
    lost: list[str] = []
    for pin in box.pins:
        side, (x, y) = pin.side, pin.at
        low, high = box.span(side)
        if not low < (x, y)[along(side)] < high:
            lost.append(pin.name)
        elif side in ("right", "bottom"):
            edge = box.edge(side)
            _set_at(pin.node, (edge, y) if side == "right" else (x, edge))
    if lost:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"The new size of {box.name} would leave pins past a corner: {', '.join(lost)}. "
            "Nothing was written.",
            reason="pin_past_corner",
            reasons=[{"code": "pin_past_corner", "pin": name} for name in lost],
        )
    for item in box.node.find_all("property"):
        if item.get(0) in ("Sheetfile", "Sheet file"):
            _shift(item, 0, grown)


# What a change leaves behind --------------------------------------------------------------------


@dataclass(frozen=True)
class LooseEnd:
    kind: Literal["wire", "bus", "label"]
    uuid: str
    at: Point


def loose_ends(after: SheetGraph, left: Iterable[Point]) -> list[LooseEnd]:
    """Wires and labels that ended on a sheet pin at one of these points and now end on nothing."""
    places = {p for p in left if not any(pin.at == p for pin in after.sheet_pins)}
    found = [LooseEnd("wire", e.wire.uuid, e.at) for e in dangling_ends(after) if e.at in places]
    found += [LooseEnd("label", x.uuid, x.at) for x in floating_labels(after) if x.at in places]
    found += [
        LooseEnd("bus", bus.uuid, p)
        for bus in after.buses
        for p in bus.ends
        if p in places and sum(p in other.ends for other in after.buses) == 1
    ]
    return found
