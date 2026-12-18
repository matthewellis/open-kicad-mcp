# SPDX-License-Identifier: Apache-2.0
"""Footprint contents as typed values, and how KiCad writes them.

The models double as tool input schemas. Lengths are mm, angles degrees, +Y down. Every token
here was checked by loading it with kicad-cli 9 and 10.
"""

from __future__ import annotations

import base64
import math
import textwrap
from collections.abc import Callable, Iterable, Sequence
from typing import Annotated, Literal, TypeAlias, get_args

from pydantic import BaseModel, ConfigDict, Field

from ..errors import ErrorKind, OkmError
from .board.geometry import Point
from .board.geometry import angle as normal_angle
from .board.layers import LAYER_IDS, is_back
from .documents import new_uuid
from .sexpr import Node, build, sym, to_atom

LIMIT = 2000.0  # KiCad stores nanometres in 32 bits, which ends at 2147 mm
Coord = Annotated[float, Field(ge=-LIMIT, le=LIMIT)]
Length = Annotated[float, Field(ge=1e-6, le=LIMIT)]
Width = Annotated[float, Field(ge=0, le=LIMIT)]
Angle = Annotated[float, Field(ge=-3600, le=3600)]
Ratio = Annotated[float, Field(ge=0, le=0.5)]

PadLayer = Literal["F.Cu", "B.Cu", "*.Cu", "F.Paste", "B.Paste", "F.Mask", "B.Mask", "*.Mask"]
#: The order KiCad writes pad layers in.
PAD_LAYERS = ("F.Cu", "*.Cu", "B.Cu", "F.Paste", "B.Paste", "F.Mask", "*.Mask", "B.Mask")


def invalid(field: str, message: str, reason: str = "invalid_value") -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def check_layer(name: str, field: str) -> None:
    if name not in LAYER_IDS:
        raise invalid(field, f"{name!r} is not a KiCad layer.", "invalid_layer")


def is_inner(layer: str) -> bool:
    return layer.startswith("In")


Attribute = Literal[
    "smd",
    "through_hole",
    "board_only",
    "exclude_from_pos_files",
    "exclude_from_bom",
    "allow_missing_courtyard",
    "dnp",
]
#: In the order KiCad writes them.
ATTRIBUTES: tuple[str, ...] = get_args(Attribute)
MOUNTING = frozenset({"smd", "through_hole"})


def check_attributes(attributes: Iterable[str]) -> None:
    if set(attributes) >= MOUNTING:
        raise invalid("attributes", "Give smd or through_hole, not both.", "conflicting_attributes")


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class XY(Item):
    x: Coord
    y: Coord

    @property
    def point(self) -> Point:
        return self.x, self.y


class WH(Item):
    w: Length
    h: Length


class Offset3(Item):
    x: float = 0
    y: float = 0
    z: float = 0


class Scale3(Item):
    x: float = 1
    y: float = 1
    z: float = 1


class Rect(Item):
    x1: Coord
    y1: Coord
    x2: Coord
    y2: Coord
    stroke_width: Width | None = None


class ModelSpec(Item):
    path: Annotated[
        str,
        Field(
            min_length=1,
            pattern=r"^[^\x00]+$",
            description="Written as given; may use ${VARIABLES}, such as ${KIPRJMOD}.",
        ),
    ]
    offset: Offset3 = Offset3()
    scale: Scale3 = Scale3()
    rotate: Offset3 = Offset3()
    hidden: bool = False
    opacity: Annotated[float, Field(ge=0, le=1)] = 1


def model_node(model: ModelSpec) -> Node:
    def xyz(head: str, v: Offset3 | Scale3) -> Node:
        return build(head, build("xyz", v.x, v.y, v.z))

    return build(
        "model",
        model.path,
        build("hide", True) if model.hidden else None,
        build("opacity", model.opacity) if model.opacity != 1 else None,
        xyz("offset", model.offset),
        xyz("scale", model.scale),
        xyz("rotate", model.rotate),
    )


