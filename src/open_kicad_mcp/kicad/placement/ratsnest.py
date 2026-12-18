# SPDX-License-Identifier: Apache-2.0
"""The connections that a net still needs, as straight lines between pads (A-PLC-09)."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from ..board import BoardDoc, Point
from ..board.contact import TOUCH_MM, Copper, CopperMap, gap
from ..board.items import point_of
from ..libraries import natural_key


@dataclass(frozen=True)
class End:
    """A pad, or a point of copper that is joined to no pad."""

    item: Copper
    at: Point


@dataclass(frozen=True)
class Airwire:
    start: End
    end: End

    @property
    def length(self) -> float:
        return math.dist(self.start.at, self.end.at)


@dataclass
class NetWires:
    net: str
    pad_count: int
    #: None when the net has too many pads.
    wires: list[Airwire] | None


def ratsnest(
    board: BoardDoc, nets: Iterable[str] | None, max_pads: int, *, consider_copper: bool
) -> list[NetWires]:
    """Each net's shortest set of lines. Without ``nets``, every net with two pads or more.

    With ``consider_copper``, pads that copper joins count as joined. Like KiCad 9 and 10, copper
    joins where it touches, also where two tracks only cross, and a piece that reaches no pad is
    one more place to connect. Lines start at pads or at ends of tracks and vias. Zones are not
    looked at.
    """
    copper = CopperMap(board)
    pads: dict[str, list[Copper]] = defaultdict(list)
    for item in copper.items:
        if item.pad is not None and item.net:
            pads[item.net].append(item)
    wanted = [n for n, p in pads.items() if len(p) > 1] if nets is None else set(nets) & set(pads)
    routed = [i for i in copper.items if i.net in wanted] if consider_copper else []
    islands = _islands(copper, routed)
    found: list[NetWires] = []
    for net in sorted(wanted):
        listed = sorted(pads[net], key=_pad_order)
        wires = None
        if len(listed) <= max_pads:
            nodes = [End(pad, pad.position) for pad in listed]
            # Like KiCad, a line may start at any end of the copper, and copper that reaches no
            # pad still needs one.
            ends = [i for i in routed if i.net == net and i.pad is None]
            nodes += [End(item, at) for item in ends for at in _ends(item)]
            wires = _span(nodes, [islands.get(id(n.item), id(n.item)) for n in nodes])
        found.append(NetWires(net, len(listed), wires))
    return found


def _pad_order(item: Copper) -> tuple[object, ...]:
    assert item.pad is not None
    pad = item.pad
    return natural_key(pad.reference), natural_key(pad.number), pad.position


def _span(nodes: list[End], islands: list[int]) -> list[Airwire]:
    """Prim's algorithm from the first pad; pads of one island are already joined."""
    best = [(math.inf, 0)] * len(nodes)
    left = set(range(len(nodes)))
    wires: list[Airwire] = []
    last = 0
    while True:
        joined = [i for i in left if islands[i] == islands[last]]
        left.difference_update(joined)
        for j in joined:
            for i in left:
                distance = math.dist(nodes[i].at, nodes[j].at)
                best[i] = min(best[i], (distance, j))
        if not left:
            return wires
        last = min(left, key=lambda i: (best[i], i))
        wires.append(Airwire(nodes[best[last][1]], nodes[last]))


def _ends(item: Copper) -> list[Point]:
    if item.kind in ("track", "arc"):
        return [point_of(item.node, "start"), point_of(item.node, "end")]
    return [item.position]


def _joined(a: Copper, b: Copper) -> bool:
    return any(
        gap(a.shapes[layer], b.shapes[layer], 1) <= TOUCH_MM
        for layer in a.shapes.keys() & b.shapes.keys()
    )


def _islands(copper: CopperMap, items: list[Copper]) -> dict[int, int]:
    """Conductors by id, with one number for all that copper joins. Zones do not count."""
    parent = {id(item): id(item) for item in items}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for item in items:
        for other in copper.near(item.box.grown(TOUCH_MM)):
            if (
                id(other) in parent
                and other.net == item.net
                and root(id(other)) != root(id(item))
                and _joined(item, other)
            ):
                parent[root(id(other))] = root(id(item))
    return {i: root(i) for i in parent}
