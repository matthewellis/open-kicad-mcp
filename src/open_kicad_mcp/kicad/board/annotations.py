# SPDX-License-Identifier: Apache-2.0
"""Dimensions, barcodes and points as board items.

KiCad 10's API makes dimensions and barcodes, but no points. KiCad 9's makes none of them.
"""

from __future__ import annotations

import dataclasses
import math
import re
from typing import Any

from kipy.proto.board import board_types_pb2 as pb
from kipy.proto.common.types import base_types_pb2, enums_pb2

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Node, build, sym
from .access import BoardEdit
from .geometry import Point, rotate, snap, snap_point, to_nm
from .items import (
    KINDS,
    Facts,
    ItemKind,
    Version,
    _lock_state,  # pyright: ignore[reportPrivateUsage]
    _set_layer,  # pyright: ignore[reportPrivateUsage]
    _set_locked,  # pyright: ignore[reportPrivateUsage]
    _set_xy,  # pyright: ignore[reportPrivateUsage]
    angle,
    is_locked,
    is_yes,
    point_of,
    register_kind,
)
from .layers import layer_to_ipc


def _number(node: Node | None, head: str, default: float = 0.0) -> float:
    return float((node.value_of(head) if node is not None else None) or default)


def _only_10(what: str) -> Any:
    def loss(_: Node, version: Version) -> str | None:
        old = version is None or version[0] < 10
        return f"the {what}, because only KiCad 10 can make or change one there" if old else None

    return loss


def require_live_10(edit: BoardEdit, capability: str, what: str) -> None:
    """Refuse a live edit that needs the API of KiCad 10."""
    if edit.live and (edit.version is None or edit.version[0] < 10):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"The API of this KiCad cannot make {what} while it has the board open.",
            hint="Close the board in KiCad and retry.",
            capability=capability,
            required_version="10.0",
        )


# Dimensions ---------------------------------------------------------------------------------------

UNITS = ("inches", "mils", "mm", "automatic")
UNIT_FORMATS = ("no_suffix", "bare_suffix", "wrap_suffix")
TEXT_POSITIONS = ("outside", "inline", "manual")
FRAMES = ("none", "rect", "circle", "roundrect")
_UNITS = dict(
    zip(UNITS, (pb.DU_INCHES, pb.DU_MILS, pb.DU_MILLIMETERS, pb.DU_AUTOMATIC), strict=True)
)
_UNIT_FORMATS = dict(
    zip(UNIT_FORMATS, (pb.DUF_NO_SUFFIX, pb.DUF_BARE_SUFFIX, pb.DUF_PAREN_SUFFIX), strict=True)
)
_ORIENTATIONS = ("horizontal", "vertical")
_SYMBOLS = {"inches": ("in", 25.4), "mils": ("mils", 0.0254), "mm": ("mm", 1.0)}
#: The half angle of KiCad's arrow heads gives the length of the line beyond the arrow.
_ARROW_SLOPE = math.sin(math.radians(27.5))


def measured(facts: Facts) -> float | None:
    """What a dimension measures, in mm. Centre marks and leaders measure nothing."""
    (ax, ay), (bx, by) = facts["points"]
    if facts["dimension"] == "orthogonal":
        return abs(bx - ax) if facts["orientation"] == "horizontal" else abs(by - ay)
    return math.hypot(bx - ax, by - ay) if facts["dimension"] in ("aligned", "radial") else None


def display_text(facts: Facts) -> str:
    """The text as KiCad formats it. Automatic units are those of the editor; here mm."""
    if facts["dimension"] == "center":
        return ""
    unit, scale = _SYMBOLS[facts["units"] if facts["units"] in _SYMBOLS else "mm"]
    value = facts["override_text"]
    if value is None:
        value = f"{(measured(facts) or 0) / scale:.{facts['precision']}f}"
        if facts["suppress_trailing_zeros"] and "." in value:
            value = value.rstrip("0").rstrip(".")
    suffix = {"no_suffix": "", "bare_suffix": f" {unit}", "wrap_suffix": f" ({unit})"}
    if facts["dimension"] == "leader":
        return str(value)
    return f"{facts['prefix']}{value}{suffix[facts['units_format']]}{facts['suffix']}"


