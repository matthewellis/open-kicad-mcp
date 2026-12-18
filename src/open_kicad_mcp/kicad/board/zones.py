# SPDX-License-Identifier: Apache-2.0
"""Zone outlines, stored fills and refilling (A-RTE-08, A-RTE-20)."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from google.protobuf.empty_pb2 import Empty
from kipy.proto.board import board_commands_pb2

from ...errors import ErrorKind, OkmError
from ..cli import CliProbe, CliRunner, run_drc
from ..documents import new_uuid
from ..ipc import outcome_uncertain
from ..sexpr import Node, build, sym
from .access import BoardEdit, LiveBoard
from .artwork import _clipper, _regions  # pyright: ignore[reportPrivateUsage]
from .contact import arc_path, inside, path_of, point_segment_distance
from .geometry import Point, bezier_points, polygon_area, same_point
from .items import facts_of, item_id, points_of
from .model import BoardDoc
from .outline import _JOIN_MM, polygon  # pyright: ignore[reportPrivateUsage]

#: How far a zone outline may be from the arcs of the board's outline.
OUTLINE_FLAT_MM = 0.005
#: An outer ring and its holes.
Region = tuple[list[Point], list[list[Point]]]


# Outlines ---------------------------------------------------------------------------------------


def simple_polygon(points: list[Point]) -> list[Point]:
    """The corners of a polygon that does not cross or touch itself, without a closing point."""
    if len(points) > 1 and same_point(points[0], points[-1]):
        points = points[:-1]
    try:
        corners: list[Point] = polygon(points)[0]["points"]
    except OkmError as exc:
        exc.fields["field"] = "outline"
        raise
    for a, b, c in zip([corners[-1], *corners], corners, [*corners[1:], corners[0]], strict=False):
        if min(point_segment_distance(c, a, b), point_segment_distance(a, b, c)) == 0:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "The polygon runs back over itself.",
                field="outline",
                reason="self_intersecting",
            )
    return corners


def ring_inside(inner: Sequence[Point], outer: Sequence[Point]) -> bool:
    """Whether the ring ``inner`` lies inside ``outer`` without touching it."""
    edges = list(zip(outer, [*outer[1:], outer[0]], strict=True))
    for p in inner:
        if not inside(p, outer) or min(point_segment_distance(p, a, b) for a, b in edges) == 0:
            return False
    return not any(
        _cross(a, b, c, d)
        for a, b in zip(inner, [*inner[1:], inner[0]], strict=True)
        for c, d in edges
    )


def _cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    def side(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def loop_points(loop: Sequence[Node], flat: float = OUTLINE_FLAT_MM) -> list[Point]:
    """The corners of one closed Edge.Cuts loop, with its curves drawn as chords."""
    if len(loop) == 1 and loop[0].head == "gr_poly":
        points = path_of(loop[0], flat)
    elif len(loop) == 1 and loop[0].head == "gr_rect":
        facts = facts_of(loop[0])
        (ax, ay), (bx, by) = facts["start"], facts["end"]
        points = [(ax, ay), (bx, ay), (bx, by), (ax, by)]
    elif len(loop) == 1 and loop[0].head == "gr_circle":
        facts = facts_of(loop[0])
        (x, y), r = facts["center"], facts["radius"]
        half = arc_path((x - r, y), (x, y - r), (x + r, y), flat)
        points = [*half, *((2 * x - px, 2 * y - py) for px, py in half[1:-1])]
    else:
        pieces = [_piece(node, flat) for node in loop]
        points = pieces.pop(0)
        while pieces:
            at = next(i for i, p in enumerate(pieces) if _joins(points[-1], p))
            piece = pieces.pop(at)
            points += piece[1:] if same_point(piece[0], points[-1], _JOIN_MM) else piece[-2::-1]
    if len(points) > 1 and same_point(points[0], points[-1], _JOIN_MM):
        points.pop()
    return points


def _joins(end: Point, piece: list[Point]) -> bool:
    return same_point(piece[0], end, _JOIN_MM) or same_point(piece[-1], end, _JOIN_MM)


def _piece(node: Node, flat: float) -> list[Point]:
    if node.head == "gr_curve":
        a, b, c, d = points_of(node)
        return bezier_points((a, b, c, d), 64)
    facts = facts_of(node)
    if node.head == "gr_arc":
        return arc_path(facts["start"], facts["mid"], facts["end"], flat)
    return [facts["start"], facts["end"]]


def board_loops(board: BoardDoc, flat: float = OUTLINE_FLAT_MM) -> Region:
    """The outer loop of the board and the cut-outs inside it, or ``no_board_outline``."""
    outline = board.outline
    loops = sorted(
        (loop_points(loop, flat) for loop in outline.loops),
        key=lambda points: abs(polygon_area(points)),
        reverse=True,
    )
    if outline.open_pieces or not loops:
        raise _no_outline("is not closed" if outline.nodes else "is missing")
    outer, *cutouts = loops
    if not all(inside(hole[0], outer) for hole in cutouts):
        raise _no_outline("has several outer loops")
    return outer, cutouts


def _no_outline(why: str) -> OkmError:
    message = f"The board outline on Edge.Cuts {why}."
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        message,
        reason="no_board_outline",
        hint="Draw one closed outline with set_board_outline.",
        operation="board_outline",
        reasons=[{"code": "no_board_outline", "message": message}],
    )


# Stored fills -----------------------------------------------------------------------------------


def filled_area(zone: Node) -> float | None:
    """The copper area in mm² on all layers together; None when the zone is not filled."""
    fills = list(zone.find_all("filled_polygon"))
    # Holes are joined to the edge by zero-width cuts, so the formula takes them off by itself.
    return sum(abs(polygon_area(points_of(f))) for f in fills) if fills else None


def filled_regions(zone: Node) -> dict[str, list[Region]]:
    """Layer -> the outlines of the stored fill with their holes."""
    found: dict[str, list[Region]] = {}
    for fill in zone.find_all("filled_polygon"):
        ring = [(round(x * 1e6), round(y * 1e6)) for x, y in points_of(fill)]
        regions = found.setdefault(fill.value_of("layer") or facts_of(zone)["layers"][0], [])
        for outer, holes in _regions(_pieces(ring), even_odd=False):
            regions.append((_mm(outer), [_mm(hole) for hole in holes]))
    return found


#: Fills with more corners than this are split before the union; see _pieces.
_SPLIT_CORNERS = 5000


def _pieces(ring: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """The fill as rings the union can take quickly.

    A stored fill is one ring with its holes joined to the edge by cuts. Clipper's union of such
    a ring slows down sharply with its size (over 40 s for 30000 corners), while splitting it into
    simple rings first takes a fraction of a second and gives the same regions. Small fills skip
    the split, so their rings keep their order and first corner.
    """
    if len(ring) <= _SPLIT_CORNERS:
        return [ring]
    try:
        return _clipper.SimplifyPolygon(ring, _clipper.PFT_NONZERO) or [ring]
    except _clipper.ClipperException:
        return [ring]


def _mm(ring: Sequence[tuple[int, int]]) -> list[Point]:
    return [(x / 1e6, y / 1e6) for x, y in ring]


def simplify(points: list[Point], tolerance: float) -> list[Point]:
    """Fewer points, none of which is further than ``tolerance`` from the result."""
    if tolerance <= 0 or len(points) < 4:
        return points
    far = max(range(len(points)), key=lambda i: abs(points[i][0] - points[0][0]))
    if far == 0:
        return points
    ring = [*points, points[0]]
    keep = {0, far, len(points)}
    todo = [(0, far), (far, len(points))]
    while todo:
        first, last = todo.pop()
        if last - first < 2:
            continue
        a, b = ring[first], ring[last]
        worst = max(range(first + 1, last), key=lambda i: point_segment_distance(ring[i], a, b))
        if point_segment_distance(ring[worst], a, b) > tolerance:
            keep.add(worst)
            todo += [(first, worst), (worst, last)]
    short = [ring[i] for i in sorted(keep)[:-1]]
    return short if len(short) > 2 else points


# Refilling --------------------------------------------------------------------------------------


async def refill_live(live: LiveBoard, timeout_s: float, operation: str) -> BoardDoc:
    """Ask KiCad to refill every zone, wait for it, and return the board."""

    def send(board: Any) -> None:
        command = board_commands_pb2.RefillZones()
        command.board.CopyFrom(live.document.specifier)
        board.client.send(command, Empty)

    await live.command(send, operation=operation, capability="ipc_refill_zones")
    # KiCad answers at once and is then busy until the fill is done.
    ping = await live.ipc.ping(timeout_s)
    if not ping.responsive:
        raise outcome_uncertain(operation, "refill_timeout")
    return await live.snapshot()


async def filled_copy(runner: CliRunner, path: Path, board: BoardDoc, timeout_s: float) -> BoardDoc:
    """The board as kicad-cli saves it after a refill. Only a private copy is written."""
    probe = CliProbe(runner.path)
    flags = ("--refill-zones", "--save-board")
    able = [await probe.has_flag("pcb drc", flag) for flag in flags]
    if not all(able) or await probe.major() != board.info.major:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "This kicad-cli cannot fill the zones of this board and keep its file format.",
            hint="Open the board in KiCad and refill the zones there.",
            capability="cli_zone_fill_save",
            detected=await probe.version(),
        )
    with tempfile.TemporaryDirectory(prefix="okm-fill-") as folder:
        copy = Path(folder) / path.name
        copy.write_bytes(board.document.to_bytes())
        for suffix in (".kicad_pro", ".kicad_dru"):
            if path.with_suffix(suffix).is_file():
                shutil.copyfile(path.with_suffix(suffix), copy.with_suffix(suffix))
        await run_drc(runner, copy, extra_args=flags, timeout_s=timeout_s)
        return BoardDoc.parse(copy.read_bytes(), _no_revision, path=path.name)


def _no_revision(_: bytes) -> str:
    return ""


def _teardrop(zone: Node) -> bool:
    attributes = zone.find("attr")
    return attributes is not None and attributes.find("teardrop") is not None


def take_fills(edit: BoardEdit, filled: BoardDoc) -> int:
    """Copy the zone fills of another version of the board. Nothing else of it is used."""
    made = list(filled.root.find_all("zone"))
    new = {key: z for z in made if (key := item_id(z)) is not None}
    zones = list(edit.board.root.find_all("zone"))
    for zone in zones:
        if _teardrop(zone):  # KiCad makes these while it fills
            _identified(zone)  # so that the read-back can tell it is gone
            edit.board.root.remove(zone)
            edit.deleted.append(zone)
            continue
        source = new.get(item_id(zone) or "")
        if source is None:
            raise outcome_uncertain("refill_zones", "zones_differ", board_state="unchanged")
        _take_fill(edit, zone, source)
    for zone in made:
        if _teardrop(zone):
            edit.add(_identified(zone.copy()))
    return sum(not _teardrop(zone) for zone in zones)


def _identified(zone: Node) -> Node:
    """A zone with a uuid. KiCad 10 saves the teardrops it makes without one."""
    if item_id(zone) is None:
        mark = build("uuid", new_uuid())
        layer = zone.find("layer") or zone.find("layers")
        if layer is None:
            zone.append(mark)
        else:
            zone.insert_after(layer, mark)
    return zone


def _take_fill(edit: BoardEdit, zone: Node, source: Node) -> None:
    before = [str(_key(n)) for n in zone.find_all("filled_polygon")]
    after = [str(_key(n)) for n in source.find_all("filled_polygon")]
    if before == after:
        return
    for old in list(zone.find_all("filled_polygon")):
        zone.remove(old)
    for fill in source.find_all("filled_polygon"):
        zone.append(fill.copy())
    flag = zone.find("fill")
    if flag is not None:
        for old in [a for a in flag.atoms() if a.raw == "yes"]:
            flag.remove(old)
        if after:
            flag.insert(1, sym("yes"))
    edit.updated.append((zone, {}))


def _key(fill: Node) -> tuple[Any, ...]:
    return fill.value_of("layer"), fill.find("island") is not None, tuple(points_of(fill))
