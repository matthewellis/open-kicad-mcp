# SPDX-License-Identifier: Apache-2.0
"""Placement planners: a row of decoupling capacitors (A-PLC-03), grouped packing (A-PLC-06)
and connectivity-driven relaxation (A-PLC-05). Each one only computes positions.

Every planner gives the same answer for the same board and options: there is no randomness, and
parts and nets are always taken in a fixed order.

Two additions to the specification keep plans legal. Parts that are still in the way after the
last pass are moved to the nearest free grid point, searched outwards in rings. And rule areas
that forbid footprints, and the through-hole pads of parts on the other side, count as obstacles.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from functools import cache

from ..board import Box, Point
from ..libraries import natural_key
from .parts import Area, Layout, Part, overlap
from .score import MAX_FANOUT, is_ground, is_unconnected

Place = tuple[Point, float]


# Shapes at any place ----------------------------------------------------------------------------


@dataclass
class Shape:
    """A part at the origin with some rotation: blocks by side, raw box and net pads."""

    blocks: dict[str, Box]
    raw: Box
    pads: list[tuple[str, Point]]


@dataclass
class Item:
    """A part in a planner."""

    part: Part
    movable: bool
    x: float
    y: float
    rotation: float
    shapes: Callable[[float], Shape]

    @property
    def shape(self) -> Shape:
        return self.shapes(self.rotation)

    def blocks(self, x: float | None = None, y: float | None = None) -> dict[str, Box]:
        dx, dy = (self.x if x is None else x), (self.y if y is None else y)
        return {s: _shift(b, dx, dy) for s, b in self.shape.blocks.items()}

    @property
    def center(self) -> Point:
        box = Box.union(self.blocks().values()) or _shift(self.shape.raw, self.x, self.y)
        return box.center

    def pads(self) -> Iterable[tuple[str, Point]]:
        return ((net, (self.x + px, self.y + py)) for net, (px, py) in self.shape.pads)


def _shift(box: Box, dx: float, dy: float) -> Box:
    return Box(box.x_min + dx, box.y_min + dy, box.x_max + dx, box.y_max + dy)


def shapes_of(layout: Layout, part: Part) -> Callable[[float], Shape]:
    @cache
    def shape(rotation: float) -> Shape:
        placed = layout.at(part, (0.0, 0.0), rotation)
        raw = Box.union([placed.box, placed.raw]) or placed.box
        pads = [(net, pad.position) for pad, net in placed.net_pads()]
        return Shape(placed.blocks, raw, pads)

    return shape


@dataclass
class Board:
    """What planners place parts into."""

    items: list[Item]
    region: Box | None
    margin: float
    obstacles: dict[str, list[Box]] = field(default_factory=dict[str, list[Box]])

    @property
    def movable(self) -> list[Item]:
        return [i for i in self.items if i.movable]

    def clashes(self, item: Item, x: float, y: float, others: Iterable[Item]) -> bool:
        """Whether the item would meet another one, an obstacle or the region's edge there."""
        blocks = item.blocks(x, y)
        if self.region is not None and not all(
            _within(self.region, box) for box in blocks.values()
        ):
            return True
        for side, box in blocks.items():
            grown = box.grown(self.margin)
            if any(overlap(grown, o) for o in self.obstacles.get(side, ())):
                return True
            for other in others:
                if other is not item and (o := other.blocks().get(side)) and overlap(grown, o):
                    return True
        return False

    def overlapping(self) -> list[tuple[Item, Item]]:
        """Pairs closer than the margin, with at least one movable part."""
        found: list[tuple[Item, Item]] = []
        boxes = [(i, i.blocks()) for i in self.items]
        boxes.sort(key=lambda e: min((b.x_min for b in e[1].values()), default=0))
        for n, (a, sa) in enumerate(boxes):
            right = max((b.x_max for b in sa.values()), default=-math.inf) + self.margin
            for b, sb in boxes[n + 1 :]:
                if min((x.x_min for x in sb.values()), default=math.inf) >= right:
                    break
                if (a.movable or b.movable) and any(
                    overlap(sa[s].grown(self.margin / 2), sb[s].grown(self.margin / 2))
                    for s in sa.keys() & sb.keys()
                ):
                    found.append((a, b) if _order(a) < _order(b) else (b, a))
        return sorted(found, key=lambda p: (_order(p[0]), _order(p[1])))

    def in_obstacle(self, item: Item) -> bool:
        return any(
            overlap(box, o)
            for side, box in item.blocks().items()
            for o in self.obstacles.get(side, ())
        )


