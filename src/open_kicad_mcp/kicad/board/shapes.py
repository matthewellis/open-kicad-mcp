# SPDX-License-Identifier: Apache-2.0
"""Shape transforms on board graphics and zones (A-INV-PCB-01).

Corner operations keep arcs as arcs. Booleans and offsets work on integer polygons in nanometres
with pyclipper, arcs drawn as chords no further than ``max_error`` from them. Every operation
changes the board through a :class:`BoardEdit` and returns plain rows for the plan.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import pyclipper as _pyclipper

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..footprint_items import points_node
from ..sexpr import Node, build
from .access import BoardEdit, refuse_locked
from .contact import arc_path, inside, path_of
from .geometry import Point, polygon_area, same_point, segments_touch
from .items import Facts, facts_of, is_locked, item_id, kind_of
from .layers import is_copper
from .outline import classify_outline
from .routing import ZONE_DEFAULTS
from .zones import loop_points, simplify

Operation = Literal[
    "fillet",
    "chamfer",
    "dogbone",
    "extend_to_meet",
    "merge",
    "subtract",
    "intersect",
    "simplify",
    "heal",
    "offset",
    "convert",
    "add_cutout",
    "duplicate_to_layer",
    "merge_zones",
    "add_similar_zone",
]
Target = Literal["polygon", "zone", "rule_area", "lines", "tracks", "arc"]
Ring = list[Point]
Region = tuple[Ring, list[Ring]]

_SCALE = 1e6
pyclipper = cast(Any, _pyclipper)
_GRAPHICS = {"gr_line", "gr_arc", "gr_rect", "gr_circle", "gr_poly"}
_CHAIN = {"gr_line", "gr_arc"}


@dataclass
class Request:
    operation: Operation
    radius: float | None = None
    distance: float | None = None
    tolerance: float = 0.005
    convert_to: Target | None = None
    net: str | None = None
    layer: str | None = None
    outline: Ring | None = None
    keep_originals: bool = False
    #: Chord error for arcs and circles drawn as polygons.
    max_error: float = 0.005
    #: The width of a track on ``net``, for ``convert_to: tracks``.
    track_width: Callable[[str], float] = lambda _net: 0.25


@dataclass
class Done:
    created: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    modified: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    deleted: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    gaps_closed: list[dict[str, float]] = field(default_factory=list[dict[str, float]])
    open_ends: list[dict[str, float]] = field(default_factory=list[dict[str, float]])
    clamped: list[dict[str, float]] = field(default_factory=list[dict[str, float]])
    #: Results with holes, written as separate polygons.
    holes_split: bool = False
    new_nodes: list[Node] = field(default_factory=list[Node])

    def plan(self) -> dict[str, Any]:
        return {
            "created": self.created,
            "modified": self.modified,
            "deleted": self.deleted,
            "gaps_closed": self.gaps_closed,
            "open_ends": self.open_ends,
        }


def _bad(message: str, reason: str, name: str = "items") -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


def _need(value: Any, name: str, operation: str) -> Any:
    if value is None:
        raise _bad(f"{operation} needs {name}.", "missing_argument", name)
    return value


# Describing items -----------------------------------------------------------------------------


def _ring_of(node: Node, flat: float) -> Ring:
    """The outline of one closed graphic."""
    facts = facts_of(node)
    if node.head == "gr_poly":
        return _open(path_of(node, flat))
    if node.head == "gr_circle":
        (x, y), r = facts["center"], facts["radius"]
        half = arc_path((x - r, y), (x, y - r), (x + r, y), flat)
        return [*half, *((2 * x - px, 2 * y - py) for px, py in half[1:-1])]
    (ax, ay), (bx, by) = facts["start"], facts["end"]
    radius = min(facts.get("corner_radius") or 0, abs(bx - ax) / 2, abs(by - ay) / 2)
    corners = [(ax, ay), (bx, ay), (bx, by), (ax, by)]
    if not radius:
        return corners
    ring: Ring = []
    for i, (cx, cy) in enumerate(corners):
        (px, py), (nx, ny) = corners[i - 1], corners[(i + 1) % 4]
        towards_p = (math.copysign(radius, px - cx) if px != cx else 0.0, 0.0)
        if py != cy:
            towards_p = (0.0, math.copysign(radius, py - cy))
        towards_n = (math.copysign(radius, nx - cx) if nx != cx else 0.0, 0.0)
        if ny != cy:
            towards_n = (0.0, math.copysign(radius, ny - cy))
        start = (cx + towards_p[0], cy + towards_p[1])
        end = (cx + towards_n[0], cy + towards_n[1])
        centre = (start[0] + towards_n[0], start[1] + towards_n[1])
        scale = radius / math.dist(centre, (cx, cy))
        mid = (centre[0] + (cx - centre[0]) * scale, centre[1] + (cy - centre[1]) * scale)
        ring += arc_path(start, mid, end, flat)[:-1]
    return ring


def _open(points: Ring) -> Ring:
    if len(points) > 1 and same_point(points[0], points[-1]):
        return points[:-1]
    return points


def regions_of(nodes: Sequence[Node], flat: float) -> list[Region]:
    """The closed areas of graphics and zones. Lines and arcs must form closed chains."""
    found: list[Region] = []
    chains: list[Node] = []
    for node in nodes:
        if node.head == "zone":
            facts = facts_of(node)
            found.append((facts["outline"], facts["cutouts"]))
        elif node.head in _CHAIN:
            chains.append(node)
        elif node.head in _GRAPHICS:
            found.append((_ring_of(node, flat), []))
        else:
            raise _bad(f"A {node.head} has no area.", "operation_not_valid_for_kind")
    if chains:
        outline = classify_outline(chains)
        if outline.open_pieces:
            raise _bad(
                "The lines and arcs do not form closed chains.",
                "chain_not_closed",
            )
        found += [(loop_points(loop, flat), []) for loop in outline.loops]
    return found


def describe(node: Node, flat: float) -> dict[str, Any]:
    """A plan row: kind, layer, corners and area."""
    facts = facts_of(node)
    row: dict[str, Any] = {"uuid": item_id(node), "kind": facts["type"]}
    row["layer"] = facts["layers"][0] if node.head == "zone" else facts.get("layer")
    try:
        regions = regions_of([node], flat) if node.head not in _CHAIN else []
    except OkmError:
        regions = []
    if node.head in _CHAIN:
        row["vertex_count"] = 2 if node.head == "gr_line" else 3
        row["area"] = 0.0
    else:
        row["vertex_count"] = sum(len(o) + sum(map(len, h)) for o, h in regions)
        row["area"] = round(_area(regions), 6)
    return row


def _area(regions: Iterable[Region]) -> float:
    return sum(abs(polygon_area(o)) - sum(abs(polygon_area(h)) for h in hs) for o, hs in regions)


# Polygons ---------------------------------------------------------------------------------------


def _scaled(ring: Ring) -> list[tuple[int, int]]:
    return [(round(x * _SCALE), round(y * _SCALE)) for x, y in ring]


def _mm(ring: Iterable[Sequence[int]]) -> Ring:
    return [(x / _SCALE, y / _SCALE) for x, y in ring]


def _tree(tree: Any) -> list[Region]:
    found: list[Region] = []
    stack: list[Any] = list(tree.Childs)
    while stack:
        outer = stack.pop(0)
        holes = list(outer.Childs)
        found.append((_mm(outer.Contour), [_mm(h.Contour) for h in holes]))
        stack += [island for hole in holes for island in hole.Childs]
    return found


def _rings(regions: Iterable[Region]) -> list[list[tuple[int, int]]]:
    return [_scaled(r) for outer, holes in regions for r in (outer, *holes) if len(r) >= 3]


def boolean(op: str, subject: list[Region], clips: list[Region]) -> list[Region]:
    clipper = pyclipper.Pyclipper()
    kinds = {"merge": pyclipper.CT_UNION, "subtract": pyclipper.CT_DIFFERENCE}
    try:
        clipper.AddPaths(_rings(subject), pyclipper.PT_SUBJECT, True)
        if clips:
            clipper.AddPaths(_rings(clips), pyclipper.PT_CLIP, True)
    except pyclipper.ClipperException as exc:
        raise _bad("A shape has no area.", "empty_shape") from exc
    rule = pyclipper.PFT_NONZERO
    tree = clipper.Execute2(kinds.get(op, pyclipper.CT_INTERSECTION), rule, rule)
    return _tree(tree)


def _union(regions: list[Region]) -> list[Region]:
    return boolean("merge", regions, [])


def _offset(regions: list[Region], distance: float, max_error: float) -> list[Region]:
    offset = pyclipper.PyclipperOffset(2.0, max_error * _SCALE)
    offset.AddPaths(_rings(_union(regions)), pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
    return _tree(offset.Execute2(distance * _SCALE))


def _simple(ring: Ring) -> bool:
    count = len(ring)
    if count < 3 or abs(polygon_area(ring)) <= 1e-9:
        return False
    edges = list(zip(ring, [*ring[1:], ring[0]], strict=True))
    for i in range(count):
        for j in range(i + 1, count):
            if j == i + 1 or (i == 0 and j == count - 1):
                continue
            if segments_touch(*edges[i], *edges[j]):
                return False
    return True


def check_simple(regions: Iterable[Region]) -> None:
    bad = [ring[0] for outer, holes in regions for ring in (outer, *holes) if not _simple(ring)]
    if bad:
        message = "A result would cross itself or have no area."
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            message,
            reason="result_self_intersecting",
            operation="transform_board_shapes",
            reasons=[
                {"code": "result_self_intersecting", "message": message, "x": p[0], "y": p[1]}
                for p in bad
            ],
        )


# Writing ----------------------------------------------------------------------------------------


class _Writer:
    def __init__(self, edit: BoardEdit, request: Request, done: Done) -> None:
        self.edit, self.request, self.done = edit, request, done

    def row(self, node: Node, *, new: bool) -> dict[str, Any]:
        row = describe(node, self.request.max_error)
        if new:
            row.pop("uuid")
        return row

    def create(self, name: str, facts: Facts) -> Node:
        node = self.edit.create(name, facts)
        self.done.created.append(self.row(node, new=True))
        self.done.new_nodes.append(node)
        return node

    def add(self, node: Node) -> Node:
        added = self.edit.add(node)
        self.done.created.append(self.row(added, new=True))
        self.done.new_nodes.append(added)
        return added

    def update(self, node: Node, facts: Facts) -> None:
        self.edit.update(node, facts)
        self.done.modified.append(self.row(node, new=False))

    def reshape_zone(self, zone: Node, outline: Ring, cutouts: list[Ring]) -> None:
        def change() -> None:
            for old in [n for n in zone.nodes() if n.head in ("polygon", "filled_polygon")]:
                zone.remove(old)
            for ring in (outline, *cutouts):
                zone.append(build("polygon", points_node(_snapped(ring))))

        def same(a: Node, b: Node) -> bool:
            wanted, got = facts_of(a), facts_of(b)
            return (wanted["outline"], wanted["cutouts"]) == (got["outline"], got["cutouts"])

        self.edit.rebuild(zone, change, same)
        self.done.modified.append(self.row(zone, new=False))

    def delete(self, nodes: Sequence[Node]) -> None:
        if self.request.keep_originals:
            return
        self.done.deleted += [self.row(n, new=False) for n in nodes]
        self.edit.delete(nodes)

    def polygons(self, regions: list[Region], like: Node) -> None:
        """New polygons with the layer, width and fill of ``like``."""
        facts = facts_of(like)
        layer = facts["layers"][0] if like.head == "zone" else facts["layer"]
        fill = facts.get("fill", like.head == "zone")
        if any(holes for _, holes in regions):
            self.done.holes_split = True
        for outer, holes in regions:
            for ring in (outer, *holes):
                self.create(
                    "poly",
                    {
                        "points": _snapped(ring),
                        "layer": layer,
                        "width": facts.get("width", 0.1) if like.head != "zone" else 0.1,
                        "fill": bool(fill) and ring is outer,
                    },
                )


def _snapped(ring: Ring) -> Ring:
    return [(round(x, 6), round(y, 6)) for x, y in ring]


# Corners ----------------------------------------------------------------------------------------


def _unit(a: Point, b: Point) -> tuple[Point, float]:
    length = math.dist(a, b)
    return ((b[0] - a[0]) / length, (b[1] - a[1]) / length), length


def _shared(lines: list[Node]) -> list[tuple[Point, Node, Node]]:
    """Corners where exactly two of the lines meet."""
    ends: list[tuple[Point, list[Node]]] = []
    for line in lines:
        facts = facts_of(line)
        for end in (facts["start"], facts["end"]):
            hit = next((e for e in ends if same_point(e[0], end)), None)
            if hit is None:
                ends.append((end, [line]))
            else:
                hit[1].append(line)
    return [(p, ns[0], ns[1]) for p, ns in ends if len(ns) == 2]


def _other_end(line: Node, corner: Point, ends: dict[int, dict[str, Point]]) -> tuple[str, Point]:
    now = ends[id(line)]
    if same_point(now["start"], corner):
        return "start", now["end"]
    return "end", now["start"]


def corners(writer: _Writer, nodes: list[Node]) -> None:
    """Fillet, chamfer or dogbone the corners where two lines meet, and the corners of polygons."""
    request = writer.request
    op = request.operation
    size = _need(request.distance if op == "chamfer" else request.radius,
                 "distance" if op == "chamfer" else "radius", op)  # fmt: skip
    if size <= 0:
        raise _bad(f"{op} needs a size above 0.", "bad_size", "radius")
    lines = [n for n in nodes if n.head == "gr_line"]
    polys = [n for n in nodes if n.head == "gr_poly"]
    if len(lines) + len(polys) != len(nodes):
        raise _bad(f"{op} works on lines and polygons.", "operation_not_valid_for_kind")
    ends = {id(n): {"start": facts_of(n)["start"], "end": facts_of(n)["end"]} for n in lines}
    material = _material_side(writer, lines) if op == "dogbone" else None
    changed = False
    for corner, first, second in _shared(lines):
        if material is not None and not material.get(_key(corner), False):
            continue
        side_a, far_a = _other_end(first, corner, ends)
        side_b, far_b = _other_end(second, corner, ends)
        made = _corner(writer, corner, far_a, far_b, size)
        if made is None:
            continue
        new_a, new_b, piece = made
        ends[id(first)][side_a] = new_a
        ends[id(second)][side_b] = new_b
        writer.create(piece[0], {**piece[1], "layer": facts_of(first)["layer"],
                                 "width": facts_of(first)["width"]})  # fmt: skip
        changed = True
    for line in lines:
        wanted = ends[id(line)]
        if (wanted["start"], wanted["end"]) != (facts_of(line)["start"], facts_of(line)["end"]):
            if same_point(wanted["start"], wanted["end"]):
                writer.done.deleted.append(writer.row(line, new=False))
                writer.edit.delete([line])
            else:
                writer.update(line, {"start": wanted["start"], "end": wanted["end"]})
    for poly in polys:
        ring = _open(path_of(poly, request.max_error))
        orientation = 1 if polygon_area(ring) > 0 else -1
        out: Ring = []
        for i, corner in enumerate(ring):
            before, after = ring[i - 1], ring[(i + 1) % len(ring)]
            # A dogbone only goes into reflex corners of the polygon's own area.
            if op == "dogbone" and _cross(before, corner, after) * orientation >= 0:
                out.append(corner)
                continue
            made = _corner(writer, corner, before, after, size)
            if made is None:
                out.append(corner)
                continue
            new_a, new_b, (kind, facts) = made
            if kind == "line":
                out += [new_a, new_b]
            else:
                out += arc_path(new_a, facts["mid"], new_b, request.max_error)
        if len(out) != len(ring):
            check_simple([(out, [])])
            writer.update(poly, {"points": _snapped(out)})
            changed = True
    if not changed:
        raise _bad(f"There is no corner for {op} among the items.", "no_corner")


def _key(point: Point) -> tuple[float, float]:
    return round(point[0], 6), round(point[1], 6)


def _cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])


def _material_side(writer: _Writer, lines: list[Node]) -> dict[tuple[float, float], bool]:
    """For dogbones: whether each corner's wedge between its lines is outside the material.

    A closed chain is the edge of material inside it, unless another Edge.Cuts loop encloses it,
    when it is a cut-out with the material outside.
    """
    found: dict[tuple[float, float], bool] = {}
    outline = classify_outline(lines)
    others = [loop_points(loop) for loop in writer.edit.board.outline.loops]
    for loop in outline.loops:
        points = loop_points(loop, writer.request.max_error)
        orientation = 1 if polygon_area(points) > 0 else -1
        hole = any(
            inside(points[0], other) and abs(polygon_area(other)) > abs(polygon_area(points))
            for other in others
        )
        for i, corner in enumerate(points):
            before, after = points[i - 1], points[(i + 1) % len(points)]
            convex = _cross(before, corner, after) * orientation > 0
            # Material inside a convex corner: the wedge is material, so no dogbone.
            found[_key(corner)] = convex == hole
    return found


def _corner(
    writer: _Writer,
    corner: Point,
    far_a: Point,
    far_b: Point,
    size: float,
) -> tuple[Point, Point, tuple[str, Facts]] | None:
    op = writer.request.operation
    (u, length_a), (v, length_b) = _unit(corner, far_a), _unit(corner, far_b)
    cos = max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1]))
    theta = math.acos(cos)
    if theta < 1e-6 or math.pi - theta < 1e-6:
        return None
    shortest = min(length_a, length_b)
    bisector, _ = _unit((0, 0), (u[0] + v[0], u[1] + v[1]))
    if op == "dogbone":
        reach = 2 * size * math.cos(theta / 2)
        if reach > shortest:
            raise _bad("The dogbone radius does not fit the lines.", "radius_too_large", "radius")
        # The circle's centre is on the bisector, ``size`` into the open wedge, so the circle
        # runs through the corner and cuts the lines at ``reach``; the corner is the arc's middle.
        new_a = (corner[0] + u[0] * reach, corner[1] + u[1] * reach)
        new_b = (corner[0] + v[0] * reach, corner[1] + v[1] * reach)
        return new_a, new_b, ("arc", {"start": new_a, "mid": corner, "end": new_b})
    if op == "chamfer":
        cut = min(size, shortest)
        if cut < size:
            writer.done.clamped.append({"x": corner[0], "y": corner[1]})
        new_a = (corner[0] + u[0] * cut, corner[1] + u[1] * cut)
        new_b = (corner[0] + v[0] * cut, corner[1] + v[1] * cut)
        return new_a, new_b, ("line", {"start": new_a, "end": new_b})
    radius = size
    reach = radius / math.tan(theta / 2)
    if reach > shortest + 1e-9:
        reach = shortest
        radius = reach * math.tan(theta / 2)
        writer.done.clamped.append({"x": corner[0], "y": corner[1], "radius": round(radius, 6)})
    new_a = (corner[0] + u[0] * reach, corner[1] + u[1] * reach)
    new_b = (corner[0] + v[0] * reach, corner[1] + v[1] * reach)
    out = radius / math.sin(theta / 2) - radius
    mid = (corner[0] + bisector[0] * out, corner[1] + bisector[1] * out)
    return new_a, new_b, ("arc", {"start": new_a, "mid": mid, "end": new_b})


def extend_to_meet(writer: _Writer, nodes: list[Node]) -> None:
    if len(nodes) != 2 or any(n.head != "gr_line" for n in nodes):
        raise _bad("extend_to_meet takes two lines.", "operation_not_valid_for_kind")
    (a1, a2), (b1, b2) = ((facts_of(n)["start"], facts_of(n)["end"]) for n in nodes)
    rx, ry = a2[0] - a1[0], a2[1] - a1[1]
    sx, sy = b2[0] - b1[0], b2[1] - b1[1]
    denominator = rx * sy - ry * sx
    if abs(denominator) < 1e-12:
        raise _bad("The lines are parallel.", "parallel_lines")
    t = ((b1[0] - a1[0]) * sy - (b1[1] - a1[1]) * sx) / denominator
    meet = (round(a1[0] + t * rx, 6), round(a1[1] + t * ry, 6))
    for node, (p, q) in zip(nodes, ((a1, a2), (b1, b2)), strict=True):
        name = "start" if math.dist(p, meet) <= math.dist(q, meet) else "end"
        writer.update(node, {name: meet})


# Area operations --------------------------------------------------------------------------------


def booleans(writer: _Writer, nodes: list[Node]) -> None:
    op = writer.request.operation
    if len(nodes) < 2:
        raise _bad(f"{op} needs at least two items.", "too_few_items")
    flat = writer.request.max_error
    first = regions_of(nodes[:1], flat)
    rest = regions_of(nodes[1:], flat)
    if op == "intersect":
        result = first
        for node in nodes[1:]:
            result = boolean("intersect", result, regions_of([node], flat))
    elif op == "subtract":
        result = boolean("subtract", first, rest)
    else:
        result = boolean("merge", first + rest, [])
    if not result:
        raise _bad(f"The {op} leaves nothing.", "empty_result")
    check_simple(result)
    writer.polygons(result, nodes[0])
    writer.delete(nodes)


def offset(writer: _Writer, nodes: list[Node]) -> None:
    distance = _need(writer.request.distance, "distance", "offset")
    result = _offset(
        regions_of(nodes, writer.request.max_error), distance, writer.request.max_error
    )
    if not result:
        raise _bad("The offset leaves nothing.", "empty_result", "distance")
    check_simple(result)
    writer.polygons(result, nodes[0])
    writer.delete(nodes)


def simplify_shapes(writer: _Writer, nodes: list[Node]) -> None:
    tolerance = writer.request.tolerance
    for node in nodes:
        if node.head == "gr_poly":
            ring = _open(path_of(node, writer.request.max_error))
            short = simplify(ring, tolerance)
            check_simple([(short, [])])
            if len(short) != len(ring):
                writer.update(node, {"points": _snapped(short)})
        elif node.head == "zone":
            facts = facts_of(node)
            outline = simplify(facts["outline"], tolerance)
            cutouts = [simplify(c, tolerance) for c in facts["cutouts"]]
            check_simple([(outline, cutouts)])
            if (outline, cutouts) != (facts["outline"], facts["cutouts"]):
                writer.reshape_zone(node, outline, cutouts)
        else:
            raise _bad("simplify works on polygons and zones.", "operation_not_valid_for_kind")


def heal(writer: _Writer, nodes: list[Node]) -> None:
    gap = _need(writer.request.distance, "distance", "heal")
    if gap <= 0 or any(n.head not in _CHAIN for n in nodes):
        raise _bad("heal joins the ends of lines and arcs within a distance above 0.",
                   "operation_not_valid_for_kind")  # fmt: skip
    ends: list[tuple[Node, str, Point]] = [
        (n, name, facts_of(n)[name]) for n in nodes for name in ("start", "end")
    ]
    lonely = [e for e in ends if sum(same_point(e[2], o[2]) for o in ends) == 1]
    pairs = sorted(
        (math.dist(a[2], b[2]), i, j)
        for i, a in enumerate(lonely)
        for j, b in enumerate(lonely)
        if i < j and a[0] is not b[0]
    )
    used: set[int] = set()
    moves: dict[int, dict[str, Point]] = {}
    for distance, i, j in pairs:
        if distance > gap or i in used or j in used:
            continue
        used |= {i, j}
        (na, sa, pa), (nb, sb, pb) = lonely[i], lonely[j]
        middle = (round((pa[0] + pb[0]) / 2, 6), round((pa[1] + pb[1]) / 2, 6))
        moves.setdefault(id(na), {})[sa] = middle
        moves.setdefault(id(nb), {})[sb] = middle
        writer.done.gaps_closed.append({"x": middle[0], "y": middle[1], "gap": round(distance, 6)})
    for node in nodes:
        if id(node) in moves:
            writer.update(node, moves[id(node)])
    writer.done.open_ends = [
        {"x": e[2][0], "y": e[2][1]} for k, e in enumerate(lonely) if k not in used
    ]
    if not writer.done.gaps_closed:
        raise _bad(f"No gap is {gap} mm or less.", "nothing_to_heal", "distance")


# Converting -------------------------------------------------------------------------------------


def convert(writer: _Writer, nodes: list[Node], resolve_net: Callable[[str], str]) -> None:
    request = writer.request
    target = _need(request.convert_to, "convert_to", "convert")
    flat = request.max_error
    layers = writer.edit.board.layers
    if target == "arc":
        _two_lines_to_arc(writer, nodes)
        return
    if target in ("lines", "tracks"):
        net = resolve_net(_need(request.net, "net", "convert")) if target == "tracks" else None
        for node in nodes:
            facts = facts_of(node)
            layer = request.layer or (facts["layers"][0] if node.head == "zone" else facts["layer"])
            if target == "tracks":
                layer = layers.resolve(layer, allowed=is_copper)
            for start, mid, end in _pieces(node, flat):
                width = request.track_width(net or "") if net else facts.get("width", 0.1)
                facts_new: Facts = {"start": start, "end": end, "width": width, "layer": layer}
                if target == "tracks":
                    facts_new["net"] = net
                    name = "arc_track" if mid else "track"
                else:
                    name = "arc" if mid else "line"
                if mid:
                    facts_new["mid"] = mid
                writer.create(name, facts_new)
        writer.delete(nodes)
        return
    regions = regions_of(nodes, flat)
    check_simple(regions)
    if target == "polygon":
        writer.polygons(regions, nodes[0])
        writer.delete(nodes)
        return
    first = facts_of(nodes[0])
    raw = request.layer or (first["layers"][0] if nodes[0].head == "zone" else first["layer"])
    if target == "zone":
        net = resolve_net(_need(request.net, "net", "convert"))
        layer = layers.resolve(raw, allowed=is_copper)
        base: Facts = {**ZONE_DEFAULTS, "net": net, "layers": [layer], "locked": False}
    else:
        layer = layers.resolve(raw)
        keepouts = {"copper_fill": True, "tracks": False, "vias": False, "pads": False}
        base = {**ZONE_DEFAULTS, "net": None, "layers": [layer], "clearance": 0.0,
                "keepouts": {**keepouts, "footprints": False}, "locked": False}  # fmt: skip
    for outer, holes in regions:
        writer.create("zone", {**base, "outline": _snapped(outer),
                               "cutouts": [_snapped(h) for h in holes]})  # fmt: skip
    writer.delete(nodes)


def _pieces(node: Node, flat: float) -> list[tuple[Point, Point | None, Point]]:
    """Straight pieces and arcs (start, mid or None, end) that draw an item's edge."""
    facts = facts_of(node)
    if node.head == "gr_line":
        return [(facts["start"], None, facts["end"])]
    if node.head == "gr_arc":
        return [(facts["start"], facts["mid"], facts["end"])]
    if node.head == "gr_circle":
        (x, y), r = facts["center"], facts["radius"]
        return [((x - r, y), (x, y - r), (x + r, y)), ((x + r, y), (x, y + r), (x - r, y))]
    found: list[tuple[Point, Point | None, Point]] = []
    for outer, holes in regions_of([node], flat):
        for ring in (outer, *holes):
            found += [(a, None, b) for a, b in zip(ring, [*ring[1:], ring[0]], strict=True)]
    return found


