# SPDX-License-Identifier: Apache-2.0
"""Vector drawings from DXF and SVG files as lines, arcs, circles and polygons (A-INV-PCB-02).

The files are untrusted: their size, the number of entities and the nesting of blocks are
bounded, and nothing they refer to is opened. Every coordinate comes out in millimetres with Y
downwards, as KiCad draws.
"""

from __future__ import annotations

import io
import math
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from ..errors import ErrorKind, OkmError
from .board.artwork import svg_outlines
from .board.geometry import Box, Point, arc_center

MAX_FILE_BYTES = 32 * 1024 * 1024
#: Entities read, blocks expanded, before a file is refused.
MAX_ENTITIES = 200_000
#: Items written, after curves are flattened.
MAX_ITEMS = 50_000
MAX_BLOCK_DEPTH = 16
#: How far a flattened curve may stray from the true one, mm.
FLATNESS = 0.01
#: Ends closer than this meet, mm.
JOIN = 0.001
#: KiCad's coordinates are 32-bit nanometres.
LIMIT_MM = 2000.0
SVG_PX = 25.4 / 96

DXF_UNITS = {"mm": 1.0, "cm": 10.0, "inch": 25.4, "mil": 0.0254}
#: $INSUNITS codes that OKM knows, in mm.
INSUNITS = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0, 9: 0.0254, 10: 914.4}
_SKIPPED = {
    "TEXT": "text is not imported",
    "MTEXT": "text is not imported",
    "ATTRIB": "text is not imported",
    "ATTDEF": "text is not imported",
    "HATCH": "fills are not imported",
    "SOLID": "fills are not imported",
    "DIMENSION": "dimensions are not imported",
    "LEADER": "dimensions are not imported",
    "MLEADER": "dimensions are not imported",
    "IMAGE": "images are not imported",
    "UNDERLAY": "external files are not opened",
    "PDFUNDERLAY": "external files are not opened",
    "DWFUNDERLAY": "external files are not opened",
    "DGNUNDERLAY": "external files are not opened",
    "OLE2FRAME": "embedded objects are not imported",
    "POINT": "points are not imported",
}

Kind = Literal["line", "arc", "circle", "poly"]


@dataclass
class Shape:
    """``line``: two points; ``arc``: start, middle, end; ``circle``: centre; ``poly``: ring."""

    kind: Kind
    points: list[Point]
    radius: float = 0.0
    filled: bool = False

    def mapped(self, change: Callable[[Point], Point], scale: float) -> Shape:
        return Shape(self.kind, [change(p) for p in self.points], self.radius * scale, self.filled)


@dataclass
class Drawing:
    """Paths of lines and arcs, loose circles, what was left out, and notes for the caller."""

    paths: list[tuple[list[Shape], bool]] = field(default_factory=list[tuple[list[Shape], bool]])
    circles: list[Shape] = field(default_factory=list[Shape])
    skipped: Counter[tuple[str, str]] = field(default_factory=Counter[tuple[str, str]])
    notes: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def skip(self, entity: str, reason: str) -> None:
        self.skipped[(entity, reason)] += 1

    def shapes(self) -> Iterator[Shape]:
        for segments, _ in self.paths:
            yield from segments
        yield from self.circles


def _bad(reason: str, message: str, field: str = "source") -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _too_many() -> OkmError:
    return _bad(
        "too_many_entities",
        f"The drawing has more than {MAX_ENTITIES} entities, blocks expanded. Simplify it first.",
    )


# Curves -----------------------------------------------------------------------------------------


def _segment(start: Point, end: Point) -> Shape | None:
    if math.dist(start, end) < JOIN:
        return None
    return Shape("line", [start, end])


def _arc(start: Point, mid: Point, end: Point) -> Shape | None:
    if math.dist(start, end) < JOIN:
        return None
    if arc_center(start, mid, end) is None:
        return _segment(start, end)
    return Shape("arc", [start, mid, end])