def _upright(dx: float, dy: float) -> float:
    """The angle of a text along a direction, turned so that it can be read."""
    degrees = math.degrees(math.atan2(-dy, dx))
    return degrees - 180 if degrees > 90 else degrees + 180 if degrees <= -90 else degrees


def _place_text(facts: Facts, text: str) -> tuple[Point, float]:
    """Where KiCad puts the text of a dimension, and its angle."""
    (ax, ay), (bx, by) = facts["points"]
    away = facts["text_size"] + facts["text_thickness"]
    kind = facts["dimension"]
    if kind in ("leader", "radial"):  # KiCad leaves these where the user puts them
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy) or 1.0
        ux, uy = dx / length, dy / length
        half = len(text) * facts["text_size"] * 0.45
        if kind == "leader":
            return (bx + math.copysign(half + away, dx or 1.0), by), 0.0
        reach = facts["leader_length"] + half + away
        return (bx + ux * reach, by + uy * reach), _upright(dx, dy)
    height = facts["height"]
    if kind == "orthogonal":
        flat = facts["orientation"] == "horizontal"
        line = (bx - ax, 0.0) if flat else (0.0, by - ay)
        middle = ((ax + bx) / 2, ay + height) if flat else (ax + height, (ay + by) / 2)
    else:
        line = (bx - ax, by - ay)
        length = math.hypot(*line)
        middle = (
            (ax + bx) / 2 - line[1] / length * height,
            (ay + by) / 2 + line[0] / length * height,
        )
    turn = _upright(*line)
    if facts["text_position"] == "outside" and line != (0.0, 0.0):
        dx, dy = rotate((0.0, -away), turn)
        middle = middle[0] + dx, middle[1] + dy
    return middle, turn if facts["keep_text_aligned"] else 0.0


def _choice(names: tuple[str, ...], raw: str | None, default: str) -> str:
    return names[int(raw)] if raw is not None and int(raw) < len(names) else default


_read_plain = KINDS["dimension"].read


def _read_dimension(node: Node) -> Facts:
    style, form, text = node.find("style"), node.find("format"), node.find("gr_text")
    facts = _read_plain(node) | {"dimension": node.value_of("type") or "aligned"}
    if style is not None:
        facts |= {
            "arrow_length": _number(style, "arrow_length"),
            "extension_offset": _number(style, "extension_offset"),
            "text_position": _choice(
                TEXT_POSITIONS, style.value_of("text_position_mode"), "outside"
            ),
            "keep_text_aligned": is_yes(style, "keep_text_aligned"),
        }
        if facts["dimension"] in ("aligned", "orthogonal"):
            facts["arrow_direction"] = style.value_of("arrow_direction") or "outward"
        if facts["dimension"] == "leader":
            facts["frame"] = _choice(FRAMES, style.value_of("text_frame"), "none")
    for name in ("height", "leader_length"):
        if node.find(name) is not None:
            facts[name] = _number(node, name)
    if facts["dimension"] == "orthogonal":
        facts["orientation"] = _choice(_ORIENTATIONS, node.value_of("orientation"), "horizontal")
    if form is not None:
        facts |= {
            "units": _choice(UNITS, form.value_of("units"), "automatic"),
            "units_format": _choice(UNIT_FORMATS, form.value_of("units_format"), "no_suffix"),
            "precision": int(form.value_of("precision") or 0),
            "suppress_trailing_zeros": is_yes(form, "suppress_zeroes"),
            "prefix": form.value_of("prefix") or "",
            "suffix": form.value_of("suffix") or "",
            "override_text": form.value_of("override_value"),
        }
    if text is not None:
        font = next((n for n in text.walk() if n.head == "font"), None)
        facts["text_size"] = _number(font, "size", 1.0)
        facts["text_thickness"] = _number(font, "thickness", 0.15)
    return facts


def _fill_dimension(message: Any, facts: Facts) -> None:
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])


