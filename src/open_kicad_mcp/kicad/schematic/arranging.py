# SPDX-License-Identifier: Apache-2.0
"""Moving several kinds of items at once with their wiring, and aligning them (A-INV-SCH-07)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from ..libraries import Box
from ..sexpr import Node
from .items import item_uuid, shift_item
from .moving import Moved, Pose, move_symbols
from .placement import GRID
from .symbols import Point

if TYPE_CHECKING:
    from .edit import SheetEdit

AlignMode = Literal["left", "center_x", "right", "top", "center_y", "bottom", "none"]
Spread = Literal["none", "centers", "gaps"]
#: Items whose anchor carries wiring.
_WIRED = frozenset({"label", "global_label", "hierarchical_label", "directive_label", "sheet"})


@dataclass(frozen=True)
class Movable:
    """An item to move, and its box in mm as it is now."""

    id: str
    node: Node
    kind: str
    box: Box


def shift_items(edit: SheetEdit, offsets: Mapping[str, Point], *, drag: bool = True) -> Moved:
    """Move items by UUID: symbols and labels with their wiring, sheet boxes with their pins."""
    offsets = {u: by for u, by in offsets.items() if by != (0, 0)}
    if not offsets:
        return Moved()
    poses = {
        s.uuid: Pose((s.at[0] + by[0], s.at[1] + by[1]), s.rotation, s.mirror)
        for s in edit.graph().symbols
        if (by := offsets.get(s.uuid)) is not None
    }
    graph = edit.graph()
    wired = {i.uuid for i in graph.labels} | {p.box_uuid for p in graph.sheet_pins}
    wired |= {n.value_of("uuid") or "" for n in edit.root.find_all("sheet")}
    shifts = {u: by for u, by in offsets.items() if u in wired and u not in poses}
    loose = {u: by for u, by in offsets.items() if u not in poses and u not in shifts}
    nodes = {item_uuid(n): n for n in edit.root.nodes()}
    for uuid, by in loose.items():
        shift_item(nodes[uuid], by)
    if poses or shifts:
        return move_symbols(edit, poses, drag=drag, shifts=shifts)
    moved = Moved()
    moved.settled = edit.settle()
    return moved


def _value(box: Box, mode: AlignMode) -> float:
    return {
        "left": box.x_min,
        "right": box.x_max,
        "top": box.y_min,
        "bottom": box.y_max,
        "center_x": (box.x_min + box.x_max) / 2,
        "center_y": (box.y_min + box.y_max) / 2,
    }[mode]


def arrange(
    items: Sequence[Movable], mode: AlignMode, spread: Spread, *, first: bool = False
) -> dict[str, tuple[float, float]]:
    """How far each item moves, in mm, by its id."""
    moves = {item.id: (0.0, 0.0) for item in items}
    axis = 0 if mode in ("left", "center_x", "right") else 1
    if mode != "none":
        values = [_value(i.box, mode) for i in items]
        if first:
            goal = values[0]
        elif mode in ("left", "top"):
            goal = min(values)
        elif mode in ("right", "bottom"):
            goal = max(values)
        else:
            goal = sum(values) / len(values)
        for item, value in zip(items, values, strict=True):
            step = goal - value
            moves[item.id] = (step, 0.0) if axis == 0 else (0.0, step)
    if spread == "none":
        return moves
    other = 1 - axis if mode != "none" else _wider(items)
    for item_id, step in _spread(items, other, spread).items():
        x, y = moves[item_id]
        moves[item_id] = (x + step, y) if other == 0 else (x, y + step)
    return moves


def _wider(items: Sequence[Movable]) -> int:
    xs = [(i.box.x_min + i.box.x_max) / 2 for i in items]
    ys = [(i.box.y_min + i.box.y_max) / 2 for i in items]
    return 0 if max(xs) - min(xs) >= max(ys) - min(ys) else 1


def _spread(items: Sequence[Movable], axis: int, spread: Spread) -> dict[str, float]:
    def low(i: Movable) -> float:
        return i.box.x_min if axis == 0 else i.box.y_min

    def high(i: Movable) -> float:
        return i.box.x_max if axis == 0 else i.box.y_max

    order = sorted(items, key=lambda i: (low(i) + high(i)) / 2)
    count = len(order) - 1
    steps: dict[str, float] = {}
    if spread == "centers":
        start = (low(order[0]) + high(order[0])) / 2
        end = (low(order[-1]) + high(order[-1])) / 2
        for k, item in enumerate(order):
            steps[item.id] = start + (end - start) * k / count - (low(item) + high(item)) / 2
        return steps
    room = high(order[-1]) - low(order[0]) - sum(high(i) - low(i) for i in order)
    place = low(order[0])
    for item in order:
        steps[item.id] = place - low(item)
        place += high(item) - low(item) + room / count
    return steps


def on_grid(step: float) -> int:
    """A distance in mm as sheet units, in whole steps of the connection grid."""
    return round(step * 10_000 / GRID) * GRID


def exact(step: float) -> int:
    return round(step * 10_000)


def is_wired(kind: str) -> bool:
    return kind in _WIRED
