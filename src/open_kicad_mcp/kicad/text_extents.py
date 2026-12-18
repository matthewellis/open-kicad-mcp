# SPDX-License-Identifier: Apache-2.0
"""How big a text is when KiCad draws it: asked of KiCad, or estimated (A-INV-PCB-11).

Positions are relative to the text's anchor, centred both ways as board texts are by default.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from kipy.proto.common.commands import base_commands_pb2
from kipy.proto.common.types import base_types_pb2, enums_pb2

#: Advances of KiCad's stroke font for the characters 32 to 126, in 21sts of the text size.
#: Measured with GetTextExtents on KiCad 10.0.6 (A-INV-PCB-11 calibrated).
_ASCII = (
    16,
    10,
    16,
    21,
    20,
    24,
    26,
    10,
    14,
    14,
    16,
    26,
    10,
    26,
    10,
    22,
    20,
    20,
    20,
    20,
    20,
    20,
    20,
    20,
    20,
    20,
    10,
    10,
    26,
    26,
    26,
    18,
    27,
    18,
    21,
    21,
    21,
    19,
    18,
    21,
    22,
    10,
    16,
    21,
    17,
    24,
    22,
    22,
    21,
    22,
    21,
    20,
    16,
    22,
    18,
    24,
    20,
    18,
    20,
    14,
    14,
    14,
    12,
    16,
    8,
    19,
    19,
    18,
    19,
    18,
    12,
    19,
    19,
    10,
    10,
    17,
    11,
    28,
    19,
    19,
    19,
    19,
    13,
    17,
    12,
    19,
    16,
    22,
    17,
    16,
    17,
    14,
    20,
    14,
    15,
)
_OTHER = {"°": 16, "±": 26, "µ": 22, "×": 26, "ä": 19, "é": 18, "ö": 19, "ü": 19, "Ω": 24}
#: For a character the tables do not hold.
_DEFAULT = 20
#: The box starts and ends this far inside the outer advances, in 21sts of the size.
_BEARING = 4.2
#: Thickness adds this many strokes to the width, and this many to the height.
_WIDTH_STROKES, _HEIGHT_STROKES = 3.0, 3.51
#: Height of one line, and each further line, as shares of the size.
_LINE_HEIGHT, _LINE_PITCH = 1.17, 1.609944
#: KiCad draws no stroke thicker than this share of the size.
_MAX_THICKNESS = 0.25
_NM = 1e6


@dataclass(frozen=True)
class TextStyle:
    size: float
    thickness: float
    bold: bool = False
    italic: bool = False
    font: str | None = None


@dataclass
class Extents:
    width: float
    height: float
    #: x and y of the top left corner, relative to the anchor.
    x: float
    y: float
    shapes: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])


def _advance(character: str) -> float:
    code = ord(character)
    units = _ASCII[code - 32] if 32 <= code < 127 else _OTHER.get(character, _DEFAULT)
    return units / 21


def approximate(text: str, style: TextStyle) -> Extents:
    """The stroke font's extents from measured advances, flagged approximate by callers.

    Italic and bold do not change the box; thickness does, up to a quarter of the size.
    """
    size = style.size
    thickness = min(style.thickness, _MAX_THICKNESS * size)
    lines = text.split("\n")
    longest = max(sum(_advance(c) for c in line) for line in lines)
    width = max(longest - _BEARING / 21, 0) * size + _WIDTH_STROKES * thickness
    height = _LINE_HEIGHT * size + _HEIGHT_STROKES * thickness
    height += (len(lines) - 1) * _LINE_PITCH * size
    return Extents(round(width, 6), round(height, 6), round(-width / 2, 6), round(-height / 2, 6))


# KiCad -------------------------------------------------------------------------------------------


def text_message(text: str, style: TextStyle) -> base_types_pb2.Text:
    message = base_types_pb2.Text()
    message.text = text
    attributes = message.attributes
    attributes.font_name = style.font or ""
    attributes.size.x_nm = attributes.size.y_nm = round(style.size * _NM)
    attributes.stroke_width.value_nm = round(style.thickness * _NM)
    attributes.bold, attributes.italic = style.bold, style.italic
    attributes.visible = True
    attributes.multiline = "\n" in text
    attributes.line_spacing = 1.0
    attributes.horizontal_alignment = enums_pb2.HorizontalAlignment.HA_CENTER
    attributes.vertical_alignment = enums_pb2.VerticalAlignment.VA_CENTER
    return message


def extents_request(text: str, style: TextStyle) -> base_commands_pb2.GetTextExtents:
    command = base_commands_pb2.GetTextExtents()
    command.text.CopyFrom(text_message(text, style))
    return command


def shapes_request(text: str, style: TextStyle) -> base_commands_pb2.GetTextAsShapes:
    command = base_commands_pb2.GetTextAsShapes()
    command.text.add().text.CopyFrom(text_message(text, style))
    return command


def from_box(box: base_types_pb2.Box2) -> Extents:
    x, y = box.position.x_nm / _NM, box.position.y_nm / _NM
    width, height = box.size.x_nm / _NM, box.size.y_nm / _NM
    return Extents(round(width, 6), round(height, 6), round(x, 6), round(y, 6))


def _xy(vector: base_types_pb2.Vector2) -> list[float]:
    return [round(vector.x_nm / _NM, 6), round(vector.y_nm / _NM, 6)]


def shapes_of(reply: base_commands_pb2.GetTextAsShapesResponse) -> list[dict[str, Any]]:
    """Every shape as ``{kind, points, width}``: filled outlines and stroked segments."""
    found: list[dict[str, Any]] = []
    joinable = False
    for entry in reply.text_with_shapes:
        for shape in entry.shapes.shapes:
            width = round(shape.attributes.stroke.width.value_nm / _NM, 6)
            which = shape.WhichOneof("geometry")
            if which == "segment":
                start, end = _xy(shape.segment.start), _xy(shape.segment.end)
                last = found[-1] if joinable else None
                # A glyph's strokes come as segments end to end; join them into one polyline.
                if last is not None and last["width"] == width and last["points"][-1] == start:
                    last["points"].append(end)
                else:
                    found.append({"kind": "stroke", "points": [start, end], "width": width})
                joinable = True
                continue
            joinable = False
            if which == "polygon":
                for polygon in shape.polygon.polygons:
                    points = _chain(polygon.outline.nodes)
                    found.append({"kind": "polygon", "points": points, "width": width})
            elif which == "bezier":
                bezier = shape.bezier
                points = [_xy(p) for p in (bezier.start, bezier.control1, bezier.control2)]
                points.append(_xy(bezier.end))
                found.append({"kind": "stroke", "points": points, "width": width})
    return found


def _chain(nodes: Sequence[Any]) -> list[list[float]]:
    points: list[list[float]] = []
    for node in nodes:
        if node.HasField("point"):
            points.append(_xy(node.point))
        else:
            points.extend(_xy(p) for p in (node.arc.start, node.arc.mid, node.arc.end))
    return points
