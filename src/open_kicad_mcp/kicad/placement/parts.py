# SPDX-License-Identifier: Apache-2.0
"""Footprints as a planner sees them: courtyards, pads and what is in the way (A-PCB-14).

Boxes decide here, as in the specification, so a turned or bent courtyard counts as larger than it
is. :func:`kicad_overlap` compares the real outlines the way KiCad's DRC does. KiCad 9.0.6 and
10.0.6 both shrink every courtyard by 5 um first, skip footprints without a closed courtyard, and
compare front courtyards with front ones and back with back, whatever side the footprint is on.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from itertools import combinations, pairwise
from typing import Any, cast

import pyclipper as _pyclipper

from ..board import BoardDoc, Box, Point, facts_of, item_id
from ..board.contact import Copper, PlacedPad, graphic_shape, pads_of
from ..board.footprint_geometry import extents_of, pad_box
from ..board.footprint_model import field_value, place, reference_of, to_board
from ..board.geometry import same_point
from ..board.groups import group_by_member
from ..board.items import is_locked
from ..board.layers import LayerTable, is_back
from ..board.routing import ZONE
from ..libraries import natural_key
from ..sexpr import Node

pyclipper = cast(Any, _pyclipper)  # it has no type information
SIDES = ("F", "B")
Ring = list[Point]
Places = Mapping[str, tuple[Point, float | None]]

SCALE = 1e6
#: KiCad joins the pieces of a courtyard across gaps of this size.
_JOIN_MM = 0.02
#: How much KiCad's DRC shrinks a courtyard before it compares it.
_SHRINK_MM = 0.005
_FLAT_MM = 0.005


# Courtyards -------------------------------------------------------------------------------------


@dataclass
class Yard:
    """The courtyard of one footprint on one side."""

    rings: list[Ring]
    #: One box per separate outline.
    boxes: list[Box]
    closed: bool = True

    @cached_property
    def shrunk(self) -> list[list[tuple[int, int]]]:
        offset = pyclipper.PyclipperOffset()
        offset.AddPaths(
            combine(self.rings, [], pyclipper.CT_UNION),
            pyclipper.JT_MITER,
            pyclipper.ET_CLOSEDPOLYGON,
        )
        return offset.Execute(-_SHRINK_MM * SCALE)

    def meets(self, other: Iterable[list[tuple[int, int]]]) -> bool:
        paths = list(other)
        if not self.shrunk or not paths:
            return False
        return bool(clip(self.shrunk, paths, pyclipper.CT_INTERSECTION))


def whole(ring: Ring) -> list[tuple[int, int]]:
    return [(round(x * SCALE), round(y * SCALE)) for x, y in ring]


def clip(subject: list[Any], clipping: list[Any], how: Any) -> list[list[tuple[int, int]]]:
    clipper = pyclipper.Pyclipper()
    added = [
        clipper.AddPaths(paths, kind, True)
        for paths, kind in ((subject, pyclipper.PT_SUBJECT), (clipping, pyclipper.PT_CLIP))
        if paths
    ]
    if not added:
        return []
    # Even-odd, so that a ring inside another one is a hole, as in KiCad.
    return clipper.Execute(how, pyclipper.PFT_EVENODD, pyclipper.PFT_EVENODD)


def combine(a: list[Ring], b: list[Ring], how: Any) -> list[list[tuple[int, int]]]:
    def usable(rings: list[Ring]) -> list[list[tuple[int, int]]]:
        paths = [whole(ring) for ring in rings]
        return [p for p in paths if len(p) > 2 and pyclipper.Area(p)]

    return clip(usable(a), usable(b), how)


def _join(pieces: list[Ring]) -> tuple[list[Ring], bool]:
    """Chain open pieces into closed rings; false when some do not close."""
    rings: list[Ring] = []
    closed = True
    left = list(pieces)
    while left:
        chain = list(left.pop(0))
        while not same_point(chain[0], chain[-1], _JOIN_MM):
            found = next(
                (
                    (i, flip)
                    for i, piece in enumerate(left)
                    for flip in (False, True)
                    if same_point(chain[-1], piece[-1 if flip else 0], _JOIN_MM)
                ),
                None,
            )
            if found is None:
                closed = False
                break
            piece = left.pop(found[0])
            chain += (piece[::-1] if found[1] else piece)[1:]
        else:
            chain.pop()
        rings.append(chain)
    return rings, closed


def _yard(footprint: Node, layer: str) -> Yard | None:
    rings: list[Ring] = []
    pieces: list[Ring] = []
    for child in footprint.nodes():
        if not child.head.startswith("fp_") or child.value_of("layer") != layer:
            continue
        strokes = graphic_shape(child)
        if child.head == "fp_circle" and len(strokes) == 1:  # filled: a point with a radius
            center = strokes[0].points[0]
            circle = pyclipper.PyclipperOffset(2.0, _FLAT_MM * SCALE)
            circle.AddPath(whole([center]), pyclipper.JT_ROUND, pyclipper.ET_OPENROUND)
            turned = circle.Execute(strokes[0].radius * SCALE)
            rings += [[(x / SCALE, y / SCALE) for x, y in path] for path in turned]
        elif child.head in ("fp_line", "fp_arc", "fp_curve", "fp_circle"):
            pieces += [list(stroke.points) for stroke in strokes]
        else:
            rings += [list(stroke.points) for stroke in strokes]
    if not rings and not pieces:
        return None
    joined, closed = _join(pieces)
    rings = [[to_board(footprint, p) for p in ring] for ring in (*rings, *joined)]
    outer = [r for r in combine(rings, [], pyclipper.CT_UNION) if pyclipper.Orientation(r)]
    boxes = [box.scaled for path in outer if (box := _Box(path))] if closed else []
    if not boxes:  # open, or without any area
        closed = False
        boxes = [box for box in [Box.around(p for ring in rings for p in ring)] if box]
    return Yard(rings, boxes, closed)


class _Box:
    """The extent of a path in KiCad's units."""

    def __init__(self, path: Iterable[tuple[int, int]]) -> None:
        box = Box.around(path)
        assert box is not None
        self.scaled = Box(*(round(v / SCALE, 6) for v in vars(box).values()))