register_kind(
    dataclasses.replace(
        KINDS["dimension"],
        read=_read_dimension,
        message=pb.Dimension,
        object_type=enums_pb2.KOT_PCB_DIMENSION,
        fill=_fill_dimension,
        lost_by_api=_only_10("dimension"),
    )
)


def add_dimension(edit: BoardEdit, facts: Facts) -> Node:
    """Add a dimension from all the facts that ``facts_of`` reads for its kind.

    ``position`` is only needed for a manual text position.
    """
    require_live_10(edit, "ipc_dimension", "dimensions")
    kind, text, uuid = facts["dimension"], display_text(facts), new_uuid()
    at, turn = _place_text(facts, text)
    if facts["text_position"] == "manual":
        at = facts["position"]
    facts = facts | {"text": text, "position": at, "rotation": turn}
    points = [build("xy", *snap_point(p)) for p in facts["points"]]
    node = build(
        "dimension",
        build("type", sym(kind)),
        build("layer", facts["layer"]),
        build("uuid", uuid),
        build("pts", *points),
    )
    if kind in ("aligned", "orthogonal"):
        node.append(build("height", snap(facts["height"])))
    if kind == "orthogonal":
        node.append(build("orientation", _ORIENTATIONS.index(facts["orientation"])))
    if kind == "radial":
        node.append(build("leader_length", snap(facts["leader_length"])))
    if kind != "center":
        node.append(_format_node(facts))
    node.append(_style_node(facts))
    if kind != "center":
        size, thickness = snap(facts["text_size"]), snap(facts["text_thickness"])
        font = build("font", build("size", size, size), build("thickness", thickness))
        node.append(
            build(
                "gr_text",
                text,
                build("at", *snap_point(at), angle(turn)),
                build("layer", facts["layer"]),
                build("uuid", uuid),
                build("effects", font),
            )
        )
    return edit.add(node, _dimension_message(facts, uuid) if edit.live else None)


def _format_node(facts: Facts) -> Node:
    node = build(
        "format",
        build("prefix", facts["prefix"]),
        build("suffix", facts["suffix"]),
        build("units", UNITS.index(facts["units"])),
        build("units_format", UNIT_FORMATS.index(facts["units_format"])),
        build("precision", facts["precision"]),
    )
    if facts["override_text"] is not None:
        node.append(build("override_value", facts["override_text"]))
    if facts["suppress_trailing_zeros"]:
        node.append(build("suppress_zeroes", True))
    return node


def _style_node(facts: Facts) -> Node:
    kind = facts["dimension"]
    node = build(
        "style",
        build("thickness", snap(facts["width"])),
        build("arrow_length", snap(facts["arrow_length"])),
        build("text_position_mode", TEXT_POSITIONS.index(facts["text_position"])),
    )
    if kind in ("aligned", "orthogonal"):
        node.append(build("arrow_direction", sym(facts["arrow_direction"])))
        node.append(build("extension_height", snap(facts["arrow_length"] * _ARROW_SLOPE)))
    if kind == "leader":
        node.append(build("text_frame", FRAMES.index(facts["frame"])))
    node.append(build("extension_offset", snap(facts["extension_offset"])))
    if facts["keep_text_aligned"]:
        node.append(build("keep_text_aligned", True))
    return node