def _two_lines_to_arc(writer: _Writer, nodes: list[Node]) -> None:
    lines = [n for n in nodes if n.head == "gr_line"]
    shared = _shared(lines) if len(lines) == 2 == len(nodes) else []
    if not shared:
        raise _bad("convert_to arc takes two lines with a common end.", "no_common_end")
    corner, first, second = shared[0]
    ends = {id(n): {"start": facts_of(n)["start"], "end": facts_of(n)["end"]} for n in lines}
    _, a = _other_end(first, corner, ends)
    _, b = _other_end(second, corner, ends)
    if abs(_cross(a, corner, b)) < 1e-12:
        raise _bad("The lines are in line, so they make no arc.", "parallel_lines")
    facts = facts_of(first)
    writer.create("arc", {"start": a, "mid": corner, "end": b,
                          "layer": facts["layer"], "width": facts["width"]})  # fmt: skip
    writer.delete(lines)


# Zones ------------------------------------------------------------------------------------------


def _zones(nodes: list[Node], op: str, count: int | None = None) -> list[Node]:
    if any(n.head != "zone" for n in nodes) or (count is not None and len(nodes) != count):
        what = "one zone" if count == 1 else "zones"
        raise _bad(f"{op} works on {what}.", "operation_not_valid_for_kind")
    return nodes