# Parts ------------------------------------------------------------------------------------------


@dataclass
class Part:
    """One footprint with a reference, where it is or where it is planned to be."""

    reference: str
    node: Node
    side: str
    position: Point
    rotation: float
    locked: bool
    #: By side, ``F`` and ``B``. Empty without a courtyard.
    yards: dict[str, Yard]
    pads: list[PlacedPad]
    nets: list[str | None]
    box: Box
    box_source: str
    #: Everything it draws, hidden text aside.
    raw: Box

    @property
    def value(self) -> str:
        return field_value(self.node, "Value")

    @property
    def uuid(self) -> str:
        return item_id(self.node) or ""

    @property
    def is_point(self) -> bool:
        return self.box_source == "anchor_only"

    @cached_property
    def pad_box(self) -> Box | None:
        return Box.union(map(pad_box, self.pads))

    def boxes(self, side: str) -> list[Box]:
        """What it takes up on one side by its courtyard, or by its pads without one."""
        if self.yards:
            return self.yards[side].boxes if side in self.yards else []
        return [] if self.is_point or side != self.side else [self.box]

    @cached_property
    def blocks(self) -> dict[str, Box]:
        """The room no other part may use, by side. Through pads also take the other side."""
        through = [pad_box(pad) for pad in self.pads if pad.through]
        found = {side: Box.union([*self.boxes(side), *through]) for side in SIDES}
        return {side: box for side, box in found.items() if box is not None}

    def net_pads(self) -> Iterator[tuple[PlacedPad, str]]:
        return ((pad, net) for pad, net in zip(self.pads, self.nets, strict=True) if net)