def _dimension_message(facts: Facts, uuid: str) -> Any:
    message = pb.Dimension()
    message.id.value = uuid
    _fill_dimension(message, {"locked": False, **facts})
    kind = facts["dimension"]
    shape, (start, end) = getattr(message, kind), facts["points"]
    ends = {"radial": ("center", "radius_point"), "center": ("center", "end")}
    first, second = ends.get(kind, ("start", "end"))
    _set_xy(getattr(shape, first), start)
    _set_xy(getattr(shape, second), end)
    if kind in ("aligned", "orthogonal"):
        shape.height.value_nm = to_nm(facts["height"])
        shape.extension_height.value_nm = to_nm(facts["arrow_length"] * _ARROW_SLOPE)
        message.arrow_direction = pb.DimensionArrowDirection.Value(
            f"DAD_{facts['arrow_direction'].upper()}"
        )
    if kind == "orthogonal":
        axes = base_types_pb2.AxisAlignment
        shape.alignment = axes.AA_X_AXIS if facts["orientation"] == "horizontal" else axes.AA_Y_AXIS
    if kind == "radial":
        shape.leader_length.value_nm = to_nm(facts["leader_length"])
    if kind == "leader":
        names = {"rect": "RECTANGLE"}
        frame = names.get(facts["frame"], facts["frame"].upper())
        shape.border_style = pb.DimensionTextBorderStyle.Value(f"DTBS_{frame}")
    message.line_thickness.value_nm = to_nm(facts["width"])
    message.arrow_length.value_nm = to_nm(facts["arrow_length"])
    message.extension_offset.value_nm = to_nm(facts["extension_offset"])
    message.text_position = pb.DimensionTextPosition.Value(f"DTP_{facts['text_position'].upper()}")
    message.keep_text_aligned = facts["keep_text_aligned"]
    if kind != "center":
        message.unit = _UNITS[facts["units"]]
        message.unit_format = _UNIT_FORMATS[facts["units_format"]]
        message.precision = pb.DimensionPrecision.Value(f"DP_FIXED_{facts['precision']}")
        message.suppress_trailing_zeroes = facts["suppress_trailing_zeros"]
        message.prefix, message.suffix = facts["prefix"], facts["suffix"]
        if facts["override_text"] is not None:
            message.override_text_enabled, message.override_text = True, facts["override_text"]
    body = message.text
    body.text = facts["text"]
    _set_xy(body.position, facts["position"])
    _set_xy(body.attributes.size, (facts["text_size"], facts["text_size"]))
    body.attributes.stroke_width.value_nm = to_nm(facts["text_thickness"])
    body.attributes.angle.value_degrees = facts["rotation"]
    body.attributes.visible, body.attributes.line_spacing = True, 1
    return message


# Barcodes -----------------------------------------------------------------------------------------

#: Our name -> file token and API value.
BARCODES = {
    "code39": ("code39", pb.BK_CODE_39),
    "code128": ("code128", pb.BK_CODE_128),
    "datamatrix": ("datamatrix", pb.BK_DATA_MATRIX),
    "qr": ("qr", pb.BK_QR_CODE),
    "micro_qr": ("microqr", pb.BK_MICRO_QR_CODE),
}
_NAMES = {token: name for name, (token, _) in BARCODES.items()}
_CORRECTED = ("qr", "micro_qr")
# The largest symbol of each kind: digits, capital letters with digits, bytes.
_CAPACITY = {
    "qr": {
        "L": (7089, 4296, 2953),
        "M": (5596, 3391, 2331),
        "Q": (3993, 2420, 1663),
        "H": (3057, 1852, 1273),
    },
    "micro_qr": {"L": (35, 21, 15), "M": (30, 18, 13), "Q": (21, 13, 9)},
    "datamatrix": {"": (3116, 2335, 1555)},
}


def check_encodable(kind: str, text: str, correction: str) -> None:
    """Refuse a text that the symbol cannot hold. Text variables are checked without their name,
    because only KiCad knows their values."""

    def refuse(why: str) -> OkmError:
        return OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"A {kind} barcode cannot hold this text: {why}.",
            field="text",
            reason="text_not_encodable",
            value=text[:100],
        )

    fixed = re.sub(r"\$\{[^}]*\}", "", text)
    if kind == "code39":
        if wrong := re.sub(r"[0-9A-Z \-.$/+%]", "", fixed):
            raise refuse(f"it has no code for {wrong[0]!r}")
        return
    if kind == "code128":
        if not fixed.isascii():
            raise refuse("it holds only ASCII characters")
        return
    sizes = _CAPACITY[kind].get(correction if kind in _CORRECTED else "")
    if sizes is None:
        raise refuse(f"it has no error correction level {correction}")
    if fixed.isascii() and fixed.isdigit():
        used, room, what = len(fixed), sizes[0], "digits"
    elif re.fullmatch(r"[0-9A-Z $%*+\-./:]*", fixed):
        used, room, what = len(fixed), sizes[1], "characters"
    else:
        used, room, what = len(fixed.encode()), sizes[2], "bytes"
    if used > room:
        raise refuse(f"it has {used} {what} and the largest symbol holds {room}")