def add_cutout(writer: _Writer, nodes: list[Node]) -> None:
    (zone,) = _zones(nodes, "add_cutout", 1)
    ring = _open(_need(writer.request.outline, "outline", "add_cutout"))
    check_simple([(ring, [])])
    facts = facts_of(zone)
    outline = facts["outline"]
    crossing = any(
        segments_touch(a, b, c, d)
        for a, b in zip(ring, [*ring[1:], ring[0]], strict=True)
        for c, d in zip(outline, [*outline[1:], outline[0]], strict=True)
    )
    if crossing or not all(inside(p, outline) for p in ring):
        raise _bad("The cut-out must lie inside the zone's outline.", "cutout_outside", "outline")
    writer.reshape_zone(zone, outline, [*facts["cutouts"], _snapped(ring)])


def merge_zones(writer: _Writer, nodes: list[Node]) -> None:
    zones = _zones(nodes, "merge_zones")
    if len(zones) < 2:
        raise _bad("merge_zones needs at least two zones.", "too_few_items")
    facts = [facts_of(z) for z in zones]
    if len({(f["net"], tuple(f["layers"])) for f in facts}) != 1:
        raise _bad("The zones must have the same net and layers.", "zones_differ")
    union = _union([(f["outline"], f["cutouts"]) for f in facts])
    if len(union) != 1:
        raise _bad("The zones do not overlap.", "zones_do_not_overlap")
    ((outer, holes),) = union
    check_simple(union)
    writer.reshape_zone(zones[0], _snapped(outer), [_snapped(h) for h in holes])
    writer.done.deleted += [writer.row(z, new=False) for z in zones[1:]]
    writer.edit.delete(zones[1:])