def _bulge_mid(start: Point, end: Point, bulge: float) -> Point:
    """The middle of the arc from ``start`` to ``end`` with this DXF bulge (CCW when positive)."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    sagitta = bulge * length / 2
    left = (-dy / length, dx / length)
    middle = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
    return middle[0] - sagitta * left[0], middle[1] - sagitta * left[1]


def _polyline(points: list[tuple[Point, float]], closed: bool) -> list[Shape]:
    """Segments of a polyline whose vertices carry the bulge of the segment that follows."""
    shapes: list[Shape] = []
    ends = len(points) if closed else len(points) - 1
    for i in range(max(ends, 0)):
        (start, bulge), (end, _) = points[i], points[(i + 1) % len(points)]
        if math.dist(start, end) < JOIN:
            continue
        made = _arc(start, _bulge_mid(start, end, bulge), end) if bulge else _segment(start, end)
        if made is not None:
            shapes.append(made)
    return shapes


def _flatten(shape: Shape) -> list[Point]:
    """The corners of a line or arc, the arc cut into chords within ``FLATNESS``."""
    if shape.kind == "line":
        return list(shape.points)
    start, mid, end = shape.points
    center = arc_center(start, mid, end)
    assert center is not None
    radius = math.dist(center, start)
    a0, am, a1 = (math.atan2(p[1] - center[1], p[0] - center[0]) for p in (start, mid, end))
    sweep = (a1 - a0) % math.tau
    if (am - a0) % math.tau > sweep:  # the middle is on the other way round
        sweep -= math.tau
    step = 2 * math.acos(max(-1.0, 1 - FLATNESS / radius)) if radius > FLATNESS else math.pi / 2
    count = max(2, math.ceil(abs(sweep) / max(step, 1e-3)))
    points = [
        (
            center[0] + radius * math.cos(a0 + sweep * i / count),
            center[1] + radius * math.sin(a0 + sweep * i / count),
        )
        for i in range(count)
    ]
    return [*points, end]


def _reversed(shape: Shape) -> Shape:
    return Shape(shape.kind, list(reversed(shape.points)), shape.radius, shape.filled)


# SVG --------------------------------------------------------------------------------------------


def read_svg(data: bytes) -> Drawing:
    """Every outline of the SVG, fill or stroke, in millimetres at 96 user units an inch."""
    found = svg_outlines(data)
    drawing = Drawing()
    count = 0
    for raw, was_closed in found.paths:
        count += len(raw)
        if count > MAX_ENTITIES:
            raise _too_many()
        points = [(x * SVG_PX, y * SVG_PX) for x, y in raw]
        closed = was_closed and len(points) > 2
        if closed and math.dist(points[0], points[-1]) < JOIN:
            points.pop()
        pairs = zip(points, points[1:] + points[:1] if closed else points[1:], strict=False)
        segments = [s for a, b in pairs if (s := _segment(a, b)) is not None]
        if segments:
            drawing.paths.append((segments, closed))
    for _ in range(found.skipped):
        drawing.skip("svg element", "hidden or not a shape")
    if found.has_stylesheet:
        drawing.notes.append(
            (
                "svg_stylesheet_ignored",
                (
                    "The SVG has a <style> sheet, which is not applied, so hidden shapes may be "
                    "imported."
                ),
            )
        )
    return drawing


# DXF --------------------------------------------------------------------------------------------


@dataclass
class _Dxf:
    unit: float
    layers: frozenset[str] | None
    drawing: Drawing = field(default_factory=Drawing)
    seen: int = 0
    used_layers: set[str] = field(default_factory=set[str])
    all_layers: set[str] = field(default_factory=set[str])

    def xy(self, point: Any) -> Point:
        return float(point[0]) * self.unit, -float(point[1]) * self.unit

    def add(self, segments: list[Shape], closed: bool) -> None:
        if segments:
            self.drawing.paths.append((segments, closed))


def read_dxf(data: bytes, units: str, layers: Iterable[str] | None) -> Drawing:
    """The drawing's model space in mm, Y flipped, blocks expanded."""
    try:
        from ezdxf import recover
    except ImportError as exc:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "Reading DXF files needs the optional ezdxf package.",
            capability="dxf_import",
            hint="Install open-kicad-mcp with the dxf extra: pip install 'open-kicad-mcp[dxf]'.",
        ) from exc
    try:
        document, _ = recover.read(io.BytesIO(data))
    except Exception as exc:  # an untrusted file can trip any part of the parser
        raise _bad("dxf_parse_error", f"The file is not a readable DXF drawing: {exc}") from exc
    notes: list[tuple[str, str]] = []
    if units == "auto":
        code = int(document.header.get("$INSUNITS", 0) or 0)
        unit = INSUNITS.get(code)
        if unit is None:
            unit = 1.0
            notes.append(
                (
                    "dxf_units_assumed",
                    "The DXF does not say its units"
                    + (f" (code {code})" if code else "")
                    + ", so millimetres were assumed. Give dxf_units if that is wrong.",
                )
            )
    else:
        unit = DXF_UNITS[units]
    state = _Dxf(unit, None if layers is None else frozenset(layers))
    state.drawing.notes += notes
    for entity in document.modelspace():
        _entity(state, document, entity, None, 0)
    if state.layers is not None and (unknown := sorted(state.layers - state.all_layers)):
        raise _bad(
            "unknown_dxf_layer",
            f"The DXF has no layer {unknown[0]!r}. Its layers are "
            + ", ".join(sorted(state.all_layers))
            + ".",
            field="dxf_layers",
        )
    return state.drawing