# Pads

DrillSize = Annotated[Length | WH, Field(description="Hole diameter, or {w, h} for an oval slot.")]


class PadSpec(Item):
    number: str
    type: Literal["smd", "thru_hole", "np_thru_hole"]
    shape: Annotated[
        Literal["rect", "oval", "circle", "roundrect"] | None,
        Field(description="Default: rect for SMD pads, circle for holes."),
    ] = None
    x: Coord
    y: Coord
    width: Length
    height: Length
    rotation: Angle = 0
    drill: DrillSize | None = None
    roundrect_rratio: Annotated[Ratio | None, Field(description="Default: 0.25.")] = None
    layers: Annotated[list[PadLayer] | None, Field(min_length=1)] = None

    @property
    def outline_shape(self) -> str:
        return self.shape or ("rect" if self.type == "smd" else "circle")


def default_pad_layers(pad_type: str) -> list[str]:
    return {
        "smd": ["F.Cu", "F.Paste", "F.Mask"],
        "connect": ["F.Cu", "F.Mask"],
        "aperture": ["F.Paste"],
    }.get(pad_type, ["*.Cu", "*.Mask"])


def layers_node(layers: Iterable[str]) -> Node:
    return build("layers", *sorted(set(layers), key=PAD_LAYERS.index))


def drill_node(size: float | WH, offset: Node | None = None) -> Node:
    if isinstance(size, WH):
        return build("drill", sym("oval"), size.w, size.h, offset)
    return build("drill", size, offset)


def at_node(x: float, y: float, angle: float = 0) -> Node:
    return build("at", x, y, normal_angle(angle) or None)


def uuid_node() -> Node:
    return build("uuid", new_uuid())


def pad_node(pad: PadSpec) -> Node:
    shape = pad.outline_shape
    rratio = 0.25 if pad.roundrect_rratio is None else pad.roundrect_rratio
    return build(
        "pad",
        pad.number,
        sym(pad.type),
        sym(shape),
        at_node(pad.x, pad.y, pad.rotation),
        build("size", pad.width, pad.height),
        drill_node(pad.drill) if pad.drill is not None else None,
        layers_node(pad.layers or default_pad_layers(pad.type)),
        build("roundrect_rratio", rratio) if shape == "roundrect" else None,
        uuid_node(),
    )


# Graphics


class Stroked(Item):
    stroke_width: Width


class Filled(Stroked):
    fill: Literal["none", "solid"] = "none"


class Line(Stroked):
    type: Literal["line"]
    start: XY
    end: XY


class Arc(Stroked):
    """Through three points."""

    type: Literal["arc"]
    start: XY
    mid: XY
    end: XY


class Rectangle(Filled):
    type: Literal["rect"]
    start: XY
    end: XY


class Circle(Filled):
    type: Literal["circle"]
    center: XY
    radius: Length


class Polygon(Filled):
    type: Literal["poly"]
    points: Annotated[list[XY], Field(min_length=3)]


class TextItem(Item):
    type: Literal["text"]
    text: Annotated[str, Field(min_length=1)]
    x: Coord
    y: Coord
    angle: Angle = 0
    size: Length = 1
    thickness: Length = 0.15
    bold: bool = False
    italic: bool = False
    justify: Literal["left", "center", "right"] = "center"
    knockout: bool = False
    hidden: bool = False


class TextBox(Item):
    type: Literal["textbox"]
    start: XY
    end: XY
    text: str
    size: Length = 1
    border: bool = True
    margins: Width = 0.5


class TableItem(Item):
    type: Literal["table"]
    origin: XY
    column_widths: Annotated[list[Length], Field(min_length=1)]
    row_heights: Annotated[list[Length], Field(min_length=1)]
    cells: Annotated[list[list[str]], Field(description="Cell texts, one list per row.")]
    border: bool = True