def _order(item: Item) -> tuple[object, ...]:
    return natural_key(item.part.reference), item.part.uuid


def _within(region: Box, box: Box) -> bool:
    return (
        box.x_min >= region.x_min - 1e-6
        and box.y_min >= region.y_min - 1e-6
        and box.x_max <= region.x_max + 1e-6
        and box.y_max <= region.y_max + 1e-6
    )


def make_board(
    layout: Layout,
    movable: set[str],
    region: Box | None,
    margin: float,
    areas: Sequence[Area],
) -> Board:
    items = [
        Item(p, p.uuid in movable, *p.position, p.rotation, shapes_of(layout, p))
        for p in layout.parts
    ]
    obstacles: dict[str, list[Box]] = {}
    for area in areas:
        if "footprints" in area.forbids and area.owner not in movable:
            for side in area.sides:
                obstacles.setdefault(side, []).extend(area.boxes)
    return Board(items, region, margin, obstacles)


def free_spot(board: Board, item: Item, grid: float, placed: Iterable[Item]) -> Point | None:
    """The nearest grid point where the item meets nothing, searched in growing rings."""
    others = list(placed)
    x0, y0 = round(item.x / grid) * grid, round(item.y / grid) * grid
    reach = 400
    if board.region is not None:
        reach = math.ceil(max(board.region.width, board.region.height) / grid) + 1
    for ring in range(reach + 1):
        spots = sorted(
            {
                (dx, dy)
                for d in range(-ring, ring + 1)
                for dx, dy in ((d, -ring), (d, ring), (-ring, d), (ring, d))
            },
            key=lambda s: (s[0] ** 2 + s[1] ** 2, s[1], s[0]),
        )
        for dx, dy in spots:
            x, y = round(x0 + dx * grid, 6), round(y0 + dy * grid, 6)
            if not board.clashes(item, x, y, others):
                return x, y
    return None


# Nets -------------------------------------------------------------------------------------------


def hpwl(items: Iterable[Item], skip: Callable[[str], bool] = is_unconnected) -> float:
    """The summed half perimeter of the box around each net's pads."""
    spans: dict[str, list[float]] = {}
    for item in items:
        for net, (x, y) in item.pads():
            if skip(net):
                continue
            box = spans.setdefault(net, [x, y, x, y])
            box[:] = [min(box[0], x), min(box[1], y), max(box[2], x), max(box[3], y)]
    return sum(b[2] - b[0] + b[3] - b[1] for b in spans.values())


def parts_by_net(items: Iterable[Item]) -> dict[str, list[Item]]:
    found: dict[str, list[Item]] = defaultdict(list)
    for item in items:
        for net in dict.fromkeys(net for net, _ in item.shape.pads):
            found[net].append(item)
    return found


# The decoupling row -----------------------------------------------------------------------------


def decoupling_row(ic: Part, caps: Sequence[Part], side: str, spacing: float) -> dict[str, Point]:
    """Anchor positions that put the capacitors in a row beside the IC (A-PLC-03)."""
    along_x = side in ("top", "bottom")
    lengths = [c.box.width if along_x else c.box.height for c in caps]
    total = sum(lengths) + spacing * (len(caps) - 1)
    cx, cy = ic.box.center
    start = (cx if along_x else cy) - total / 2
    planned: dict[str, Point] = {}
    for cap, length in zip(caps, lengths, strict=True):
        middle = start + length / 2
        start += length + spacing
        if side == "bottom":
            target = (middle, ic.box.y_max + spacing + cap.box.height / 2)
        elif side == "top":
            target = (middle, ic.box.y_min - spacing - cap.box.height / 2)
        elif side == "right":
            target = (ic.box.x_max + spacing + cap.box.width / 2, middle)
        else:
            target = (ic.box.x_min - spacing - cap.box.width / 2, middle)
        bx, by = cap.box.center
        x, y = cap.position
        planned[cap.reference] = (round(target[0] + x - bx, 3), round(target[1] + y - by, 3))
    return planned