def _entity(state: _Dxf, document: Any, entity: Any, parent: str | None, depth: int) -> None:
    state.seen += 1
    if state.seen > MAX_ENTITIES:
        raise _too_many()
    kind: str = entity.dxftype()
    layer: str = entity.dxf.get("layer", "0")
    if layer == "0" and parent is not None:
        layer = parent  # an entity of a block on layer 0 takes the layer of its insert
    state.all_layers.add(layer)
    if kind == "INSERT":
        _insert(state, document, entity, layer, depth)
        return
    if state.layers is not None and layer not in state.layers:
        return
    drawing = state.drawing
    try:
        if kind == "LINE":
            state.add(
                [s for s in [_segment(state.xy(entity.dxf.start), state.xy(entity.dxf.end))] if s],
                False,
            )
        elif kind == "ARC":
            a0, a1 = entity.dxf.start_angle, entity.dxf.end_angle
            sweep = (a1 - a0) % 360 or 360
            start, mid, end = (state.xy(p) for p in entity.vertices([a0, a0 + sweep / 2, a1]))
            if sweep >= 360:
                _circle(state, entity)
            elif (made := _arc(start, mid, end)) is not None:
                state.add([made], False)
        elif kind == "CIRCLE":
            _circle(state, entity)
        elif kind == "LWPOLYLINE":
            ocs, elevation = entity.ocs(), entity.dxf.get("elevation", 0)
            points = [
                (state.xy(ocs.to_wcs((x, y, elevation))), b) for x, y, b in entity.get_points("xyb")
            ]
            # A mirrored coordinate system turns the arcs the other way.
            flip = -1 if entity.dxf.get("extrusion", (0, 0, 1))[2] < 0 else 1
            points = [(p, -b * flip) for p, b in points]  # Y is flipped too
            state.add(_polyline(points, entity.closed), entity.closed)
        elif kind == "POLYLINE":
            if entity.is_poly_face_mesh or entity.is_polygon_mesh:
                drawing.skip(kind, "meshes are not imported")
                return
            ocs = entity.ocs() if entity.is_2d_polyline else None
            points = []
            for vertex in entity.vertices:
                where = vertex.dxf.location
                if ocs is not None:
                    where = ocs.to_wcs(where)
                points.append((state.xy(where), -vertex.dxf.get("bulge", 0) if ocs else 0))
            if ocs is not None and entity.dxf.get("extrusion", (0, 0, 1))[2] < 0:
                points = [(p, -b) for p, b in points]
            state.add(_polyline(points, entity.is_closed), entity.is_closed)
        elif kind in ("ELLIPSE", "SPLINE"):
            corners = [state.xy(p) for p in entity.flattening(FLATNESS / state.unit)]
            closed = len(corners) > 2 and math.dist(corners[0], corners[-1]) < JOIN
            if closed:
                corners.pop()
            pairs = zip(corners, corners[1:] + corners[:1] if closed else corners[1:], strict=False)
            state.add([s for a, b in pairs if (s := _segment(a, b)) is not None], closed)
            drawing.skip(kind, "approximated by straight lines")
        else:
            drawing.skip(kind, _SKIPPED.get(kind, "not supported"))
    except (AttributeError, ValueError, ZeroDivisionError, TypeError) as exc:
        drawing.skip(kind, f"unreadable: {exc}")


def _circle(state: _Dxf, entity: Any) -> None:
    center = state.xy(entity.ocs().to_wcs(entity.dxf.center))
    radius = float(entity.dxf.radius) * state.unit
    if radius >= JOIN:
        state.drawing.circles.append(Shape("circle", [center], radius))


def _insert(state: _Dxf, document: Any, insert: Any, layer: str, depth: int) -> None:
    name = insert.dxf.name
    block = document.blocks.get(name)
    if block is None:
        state.drawing.skip("INSERT", f"block {name} is missing")
        return
    if block.block.is_xref or block.block.is_xref_overlay:
        state.drawing.skip("INSERT", "external references are not opened")
        return
    if depth >= MAX_BLOCK_DEPTH:
        raise _bad(
            "dxf_parse_error",
            f"Blocks are nested more than {MAX_BLOCK_DEPTH} deep, or include themselves.",
        )
    copies = insert.multi_insert() if insert.mcount > 1 else [insert]
    for copy in copies:
        try:
            parts = list(copy.virtual_entities())
        # ezdxf refuses some transforms, for example of text, with errors of many types.
        except Exception as exc:  # noqa: BLE001
            state.drawing.skip("INSERT", f"cannot be expanded: {exc}")
            continue
        for part in parts:
            _entity(state, document, part, layer, depth + 1)