def _part(board: BoardDoc, node: Node, layers: LayerTable, locked: bool) -> Part:
    facts = facts_of(node)
    side = "B" if is_back(facts["layer"]) else "F"
    yards = {s: yard for s in SIDES if (yard := _yard(node, f"{s}.CrtYd"))}
    pads = pads_of(node, layers.copper)
    box = Box.union(b for s in SIDES if s in yards for b in yards[s].boxes)
    source = "courtyard"
    if box is None:
        box, source = Box.union(map(pad_box, pads)), "pads_fallback"
    if box is None:
        box, source = Box(*facts["position"], *facts["position"]), "anchor_only"
    return Part(
        reference=reference_of(node),
        node=node,
        side=side,
        position=facts["position"],
        rotation=facts["rotation"],
        locked=locked,
        yards=yards,
        pads=pads,
        nets=[board.net_of(pad.node) for pad in pads],
        box=box,
        box_source=source,
        raw=extents_of(node, layers).raw or box,
    )


@dataclass
class Layout:
    """The parts of a board in natural order. Boards can hold the same reference twice."""

    board: BoardDoc
    parts: list[Part]
    #: Footprints without a reference.
    skipped: int = 0
    _layers: LayerTable | None = field(default=None, repr=False)

    @classmethod
    def read(cls, board: BoardDoc) -> Layout:
        layers = board.layers
        groups = group_by_member(board)
        parts: list[Part] = []
        nodes = board.footprints()
        for node in nodes:
            if not reference_of(node):
                continue
            group = groups.get(item_id(node) or "")
            locked = is_locked(node) or (group is not None and is_locked(group))
            parts.append(_part(board, node, layers, locked))
        parts.sort(key=lambda p: (natural_key(p.reference), p.uuid))
        return cls(board, parts, len(nodes) - len(parts), layers)

    @cached_property
    def by_reference(self) -> dict[str, list[Part]]:
        found: dict[str, list[Part]] = {}
        for part in self.parts:
            found.setdefault(part.reference, []).append(part)
        return found

    def at(self, part: Part, position: Point, rotation: float | None) -> Part:
        """The part as it would be somewhere else."""
        node = part.node.copy()
        place(node, position, rotation)
        assert self._layers is not None
        return _part_like(self.board, part, node, self._layers)

    def moved(self, places: Places) -> Layout:
        """The same board with some parts, by UUID, at other places."""
        parts = [self.at(p, *places[p.uuid]) if p.uuid in places else p for p in self.parts]
        return Layout(self.board, parts, self.skipped, self._layers)


def _part_like(board: BoardDoc, part: Part, node: Node, layers: LayerTable) -> Part:
    placed = _part(board, node, layers, part.locked)
    placed.nets = part.nets  # the copy is on no board, which its net numbers need
    return placed


# Overlaps ---------------------------------------------------------------------------------------


def overlap(a: Box, b: Box) -> Box | None:
    """The shared area of two boxes. Boxes that only touch share none."""
    x1, y1 = max(a.x_min, b.x_min), max(a.y_min, b.y_min)
    x2, y2 = min(a.x_max, b.x_max), min(a.y_max, b.y_max)
    return Box(x1, y1, x2, y2) if x2 - x1 > 1e-6 and y2 - y1 > 1e-6 else None


def area(box: Box) -> float:
    return box.width * box.height


def yard_overlap(a: Part, b: Part, margin: float = 0) -> Box | None:
    """The largest overlap of their courtyard boxes on one side, each grown by ``margin``."""
    found = [
        shared
        for side in SIDES
        for x in a.boxes(side)
        for y in b.boxes(side)
        if (shared := overlap(x.grown(margin), y.grown(margin)))
    ]
    return max(found, key=area, default=None)


def overlaps(parts: Sequence[Part], margin: float = 0) -> Iterator[tuple[Part, Part, Box]]:
    for a, b in combinations(parts, 2):
        if shared := yard_overlap(a, b, margin):
            yield a, b, shared