# Grouped packing --------------------------------------------------------------------------------


@dataclass
class Block:
    """Something to pack: a part, or a packed group of them, with its box at the origin."""

    box: Box
    members: list[tuple[Item, Point]]
    key: str


def _on_grid(box: Box, grid: float) -> Box:
    def down(v: float) -> float:
        return math.floor(round(v / grid, 6)) * grid

    def up(v: float) -> float:
        return math.ceil(round(v / grid, 6)) * grid

    return Box(down(box.x_min), down(box.y_min), up(box.x_max), up(box.y_max))


def pack(blocks: Sequence[Block], key: str, grid: float, gap: float) -> Block:
    """Pack blocks tightly (HierPlace style), the largest first. Corners stay on the grid."""
    ordered = sorted(blocks, key=lambda b: (-b.box.width * b.box.height, natural_key(b.key)))
    placed: list[tuple[Block, Box]] = []
    points: list[Point] = []
    for block in ordered:
        size = _on_grid(block.box.grown(gap), grid)
        w, h = size.width, size.height
        if not placed:
            spot = Box(0, 0, w, h)
        else:
            best: tuple[float, int] | None = None
            for n, (px, py) in enumerate(points):
                trial = Box(px, py, px + w, py + h)
                if any(overlap(trial.grown(-1e-6), b) for _, b in placed):
                    continue
                total = Box.union([trial, *(b for _, b in placed)])
                assert total is not None
                cost = total.height + total.width + abs(total.height - total.width)
                if best is None or cost <= best[0]:
                    best = (cost, n)
            if best is None:  # cannot happen: the far corner is always free
                px = max(b.x_max for _, b in placed)
                spot = Box(px, 0, px + w, h)
            else:
                px, py = points.pop(best[1])
                spot = Box(px, py, px + w, py + h)
        placed.append((block, spot))
        points += [(spot.x_min, spot.y_max), (spot.x_max, spot.y_min)]
    members: list[tuple[Item, Point]] = []
    for block, spot in placed:
        size = _on_grid(block.box.grown(gap), grid)
        dx, dy = spot.x_min - size.x_min, spot.y_min - size.y_min
        members += [(item, (x + dx, y + dy)) for item, (x, y) in block.members]
    box = Box.union(spot for _, spot in placed) or Box(0, 0, 0, 0)
    return Block(box, members, key)


def part_block(item: Item, grid: float) -> Block:
    raw = Box.union([item.shape.raw, *item.shape.blocks.values()]) or item.shape.raw
    return Block(raw, [(item, (0.0, 0.0))], item.part.reference)


