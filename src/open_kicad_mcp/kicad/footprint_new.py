# SPDX-License-Identifier: Apache-2.0
"""New footprints with generated outlines, texts and pin 1 marks (A-LIB-09)."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from ..errors import OkmError
from . import formats
from .board.geometry import Box, Point, rotate
from .documents import blank_footprint
from .footprint_items import (
    ATTRIBUTES,
    XY,
    Attribute,
    Item,
    Length,
    ModelSpec,
    PadSpec,
    Rect,
    Width,
    check_attributes,
    invalid,
    model_node,
    pad_node,
    points_node,
    property_node,
    stroke_node,
    uuid_node,
)
from .sexpr import Document, Node, build, sym


def check_name(name: str, field: str = "name") -> None:
    """Refuse a name that cannot be used for a library item and its file."""
    if (
        not name.strip(". ")
        or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', name)
        or len(name.encode("utf-8", "replace")) > 200
    ):
        raise invalid(field, f"{name!r} cannot be used as a name.", "bad_name")


def format_major(library: Path) -> int:
    """The format for a new footprint: 9 in a library that only holds older files, else 10."""
    major = formats.BASELINE_MAJOR
    for file in library.glob("*.kicad_mod"):
        try:
            with file.open("rb") as stream:
                info = formats.inspect(stream.read(8192), path=file)
        except (OkmError, OSError):
            continue
        if info.supports("footprint_units"):
            return formats.BASELINE_MAJOR
        major = formats.OLDEST_WRITABLE_MAJOR
    return major


class FootprintSpec(Item):
    """What a new footprint holds."""

    name: Annotated[str, Field(description="Footprint name; also its file name and Value.")]
    pads: list[PadSpec]
    description: str = ""
    tags: list[str] = []
    attributes: Annotated[
        list[Attribute] | None,
        Field(description="Default: smd when any pad is SMD, else through_hole."),
    ] = None
    body_width: Annotated[
        Length | None, Field(description="Component body; give both width and height.")
    ] = None
    body_height: Length | None = None
    courtyard_clearance: Annotated[
        Width | None, Field(description="Overrides every clearance rule.")
    ] = None
    package_type: Annotated[
        Literal["smd", "through_hole", "small", "bga"] | None,
        Field(description="Courtyard clearance: 0.25, 0.5, 0.15 or 1.0 mm."),
    ] = None
    courtyard: Literal["auto", "none"] | Rect = "auto"
    silkscreen: Literal["auto", "none"] | Rect = "auto"
    fab: Literal["auto", "none"] | Rect = "auto"
    pin1_marker: Annotated[
        bool, Field(description="Silkscreen dot and fab chamfer at pin 1, on auto outlines.")
    ] = True
    reference_position: XY | None = None
    value_position: XY | None = None
    models: list[ModelSpec] = []


ClearanceRule = Literal["explicit", "package_type", "thru_hole", "small_body", "default"]
PACKAGE_CLEARANCE = {"bga": 1.0, "through_hole": 0.5, "smd": 0.25, "small": 0.15}


@dataclass
class Generated:
    document: Document
    attributes: list[str]
    clearance: float | None = None
    rule: ClearanceRule | None = None
    courtyard: Box | None = None
    silkscreen: Box | None = None
    fab: Box | None = None
    pin1_marked: bool = False
    pin1_pad: str | None = None


def check_spec(spec: FootprintSpec) -> None:
    check_name(spec.name)
    for i, pad in enumerate(spec.pads):
        where = f"pads[{i}]"
        if pad.type == "smd" and pad.drill is not None:
            raise invalid(f"{where}.drill", "An SMD pad has no hole.", "unexpected_drill")
        if pad.type != "smd" and pad.drill is None:
            raise invalid(f"{where}.drill", f"A {pad.type} pad needs a drill.", "missing_drill")
        if pad.roundrect_rratio is not None and pad.outline_shape != "roundrect":
            message = "Only roundrect pads have a corner ratio."
            raise invalid(f"{where}.roundrect_rratio", message, "not_roundrect")
    if (spec.body_width is None) != (spec.body_height is None):
        missing = "body_width" if spec.body_width is None else "body_height"
        raise invalid(missing, "Give both body_width and body_height.", "missing")
    check_attributes(spec.attributes or ())


def pad_corners(pad: PadSpec) -> list[Point]:
    """The corners of the rectangle around a pad, turned with it."""
    width, height, angle = pad.width, pad.height, pad.rotation
    if pad.outline_shape == "circle":
        width = height = max(width, height)
        angle = 0
    box = Box(-width / 2, -height / 2, width / 2, height / 2)
    return [(pad.x + dx, pad.y + dy) for dx, dy in (rotate(c, angle) for c in box.corners())]


def _clearance(spec: FootprintSpec) -> tuple[float, ClearanceRule]:
    if spec.courtyard_clearance is not None:
        return spec.courtyard_clearance, "explicit"
    if spec.package_type is not None:
        return PACKAGE_CLEARANCE[spec.package_type], "package_type"
    if any(pad.type != "smd" for pad in spec.pads):
        return 0.5, "thru_hole"
    if spec.body_width and spec.body_height and max(spec.body_width, spec.body_height) < 1.6:
        return 0.15, "small_body"
    return 0.25, "default"


def _outward(box: Box, grid: float = 0.01) -> Box:
    def down(value: float) -> float:
        return round(math.floor(value / grid + 1e-6) * grid, 6)

    return Box(down(box.x_min), down(box.y_min), -down(-box.x_max), -down(-box.y_max))


def _given(rect: Rect) -> Box:
    xs, ys = sorted((rect.x1, rect.x2)), sorted((rect.y1, rect.y2))
    return Box(xs[0], ys[0], xs[1], ys[1])


def _rectangle(box: Box, layer: str, width: float) -> Node:
    return build(
        "fp_rect",
        build("start", box.x_min, box.y_min),
        build("end", box.x_max, box.y_max),
        stroke_node(width),
        build("fill", False),
        build("layer", layer),
        uuid_node(),
    )


def _polygon(points: Iterable[Point], layer: str, width: float, *, filled: bool) -> Node:
    return build(
        "fp_poly",
        points_node(points),
        stroke_node(width),
        build("fill", filled),
        build("layer", layer),
        uuid_node(),
    )


def _fab_outline(box: Box, pin1: Point | None) -> list[Point]:
    """The body outline, with the corner nearest pin 1 cut off."""
    corners = list(box.corners())  # clockwise from the top left
    if pin1 is None:
        return corners
    short = min(box.width, box.height)
    cut = min(max(0.25 * short, 0.3), 1.0, 0.4 * short)
    cx, cy = box.center
    right, below = pin1[0] > cx + 1e-9, pin1[1] > cy + 1e-9
    at = (2 if right else 3) if below else (1 if right else 0)
    x, y = corners[at]
    along_x = (x - cut if right else x + cut, y)
    along_y = (x, y - cut if below else y + cut)
    corners[at : at + 1] = [along_y, along_x] if at % 2 == 0 else [along_x, along_y]
    return corners


def _pin1_dot(envelope: Box, silk: Box, pin1: Point) -> Node:
    """A dot outside the outline, on the side that pin 1 is nearest to."""
    (cx, cy), (px, py) = envelope.center, pin1
    across, down = (px - cx) / envelope.width, (py - cy) / envelope.height
    if abs(across) >= abs(down) - 1e-9:
        x, y = (silk.x_max + 0.4 if across > 1e-9 else silk.x_min - 0.4), py
    else:
        x, y = px, (silk.y_max + 0.4 if down > 0 else silk.y_min - 0.4)
    return build(
        "fp_circle",
        build("center", x, y),
        build("end", x + 0.15, y),
        stroke_node(0),
        build("fill", True),
        build("layer", "F.SilkS"),
        uuid_node(),
    )


def generate(spec: FootprintSpec, major: int) -> Generated:
    """Build the footprint. The spec must have passed :func:`check_spec`."""
    attributes = [a for a in ATTRIBUTES if a in (spec.attributes or ())]
    if spec.attributes is None and spec.pads:
        attributes = ["smd" if any(p.type == "smd" for p in spec.pads) else "through_hole"]
    made = Generated(blank_footprint(spec.name, major=major), attributes)
    drawn = list[Node]()

    def explicit(rect: Rect, layer: str, width: float) -> Box:
        given = width if rect.stroke_width is None else rect.stroke_width
        drawn.append(_rectangle(_given(rect), layer, given))
        return _given(rect)

    envelope = Box.around(corner for pad in spec.pads for corner in pad_corners(pad))
    first = next((p for p in spec.pads if p.number == "1"), spec.pads[0] if spec.pads else None)
    made.pin1_pad = first.number if first else None
    pin1 = (first.x, first.y) if first and spec.pin1_marker else None
    body = envelope
    if envelope and spec.body_width and spec.body_height:
        (cx, cy), w, h = envelope.center, spec.body_width / 2, spec.body_height / 2
        body = Box(cx - w, cy - h, cx + w, cy + h)

    if isinstance(spec.silkscreen, Rect):
        made.silkscreen = explicit(spec.silkscreen, "F.SilkS", 0.12)
    elif spec.silkscreen == "auto" and envelope:
        made.silkscreen = envelope.grown(0.15)
        drawn.append(_rectangle(made.silkscreen, "F.SilkS", 0.12))
        if pin1:
            drawn.append(_pin1_dot(envelope, made.silkscreen, pin1))
            made.pin1_marked = True
    if isinstance(spec.courtyard, Rect):
        made.courtyard = explicit(spec.courtyard, "F.CrtYd", 0.05)
        made.rule = "explicit"
    elif spec.courtyard == "auto" and (extent := Box.union((envelope, body))):
        made.clearance, made.rule = _clearance(spec)
        made.courtyard = _outward(extent.grown(made.clearance))
        drawn.append(_rectangle(made.courtyard, "F.CrtYd", 0.05))
    if isinstance(spec.fab, Rect):
        made.fab = explicit(spec.fab, "F.Fab", 0.1)
    elif spec.fab == "auto" and body:
        made.fab = body
        drawn.append(_polygon(_fab_outline(body, pin1), "F.Fab", 0.1, filled=False))
        made.pin1_marked = made.pin1_marked or pin1 is not None

    frame = made.courtyard or Box.union((made.silkscreen, made.fab, envelope)) or Box(0, 0, 0, 0)
    middle = frame.center[0]
    above = spec.reference_position.point if spec.reference_position else (middle, frame.y_min - 1)
    below = spec.value_position.point if spec.value_position else (middle, frame.y_max + 1)

    contents = [
        build("descr", spec.description) if spec.description else None,
        build("tags", " ".join(spec.tags)) if spec.tags else None,
        property_node("Reference", "REF**", *above, "F.SilkS"),
        property_node("Value", spec.name, *below, "F.Fab"),
        property_node("Datasheet", "", 0, 0, "F.Fab", hidden=True),
        property_node("Description", "", 0, 0, "F.Fab", hidden=True),
        build("attr", *map(sym, attributes)) if attributes else None,
        *drawn,
        *map(pad_node, spec.pads),
        build("embedded_fonts", False),
        *map(model_node, spec.models),
    ]
    for node in filter(None, contents):
        made.document.root.append(node)
    return made


def image_footprint(
    name: str, polygons: Iterable[Sequence[Point]], layer: str, major: int
) -> Document:
    """A board-only footprint that is a drawing (A-LIB-14, step 8)."""
    document = blank_footprint(name, major=major)
    flags = ("board_only", "exclude_from_pos_files", "exclude_from_bom")
    contents = [
        property_node("Reference", "G***", 0, 0, layer, hidden=True),
        property_node("Value", name, 0, 0, layer, hidden=True),
        build("attr", *map(sym, flags)),
        *(_polygon(points, layer, 0, filled=True) for points in polygons),
        build("embedded_fonts", False),
    ]
    for node in contents:
        document.root.append(node)
    return document
