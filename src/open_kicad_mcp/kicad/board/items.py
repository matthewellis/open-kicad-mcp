# SPDX-License-Identifier: Apache-2.0
"""Board items as plain facts, with one reader and two writers: the file and KiCad's API.

An ``ItemKind`` says how one kind of item is read from its S-expression, changed in a file and
sent to KiCad. Editing code talks in facts (``{"layer": "F.SilkS", "start": (1, 2)}``), so a live
edit and a file edit cannot drift apart. Other domains add kinds with ``register_kind``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from google.protobuf.message import Message
from kipy.proto.board import board_types_pb2
from kipy.proto.common.types import base_types_pb2, enums_pb2

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Node, build, sym
from .geometry import Box, Point, angle, close, same_point, snap, snap_point, to_nm
from .layers import layer_to_ipc

if TYPE_CHECKING:
    from .model import BoardDoc

Facts = dict[str, Any]

#: Changes to these move, resize or reshape an item, so a lock forbids them (pcb.md P9).
GEOMETRY = frozenset(
    {"start", "end", "mid", "center", "radius", "points", "position", "rotation", "size"}
)


#: A running KiCad's version, such as (10, 0, 6). None, unknown, counts as the oldest one.
Version = tuple[int, ...] | None


def _nothing_lost(_: Node, _version: Version) -> str | None:
    return None


@dataclass(frozen=True)
class ItemKind:
    name: str
    head: str
    read: Callable[[Node], Facts]
    #: Change an existing or empty node.
    write: Callable[[Node, Facts], None]
    #: Facts that ``write`` and ``fill`` accept.
    writable: frozenset[str]
    #: KiCad's API message and object type; None when the API cannot write this kind.
    message: Callable[[], Message] | None = None
    object_type: int = 0
    #: Put facts in a message. Fields that the facts do not name keep their value.
    fill: Callable[[Any, Facts], None] | None = None
    #: What the API of this KiCad version would drop from this item on a create or update, or
    #: None. A live edit that would lose something, before or after the change, is refused.
    lost_by_api: Callable[[Node, Version], str | None] = _nothing_lost
    #: A complete message for an item of a board, for changes that ``fill`` does not cover.
    build: Callable[[Node, BoardDoc], Message] | None = None
    geometry: frozenset[str] = GEOMETRY


KINDS: dict[str, ItemKind] = {}


def register_kind(kind: ItemKind) -> ItemKind:
    KINDS[kind.head] = kind
    return kind


def kind_of(node: Node) -> ItemKind:
    return KINDS[node.head]


def facts_of(node: Node) -> Facts:
    return KINDS[node.head].read(node)


def new_item(name: str, facts: Facts, attach: Callable[[Node], object] | None = None) -> Node:
    """A complete new node of the kind called ``name``, with a fresh UUID.

    ``attach`` puts the node on a board before it is filled, so that ``write`` can look up the
    board through ``node.parent``, for example its net table.
    """
    kind = next(k for k in KINDS.values() if k.name == name)
    node = build(kind.head)
    if attach is not None:
        attach(node)
    kind.write(node, facts)
    node.append(build("uuid", new_uuid()))
    return node


def item_id(node: Node) -> str | None:
    return node.value_of("uuid") or node.value_of("tstamp")


def is_locked(node: Node) -> bool:
    return node.value_of("locked") == "yes" or any(a.raw == "locked" for a in node.atoms())


def is_yes(node: Node | None, head: str, default: bool = False) -> bool:
    """A flag written as ``(head yes)``, ``(head)`` or a bare ``head``."""
    if node is None:
        return default
    child = node.find(head)
    if child is not None:
        return child.get(0, "yes") == "yes"
    return default or any(a.raw == head for a in node.atoms())


def point_of(node: Node, head: str) -> Point:
    child = node.find(head)
    if child is None:
        return 0.0, 0.0
    return child.get_float(0) or 0.0, child.get_float(1) or 0.0


def points_of(node: Node) -> list[Point]:
    """The corners of the ``pts`` list. Arcs inside it count as their start, middle and end."""
    found: list[Point] = []
    pts = node.find("pts")
    for child in pts.nodes() if pts is not None else ():
        if child.head == "xy":
            found.append((child.get_float(0) or 0.0, child.get_float(1) or 0.0))
        elif child.head == "arc":
            found += [point_of(child, name) for name in ("start", "mid", "end")]
    return found


def differences(wanted: Facts, found: Facts) -> list[str]:
    """The names of wanted facts that the item does not have, within one nanometre.

    KiCad may swap the ends of an arc and the corners of a rectangle, which is the same item.
    """
    wanted, found = in_order(wanted), in_order(found)
    return sorted(name for name, value in wanted.items() if not _same(value, found.get(name)))


def _along(point: Point) -> float:
    """An order of points that the last digit of a coordinate does not change for ends that are
    above or beside each other."""
    return point[0] + 0.618034 * point[1]


def in_order(facts: Facts) -> Facts:
    if facts.get("type") not in ("arc", "rect") or not {"start", "end"} <= facts.keys():
        return facts
    start, end = facts["start"], facts["end"]
    if facts["type"] == "rect":
        box = Box.around([start, end])
        assert box is not None
        start, end = (box.x_min, box.y_min), (box.x_max, box.y_max)
    elif _along(end) < _along(start):
        start, end = end, start
    return {**facts, "start": start, "end": end}


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return close(a, b)
    if isinstance(a, tuple) and isinstance(b, tuple) and len(a) == len(b) == 2:  # pyright: ignore[reportUnknownArgumentType]
        return same_point(a, b)  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))  # pyright: ignore[reportUnknownArgumentType]
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return all(_same(v, b.get(k)) for k, v in a.items())  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType, reportUnknownMemberType]
    return a == b


# Graphics ---------------------------------------------------------------------------------------


def _layer_of(node: Node) -> str:
    return node.value_of("layer") or node.value_of("layers") or ""


def _set_layer(node: Node, layer: str) -> None:
    if node.find("layers") is not None:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            "This graphic is on copper and solder mask at once. Change its layers in KiCad.",
            reason="multi_layer_graphic",
            operation="update",
            reasons=[{"code": "multi_layer_graphic", "uuid": item_id(node)}],
        )
    found = node.find("layer")
    if found is None:
        node.append(build("layer", layer))
    else:
        found.set(0, layer)


def _set_point(node: Node, head: str, point: Point) -> None:
    node.set_child(head, *snap_point(point))


def _set_locked(node: Node, locked: bool) -> None:
    if locked or node.find("locked") is not None:
        node.set_child("locked", locked)


STROKE_STYLES = {
    "default": enums_pb2.StrokeLineStyle.SLS_DEFAULT,
    "solid": enums_pb2.StrokeLineStyle.SLS_SOLID,
    "dash": enums_pb2.StrokeLineStyle.SLS_DASH,
    "dot": enums_pb2.StrokeLineStyle.SLS_DOT,
    "dash_dot": enums_pb2.StrokeLineStyle.SLS_DASHDOT,
    "dash_dot_dot": enums_pb2.StrokeLineStyle.SLS_DASHDOTDOT,
}
#: Fills that only KiCad 10 files have (``fmt_hatched_shape``).
FILL_PATTERNS = ("hatch", "reverse_hatch", "cross_hatch")


def _read_shape(name: str) -> Callable[[Node], Facts]:
    def read(node: Node) -> Facts:
        stroke = node.find("stroke")
        style = stroke.value_of("type") if stroke is not None else None
        facts: Facts = {
            "type": name,
            "layer": _layer_of(node),
            "locked": is_locked(node),
            "width": float((stroke or node).value_of("width") or 0),
            "stroke_style": style or "default",
            "net": _net_of(node),
            # A graphic with its own mask opening is on the copper and the mask layer.
            "solder_mask_margin": float(node.value_of("solder_mask_margin") or 0)
            if node.find("layers") is not None
            else None,
        }
        if name in ("rect", "circle", "poly"):
            fill = node.value_of("fill")
            facts["fill"] = fill in ("yes", "solid")
            facts["fill_pattern"] = fill if fill in FILL_PATTERNS else None
        if name == "rect":
            facts["corner_radius"] = float(node.value_of("radius") or 0)
        if name in ("line", "rect", "arc"):
            facts["start"], facts["end"] = point_of(node, "start"), point_of(node, "end")
        if name == "arc":
            facts["mid"] = point_of(node, "mid")
        if name == "circle":
            facts["center"] = center = point_of(node, "center")
            facts["radius"] = round(math.dist(center, point_of(node, "end")), 6)
        if name in ("poly", "curve"):
            facts["points"] = points_of(node)
        return facts

    return read


def _write_shape(node: Node, facts: Facts) -> None:
    for name in ("start", "mid"):
        if name in facts:
            _set_point(node, name, facts[name])
    if "center" in facts or "radius" in facts:
        radius = facts.get("radius")
        if radius is None:
            radius = math.dist(point_of(node, "center"), point_of(node, "end"))
        center = facts.get("center", point_of(node, "center"))
        _set_point(node, "center", center)
        _set_point(node, "end", (center[0] + radius, center[1]))
    if "end" in facts:
        _set_point(node, "end", facts["end"])
    if "points" in facts:
        corners = build("pts", *(build("xy", *snap_point(p)) for p in facts["points"]))
        old = node.find("pts")
        if old is None:
            node.append(corners)
        else:
            node.replace(old, corners)
    if "locked" in facts:
        _set_locked(node, facts["locked"])
    if facts.get("corner_radius") or node.find("radius") is not None:
        radius = facts.get("corner_radius", float(node.value_of("radius") or 0))
        node.set_child("radius", snap(radius))
    if "width" in facts or "stroke_style" in facts:
        stroke = node.find("stroke")
        if stroke is None:
            stroke = node.append(build("stroke", build("width", 0), build("type", sym("default"))))
        if "width" in facts:
            stroke.set_child("width", snap(facts["width"]))
        if "stroke_style" in facts:
            stroke.set_child("type", sym(facts["stroke_style"]))
    if "fill" in facts or "fill_pattern" in facts:
        solid = facts.get("fill", node.value_of("fill") in ("yes", "solid"))
        node.set_child("fill", sym(facts.get("fill_pattern") or ("yes" if solid else "no")))
    if "layer" in facts or "solder_mask_margin" in facts:
        _set_shape_layers(node, facts)
    if facts.get("net"):
        from .routing import _write_net  # pyright: ignore[reportPrivateUsage]

        _write_net(node, facts["net"])
    elif "net" in facts and (net := node.find("net")) is not None:
        node.remove(net)


def _net_of(node: Node) -> str | None:
    if node.find("net") is None:
        return None
    from .routing import _read_net  # pyright: ignore[reportPrivateUsage]

    return _read_net(node)  # routing needs this module, so it cannot be imported above


def _set_shape_layers(node: Node, facts: Facts) -> None:
    """Put a shape on its layer, and on the mask layer of that side when it opens the mask."""
    old = node.find("layers") or node.find("layer")
    margin = node.find("solder_mask_margin")
    opened = facts.get(
        "solder_mask_margin",
        None if node.find("layers") is None else float(margin.get(0) or 0) if margin else 0.0,
    )
    layer = facts.get("layer", _layer_of(node))
    if opened is not None and layer not in ("F.Cu", "B.Cu"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"Only graphics on F.Cu or B.Cu can open the solder mask, not one on {layer}.",
            reason="multi_layer_graphic",
            field="layer",
            value=layer,
        )
    names = [layer] if opened is None else [layer, layer.replace(".Cu", ".Mask")]
    new = build("layer" if len(names) == 1 else "layers", *names)
    if old is None:
        node.append(new)
    else:
        node.replace(old, new)
    if opened is None and margin is not None:
        node.remove(margin)
    elif opened is not None:
        node.set_child("solder_mask_margin", snap(opened))


def _set_xy(message: Any, point: Point) -> None:
    message.x_nm, message.y_nm = to_nm(point[0]), to_nm(point[1])


def _lock_state(locked: bool) -> base_types_pb2.LockedState.ValueType:
    states = base_types_pb2.LockedState
    return states.LS_LOCKED if locked else states.LS_UNLOCKED


def _fill_shape(message: board_types_pb2.BoardGraphicShape, facts: Facts) -> None:
    shape, name = message.shape, facts["type"]
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])
    if "net" in facts:
        message.net.Clear()
        message.net.name = facts["net"] or ""
    if "solder_mask_margin" in facts:
        message.solder_mask.Clear()
        if facts["solder_mask_margin"] is not None:
            message.solder_mask.expose_copper = True
            message.solder_mask.solder_mask_margin.value_nm = to_nm(facts["solder_mask_margin"])
    if "corner_radius" in facts:
        shape.rectangle.corner_radius.value_nm = to_nm(facts["corner_radius"])
    if "stroke_style" in facts:
        shape.attributes.stroke.style = STROKE_STYLES[facts["stroke_style"]]
    if "width" in facts:
        stroke = shape.attributes.stroke
        stroke.width.value_nm = to_nm(facts["width"])
        if stroke.style == enums_pb2.StrokeLineStyle.SLS_UNKNOWN:
            stroke.style = enums_pb2.StrokeLineStyle.SLS_DEFAULT
    if "fill" in facts:
        types = base_types_pb2.GraphicFillType
        fill = shape.attributes.fill
        fill.fill_type = types.GFT_FILLED if facts["fill"] else types.GFT_UNFILLED
    if name in ("line", "arc"):
        target = shape.segment if name == "line" else shape.arc
        for end in ("start", "mid", "end"):
            if end in facts:
                _set_xy(getattr(target, end), facts[end])
    elif name == "rect" and "start" in facts:
        box = Box.around([facts["start"], facts["end"]])
        assert box is not None
        _set_xy(shape.rectangle.top_left, (box.x_min, box.y_min))
        _set_xy(shape.rectangle.bottom_right, (box.x_max, box.y_max))
    elif name == "circle" and "center" in facts:
        center = facts["center"]
        _set_xy(shape.circle.center, center)
        _set_xy(shape.circle.radius_point, (center[0] + facts["radius"], center[1]))
    elif name == "poly" and "points" in facts:
        shape.polygon.Clear()
        outline = shape.polygon.polygons.add().outline
        outline.closed = True
        for point in facts["points"]:
            _set_xy(outline.nodes.add().point, point)
    elif name == "curve" and "points" in facts:
        for end, point in zip(
            ("start", "control1", "control2", "end"), facts["points"], strict=True
        ):
            _set_xy(getattr(shape.bezier, end), point)


def _shape_loss(node: Node, version: Version) -> str | None:
    if node.value_of("fill") not in (None, "yes", "no", "solid", "none"):
        return "its hatched fill"
    if node.find("layers") is not None:
        return "its solder mask layers"
    if node.value_of("radius") not in (None, "0") and (version is None or version[0] < 10):
        return "its rounded corners"
    pts = node.find("pts")
    if pts is not None and pts.find("arc") is not None:
        return "the arcs in its outline"
    return None


_COMMON = {"type", "layer", "locked", "width"}
_SHAPE = _COMMON | {"stroke_style", "net", "solder_mask_margin"}
_CLOSED = {"fill", "fill_pattern"}
for _name, _head, _own in (
    ("line", "gr_line", {"start", "end"}),
    ("rect", "gr_rect", {"start", "end", "corner_radius"} | _CLOSED),
    ("arc", "gr_arc", {"start", "mid", "end"}),
    ("circle", "gr_circle", {"center", "radius"} | _CLOSED),
    ("poly", "gr_poly", {"points"} | _CLOSED),
    ("curve", "gr_curve", {"points"}),
):
    register_kind(
        ItemKind(
            _name,
            _head,
            read=_read_shape(_name),
            write=_write_shape,
            writable=frozenset(_SHAPE | _own),
            message=board_types_pb2.BoardGraphicShape,
            object_type=enums_pb2.KiCadObjectType.KOT_PCB_SHAPE,
            fill=_fill_shape,
            lost_by_api=_shape_loss,
            geometry=GEOMETRY | {"corner_radius"},
        )
    )


# Text -------------------------------------------------------------------------------------------


def _read_text(node: Node) -> Facts:
    effects = node.find("effects")
    font = None if effects is None else effects.find("font")
    size = None if font is None else font.find("size")
    justify = None if effects is None else effects.find("justify")
    words = [] if justify is None else [a.raw for a in justify.atoms()]
    layer = node.find("layer")
    height = (size.get_float(0) if size is not None else None) or 1.0
    glyph_width = (size.get_float(1) if size is not None else None) or height
    thickness = font.value_of("thickness") if font is not None else None
    bold = is_yes(font, "bold")
    facts: Facts = {
        "type": "text" if node.head == "gr_text" else "textbox",
        "text": node.get(0) or "",
        "layer": _layer_of(node),
        "locked": is_locked(node),
        "size": height,
        "glyph_width": glyph_width,
        "width": float(thickness) if thickness else round(height * (0.2 if bold else 0.15), 6),
        "bold": bold,
        "italic": is_yes(font, "italic"),
        "mirrored": "mirror" in words,
        "justify": next((w for w in words if w in ("left", "right")), "center"),
        "font": None if font is None else font.value_of("face"),
        "knockout": is_yes(node, "knockout")
        or (layer is not None and any(a.raw == "knockout" for a in layer.atoms())),
    }
    if node.head == "gr_text":
        at = node.find("at")
        facts["position"] = point_of(node, "at")
        facts["rotation"] = angle((at.get_float(2) if at is not None else None) or 0)
        return facts
    if corners := Box.around(points_of(node)):  # a turned box lists its four corners
        facts["start"], facts["end"] = (
            (corners.x_min, corners.y_min),
            (corners.x_max, corners.y_max),
        )
    else:
        facts["start"], facts["end"] = point_of(node, "start"), point_of(node, "end")
    stroke, margins = node.find("stroke"), node.find("margins")
    facts["border"] = {
        "enabled": is_yes(node, "border"),
        "width": float((stroke.value_of("width") if stroke is not None else None) or 0),
        "style": (stroke.value_of("type") if stroke is not None else None) or "default",
    }
    if margins is not None:
        sides = ("left", "top", "right", "bottom")
        facts["margins"] = {side: margins.get_float(i) or 0.0 for i, side in enumerate(sides)}
    return facts


def _child(node: Node, head: str) -> Node:
    return node.find(head) or node.append(build(head))


def _write_text(node: Node, facts: Facts) -> None:
    if "text" in facts:
        node.set(0, facts["text"])
    if "locked" in facts:
        _set_locked(node, facts["locked"])
    if "position" in facts or "rotation" in facts:
        at = node.find("at")
        turn = facts.get("rotation", (at.get_float(2) if at is not None else None) or 0)
        node.set_child("at", *snap_point(facts.get("position", point_of(node, "at"))), angle(turn))
    for name in ("start", "end"):
        if name in facts:
            _set_point(node, name, facts[name])
    if "margins" in facts:
        sides = ("left", "top", "right", "bottom")
        node.set_child("margins", *(snap(facts["margins"][side]) for side in sides))
    if "layer" in facts:
        _set_layer(node, facts["layer"])
    if "knockout" in facts and facts["knockout"] != _read_text(node)["knockout"]:
        if node.head == "gr_text_box":
            node.set_child("knockout", facts["knockout"])
        else:
            layer = _child(node, "layer")
            if facts["knockout"]:
                layer.insert(len(layer.children), sym("knockout"))
            else:
                layer.remove(next(a for a in layer.atoms() if a.raw == "knockout"))
    if facts.keys() & {"size", "glyph_width", "width", "bold", "italic", "font"}:
        font = _child(_child(node, "effects"), "font")
        if facts.get("font"):
            font.set_child("face", facts["font"])
        if facts.keys() & {"size", "glyph_width"}:
            # KiCad writes the glyph height first, then the width. A width that is not given
            # stays as it was; a text that has no size yet gets square glyphs.
            old = font.find("size")
            height = facts.get("size", (old.get_float(0) if old is not None else None) or 1.0)
            kept = (old.get_float(1) if old is not None else None) or height
            width = facts.get("glyph_width", kept if old is not None else height)
            font.set_child("size", snap(height), snap(width))
        if "width" in facts:
            font.set_child("thickness", snap(facts["width"]))
        for style in ("bold", "italic"):
            if style in facts and (facts[style] or font.find(style) is not None):
                font.set_child(style, facts[style])
    if "mirrored" in facts or "justify" in facts:
        now = {**_read_text(node), **facts}
        words = [] if now["justify"] == "center" else [sym(now["justify"])]
        words += [sym("mirror")] if now["mirrored"] else []
        effects = _child(node, "effects")
        if words:
            effects.set_child("justify", *words)
        elif (old := effects.find("justify")) is not None:
            effects.remove(old)
    if "border" in facts:
        border = facts["border"]
        node.set_child("border", border["enabled"])
        stroke = build(
            "stroke", build("width", snap(border["width"])), build("type", sym(border["style"]))
        )
        if (old := node.find("stroke")) is not None:
            node.replace(old, stroke)
        else:
            node.append(stroke)
    # KiCad draws the cached outline of TrueType text, so it must not outlive a change.
    if (cache := node.find("render_cache")) is not None:
        node.remove(cache)


def _fill_text(message: Any, facts: Facts) -> None:
    box = facts["type"] == "textbox"
    body = message.textbox if box else message.text
    attributes = body.attributes
    if "text" in facts:
        body.text = facts["text"]
        attributes.multiline = "\n" in facts["text"] or box
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])
    if "knockout" in facts:
        message.knockout = facts["knockout"]
    if "position" in facts:
        _set_xy(body.position, facts["position"])
    if "rotation" in facts:
        attributes.angle.value_degrees = facts["rotation"]
    if "start" in facts:
        _set_xy(body.top_left, facts["start"])
    if "end" in facts:
        _set_xy(body.bottom_right, facts["end"])
    if facts.keys() & {"size", "glyph_width"}:
        new = attributes.size.y_nm == 0
        height = facts.get("size", attributes.size.y_nm / 1e6)
        kept = height if new else attributes.size.x_nm / 1e6
        _set_xy(attributes.size, (facts.get("glyph_width", kept), height))
    if "width" in facts:
        attributes.stroke_width.value_nm = to_nm(facts["width"])
    for name in ("bold", "italic", "mirrored"):
        if name in facts:
            setattr(attributes, name, facts[name])
    if facts.get("font"):
        attributes.font_name = facts["font"]
    if "justify" in facts:
        sides = enums_pb2.HorizontalAlignment
        attributes.horizontal_alignment = sides.Value(f"HA_{facts['justify'].upper()}")
    if "border" in facts:
        body.border_enabled = facts["border"]["enabled"]
    for side, value in (facts.get("margins") or {}).items():
        getattr(body, f"margin_{side}").value_nm = to_nm(value)
    if attributes.line_spacing == 0:  # a new message
        attributes.line_spacing = 1
        attributes.visible = True
        attributes.vertical_alignment = enums_pb2.VerticalAlignment.VA_CENTER


#: KiCad's margin for a new text box, in mm.
TEXTBOX_MARGIN = 1.0025


def _textbox_loss(node: Node, _version: Version) -> str | None:
    """KiCad 9 and 10 neither take nor report these: every text box gets the same ones."""
    if node.find("pts") is not None:
        return "its rotation"
    facts = _read_text(node)
    if facts["border"] != {"enabled": True, "width": 0.1, "style": "default"}:
        return "its border setting; KiCad draws a default border of 0.1 mm on all of these"
    if any(not close(m, TEXTBOX_MARGIN) for m in facts.get("margins", {}).values()):
        return f"its margins; KiCad makes them all {TEXTBOX_MARGIN} mm"
    return None


_TEXT = _COMMON | {
    "text",
    "size",
    "glyph_width",
    "bold",
    "italic",
    "mirrored",
    "justify",
    "font",
    "knockout",
}
register_kind(
    ItemKind(
        "text",
        "gr_text",
        read=_read_text,
        write=_write_text,
        writable=frozenset(_TEXT | {"position", "rotation"}),
        message=board_types_pb2.BoardText,
        object_type=enums_pb2.KiCadObjectType.KOT_PCB_TEXT,
        fill=_fill_text,
    )
)
register_kind(
    ItemKind(
        "textbox",
        "gr_text_box",
        read=_read_text,
        write=_write_text,
        writable=frozenset(_TEXT | {"start", "end", "border", "margins"}),
        message=board_types_pb2.BoardTextBox,
        object_type=enums_pb2.KiCadObjectType.KOT_PCB_TEXTBOX,
        fill=_fill_text,
        lost_by_api=_textbox_loss,
    )
)


# Dimensions -------------------------------------------------------------------------------------


def _read_dimension(node: Node) -> Facts:
    style, text = node.find("style"), node.find("gr_text")
    facts: Facts = {
        "type": "dimension",
        "layer": _layer_of(node),
        "locked": is_locked(node),
        "width": float((style.value_of("thickness") if style is not None else None) or 0),
        "points": points_of(node),
    }
    if text is not None:
        facts["text"], facts["position"] = text.get(0) or "", point_of(text, "at")
    return facts


def _write_dimension(node: Node, facts: Facts) -> None:
    if "layer" in facts:
        for part in (node, *node.find_all("gr_text")):
            _set_layer(part, facts["layer"])
    if "locked" in facts:
        _set_locked(node, facts["locked"])


register_kind(
    ItemKind(
        "dimension",
        "dimension",
        read=_read_dimension,
        write=_write_dimension,
        writable=frozenset({"layer", "locked"}),
    )
)

#: The graphic types that tools list, in the order of the specification.
GRAPHIC_TYPES = (
    "line",
    "rect",
    "arc",
    "circle",
    "poly",
    "curve",
    "text",
    "textbox",
    "dimension",
)
GRAPHIC_HEADS = frozenset(k.head for k in KINDS.values() if k.name in GRAPHIC_TYPES)