def duplicate_to_layer(writer: _Writer, nodes: list[Node]) -> None:
    raw = _need(writer.request.layer, "layer", "duplicate_to_layer")
    for node in nodes:
        copy = node.copy()
        for part in [n for n in copy.nodes() if n.head in ("filled_polygon", "fill_segments")]:
            copy.remove(part)
        copy.set_child("uuid", new_uuid())
        kind = kind_of(copy)
        if node.head == "zone":
            layer = writer.edit.board.layers.resolve(raw, allowed=is_copper)
            old = copy.find("layers") or copy.find("layer")
            assert old is not None
            copy.replace(old, build("layer", layer))
            fill = copy.find("fill")
            if fill is not None:
                for word in [a for a in fill.atoms() if a.raw == "yes"]:
                    fill.remove(word)
        elif node.head in _GRAPHICS:
            kind.write(copy, {"layer": writer.edit.board.layers.resolve(raw)})
        else:
            raise _bad("duplicate_to_layer copies graphics and zones.",
                       "operation_not_valid_for_kind")  # fmt: skip
        writer.add(copy)


def add_similar_zone(writer: _Writer, nodes: list[Node], resolve_net: Callable[[str], str]) -> None:
    (zone,) = _zones(nodes, "add_similar_zone", 1)
    ring = _open(_need(writer.request.outline, "outline", "add_similar_zone"))
    check_simple([(ring, [])])
    facts = facts_of(zone)
    keep = {name: facts[name] for name in ZONE_DEFAULTS if name in facts}
    net = resolve_net(writer.request.net) if writer.request.net else facts["net"]
    writer.create("zone", {**ZONE_DEFAULTS, **keep, "name": "", "net": net,
                           "layers": facts["layers"], "locked": False,
                           "outline": _snapped(ring), "cutouts": []})  # fmt: skip