class DimensionFormat(Item):
    units: Literal["mm", "in", "mils", "auto"] = "mm"
    precision: Annotated[int, Field(ge=0, le=5)] = 2
    show_units: bool = True
    prefix: str = ""
    suffix: str = ""
    override_text: Annotated[
        str | None, Field(description="Text to show instead of the measured value.")
    ] = None


class Dimension(Item):
    type: Literal["dimension"]
    kind: Literal["aligned", "orthogonal", "radial", "leader", "center"]
    points: Annotated[list[XY], Field(min_length=2, max_length=2)]
    height: Annotated[
        Coord, Field(description="Distance of the dimension line; aligned and orthogonal only.")
    ] = 2
    format: DimensionFormat = DimensionFormat()


class Barcode(Item):
    type: Literal["barcode"]
    kind: Literal["code39", "code128", "datamatrix", "qr", "micro_qr"]
    text: Annotated[str, Field(min_length=1)]
    x: Coord
    y: Coord
    size: Length
    knockout: bool = False


class KeepOut(Item):
    tracks: bool = False
    vias: bool = False
    pads: bool = False
    zones: bool = False
    footprints: bool = False


class RuleArea(Item):
    type: Literal["rule_area"]
    outline: Annotated[list[XY], Field(min_length=3)]
    keep_out: KeepOut
    layers: Annotated[list[str], Field(description="Default: the `layer` argument.")] = []


class ImageItem(Item):
    """A reference image, shown in the footprint editor only."""

    type: Literal["image"]
    path: Annotated[str, Field(description="PNG or JPEG file.")]
    x: Coord
    y: Coord
    scale: Annotated[float, Field(gt=0, le=1000)] = 1


AnyShape: TypeAlias = Line | Arc | Rectangle | Circle | Polygon
Shape: TypeAlias = Annotated[AnyShape, Field(discriminator="type")]
AnyGraphic: TypeAlias = (
    AnyShape | TextItem | TextBox | TableItem | Dimension | Barcode | RuleArea | ImageItem
)
GraphicItem: TypeAlias = Annotated[AnyGraphic, Field(discriminator="type")]


def points_node(points: Iterable[Point]) -> Node:
    return build("pts", *(build("xy", x, y) for x, y in points))


def stroke_node(width: float) -> Node:
    return build("stroke", build("width", width), build("type", sym("solid")))


def _geometry(shape: AnyShape, field: str) -> list[Node]:
    def at(head: str, p: XY) -> Node:
        return build(head, p.x, p.y)

    match shape:
        case Arc(start=s, mid=m, end=e):
            if abs((m.x - s.x) * (e.y - s.y) - (m.y - s.y) * (e.x - s.x)) < 1e-9:
                raise invalid(field, "The three points of the arc are in line.", "bad_arc")
            return [at("start", s), at("mid", m), at("end", e)]
        case Circle(center=c, radius=r):
            return [at("center", c), build("end", c.x + r, c.y)]
        case Polygon(points=pts):
            return [points_node(p.point for p in pts)]
        case _:
            return [at("start", shape.start), at("end", shape.end)]


def shape_node(shape: AnyShape, layer: str, field: str = "graphics") -> Node:
    """One drawing primitive of a footprint."""
    return build(
        f"fp_{shape.type}",
        *_geometry(shape, field),
        stroke_node(shape.stroke_width),
        build("fill", shape.fill == "solid") if isinstance(shape, Filled) else None,
        build("layer", layer),
        uuid_node(),
    )


def primitive_node(shape: AnyShape, field: str) -> Node:
    """One primitive of a custom pad shape."""
    return build(
        f"gr_{shape.type}",
        *_geometry(shape, field),
        build("width", shape.stroke_width),
        build("fill", shape.fill == "solid") if isinstance(shape, Filled) else None,
    )


def effects_node(
    size: float = 1,
    thickness: float = 0.15,
    *,
    bold: bool = False,
    italic: bool = False,
    justify: Sequence[str] = (),
) -> Node:
    return build(
        "effects",
        build(
            "font",
            build("size", size, size),
            build("thickness", thickness),
            build("bold", True) if bold else None,
            build("italic", True) if italic else None,
        ),
        build("justify", *map(sym, justify)) if justify else None,
    )


