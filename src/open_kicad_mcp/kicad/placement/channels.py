# SPDX-License-Identifier: Apache-2.0
"""Repeating the layout of one channel on others (A-INV-PLC-01).

A channel is a set of footprints: a sheet instance with its sub-sheets, the footprints whose anchor
is in a rule area, or a list of references. Footprints are matched between two channels by their
symbol path below the channel's own path, then by the shape of their connections, refined in the
manner of Weisfeiler and Lehman. One matched pair, the anchor, fixes a rigid transform that carries
the source's positions, and its copper and drawings, onto the target.
"""

from __future__ import annotations

import math
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from ..board import BoardDoc, Box, Point, item_id
from ..board.footprint_model import flip_layer, normal_angle
from ..board.geometry import rotate
from ..board.routing import ZONE
from ..libraries import natural_key
from ..sexpr import Node
from .parts import SCALE, Layout, Part, pyclipper, whole

Method = Literal["sheet_path", "topology"]
MatchMode = Literal["sheet_path_then_topology", "sheet_path", "topology"]
#: Around the courtyards of a channel without a rule area, where its copper and drawings are.
REGION_MARGIN_MM = 1.0
COPPER = ("segment", "arc", "via")
GRAPHICS = ("gr_line", "gr_rect", "gr_circle", "gr_arc", "gr_poly", "gr_curve")
TEXT = ("gr_text", "gr_text_box")
_POINT_HEADS = ("start", "end", "mid", "center", "xy", "at")


def symbol_path(part: Part) -> list[str]:
    raw = part.node.value_of("path") or ""
    return [p for p in raw.split("/") if p]


def sheet_name(part: Part) -> str:
    return part.node.value_of("sheetname") or ""


def sheet_file(part: Part) -> str:
    return part.node.value_of("sheetfile") or ""


def normal_sheet(path: str) -> str:
    inner = path.strip("/")
    return f"/{inner}/" if inner else "/"


@dataclass
class Channel:
    name: str
    parts: list[Part]
    #: The outline of its rule area, if it has one.
    outline: list[Point] | None = None

    @property
    def prefix(self) -> list[str]:
        """The symbol path that all its footprints start with, the sheet instance's own."""
        paths = [symbol_path(p)[:-1] for p in self.parts if symbol_path(p)]
        if not paths:
            return []
        common = paths[0]
        for other in paths[1:]:
            n = 0
            while n < min(len(common), len(other)) and common[n] == other[n]:
                n += 1
            common = common[:n]
        return common

    def region(self) -> list[Point]:
        if self.outline:
            return self.outline
        box = Box.union(p.box for p in self.parts)
        assert box is not None
        return list(box.grown(REGION_MARGIN_MM).corners())

    @property
    def references(self) -> list[str]:
        return sorted((p.reference for p in self.parts), key=natural_key)


def sheet_channel(layout: Layout, sheet: str) -> Channel | None:
    wanted = normal_sheet(sheet)
    parts = [p for p in layout.parts if normal_sheet(sheet_name(p)).startswith(wanted)]
    return Channel(wanted, parts) if parts and wanted != "/" else None


def sibling_sheets(layout: Layout, sheet: str) -> list[str]:
    """The other instances of the sheet file of ``sheet``, in natural order."""
    files: dict[str, set[str]] = defaultdict(set)
    for part in layout.parts:
        files[normal_sheet(sheet_name(part))].add(sheet_file(part))
    mine = files.get(normal_sheet(sheet), set())
    depth = normal_sheet(sheet).count("/")
    found = [
        name
        for name, file in files.items()
        if file == mine and name != normal_sheet(sheet) and name.count("/") == depth
    ]
    return sorted(found, key=natural_key)


def area_channel(layout: Layout, outline: list[Point], name: str) -> Channel:
    path = whole(outline)
    parts = [p for p in layout.parts if pyclipper.PointInPolygon(whole([p.position])[0], path)]
    return Channel(name, parts, outline)


# Matching ---------------------------------------------------------------------------------------


@dataclass
class Match:
    source: Part
    target: Part
    method: Method


def match_parts(source: Channel, target: Channel, mode: MatchMode) -> list[Match]:
    """Pairs in the source's natural order: by symbol path, then by connections."""
    found: list[Match] = []
    if mode != "topology":
        found = _by_path(source, target)
    if mode != "sheet_path":
        found += _by_topology(source, target, found)
    order = {id(p): i for i, p in enumerate(source.parts)}
    return sorted(found, key=lambda m: order[id(m.source)])


