# SPDX-License-Identifier: Apache-2.0
"""Putting pins and points on named nets (A-SCH-11, A-SCH-12, A-SCH-17, A-SCH-21)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any, Literal, TypeAlias

from ...errors import ErrorKind, OkmError
from ..sexpr import Node
from .checks import merge_reasons, net_merges, point_dict, refuse
from .connectivity import Group, Label, LabelType, Pin, SheetGraph, Wire, resolve_name
from .edit import SheetEdit
from .embedding import cache, embed, embedded, relaid, to_format
from .hierarchy import node_property
from .labels import label_node, stored_name
from .placement import Mirror, NewSymbol, Placer
from .symbols import PlacedSymbol, Point, read_definitions, read_symbols, transform
from .wiring import Obstacles, item_dict, step, wire_node

ItemKind: TypeAlias = Literal["net_label", "global_label", "hierarchical_label", "power_symbol"]
Note: TypeAlias = Literal["deduped", "wired_to_existing_label", "already_connected"]

FACING_REACH = 140_000  # 14 mm
_TYPES: dict[ItemKind, LabelType] = {
    "net_label": "local",
    "global_label": "global",
    "hierarchical_label": "hierarchical",
    # Stands for the symbol while the rest of the call is planned.
    "power_symbol": "global",
}
_KINDS: dict[LabelType, ItemKind] = {
    "local": "net_label",
    "global": "global_label",
    "hierarchical": "hierarchical_label",
}

# Supply names --------------------------------------------------------------------------------

_STEMS = ("GND", "AGND", "DGND", "PGND", "VCC", "VDD", "AVCC")
_SUPPLY_WORD = re.compile(r"(VIN|VBUS|VBAT|PWR|POWER)\d*")
_VOLTAGE = re.compile(r"[+-]?\d+V\d*")
_SIGNAL_WORDS = frozenset(
    {"SENSE", "SNS", "EN", "ENABLE", "PG", "PGOOD", "FB", "ADC", "CTRL", "FAULT", "ALERT", "MON"}
)


def is_supply_like(net: str) -> bool:
    """Whether a net name looks like a supply rail and not like a signal about one."""
    name = net.rpartition("/")[2].upper()
    first, *rest = name.split("_")
    if _SIGNAL_WORDS.intersection(rest):
        return False
    return (
        name.startswith(_STEMS)
        or _SUPPLY_WORD.fullmatch(first) is not None
        or _VOLTAGE.fullmatch(first) is not None
    )


def is_power_flag(symbol: PlacedSymbol) -> bool:
    return symbol.lib_id.rpartition(":")[2] == "PWR_FLAG"


def unflagged_supplies(graph: SheetGraph, nets: Iterable[str]) -> list[str]:
    """Supply-like nets that no PWR_FLAG on this sheet is connected to."""
    found: list[str] = []
    for net in dict.fromkeys(nets):
        group = graph.named(net) if is_supply_like(net) else None
        if group is not None and not any(is_power_flag(p.symbol) for p in group.pins):
            found.append(net)
    return found


# Power symbols -------------------------------------------------------------------------------


def embed_power(edit: SheetEdit, lib_id: str, scope: Literal["global", "local"] | None) -> None:
    """Make sure the sheet has the definition and that it is a power symbol."""
    power = embed(edit, lib_id).find("power")
    if power is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{lib_id} is not a power symbol.",
            field="lib_id",
            reason="not_a_power_symbol",
        )
    found = "local" if power.get(0) == "local" else "global"
    if scope is not None and found != scope:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{lib_id} is a {found} power symbol, not a {scope} one.",
            what="symbol",
            name=lib_id,
            suggestions=[],
            hint="Pass the lib_id of a power symbol with the wanted scope. KiCad's own libraries "
            "have only global ones."
            if scope == "local"
            else None,
        )


def place_power(
    placer: Placer,
    lib_id: str,
    net: str,
    pin_at: Point,
    rotation: int | None,
    stub: int = 0,
    *,
    mirror: Mirror = "none",
    reference: str | None = None,
) -> Node:
    """Place a power symbol with its pin at a point.

    Without a ``rotation`` the body continues in the direction ``stub``.
    """
    edit = placer.edit
    (pin, *_) = read_definitions(edit.root)[lib_id].pins or (None,)
    offset, turned = (0, 0), rotation or 0
    if pin is not None:
        # The library angle points from the pin toward the body.
        turned = (stub - pin.angle) % 360 if rotation is None else rotation
        offset = transform((pin.x, -pin.y), turned, None if mirror == "none" else mirror)
    origin = (pin_at[0] - offset[0], pin_at[1] - offset[1])
    new = NewSymbol(lib_id, origin, reference, value=net, rotation=turned, mirror=mirror)
    return placer.place(new)


# Connections ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """One pin or point to put on a net."""

    net: str
    at: Point
    pin: Pin | None
    #: Where the stub leaves. Without one it is the pin's outward direction.
    direction: int | None
    length: int
    kind: ItemKind | Literal["auto"] = "auto"
    shape: str | None = None
    #: Keep text horizontal and try other directions, as for a single connection.
    single: bool = False
    reuse_facing: bool = False


@dataclass(frozen=True)
class NetItem:
    """What gives a connection its net."""

    kind: ItemKind
    uuid: str
    at: Point
    rotation: int
    reference: str | None = None


@dataclass(frozen=True)
class Connection:
    request: Request
    direction: int
    item: NetItem
    wire: Node | None = None
    note: Note | None = None

    @property
    def wrote(self) -> bool:
        return self.note in (None, "wired_to_existing_label")


class NetPlanner:
    """Adds stubs, labels and power symbols to a sheet, one request after the other.

    ``connect`` raises ``plan_blocked`` for a request that cannot be met cleanly. Later requests
    see the geometry of the earlier ones.
    """

    def __init__(self, edit: SheetEdit) -> None:
        self.edit = edit
        self.graph = edit.graph()
        self.obstacles = Obstacles(self.graph)
        #: What this call put on a group or a bare point.
        self._done: dict[object, Connection] = {}
        self._labels = [label for label in self.graph.labels if label.type != "directive"]
        self._planned: dict[str, str] = {}
        self._kinds: dict[str, ItemKind] = {}

    @cached_property
    def placer(self) -> Placer:
        placer = Placer(self.edit)
        # The hierarchy does not show what this call has placed on the sheet before.
        for symbol in self.edit.root.find_all("symbol"):
            placer.numbers.reserve(node_property(symbol, "Reference"))
            for node in symbol.walk():
                if node.head == "path":
                    placer.numbers.reserve(node.value_of("reference") or "")
        return placer

    def connect(self, request: Request) -> Connection:
        group = self._group(request)
        key: object = request.at if group is None else id(group)
        direction = request.direction
        if direction is None:
            direction = request.pin.pin.outward if request.pin else self._outward_at(request.at)
        if (earlier := self._done.get(key)) is not None:
            if earlier.request.net != request.net:
                self._refuse_merge(request, [earlier.request.net])
            return replace(earlier, request=request, wire=None, note="deduped")
        if group is not None and group.names:
            if request.net not in group.texts:
                self._refuse_merge(request, sorted(group.texts))
            item = self._naming_item(group, request.net)
            return Connection(request, direction, item, note="already_connected")
        kind = self._auto(request.net) if request.kind == "auto" else request.kind
        made = self._facing(request, direction, kind) or self._stub(request, direction, kind)
        self._done[key] = made
        return made

    def _group(self, request: Request) -> Group | None:
        if (pin := request.pin) is not None:
            # The pin may come from an earlier reading of the sheet.
            key = (pin.symbol.uuid, pin.pin)
            here = (i for i in self.graph.at(pin.at) if isinstance(i, Pin))
            same = next((i for i in here if (i.symbol.uuid, i.pin) == key), None)
            return self.graph.group_of(same) if same is not None else None
        items = (*self.graph.at(request.at), *self.graph.wires_through(request.at))
        return next((g for i in items if (g := self.graph.group_of(i)) is not None), None)

    def _outward_at(self, at: Point) -> int:
        found = {i.pin.outward for i in self.graph.at(at) if isinstance(i, Pin)}
        return found.pop() if len(found) == 1 else 0

    def _refuse_merge(self, request: Request, names: list[str]) -> None:
        pin = request.pin
        what = f"Pin {pin.pin.number} of {pin.symbol.stored_reference}" if pin else "The point"
        refuse(
            [
                {
                    "code": "net_merge",
                    "message": f"{what} is on {', '.join(names)} and cannot also be {request.net}.",
                    "nets": [*names, request.net],
                    "at": point_dict(request.at),
                    **({"item": item_dict(pin)} if pin else {}),
                }
            ]
        )

    def _naming_item(self, group: Group, net: str) -> NetItem:
        source = next(name for name in group.names if name.text == net).item
        if isinstance(source, Pin):
            symbol = source.symbol
            return NetItem(
                "power_symbol", symbol.uuid, source.at, symbol.rotation, symbol.stored_reference
            )
        kind = _KINDS[source.type]
        return NetItem(kind, source.uuid, source.at, source.rotation)

    # Drawing

    def _facing(self, request: Request, direction: int, kind: ItemKind) -> Connection | None:
        """A wire to a label of the same net that faces the pin (``reuse_facing``)."""
        if not request.reuse_facing or kind != "net_label":
            return None
        near: list[tuple[int, Label]] = []
        for label in self._labels:
            away = abs(label.at[0] - request.at[0]) + abs(label.at[1] - request.at[1])
            if (
                label.type == "local"
                and label.text == request.net
                and label.rotation == (direction + 180) % 360
                and 0 < away <= FACING_REACH
                and step(request.at, direction, away) == label.at
            ):
                near.append((away, label))
        if not near:
            return None
        label = min(near, key=lambda n: n[0])[1]
        path = [request.at, label.at]
        if self.obstacles.contacts(path, allowed=path):
            return None
        item = NetItem(kind, label.uuid, label.at, label.rotation)
        wire = self._draw(request.at, label.at)
        return Connection(request, direction, item, wire, "wired_to_existing_label")

    def _stub(self, request: Request, direction: int, kind: ItemKind) -> Connection:
        tries = [direction]
        if request.single and request.direction is None and request.length:
            tries += [(direction + 90) % 360, (direction + 270) % 360]
        reasons: list[dict[str, Any]] = []
        for way in tries:
            end = step(request.at, way, request.length)
            path = [request.at, end] if request.length else [end]
            contacts = self.obstacles.contacts(path, allowed=[request.at])
            shared = next(
                (
                    c.item
                    for c in contacts
                    if isinstance(c.item, Label) and c.at == end and c.item.text == request.net
                ),
                None,
            )
            if shared is not None and all(
                c.at == end and self._is_on(c.item, request.net) for c in contacts
            ):
                kind = _KINDS[shared.type]
                item = NetItem(kind, shared.uuid, end, shared.rotation)
                wire = self._draw(request.at, end)
                return Connection(request, way, item, wire, "wired_to_existing_label")
            if not contacts:
                wire = self._draw(request.at, end) if request.length else None
                return Connection(request, way, self._name(request, kind, end, way), wire)
            pin = request.pin
            extra: dict[str, Any] = {"target": item_dict(pin)} if pin else {}
            reasons += self.obstacles.reasons(contacts, direction=way, **extra)
        refuse(reasons)
        raise AssertionError

    def _is_on(self, item: Any, net: str) -> bool:
        uuid = getattr(item, "uuid", None)
        if uuid in self._planned:
            return self._planned[uuid] == net
        group = self.graph.group_of(item)
        return group is not None and net in group.texts

    def _draw(self, start: Point, end: Point) -> Node:
        node = self.edit.add(wire_node(start, end))
        wire = Wire(node, node.value_of("uuid") or "", (start, end))
        self.obstacles.add(wire)
        return node

    def _name(self, request: Request, kind: ItemKind, at: Point, direction: int) -> NetItem:
        net = request.net
        if kind == "power_symbol":
            node = place_power(self.placer, self._power_symbol(net), net, at, None, direction)
            rotation, reference = _rotation(node), node_property(node, "Reference")
        else:
            rotation = direction
            if request.single:
                rotation = 180 if direction == 180 else 0
            text = stored_name(net)
            info = self.edit.info
            node = self.edit.add(label_node(kind, text, at, rotation, info, shape=request.shape))
            reference = None
        uuid = node.value_of("uuid") or ""
        label = Label(node, uuid, _TYPES[kind], net, at, rotation, None, False)
        self.obstacles.add(label)
        self._planned[uuid] = net
        if kind != "power_symbol":
            self._labels.append(label)
        return NetItem(kind, uuid, at, rotation, reference)

    # Choosing what names a net (A-SCH-12)

    @cached_property
    def _globals(self) -> set[str]:
        return {
            resolve_name(node.get(0) or "", self.edit.variables)
            for file in self.edit.hierarchy.files.values()
            for node in file.root.find_all("global_label")
        }

    @cached_property
    def _powers(self) -> dict[str, tuple[str, Node]]:
        """The symbol that stands for each supply in the project, and a sheet that has it."""
        found: dict[str, tuple[str, Node]] = {}
        for file in self.edit.hierarchy.files.values():
            for symbol in read_symbols(file.root):
                definition = symbol.definition
                if definition is None or definition.power != "global" or is_power_flag(symbol):
                    continue
                # A changed copy has another name and cannot be placed by its lib_id.
                if definition.name == symbol.lib_id:
                    value = resolve_name(symbol.stored_value, self.edit.variables)
                    found.setdefault(value, (symbol.lib_id, file.root))
        return found

    def _auto(self, net: str) -> ItemKind:
        if net not in self._kinds:
            self._kinds[net] = self._choose(net)
        return self._kinds[net]

    def _choose(self, net: str) -> ItemKind:
        if net in self._globals:
            return "global_label"
        if net in self._powers:
            return "power_symbol"
        if is_supply_like(net):
            try:
                embed_power(self.edit, f"power:{net}", "global")
                return "power_symbol"
            except OkmError:
                # No such symbol, or no power library: a label does as well.
                pass
        return "net_label"

    def _power_symbol(self, net: str) -> str:
        lib_id, sheet = self._powers.get(net, (f"power:{net}", None))
        if sheet is not None and embedded(self.edit.root, lib_id) is None:
            definition = embedded(sheet, lib_id)
            if definition is not None:
                copied = relaid(definition)
                to_format(copied, self.edit.info)
                cache(self.edit.root).append(copied)
        embed_power(self.edit, lib_id, "global")
        return lib_id


def _rotation(symbol: Node) -> int:
    at = symbol.find("at")
    return round(at.get_float(2, 0) or 0) % 360 if at is not None else 0


# Replacing labels ----------------------------------------------------------------------------


def clear_pins(edit: SheetEdit, targets: Iterable[tuple[Pin, str, Point]]) -> list[Node]:
    """Remove the labels on pins, and the wires that lead from a pin only to them.

    Each target is a pin, the net it will get and the end of its new stub. Global and
    hierarchical labels of another net stay, so that the pin cannot leave them unnoticed.
    """
    graph = edit.graph()
    gone: dict[str, Node] = {}

    def clear(point: Point, net: str) -> None:
        for item in graph.at(point):
            if isinstance(item, Label) and (item.type == "local" or item.text == net):
                gone[item.uuid] = item.node

    for pin, net, end in targets:
        for item in graph.at(pin.at):
            if not isinstance(item, Wire) or len(item.points) != 2:
                continue
            far = item.ends[1] if item.ends[0] == pin.at else item.ends[0]
            others = [i for i in graph.at(far) if i is not item]
            if others and all(
                isinstance(i, Label) and (i.type == "local" or i.text == net) for i in others
            ):
                gone[item.uuid] = item.node
                clear(far, net)
        clear(pin.at, net)
        clear(end, net)
    for node in gone.values():
        edit.remove(node)
    return list(gone.values())


def check_after_clearing(edit: SheetEdit, cleared: SheetGraph) -> None:
    """The net-merge check for an edit that first removed names.

    The usual check would take a pin that leaves one net for another as a merge of the two.
    """
    edit.allow_net_merge = True
    edit.checks.append(
        lambda e: refuse(merge_reasons(net_merges(cleared, e.graph())), path=str(e.path))
    )