def _mirror(layer: str) -> list[str]:
    return ["mirror"] if is_back(layer) else []


def property_node(
    name: str, value: str, x: float, y: float, layer: str, *, hidden: bool = False
) -> Node:
    return build(
        "property",
        name,
        value,
        build("at", x, y, 0),
        build("layer", layer),
        build("hide", True) if hidden else None,
        uuid_node(),
        effects_node(justify=_mirror(layer)),
    )


def _text(item: TextItem, layer: str) -> Node:
    justify = [] if item.justify == "center" else [item.justify]
    return build(
        "fp_text",
        sym("user"),
        item.text,
        build("at", item.x, item.y, normal_angle(item.angle)),
        build("layer", layer, sym("knockout") if item.knockout else None),
        build("hide", True) if item.hidden else None,
        uuid_node(),
        effects_node(
            item.size,
            item.thickness,
            bold=item.bold,
            italic=item.italic,
            justify=justify + _mirror(layer),
        ),
    )


def _text_box(item: TextBox, layer: str) -> Node:
    return build(
        "fp_text_box",
        item.text,
        build("start", item.start.x, item.start.y),
        build("end", item.end.x, item.end.y),
        build("margins", *[item.margins] * 4),
        build("layer", layer),
        uuid_node(),
        effects_node(item.size, item.size * 0.15, justify=["left", "top", *_mirror(layer)]),
        build("border", item.border),
        stroke_node(0.1),
    )


def _table(item: TableItem, layer: str, field: str) -> Node:
    columns, rows = len(item.column_widths), len(item.row_heights)
    if len(item.cells) != rows or any(len(row) != columns for row in item.cells):
        raise invalid(f"{field}.cells", f"Expected {rows} rows of {columns} texts.", "bad_table")
    cells = list[Node]()
    y = item.origin.y
    for texts, height in zip(item.cells, item.row_heights, strict=True):
        x = item.origin.x
        for text, width in zip(texts, item.column_widths, strict=True):
            cells.append(
                build(
                    "table_cell",
                    text,
                    build("start", x, y),
                    build("end", x + width, y + height),
                    build("margins", 0.5, 0.5, 0.5, 0.5),
                    build("span", 1, 1),
                    build("layer", layer),
                    uuid_node(),
                    effects_node(justify=["left", "top", *_mirror(layer)]),
                )
            )
            x += width
        y += height
    lines = item.border
    return build(
        "table",
        build("column_count", columns),
        uuid_node(),
        build("layer", layer),
        build("border", build("external", lines), build("header", lines), stroke_node(0.1)),
        build("separators", build("rows", lines), build("cols", lines), stroke_node(0.1)),
        build("column_widths", *item.column_widths),
        build("row_heights", *item.row_heights),
        build("cells", *cells),
    )


# Unit code in the file, size in mm, text after the value.
_UNITS = {
    "in": (0, 25.4, " in"),
    "mils": (1, 0.0254, " mils"),
    "mm": (2, 1, " mm"),
    "auto": (3, 1, " mm"),
}