# Placing ----------------------------------------------------------------------------------------


def _box(shapes: Iterable[Shape]) -> Box | None:
    points: list[Point] = []
    for shape in shapes:
        if shape.kind == "circle":
            (x, y), r = shape.points[0], shape.radius
            points += [(x - r, y - r), (x + r, y + r)]
        elif shape.kind == "arc":
            points += _flatten(shape)
        else:
            points += shape.points
    return Box.around(points)


@dataclass
class Placed:
    shapes: list[Shape]
    box: Box


def place(
    drawing: Drawing,
    *,
    scale: float,
    origin: Point,
    fit_at: bool,
    polygons: bool,
) -> Placed:
    """Scale, move and, for polygons, join the drawing into the shapes to write."""
    found = _box(drawing.shapes())
    if found is None:
        raise _bad("no_drawable_entities", "The file has nothing that can be drawn.")
    left, top = (found.x_min * scale, found.y_min * scale) if fit_at else (0.0, 0.0)

    def move(p: Point) -> Point:
        return p[0] * scale - left + origin[0], p[1] * scale - top + origin[1]

    paths = [([s.mapped(move, scale) for s in segs], closed) for segs, closed in drawing.paths]
    circles = [c.mapped(move, scale) for c in drawing.circles]
    shapes: list[Shape] = []
    if polygons:
        loose = [segs for segs, closed in paths if not closed]
        rings, still_open = _chain(loose)
        for segs in [*(s for s, closed in paths if closed), *rings]:
            corners = [p for s in segs for p in _flatten(s)[:-1]]
            if len(corners) >= 3:
                shapes.append(Shape("poly", corners, filled=True))
            else:
                shapes += segs
        for segs in still_open:
            shapes += segs
        shapes += [Shape("circle", c.points, c.radius, filled=True) for c in circles]
    else:
        shapes = [s for segs, _ in paths for s in segs] + circles
    if len(shapes) > MAX_ITEMS:
        raise _bad(
            "too_many_entities",
            f"The drawing would make {len(shapes)} items; at most {MAX_ITEMS} are written.",
        )
    box = _box(shapes)
    assert box is not None
    if max(abs(box.x_min), abs(box.x_max), abs(box.y_min), abs(box.y_max)) > LIMIT_MM:
        raise _bad(
            "out_of_range",
            f"Placed, the drawing reaches beyond {LIMIT_MM:g} mm from the origin. Check its "
            "units, scale and origin.",
            field="scale",
        )
    return Placed(shapes, box)


def _key(point: Point) -> tuple[int, int]:
    return round(point[0] / JOIN), round(point[1] / JOIN)


def _chain(paths: list[list[Shape]]) -> tuple[list[list[Shape]], list[list[Shape]]]:
    """Join open paths end to end. Returns the closed rings and what stays open."""
    pending = [list(p) for p in paths if p]
    ends: dict[tuple[int, int], list[int]] = {}
    for i, path in enumerate(pending):
        for point in (path[0].points[0], path[-1].points[-1]):
            ends.setdefault(_key(point), []).append(i)
    used = [False] * len(pending)
    rings: list[list[Shape]] = []
    still: list[list[Shape]] = []

    def take(point: Point) -> list[Shape] | None:
        for j in ends.get(_key(point), []):
            if not used[j]:
                used[j] = True
                path = pending[j]
                if _key(path[0].points[0]) == _key(point):
                    return path
                return [_reversed(s) for s in reversed(path)]
        return None

    for i, path in enumerate(pending):
        if used[i]:
            continue
        used[i] = True
        chain = list(path)
        while _key(chain[-1].points[-1]) != _key(chain[0].points[0]):
            more = take(chain[-1].points[-1])
            if more is None:
                break
            chain += more
        while _key(chain[-1].points[-1]) != _key(chain[0].points[0]):
            more = take(chain[0].points[0])  # starts where the chain starts: turn it round
            if more is None:
                break
            chain = [_reversed(s) for s in reversed(more)] + chain
        if _key(chain[-1].points[-1]) == _key(chain[0].points[0]) and len(chain) > 1:
            rings.append(chain)
        else:
            still.append(chain)
    return rings, still