def _by_path(source: Channel, target: Channel) -> list[Match]:
    def keyed(channel: Channel) -> dict[tuple[str, ...], list[Part]]:
        start = len(channel.prefix)
        found: dict[tuple[str, ...], list[Part]] = defaultdict(list)
        for part in channel.parts:
            if path := symbol_path(part):
                found[tuple(path[start:])].append(part)
        return found

    theirs = keyed(target)
    return [
        Match(parts[0], theirs[key][0], "sheet_path")
        for key, parts in keyed(source).items()
        if len(parts) == 1 and len(theirs.get(key, ())) == 1
    ]


def _signature(part: Part, degree: Counter[str]) -> tuple[object, ...]:
    pads = sorted(
        (
            (pad.number, degree[net] if net else 0)
            for pad, net in zip(part.pads, part.nets, strict=True)
        ),
        key=lambda row: (natural_key(row[0]), row[1]),
    )
    return part.node.get(0) or "", len(part.pads), tuple(pads)


def _colours(
    channel: Channel, seeds: Mapping[int, object], names: dict[object, int]
) -> dict[int, int]:
    """Colour refinement over footprints that share a net, by pad numbers. ``names`` turns the
    colour descriptions into numbers and is shared by both channels, so equal means equal."""
    degree = Counter(net for p in channel.parts for net in p.nets if net)
    on_net: dict[str, list[tuple[Part, str]]] = defaultdict(list)
    for part in channel.parts:
        for pad, net in zip(part.pads, part.nets, strict=True):
            if net:
                on_net[net].append((part, pad.number))

    def name(description: object) -> int:
        return names.setdefault(description, len(names))

    colour = {id(p): name(seeds.get(id(p), ("sig", _signature(p, degree)))) for p in channel.parts}
    for _ in range(len(channel.parts)):
        new: dict[int, int] = {}
        for part in channel.parts:
            around = sorted(
                (pad.number, colour[id(other)], number)
                for pad, net in zip(part.pads, part.nets, strict=True)
                if net
                for other, number in on_net[net]
                if other is not part
            )
            new[id(part)] = name((colour[id(part)], tuple(around)))
        stable = len(set(new.values())) == len(set(colour.values()))
        colour = new
        if stable:
            break
    return colour


def _by_topology(source: Channel, target: Channel, known: list[Match]) -> list[Match]:
    seeds_s = {id(m.source): ("matched", i) for i, m in enumerate(known)}
    seeds_t = {id(m.target): ("matched", i) for i, m in enumerate(known)}
    names: dict[object, int] = {}
    # Both at once, so that the numbers mean the same on both sides.
    ours = _colours(source, seeds_s, names)
    theirs = _colours(target, seeds_t, names)
    used_s = {id(m.source) for m in known}
    used_t = {id(m.target) for m in known}
    classes_s: dict[int, list[Part]] = defaultdict(list)
    classes_t: dict[int, list[Part]] = defaultdict(list)
    for part in source.parts:
        if id(part) not in used_s:
            classes_s[ours[id(part)]].append(part)
    for part in target.parts:
        if id(part) not in used_t:
            classes_t[theirs[id(part)]].append(part)
    found: list[Match] = []
    ties: list[tuple[list[Part], list[Part]]] = []
    for colour, parts in classes_s.items():
        others = classes_t.get(colour, [])
        if len(parts) == 1 and len(others) == 1:
            found.append(Match(parts[0], others[0], "topology"))
        elif parts and others:
            ties.append((parts, others))
    pairs = [*known, *found]
    if ties and pairs:
        anchor = min(pairs, key=lambda m: natural_key(m.source.reference))
        carry = Transform.between(anchor.source, anchor.target)
        for parts, others in ties:
            left = list(others)
            for part in parts:
                spot = carry.point(part.position)
                best = min(
                    left, key=lambda o: (math.dist(spot, o.position), natural_key(o.reference))
                )
                found.append(Match(part, best, "topology"))
                left.remove(best)
                if not left:
                    break
    return found


# Transform --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Transform:
    """Turns, and mirrors when the anchors are on different sides, about the source anchor, then
    moves it onto the target anchor."""

    origin: Point
    to: Point
    turn: float
    mirror: bool

    @classmethod
    def between(cls, source: Part, target: Part) -> Transform:
        mirror = source.side != target.side
        start = -source.rotation if mirror else source.rotation
        return cls(source.position, target.position, target.rotation - start, mirror)

    def point(self, p: Point) -> Point:
        x, y = p[0] - self.origin[0], p[1] - self.origin[1]
        if self.mirror:
            y = -y
        x, y = rotate((x, y), self.turn)
        return round(self.to[0] + x, 6), round(self.to[1] + y, 6)

    def rotation(self, degrees: float) -> float:
        return normal_angle((-degrees if self.mirror else degrees) + self.turn)

    def side(self, side: str) -> Literal["F", "B"]:
        flipped = {"F": "B", "B": "F"}[side] if self.mirror else side
        return "B" if flipped == "B" else "F"