def kicad_overlap(a: Part, b: Part) -> bool:
    """Whether KiCad's DRC reports these two courtyards, without rules of the project's own."""
    return any(
        a.yards[side].closed and b.yards[side].closed and a.yards[side].meets(b.yards[side].shrunk)
        for side in a.yards.keys() & b.yards.keys()
    )


# Keep-outs --------------------------------------------------------------------------------------


@dataclass
class Area:
    """A rule area that forbids something, in KiCad's units and cut into boxes."""

    name: str
    layers: list[str]
    forbids: frozenset[str]
    paths: list[list[tuple[int, int]]]
    #: The UUID of the footprint that it belongs to.
    owner: str | None = None

    @property
    def sides(self) -> list[str]:
        return [side for side in SIDES if f"{side}.Cu" in self.layers]

    @cached_property
    def boxes(self) -> list[Box]:
        """Horizontal strips that cover the area: exact for upright shapes, else 1 mm high."""
        return _strips(self.paths)

    def meets(self, part: Part) -> bool:
        """Whether the part may not be here. KiCad itself only looks at closed courtyards."""
        if self.owner is not None and self.owner == part.uuid:
            return False
        for side in self.sides:
            yard = part.yards.get(side)
            if yard is not None and yard.closed:
                if "footprints" in self.forbids and yard.meets(self.paths):
                    return True
            elif "footprints" in self.forbids and any(
                overlap(a, b) for a in part.boxes(side) for b in self.boxes
            ):
                return True
        if "pads" not in self.forbids:
            return False
        return any(
            clip([whole(list(box.corners()))], self.paths, pyclipper.CT_INTERSECTION)
            for pad in part.pads
            if pad.layers & set(self.layers) and (box := pad_box(pad))
        )

    def meets_copper(self, item: Copper) -> bool:
        """Whether a track or via, taken by its box, is in the area."""
        if not item.shapes.keys() & set(self.layers):
            return False
        corners = whole(list(item.box.corners()))
        return bool(clip([corners], self.paths, pyclipper.CT_INTERSECTION))


def _strips(paths: list[list[tuple[int, int]]]) -> list[Box]:
    sides = [(a, b) for p in paths for a, b in zip(p, [*p[1:], p[0]], strict=True)]
    levels = {y for _, y in (point for path in paths for point in path)}
    for (ax, ay), (bx, by) in sides:
        if ax != bx and ay != by:
            low, high = sorted((ay, by))
            levels.update(range(low, high, int(SCALE)))
    found: list[Box] = []
    ordered = sorted(levels)
    across = [x for path in paths for x, _ in path] or [0]
    left, right = min(across), max(across)
    for top, bottom in pairwise(ordered):
        band = [(left, top), (right, top), (right, bottom), (left, bottom)]
        for piece in clip(paths, [band], pyclipper.CT_INTERSECTION):
            if pyclipper.Orientation(piece):
                box = _Box(piece).scaled
                above = next(
                    (
                        i
                        for i, b in enumerate(found)
                        if (b.x_min, b.x_max, b.y_max) == (box.x_min, box.x_max, box.y_min)
                    ),
                    None,
                )
                if above is None:
                    found.append(box)
                else:
                    found[above] = Box(box.x_min, found[above].y_min, box.x_max, box.y_max)
    return found


def keepouts(board: BoardDoc, *kinds: str) -> list[Area]:
    """The rule areas that forbid any of ``kinds``, also those inside footprints."""
    found: list[Area] = []
    zones: list[tuple[Node, Node | None]] = [(node, None) for node in board.root.find_all("zone")]
    zones += [(zone, part) for part in board.footprints() for zone in part.find_all("zone")]
    for node, owner in zones:
        facts = ZONE.read(node)
        forbids = frozenset(k for k, on in (facts["keepouts"] or {}).items() if on)
        if not forbids & set(kinds):
            continue
        rings = [facts["outline"], *facts["cutouts"]]
        paths = combine(rings, [], pyclipper.CT_UNION)
        uuid = None if owner is None else item_id(owner) or ""
        found.append(Area(facts["name"], facts["layers"], forbids, paths, uuid))
    return found