def _read_barcode(node: Node) -> Facts:
    at, size, margins = node.find("at"), node.find("size"), node.find("margins")
    kind = node.value_of("type") or ""
    return {
        "type": "barcode",
        "barcode": _NAMES.get(kind, kind),
        "text": node.value_of("text") or "",
        "layer": node.value_of("layer") or "",
        "locked": is_locked(node),
        "position": point_of(node, "at"),
        "rotation": angle((at.get_float(2) if at is not None else None) or 0),
        "size": (_number(node, "size"), (size.get_float(1) if size is not None else None) or 0.0),
        "text_height": _number(node, "text_height"),
        "show_text": not is_yes(node, "hide"),
        "error_correction": node.value_of("ecc_level"),
        "knockout": is_yes(node, "knockout"),
        "margins": None if margins is None else point_of(node, "margins"),
    }


def _write_barcode(node: Node, facts: Facts) -> None:
    if "locked" in facts:
        _set_locked(node, facts["locked"])
    if "position" in facts or "rotation" in facts:
        now = {**_read_barcode(node), **facts}
        node.set_child("at", *snap_point(now["position"]), angle(now["rotation"]))
    if "layer" in facts:
        _set_layer(node, facts["layer"])
    if "size" in facts:
        node.set_child("size", *map(snap, facts["size"]))
    if "text" in facts:
        node.set_child("text", facts["text"])
    if "text_height" in facts:
        node.set_child("text_height", snap(facts["text_height"]))
    if "barcode" in facts:
        node.set_child("type", sym(BARCODES[facts["barcode"]][0]))
    if facts.get("error_correction"):
        node.set_child("ecc_level", sym(facts["error_correction"]))
    if "show_text" in facts:
        node.set_child("hide", not facts["show_text"])
    if "knockout" in facts:
        node.set_child("knockout", facts["knockout"])


def _fill_barcode(message: Any, facts: Facts) -> None:
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])
    if "position" in facts:
        _set_xy(message.position, facts["position"])
    if "rotation" in facts:
        message.orientation.value_degrees = facts["rotation"]
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])
    if "size" in facts:
        message.width.value_nm, message.height.value_nm = map(to_nm, facts["size"])
    if "text" in facts:
        message.text = facts["text"]
    if "text_height" in facts:
        message.text_height.value_nm = to_nm(facts["text_height"])
    if "barcode" in facts:
        message.kind = BARCODES[facts["barcode"]][1]
    if facts.get("error_correction"):
        message.error_correction = pb.BarcodeErrorCorrection.Value(
            f"BEC_{facts['error_correction']}"
        )
    for name in ("show_text", "knockout"):
        if name in facts:
            setattr(message, name, facts[name])


BARCODE = register_kind(
    ItemKind(
        "barcode",
        "barcode",
        read=_read_barcode,
        write=_write_barcode,
        writable=frozenset(
            {"type", "barcode", "text", "layer", "locked", "position", "rotation", "size"}
            | {"text_height", "show_text", "error_correction", "knockout"}
        ),
        message=pb.Barcode,
        object_type=enums_pb2.KOT_PCB_BARCODE,
        fill=_fill_barcode,
        lost_by_api=_only_10("barcode"),
    )
)


# Points -------------------------------------------------------------------------------------------


def _read_point(node: Node) -> Facts:
    return {
        "type": "point",
        "position": point_of(node, "at"),
        "size": _number(node, "size"),
        "layer": node.value_of("layer") or "",
        "locked": is_locked(node),
    }


def _write_point(node: Node, facts: Facts) -> None:
    if "position" in facts:
        node.set_child("at", *snap_point(facts["position"]))
    if "size" in facts:
        node.set_child("size", snap(facts["size"]))
    if "layer" in facts:
        _set_layer(node, facts["layer"])


#: KiCad 10.0.6 neither takes points over its API nor keeps a lock on one.
POINT = register_kind(
    ItemKind(
        "point",
        "point",
        read=_read_point,
        write=_write_point,
        writable=frozenset({"type", "position", "size", "layer"}),
    )
)