# Entry ------------------------------------------------------------------------------------------


def transform(
    edit: BoardEdit, uuids: Sequence[str], request: Request, resolve_net: Callable[[str], str]
) -> Done:
    nodes: list[Node] = []
    for uuid in dict.fromkeys(uuids):
        node = edit.board.item(uuid)
        if node is None or (node.head not in _GRAPHICS and node.head != "zone"):
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no graphic or zone {uuid}.",
                what="item",
                name=uuid,
            )
        nodes.append(node)
    refuse_locked([n for n in nodes if is_locked(n)], "transformed")
    done = Done()
    writer = _Writer(edit, request, done)
    op = request.operation
    if op in ("fillet", "chamfer", "dogbone"):
        corners(writer, nodes)
    elif op == "extend_to_meet":
        extend_to_meet(writer, nodes)
    elif op in ("merge", "subtract", "intersect"):
        booleans(writer, nodes)
    elif op == "simplify":
        simplify_shapes(writer, nodes)
    elif op == "heal":
        heal(writer, nodes)
    elif op == "offset":
        offset(writer, nodes)
    elif op == "convert":
        convert(writer, nodes, resolve_net)
    elif op == "add_cutout":
        add_cutout(writer, nodes)
    elif op == "duplicate_to_layer":
        duplicate_to_layer(writer, nodes)
    elif op == "merge_zones":
        merge_zones(writer, nodes)
    else:
        add_similar_zone(writer, nodes, resolve_net)
    return done