def _dimension(item: Dimension, layer: str, field: str) -> Node:
    (x1, y1), (x2, y2) = (p.point for p in item.points)
    dx, dy, look = x2 - x1, y2 - y1, item.format
    if not (dx or dy):
        raise invalid(f"{field}.points", "The two points are the same.", "zero_length")
    linear = item.kind in {"aligned", "orthogonal"}
    orthogonal, leader = item.kind == "orthogonal", item.kind == "leader"
    code, size, unit = _UNITS[look.units]
    value = max(abs(dx), abs(dy)) if orthogonal else math.hypot(dx, dy)
    text = look.override_text or ("Leader" if leader else None)
    # KiCad works the text and its place out again when it loads the file.
    shown = text or f"{value / size:.{look.precision}f}{unit if look.show_units else ''}"
    prefix = look.prefix or ("R " if item.kind == "radial" else "")
    uuid = uuid_node()  # KiCad gives the dimension the id of its text
    place = ((x1 + x2) / 2, (y1 + y2) / 2 + item.height) if linear else (x2, y2)
    labels = [
        build(
            "format",
            build("prefix", prefix),
            build("suffix", look.suffix),
            build("units", code),
            build("units_format", int(look.show_units)),
            build("precision", look.precision),
            build("override_value", text) if text else None,
        ),
        build(
            "gr_text",
            f"{prefix}{shown}{look.suffix}",
            build("at", *place, 0),
            build("layer", layer),
            uuid.copy(),
            effects_node(justify=_mirror(layer)),
        ),
    ]
    format_, label = labels if item.kind != "center" else (None, None)
    return build(
        "dimension",
        build("type", sym(item.kind)),
        build("layer", layer),
        uuid,
        points_node([(x1, y1), (x2, y2)]),
        build("height", item.height) if linear else None,
        build("orientation", int(abs(dy) > abs(dx))) if orthogonal else None,
        build("leader_length", 2) if item.kind == "radial" else None,
        format_,
        build(
            "style",
            build("thickness", 0.1),
            build("arrow_length", 1.27),
            build("text_position_mode", 0),
            build("extension_height", 0.58642) if linear else None,
            build("text_frame", 0) if leader else None,
            build("extension_offset", 0),
            None if leader else build("keep_text_aligned", True),
        ),
        label,
    )


def _barcode(item: Barcode, layer: str) -> Node:
    kind = item.kind.replace("_", "")
    return build(
        "barcode",
        build("at", item.x, item.y, 0),
        build("layer", layer),
        build("size", item.size, item.size),
        build("text", item.text),
        build("text_height", 1),
        build("type", sym(kind)),
        build("ecc_level", sym("L")) if kind in {"qr", "microqr"} else None,
        uuid_node(),
        build("hide", False),
        build("knockout", item.knockout),
    )


def _rule_area(item: RuleArea, layer: str) -> Node:
    def rule(head: str, forbidden: bool) -> Node:
        return build(head, sym("not_allowed" if forbidden else "allowed"))

    keep = item.keep_out
    return build(
        "zone",
        build("layers", *(item.layers or [layer])),
        uuid_node(),
        build("hatch", sym("edge"), 0.5),
        build("connect_pads", build("clearance", 0)),
        build("min_thickness", 0.25),
        build(
            "keepout",
            rule("tracks", keep.tracks),
            rule("vias", keep.vias),
            rule("pads", keep.pads),
            rule("copperpour", keep.zones),
            rule("footprints", keep.footprints),
        ),
        build("fill", build("thermal_gap", 0.5), build("thermal_bridge_width", 0.5)),
        build("polygon", points_node(p.point for p in item.outline)),
    )


def _image(item: ImageItem, layer: str, png: bytes) -> Node:
    return build(
        "image",
        build("at", item.x, item.y),
        build("layer", layer),
        build("scale", item.scale) if item.scale != 1 else None,
        build("data", *textwrap.wrap(base64.b64encode(png).decode(), 76)),
        uuid_node(),
    )


def graphic_node(item: AnyGraphic, layer: str, field: str, png: bytes = b"") -> Node:
    """One item of ``set_footprint_graphics``; ``png`` is the content of an image item."""
    match item:
        case TextItem():
            return _text(item, layer)
        case TextBox():
            return _text_box(item, layer)
        case TableItem():
            return _table(item, layer, field)
        case Dimension():
            return _dimension(item, layer, field)
        case Barcode():
            return _barcode(item, layer)
        case RuleArea():
            return _rule_area(item, layer)
        case ImageItem():
            return _image(item, layer, png)
        case _:
            return shape_node(item, layer, field)


# The less common properties of a pad