def net_clusters(items: Sequence[Item]) -> list[list[Item]]:
    """Movable parts joined by nets that are not ground, unconnected or of high fanout."""
    parent = list(range(len(items)))

    def root(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    index = {id(item): n for n, item in enumerate(items)}
    for net, members in sorted(parts_by_net(items).items()):
        if is_ground(net) or is_unconnected(net) or len(members) > MAX_FANOUT:
            continue
        first = root(index[id(members[0])])
        for other in members[1:]:
            parent[root(index[id(other)])] = first
    groups: dict[int, list[Item]] = defaultdict(list)
    for n, item in enumerate(items):
        groups[root(n)].append(item)
    return sorted(groups.values(), key=lambda g: min(natural_key(i.part.reference) for i in g))


def sheet_key(part: Part) -> str:
    path = part.node.value_of("path") or ""
    return path.rpartition("/")[0] if path else "board-only"


def sheet_names(parts: Iterable[Part]) -> dict[str, str]:
    """Sheet path to the name KiCad shows, where a footprint says it."""
    found: dict[str, str] = {}
    for part in parts:
        name = part.node.value_of("sheetname")
        if name:
            found.setdefault(sheet_key(part), name)
    return found


def grouped(
    board: Board, group_by: str, grid: float
) -> tuple[dict[str, Place], list[tuple[str, list[str]]]]:
    """Targets for the movable parts, and the groups by key (A-PLC-06)."""
    movable = board.movable
    if not movable:
        return {}, []
    groups: list[tuple[str, list[Item]]]
    if group_by == "nets":
        groups = [(f"cluster-{n + 1}", c) for n, c in enumerate(net_clusters(movable))]
    else:
        by_sheet: dict[str, list[Item]] = defaultdict(list)
        for item in movable:
            by_sheet[sheet_key(item.part)].append(item)
        groups = sorted(by_sheet.items(), key=lambda g: g[0])
    packed = {
        key: pack([part_block(i, grid) for i in members], key, grid, board.margin)
        for key, members in groups
    }
    if group_by == "nets":
        whole = pack(list(packed.values()), "", grid, 5 * board.margin)
    else:
        whole = _nest(packed, grid, 5 * board.margin)
    start = (
        min(i.blocks().get(i.part.side, i.shape.raw).x_min for i in movable),
        min(i.blocks().get(i.part.side, i.shape.raw).y_min for i in movable),
    )
    if board.region is not None:
        start = (board.region.x_min + board.margin, board.region.y_min + board.margin)
    ox = math.ceil(round(start[0] / grid, 6)) * grid - whole.box.x_min
    oy = math.ceil(round(start[1] / grid, 6)) * grid - whole.box.y_min
    targets = {id(item): (round(x + ox, 6), round(y + oy, 6)) for item, (x, y) in whole.members}
    for item in movable:
        item.x, item.y = targets[id(item)]
    _settle(board, grid)
    names = sheet_names(i.part for i in movable)
    listed = [
        (names.get(key, key), sorted((i.part.reference for i in members), key=natural_key))
        for key, members in groups
    ]
    return {i.part.uuid: ((i.x, i.y), i.rotation) for i in movable}, listed


def _nest(packed: dict[str, Block], grid: float, gap: float) -> Block:
    """Pack each sheet's group with those of the sheets below it, up to the root."""
    blocks = dict(packed)
    while len(blocks) > 1:
        deepest = (
            max(k.count("/") for k in blocks if k != "board-only")
            if any(k != "board-only" for k in blocks)
            else 0
        )
        level = [k for k in blocks if k != "board-only" and k.count("/") == deepest]
        if deepest <= 1:
            return pack(list(blocks.values()), "", grid, gap)
        parents: dict[str, list[Block]] = defaultdict(list)
        for key in level:
            parents[key.rpartition("/")[0]].append(blocks.pop(key))
        for parent, children in sorted(parents.items()):
            own = blocks.pop(parent, None)
            blocks[parent] = pack([*([own] if own else []), *children], parent, grid, gap)
    return next(iter(blocks.values()))


def _settle(board: Board, grid: float) -> None:
    """Move whatever still meets a fixed part, an obstacle or the region's edge."""
    fixed = [i for i in board.items if not i.movable]
    order = sorted(board.movable, key=_order)
    if not any(board.clashes(i, i.x, i.y, fixed) for i in order):
        return
    # Move the whole block first, so that it stays together.
    for dx, dy in _rings(20):
        offset = (dx * grid, dy * grid)
        if all(not board.clashes(i, i.x + offset[0], i.y + offset[1], fixed) for i in order):
            for item in order:
                item.x, item.y = round(item.x + offset[0], 6), round(item.y + offset[1], 6)
            return
    for item in order:
        if board.clashes(item, item.x, item.y, board.items):
            spot = free_spot(board, item, grid, board.items)
            if spot is not None:
                item.x, item.y = spot


def _rings(reach: int) -> list[tuple[int, int]]:
    spots = [(dx, dy) for dx in range(-reach, reach + 1) for dy in range(-reach, reach + 1)]
    return sorted(spots, key=lambda s: (s[0] ** 2 + s[1] ** 2, s[1], s[0]))


# Connectivity relaxation ------------------------------------------------------------------------


@dataclass
class Options:
    iterations: int = 200
    rotate: bool = True
    rotation_steps: Sequence[float] = (0, 90, 180, 270)
    spread: bool = True
    align: bool = True
    align_tolerance: float = 1.5
    power_nets: Sequence[str] = ("VCC", "VDD", "VBAT", "VIN", "VBUS", "3V3", "5V", "12V", "PWR")
    power_weight: float = 3.0
    decoupling_boost: float = 2.0
    grid: float = 0.5


@dataclass
class Relaxed:
    converged: bool
    iterations: int
    legal_passes: int


def _edges(board: Board, options: Options) -> list[tuple[Item, Item, float]]:
    weights: dict[tuple[int, int], float] = defaultdict(float)
    index = {id(item): n for n, item in enumerate(board.items)}
    for net, members in sorted(parts_by_net(board.items).items()):
        if is_unconnected(net) or len(members) < 2:
            continue
        power = any(p.lower() in net.lower() for p in options.power_nets)
        weight = (options.power_weight if power else 1.0) / (len(members) - 1)
        for i, a in enumerate(members):
            for b in members[i + 1 :]:
                small = [len(x.shape.pads) <= 2 for x in (a, b)]
                boost = options.decoupling_boost if small[0] != small[1] else 1.0
                key = tuple(sorted((index[id(a)], index[id(b)])))
                weights[key] += weight * boost  # type: ignore[index]
    return [(board.items[a], board.items[b], w) for (a, b), w in sorted(weights.items())]


def _half(item: Item) -> tuple[float, float]:
    boxes = list(item.shape.blocks.values()) or [item.shape.raw]
    box = Box.union(boxes) or item.shape.raw
    return box.width / 2, box.height / 2


def _clamp(board: Board, item: Item) -> None:
    region = board.region
    if region is None or not item.shape.blocks:
        return
    box = Box.union(item.blocks().values())
    assert box is not None
    dx = max(0.0, region.x_min - box.x_min) - max(0.0, box.x_max - region.x_max)
    dy = max(0.0, region.y_min - box.y_min) - max(0.0, box.y_max - region.y_max)
    item.x, item.y = item.x + dx, item.y + dy


def _snap(board: Board, item: Item, grid: float) -> None:
    """To the nearest grid point, or the nearest one inside the region."""
    x, y = item.x, item.y
    item.x, item.y = round(x / grid) * grid, round(y / grid) * grid
    _clamp(board, item)
    item.x = round(_inward(item.x, item.x - round(x / grid) * grid, grid), 6)
    item.y = round(_inward(item.y, item.y - round(y / grid) * grid, grid), 6)


def _inward(value: float, shift: float, grid: float) -> float:
    """The grid point at ``value``, or past it in the direction that clamping moved it."""
    k = value / grid
    if abs(shift) < 1e-9:
        return round(k) * grid
    return (math.ceil(k - 1e-9) if shift > 0 else math.floor(k + 1e-9)) * grid


def _push(a: Item, b: Item, margin: float) -> tuple[float, float] | None:
    """The smallest move of ``a`` (the opposite for ``b``) that parts them, or None."""
    best: tuple[float, float, float] | None = None
    sa, sb = a.blocks(), b.blocks()
    for side in sorted(sa.keys() & sb.keys()):
        x, y = sa[side], sb[side]
        moves = [
            (x.x_max - y.x_min + margin, -1.0, 0.0),
            (y.x_max - x.x_min + margin, 1.0, 0.0),
            (x.y_max - y.y_min + margin, 0.0, -1.0),
            (y.y_max - x.y_min + margin, 0.0, 1.0),
        ]
        if all(m[0] > 1e-9 for m in moves):
            move = min(moves)
            if best is None or move[0] > best[0]:
                best = move
    return None if best is None else (best[0] * best[1], best[0] * best[2])


def _obstacle_push(board: Board, item: Item) -> tuple[float, float] | None:
    for side, box in sorted(item.blocks().items()):
        for o in board.obstacles.get(side, ()):
            moves = [
                (box.x_max - o.x_min + board.margin, -1.0, 0.0),
                (o.x_max - box.x_min + board.margin, 1.0, 0.0),
                (box.y_max - o.y_min + board.margin, 0.0, -1.0),
                (o.y_max - box.y_min + board.margin, 0.0, 1.0),
            ]
            if all(m[0] > 1e-9 for m in moves):
                d, mx, my = min(moves)
                return d * mx, d * my
    return None


def relax(board: Board, options: Options) -> Relaxed:
    """Move the movable parts to shorten their nets without overlaps (A-PLC-05)."""
    movable = board.movable
    _destack(movable)
    edges = _edges(board, options)
    _springs(board, edges, options.iterations)
    if options.rotate:
        for _ in range(2):
            _turn(board, options)
            _springs(board, edges, max(20, options.iterations // 4))
    if options.spread:
        _spread(board)
    if options.align:
        _align(movable, options.align_tolerance)
    for item in movable:
        _snap(board, item, options.grid)
    passes, legal = _legalise(board)
    if not legal:
        _settle_each(board, options.grid)
        legal = not board.overlapping() and not any(board.in_obstacle(i) for i in movable)
    for item in movable:
        item.x, item.y = round(item.x, 3), round(item.y, 3)
    return Relaxed(legal, options.iterations, passes)


def _destack(movable: list[Item]) -> None:
    seen: dict[tuple[float, float], int] = defaultdict(int)
    for item in sorted(movable, key=_order):
        key = (round(item.x, 6), round(item.y, 6))
        k = seen[key]
        seen[key] += 1
        if k:
            angle = 2 * math.pi * k / 8
            item.x, item.y = item.x + math.cos(angle), item.y + math.sin(angle)


def _springs(board: Board, edges: list[tuple[Item, Item, float]], passes: int) -> None:
    movable = board.movable
    for n in range(passes):
        heat = 1 - n / max(1, passes)
        step = 5 * heat + 0.2
        force: dict[int, list[float]] = {id(i): [0.0, 0.0] for i in movable}
        for a, b, weight in edges:
            (ax, ay), (bx, by) = a.center, b.center
            dx, dy = bx - ax, by - ay
            distance = math.hypot(dx, dy) or 1e-9
            rest = sum(_half(a)) / 2 + sum(_half(b)) / 2 + board.margin
            pull = 0.08 * weight * (distance - rest)
            fx, fy = pull * dx / distance, pull * dy / distance
            if a.movable:
                force[id(a)][0] += fx
                force[id(a)][1] += fy
            if b.movable:
                force[id(b)][0] -= fx
                force[id(b)][1] -= fy
        for a, b in board.overlapping():
            push = _push(a, b, board.margin)
            if push is None:
                continue
            if a.movable:
                force[id(a)][0] += 0.6 * push[0]
                force[id(a)][1] += 0.6 * push[1]
            if b.movable:
                force[id(b)][0] -= 0.6 * push[0]
                force[id(b)][1] -= 0.6 * push[1]
        for item in movable:
            fx, fy = force[id(item)]
            if (away := _obstacle_push(board, item)) is not None:
                fx, fy = fx + 0.6 * away[0], fy + 0.6 * away[1]
            size = math.hypot(fx, fy)
            if size > step:
                fx, fy = fx * step / size, fy * step / size
            item.x, item.y = item.x + fx, item.y + fy
            _clamp(board, item)


def _net_cost(item: Item, others: dict[str, list[Item]]) -> float:
    cost = 0.0
    for net in dict.fromkeys(n for n, _ in item.shape.pads):
        if is_unconnected(net):
            continue
        points = [p for other in others[net] for n, p in other.pads() if n == net]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        cost += max(xs) - min(xs) + max(ys) - min(ys)
    return cost


def _turn(board: Board, options: Options) -> None:
    by_net = parts_by_net(board.items)
    for item in sorted(board.movable, key=_order):
        start = item.part.rotation
        best = (_net_cost(item, by_net), item.rotation)
        for step in options.rotation_steps:
            angle = (start + step) % 360
            if angle == item.rotation:
                continue
            old = item.rotation
            item.rotation = angle
            cost = _net_cost(item, by_net)
            if cost < best[0] - 1e-9:
                best = (cost, angle)
            item.rotation = old
        item.rotation = best[1]


def _spread(board: Board) -> None:
    region = board.region or Box.union(b for i in board.items for b in i.blocks().values())
    movable = board.movable
    if region is None or not movable or region.width <= 0 or region.height <= 0:
        return
    count = len(board.items)
    nx = min(48, max(4, math.floor(1.5 * math.sqrt(count))))
    ny = min(48, max(4, round(nx * region.height / region.width)))
    cw, ch = region.width / nx, region.height / ny

    def cell(p: Point) -> tuple[int, int]:
        cx = min(nx - 1, max(0, int((p[0] - region.x_min) / cw)))
        return cx, min(ny - 1, max(0, int((p[1] - region.y_min) / ch)))

    for n in range(80):
        density = [[0.0] * ny for _ in range(nx)]
        for item in board.items:
            for box in item.blocks().values():
                x, y = cell(box.center)
                density[x][y] += box.width * box.height
        smooth = [
            [
                sum(
                    density[i][j]
                    for i in range(max(0, x - 1), min(nx, x + 2))
                    for j in range(max(0, y - 1), min(ny, y + 2))
                )
                / 9
                for y in range(ny)
            ]
            for x in range(nx)
        ]
        strength = 0.08 * (1 - n / 80)
        for item in movable:
            x, y = cell(item.center)
            if smooth[x][y] < 0.5 * cw * ch:
                continue  # Only crowded parts spread out.
            gx = smooth[min(nx - 1, x + 1)][y] - smooth[max(0, x - 1)][y]
            gy = smooth[x][min(ny - 1, y + 1)] - smooth[x][max(0, y - 1)]
            mx = max(-cw / 2, min(cw / 2, -strength * gx))
            my = max(-ch / 2, min(ch / 2, -strength * gy))
            item.x, item.y = item.x + mx, item.y + my
            _clamp(board, item)


def _align(movable: list[Item], tolerance: float) -> None:
    for axis in (1, 0):
        ordered = sorted(movable, key=lambda i: (i.center[axis], _order(i)))
        group: list[Item] = []
        for item in [*ordered, None]:
            if item is not None and (
                not group or abs(item.center[axis] - group[-1].center[axis]) <= tolerance
            ):
                group.append(item)
                continue
            if len(group) > 1:
                mean = sum(i.center[axis] for i in group) / len(group)
                for member in group:
                    shift = mean - member.center[axis]
                    if axis:
                        member.y += shift
                    else:
                        member.x += shift
            group = [item] if item is not None else []


def _legalise(board: Board) -> tuple[int, bool]:
    stuck, best = 0, math.inf
    for n in range(200):
        pairs = board.overlapping()
        hit = [i for i in board.movable if board.in_obstacle(i)]
        if not pairs and not hit:
            return n, True
        if len(pairs) + len(hit) < best:
            best, stuck = len(pairs) + len(hit), 0
        else:
            stuck += 1
        moves: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for a, b in pairs:
            push = _push(a, b, board.margin)
            if push is None:
                continue
            share = 0.5 if a.movable and b.movable else 1.0
            if a.movable:
                moves[id(a)][0] += push[0] * share
                moves[id(a)][1] += push[1] * share
            if b.movable:
                moves[id(b)][0] -= push[0] * share
                moves[id(b)][1] -= push[1] * share
        for item in hit:
            away = _obstacle_push(board, item)
            if away is not None:
                moves[id(item)][0] += away[0]
                moves[id(item)][1] += away[1]
        middle = _centroid(board.movable)
        for item in board.movable:
            if id(item) not in moves:
                continue
            mx, my = moves[id(item)]
            if stuck >= 3:
                cx, cy = item.center
                d = math.hypot(cx - middle[0], cy - middle[1]) or 1
                mx, my = mx + 0.4 * (cx - middle[0]) / d, my + 0.4 * (cy - middle[1]) / d
            size = math.hypot(mx, my)
            if size > 1.5:
                mx, my = mx * 1.5 / size, my * 1.5 / size
            item.x, item.y = item.x + mx, item.y + my
            _clamp(board, item)
    return 200, False


def _centroid(items: Sequence[Item]) -> Point:
    points = [i.center for i in items] or [(0.0, 0.0)]
    return sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points)


def _settle_each(board: Board, grid: float) -> None:
    """Put every part that is still in the way at the nearest free grid point."""
    for item in sorted(board.movable, key=lambda i: (-_area(i), _order(i))):
        others = [o for o in board.items if o is not item]
        if board.clashes(item, item.x, item.y, others):
            spot = free_spot(board, item, grid, others)
            if spot is not None:
                item.x, item.y = spot


def _area(item: Item) -> float:
    return sum(b.width * b.height for b in item.shape.blocks.values())