# Copper, zones and drawings ---------------------------------------------------------------------


def inside(points: Iterable[Point], outline: Sequence[Point]) -> bool:
    path = whole(list(outline))
    listed = list(points)
    return bool(listed) and all(pyclipper.PointInPolygon(q, path) != 0 for q in whole(listed))


def node_points(node: Node) -> list[Point]:
    """Every point an item is drawn through, in board coordinates."""
    found: list[Point] = []
    for child in node.walk():
        if child.head in _POINT_HEADS and child is not node:
            x, y = child.get_float(0), child.get_float(1)
            if x is not None and y is not None:
                found.append((x, y))
    return found


def moved_copy(
    node: Node,
    carry: Transform,
    *,
    key: str,
    inner: int,
) -> Node:
    """A copy of a top-level item carried by ``carry``, with a UUID made from ``key``."""
    copy = node.copy()
    for child in copy.walk():
        if child.head in _POINT_HEADS and child is not copy:
            x, y = child.get_float(0), child.get_float(1)
            if x is None or y is None:
                continue
            nx, ny = carry.point((x, y))
            child.set(0, round(nx, 6))
            child.set(1, round(ny, 6))
            if child.head == "at" and copy.head in TEXT:
                angle = child.get_float(2) or 0.0
                child.set(2, round((-angle if carry.mirror else angle) + carry.turn, 6) % 360)
        if carry.mirror and child.head in ("layer", "layers"):
            for i, atom in enumerate(child.atoms()):
                child.set(i, flip_layer(atom.value, inner))
    for row in [c for c in copy.nodes() if c.head in ("filled_polygon", "fill_segments")]:
        copy.remove(row)
    copy.set_child("uuid", str(uuid.uuid5(uuid.NAMESPACE_OID, key)))
    if (lock := copy.find("locked")) is not None:
        copy.remove(lock)
    for atom in [a for a in copy.atoms() if a.raw == "locked"]:
        copy.remove(atom)
    return copy


def zone_is_rule_area(node: Node) -> bool:
    return ZONE.read(node)["keepouts"] is not None


def items_in(board: BoardDoc, heads: Sequence[str], outline: Sequence[Point]) -> list[Node]:
    """Top-level items wholly inside an outline, in UUID order."""
    found = [n for n in board.root.nodes() if n.head in heads and inside(node_points(n), outline)]
    return sorted(found, key=lambda n: item_id(n) or "")


@dataclass
class Plan:
    """What repeating onto one target does."""

    target: Channel
    matches: list[Match]
    unmatched_source: list[str]
    unmatched_target: list[str]
    net_map: dict[str, str]
    conflicts: list[dict[str, str]] = field(default_factory=list[dict[str, str]])


def net_map(matches: Sequence[Match]) -> tuple[dict[str, str], list[str]]:
    """Source net to target net through matched pads, and the source nets that map to two."""
    found: dict[str, set[str]] = defaultdict(set)
    for m in matches:
        theirs = {pad.number: net for pad, net in zip(m.target.pads, m.target.nets, strict=True)}
        for pad, net in zip(m.source.pads, m.source.nets, strict=True):
            other = theirs.get(pad.number)
            if net and other:
                found[net].add(other)
    unique = {net: next(iter(targets)) for net, targets in found.items() if len(targets) == 1}
    return unique, sorted((net for net, t in found.items() if len(t) > 1), key=natural_key)


def net_mismatches(matches: Sequence[Match], nets: dict[str, str]) -> list[str]:
    """The mapped nets whose pads in the target differ from the matched pads in the source."""
    partner = {id(m.source): m.target for m in matches}
    matched = [m.target for m in matches]
    wrong: list[str] = []
    for net, other in sorted(nets.items(), key=lambda row: natural_key(row[0])):
        ours = {
            (id(partner[id(m.source)]), pad.number)
            for m in matches
            for pad, n in zip(m.source.pads, m.source.nets, strict=True)
            if n == net
        }
        theirs = {
            (id(part), pad.number)
            for part in matched
            for pad, n in zip(part.pads, part.nets, strict=True)
            if n == other
        }
        if ours != theirs:
            wrong.append(net)
    return wrong


def scale_area(outline: Sequence[Point]) -> float:
    return abs(pyclipper.Area(whole(list(outline)))) / SCALE**2