PadShapeName = Literal[
    "rect", "oval", "circle", "roundrect", "chamfered_rect", "trapezoid", "custom"
]
PadTypeName = Literal["smd", "thru_hole", "np_thru_hole", "connect", "aperture"]
ZoneConnection = Literal["inherited", "solid", "thermal", "none"]
ZONE_CODES = {"none": 0, "thermal": 1, "solid": 2}


class Chamfer(Item):
    ratio: Ratio
    corners: Annotated[
        list[Literal["top_left", "top_right", "bottom_left", "bottom_right"]],
        Field(min_length=1),
    ]


class CustomShape(Item):
    anchor: Annotated[
        Literal["rect", "circle"],
        Field(description="Anchor pad; the pad's width and height are its size."),
    ]
    primitives: Annotated[
        list[Shape], Field(min_length=1, description="Relative to the unrotated pad.")
    ]


class StackLayer(Item):
    shape: Literal["rect", "oval", "circle", "roundrect"]
    width: Length
    height: Length
    roundrect_rratio: Ratio | None = None
    offset: XY | None = None


class Padstack(Item):
    mode: Literal["normal", "front_inner_back", "custom"]
    layers: Annotated[
        dict[str, StackLayer],
        Field(
            description="front_inner_back: inner and B.Cu; custom: In1.Cu to In30.Cu and B.Cu. "
            "The pad's own shape is the front; layers left out copy it."
        ),
    ] = {}


class Hole(Item):
    shape: Literal["circle", "oval"] = "circle"
    width: Length
    height: Annotated[Length | None, Field(description="Default: the width.")] = None
    offset: Annotated[XY | None, Field(description="Of the pad shape from the hole.")] = None
    plated: bool | None = None


class PadOverrides(Item):
    """Null removes an override."""

    clearance: Width | None = None
    solder_mask_margin: Coord | None = None
    paste_margin: Coord | None = None
    paste_ratio: Annotated[float, Field(ge=-1, le=1)] | None = None
    thermal_gap: Width | None = None
    thermal_spoke_width: Width | None = None
    thermal_spoke_angle: Angle | None = None


OVERRIDE_TOKENS = {
    "clearance": "clearance",
    "solder_mask_margin": "solder_mask_margin",
    "paste_margin": "solder_paste_margin",
    "paste_ratio": "solder_paste_margin_ratio",
    "thermal_gap": "thermal_gap",
    "thermal_spoke_width": "thermal_bridge_width",
    "thermal_spoke_angle": "thermal_bridge_angle",
}


class Machining(Item):
    mode: Literal["counterbore", "countersink"]
    diameter: Length
    depth: Length | None = None
    angle: Annotated[float, Field(gt=0, lt=180)] | None = None


class PostMachining(Item):
    """Null removes the machining of that side."""

    front: Machining | None = None
    back: Machining | None = None


class Backdrill(Item):
    side: Literal["top", "bottom", "both"]
    diameter: Length
    must_cut_layer: Annotated[str, Field(pattern=r"^In([1-9]|[12][0-9]|30)\.Cu$")]


FabricationProperty = Literal[
    "none",
    "bga",
    "fiducial_local",
    "fiducial_global",
    "testpoint",
    "heatsink",
    "castellated",
    "mechanical",
    "pressfit",
]
PROPERTY_TOKENS = {"fiducial_local": "fiducial_loc", "fiducial_global": "fiducial_glob"}


def set_zone_connect(node: Node, value: ZoneConnection, insert: Callable[[Node], object]) -> None:
    """Set the zone connection of a pad or footprint; ``inherited`` removes it."""
    if value != "inherited" and node.find("zone_connect") is None:
        insert(build("zone_connect", ZONE_CODES[value]))
    elif value != "inherited":
        node.set_child("zone_connect", ZONE_CODES[value])
    elif (override := node.find("zone_connect")) is not None:
        node.remove(override)


def string_list(values: Iterable[str]) -> Node:
    """A list without a keyword, such as one group of jumper pads: ``("1" "2")``."""
    node = Node()
    for i, value in enumerate(values):
        node.insert(i, to_atom(value))
    return node
