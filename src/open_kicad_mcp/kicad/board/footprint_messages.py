# SPDX-License-Identifier: Apache-2.0
"""Footprints as messages of KiCad's API.

KiCad changes a footprint by replacing it with the one it is sent, so ``fill`` starts from KiCad's
own message and ``lost_by_api`` names what that message leaves out. ``build_message`` makes a
complete message for a new footprint. Positions inside a message are board positions.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from google.protobuf.any_pb2 import Any as AnyMessage
from google.protobuf.message import Message
from kipy.proto.board import board_types_pb2 as types
from kipy.proto.common.types import base_types_pb2 as base
from kipy.proto.common.types import enums_pb2 as enums

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Node
from .footprint_model import (
    FLAGS,
    FOOTPRINT_FILTERS,
    copper_shapes,
    field_node,
    fields_of,
    normal_angle,
    number_of,
    rotation_of,
    to_board,
    words_of,
    xyz_of,
)
from .geometry import Point, rotate, to_nm
from .items import KINDS, Facts, is_locked, is_yes, item_id, point_of
from .layers import LAYER_IDS, layer_to_ipc
from .model import BoardDoc

_MOUNTING = {
    "smd": types.FootprintMountingStyle.FMS_SMD,
    "through_hole": types.FootprintMountingStyle.FMS_THROUGH_HOLE,
    "unspecified": types.FootprintMountingStyle.FMS_UNSPECIFIED,
}
#: Our attribute names and the API's.
_FLAG_FIELDS = {
    "exclude_from_pos_files": "exclude_from_position_files",
    "exclude_from_bom": "exclude_from_bill_of_materials",
    "board_only": "not_in_schematic",
    "dnp": "do_not_populate",
    "allow_missing_courtyard": "exempt_from_courtyard_requirement",
}
_CONNECTIONS = {
    "inherit": types.ZoneConnectionStyle.ZCS_INHERITED,
    "none": types.ZoneConnectionStyle.ZCS_NONE,
    "thermal": types.ZoneConnectionStyle.ZCS_THERMAL,
    "solid": types.ZoneConnectionStyle.ZCS_FULL,
    "pth_thermal": types.ZoneConnectionStyle.ZCS_PTH_THERMAL,
}
_CONNECTION_CODES = {"0": "none", "1": "thermal", "2": "solid", "3": "pth_thermal"}
_PAD_TYPES = {
    "smd": types.PadType.PT_SMD,
    "thru_hole": types.PadType.PT_PTH,
    "np_thru_hole": types.PadType.PT_NPTH,
    "connect": types.PadType.PT_EDGE_CONNECTOR,
}
_SHAPES = {
    "circle": types.PadStackShape.PSS_CIRCLE,
    "rect": types.PadStackShape.PSS_RECTANGLE,
    "oval": types.PadStackShape.PSS_OVAL,
    "trapezoid": types.PadStackShape.PSS_TRAPEZOID,
    "roundrect": types.PadStackShape.PSS_ROUNDRECT,
    "chamfered_rect": types.PadStackShape.PSS_CHAMFEREDRECT,
    "custom": types.PadStackShape.PSS_CUSTOM,
}
_STROKES = {
    "default": enums.StrokeLineStyle.SLS_DEFAULT,
    "solid": enums.StrokeLineStyle.SLS_SOLID,
    "dash": enums.StrokeLineStyle.SLS_DASH,
    "dot": enums.StrokeLineStyle.SLS_DOT,
    "dash_dot": enums.StrokeLineStyle.SLS_DASHDOT,
    "dash_dot_dot": enums.StrokeLineStyle.SLS_DASHDOTDOT,
}
_PLAIN_FILLS = (None, "yes", "no", "solid", "none")
_OPPOSITE = {
    enums.HorizontalAlignment.HA_LEFT: enums.HorizontalAlignment.HA_RIGHT,
    enums.HorizontalAlignment.HA_RIGHT: enums.HorizontalAlignment.HA_LEFT,
    enums.VerticalAlignment.VA_TOP: enums.VerticalAlignment.VA_BOTTOM,
    enums.VerticalAlignment.VA_BOTTOM: enums.VerticalAlignment.VA_TOP,
}
_FIELDS = {
    "Reference": "reference_field",
    "Value": "value_field",
    "Datasheet": "datasheet_field",
    "Description": "description_field",
}


def _set_xy(vector: Any, point: Point) -> None:
    vector.x_nm, vector.y_nm = to_nm(point[0]), to_nm(point[1])


def _xy(vector: Any) -> Point:
    return vector.x_nm / 1e6, vector.y_nm / 1e6


def _lock(locked: bool) -> base.LockedState.ValueType:
    return base.LockedState.LS_LOCKED if locked else base.LockedState.LS_UNLOCKED


# What the API leaves out ------------------------------------------------------------------------


def lost_by_api(footprint: Node, version: tuple[int, ...] | None) -> str | None:
    """What a KiCad of this version would lose when it is sent this footprint (A-PCB-22)."""
    release = version or (0,)
    heads = {n.head for n in footprint.nodes()}
    pads = list(footprint.find_all("pad"))
    embedded = footprint.find("embedded_files")
    old_paths = release[0] < 10 and heads & {"path", "sheetname", "sheetfile"}
    checks: tuple[tuple[bool, str], ...] = (
        ("units" in heads and release < (10, 0, 8), "its pad-to-unit map"),
        ("component_classes" in heads, "its component class"),
        ("group" in heads, "its groups"),
        ("variant" in heads and release < (10, 0, 7), "its design variants"),
        (
            embedded is not None and any(embedded.nodes()) and release < (10, 0, 7),
            "its embedded files",
        ),
        (bool(heads & {"dimension", "point", "barcode", "image", "table"}), "its annotations"),
        (bool(old_paths), "its link to the schematic"),
        (
            field_node(footprint, FOOTPRINT_FILTERS) is not None and release < (9, 0, 7),
            "its symbol's footprint filters",
        ),
        (release[0] < 10 and _has_custom_fields(footprint), "its custom fields"),
        (release[0] < 10 and _has_slots(footprint), "the shape of its slotted holes"),
        (release[0] < 10 and "allow_soldermask_bridges" in _attr(footprint), "its attributes"),
        (
            any(p.find("property") is not None for p in pads),
            "the fabrication property of its pads",
        ),
        (
            any(is_yes(t, "enabled") for p in pads for t in p.find_all("teardrops")),
            "the teardrops of its pads",
        ),
        (
            any(
                n.value_of("fill") not in (None, "yes", "no", "solid", "none")
                for n in _shapes(footprint)
            ),
            "a hatched fill",
        ),
    )
    return next((what for applies, what in checks if applies), None)


def changed_by_api(footprint: Node) -> list[str]:
    """Cosmetic details that KiCad 9 and 10 do not keep when they are sent a footprint."""
    strokes = any(
        (s := n.find("stroke")) and s.value_of("type") == "default" for n in _shapes(footprint)
    )
    checks = (
        (strokes, "default line styles become solid"),
        (footprint.find("fp_text_box") is not None, "text boxes get default margins and borders"),
    )
    return [what for applies, what in checks if applies]


def _has_custom_fields(footprint: Node) -> bool:
    return bool(fields_of(footprint).keys() - _FIELDS.keys())


def _has_slots(footprint: Node) -> bool:
    pads = footprint.find_all("pad")
    return any("oval" in words_of(drill) for pad in pads for drill in pad.find_all("drill"))


def _attr(footprint: Node) -> list[str]:
    return words_of(footprint.find("attr"))


def _shapes(footprint: Node) -> list[Node]:
    return [n for n in footprint.nodes() if f"gr_{n.head[3:]}" in KINDS and "text" not in n.head]


# Changing KiCad's message -----------------------------------------------------------------------


def fill(message: Any, facts: Facts) -> None:
    """Put changed facts into KiCad's message for a placed footprint."""
    # KiCad 9 sends the overrides in one place and reads them from another.
    if message.definition.HasField("overrides") and not message.HasField("overrides"):
        message.overrides.CopyFrom(message.definition.overrides)
    if "position" in facts or "rotation" in facts:
        position = facts.get("position", _xy(message.position))
        rotation = facts.get("rotation", message.orientation.value_degrees)
        _place(message, position, rotation)
    if "locked" in facts:
        message.locked = _lock(facts["locked"])
    if "attributes" in facts:
        _fill_attributes(message, facts["attributes"])
    if "overrides" in facts:
        _fill_overrides(message, facts["overrides"])
    if "jumpers" in facts:
        _fill_jumpers(message, facts["jumpers"])
    if "fields" in facts:
        _fill_fields(message, facts["fields"])
    if "texts" in facts:
        _fill_texts(message, facts["texts"])


def _place(message: Any, position: Point, rotation: float) -> None:
    old = _xy(message.position)
    delta = normal_angle(rotation - message.orientation.value_degrees)

    def moved(vector: Any) -> None:
        x, y = rotate((vector.x_nm / 1e6 - old[0], vector.y_nm / 1e6 - old[1]), delta)
        _set_xy(vector, (position[0] + x, position[1] + y))

    for name in _FIELDS.values():
        _move_text(getattr(message, name).text.text, moved, delta)
    for packed in message.definition.items:
        item = _unpack(packed)
        if isinstance(item, types.Field):
            _move_text(item.text.text, moved, delta)
        elif isinstance(item, types.BoardText):
            _move_text(item.text, moved, delta)
        elif isinstance(item, types.Pad):
            moved(item.position)
            angle = item.pad_stack.angle
            angle.value_degrees = normal_angle(angle.value_degrees + delta) % 360
        elif isinstance(item, types.BoardTextBox):
            moved(item.textbox.top_left)
            moved(item.textbox.bottom_right)
            turn = item.textbox.attributes.angle
            turn.value_degrees = normal_angle(turn.value_degrees + delta) % 360
        elif isinstance(item, types.BoardGraphicShape):
            _move_shape(item.shape, moved, delta)
        elif isinstance(item, types.Zone):
            _move_points(item.outline, moved)
            _move_points(item.filled_polygons, moved)
        packed.Pack(item)
    _set_xy(message.position, position)
    message.orientation.value_degrees = normal_angle(rotation)


def _unpack(packed: AnyMessage) -> Message:
    item: Message = getattr(types, packed.TypeName().rpartition(".")[2])()
    packed.Unpack(item)
    return item


def _move_text(text: Any, moved: Callable[[Any], None], delta: float) -> None:
    moved(text.position)
    attributes = text.attributes
    angle = round(attributes.angle.value_degrees + delta, 6) % 360
    if delta and angle >= 180 and attributes.keep_upright:
        angle -= 180
        for name in ("horizontal_alignment", "vertical_alignment"):
            value = getattr(attributes, name)
            setattr(attributes, name, _OPPOSITE.get(value, value))
    attributes.angle.value_degrees = angle


def _move_points(message: Any, moved: Callable[[Any], None]) -> None:
    """Move every position inside a shape or an outline."""
    if isinstance(message, base.Vector2):
        moved(message)
        return
    for field, value in message.ListFields():
        if field.name in ("attributes", "corner_radius") or field.message_type is None:
            continue
        for part in [value] if isinstance(value, Message) else value:
            if isinstance(part, Message):
                _move_points(part, moved)


def _move_shape(shape: Any, moved: Callable[[Any], None], delta: float) -> None:
    for geometry in ("segment", "arc", "circle", "bezier", "rectangle"):
        if shape.HasField(geometry):
            # A point at the very origin is sent without values, so name every point.
            for field in getattr(shape, geometry).DESCRIPTOR.fields:
                if field.message_type is base.Vector2.DESCRIPTOR:
                    getattr(getattr(shape, geometry), field.name).SetInParent()
    if shape.HasField("rectangle") and delta % 90:
        box = shape.rectangle
        (x0, y0), (x1, y1) = _xy(box.top_left), _xy(box.bottom_right)
        _set_corners(shape, [(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
    _move_points(shape, moved)


def _set_corners(shape: Any, corners: list[Point]) -> None:
    shape.polygon.Clear()
    outline = shape.polygon.polygons.add().outline
    outline.closed = True
    for corner in corners:
        _set_xy(outline.nodes.add().point, corner)


def _fill_attributes(message: Any, wanted: Facts) -> None:
    message.attributes.mounting_style = _MOUNTING[wanted["mounting_type"]]
    for flag in FLAGS:
        setattr(message.attributes, _FLAG_FIELDS[flag], wanted[flag])


def _fill_overrides(message: Any, wanted: Facts) -> None:
    for target in (message.overrides, message.definition.overrides):
        target.Clear()
        if wanted["clearance"] is not None:
            target.copper_clearance.value_nm = to_nm(wanted["clearance"])
        if wanted["solder_mask_margin"] is not None:
            target.solder_mask.solder_mask_margin.value_nm = to_nm(wanted["solder_mask_margin"])
        if wanted["paste_margin"] is not None:
            target.solder_paste.solder_paste_margin.value_nm = to_nm(wanted["paste_margin"])
        if wanted["paste_ratio"] is not None:
            target.solder_paste.solder_paste_margin_ratio.value = wanted["paste_ratio"]
        target.zone_connection = _CONNECTIONS[wanted["zone_connection"]]


def _fill_jumpers(message: Any, wanted: Facts) -> None:
    jumpers = message.definition.jumpers
    jumpers.Clear()
    jumpers.duplicate_names_are_jumpered = wanted["duplicate_pad_numbers"]
    for group in wanted["groups"]:
        jumpers.groups.add().pad_names.extend(group)


def _fill_fields(message: Any, wanted: dict[str, Facts]) -> None:
    left = dict(wanted)
    kept: list[Message] = []
    for packed in message.definition.items:
        item = _unpack(packed)
        if isinstance(item, types.Field):
            if item.name not in left:
                continue
            _fill_field(item, left.pop(item.name))
        kept.append(item)
    for name, attribute in _FIELDS.items():
        if name in left:
            _fill_field(getattr(message, attribute), left.pop(name))
    # KiCad 10 numbers all user fields 0; KiCad 9 counts them after the five standard ones.
    modern = message.reference_field.id.id == 1
    for name, facts in left.items():
        number = 0 if modern else 5 + sum(isinstance(i, types.Field) for i in kept)
        item = types.Field(name=name)
        item.id.id = number
        item.text.id.value = new_uuid()
        item.text.text.attributes.line_spacing = 1
        item.text.text.attributes.keep_upright = True
        _fill_field(item, facts)
        kept.append(item)
    del message.definition.items[:]
    for item in kept:
        message.definition.items.add().Pack(item)


def _fill_texts(message: Any, wanted: dict[str, Facts]) -> None:
    """The footprint's own texts, by UUID."""
    for packed in message.definition.items:
        item = _unpack(packed)
        if isinstance(item, types.BoardText) and item.id.value in wanted:
            _fill_board_text(item, wanted[item.id.value])
            packed.Pack(item)


def _fill_field(field: Any, facts: Facts) -> None:
    field.visible = facts["visible"]
    _fill_board_text(field.text, facts)


def _fill_board_text(board_text: Any, facts: Facts) -> None:
    text, attributes = board_text.text, board_text.text.attributes
    text.text = facts["value"]
    _set_xy(text.position, facts["position"])
    attributes.angle.value_degrees = facts["rotation"]
    attributes.visible = facts["visible"]
    board_text.layer = layer_to_ipc(facts["layer"])
    if attributes.size.y_nm != to_nm(facts["size"]):
        _set_xy(attributes.size, (facts["size"], facts["size"]))
    attributes.stroke_width.value_nm = to_nm(facts["thickness"])
    attributes.mirrored = facts["mirrored"]
    attributes.horizontal_alignment = enums.HorizontalAlignment.Value(
        f"HA_{facts['justify'][0].upper()}"
    )
    attributes.vertical_alignment = enums.VerticalAlignment.Value(
        f"VA_{facts['justify'][1].upper()}"
    )


# A complete message -----------------------------------------------------------------------------


def build_message(footprint: Node, facts: Facts, board: BoardDoc) -> Message:
    """KiCad's message for a footprint that is not on its board yet."""
    modern = (board.info.major or 10) >= 10
    message: Any = types.FootprintInstance()
    message.id.value = item_id(footprint) or ""
    _set_xy(message.position, facts["position"])
    message.orientation.value_degrees = facts["rotation"]
    message.layer = layer_to_ipc(facts["layer"])
    message.locked = _lock(facts["locked"])
    definition = message.definition
    nickname, _, name = facts["footprint"].rpartition(":")
    definition.id.library_nickname, definition.id.entry_name = nickname, name
    definition.attributes.description = footprint.value_of("descr") or ""
    definition.attributes.keywords = footprint.value_of("tags") or ""
    _fill_attributes(message, facts["attributes"])
    if "allow_soldermask_bridges" in _attr(footprint):
        message.attributes.allow_soldermask_bridges = True
    _fill_overrides(message, facts["overrides"])
    _fill_jumpers(message, facts["jumpers"])
    ties = footprint.find("net_tie_pad_groups")
    for group in ties.atoms() if ties is not None else ():
        pads = [number.strip() for number in group.value.split(",")]
        if not modern:  # KiCad 9 joins them with spaces and expects commas
            pads[:-1] = [f"{number}," for number in pads[:-1]]
        definition.net_ties.add().pad_number.extend(pads)
    for layer in words_of(footprint.find("private_layers")):
        definition.private_layers.append(layer_to_ipc(layer))
    for part in [p for p in (footprint.value_of("path") or "").split("/") if p]:
        message.symbol_path.path.add().value = part
    message.symbol_sheet_name = footprint.value_of("sheetname") or ""
    message.symbol_sheet_filename = footprint.value_of("sheetfile") or ""
    if (filters := field_node(footprint, FOOTPRINT_FILTERS)) is not None:
        message.symbol_footprint_filters = filters.get(1) or ""

    numbers = (1, 2, 4, 5) if modern else (0, 1, 3, 4)
    for (name, attribute), number in zip(_FIELDS.items(), numbers, strict=True):
        if (node := field_node(footprint, name)) is not None:
            _build_field(getattr(message, attribute), footprint, node, number)
    user = 0 if modern else 5
    for child in footprint.nodes():
        item = _build_item(footprint, child, board, user)
        if item is None:
            continue
        if isinstance(item, types.Field) and not modern:
            user += 1
        definition.items.add().Pack(item)
    return message


_SILENT = frozenset(
    {"layer", "uuid", "tstamp", "at", "descr", "tags", "attr", "path", "sheetname", "sheetfile"}
    | {"locked", "clearance", "solder_mask_margin", "solder_paste_margin", "zone_connect"}
    | {"solder_paste_margin_ratio", "solder_paste_ratio", "embedded_fonts", "private_layers"}
    | {"net_tie_pad_groups", "jumper_pad_groups", "duplicate_pad_numbers_are_jumpers"}
    | {"thermal_width", "thermal_gap", "autoplace_cost90", "autoplace_cost180", "tedit", "units"}
    | {"group", "point", "embedded_files", "version", "generator", "generator_version"}
)


def _build_item(footprint: Node, child: Node, board: BoardDoc, user: int) -> Message | None:
    if child.head == "property":
        if child.get(0) in _FIELDS or child.get(0) == FOOTPRINT_FILTERS:
            return None
        field = types.Field()
        _build_field(field, footprint, child, user)
        return field
    if child.head == "fp_text" and child.get(0) != "user":
        return None
    if child.head in ("fp_text", "fp_text_box"):
        return _build_text(footprint, child)
    if child.head == "pad":
        return _build_pad(footprint, child, board)
    if child.head == "model":
        return _build_model(child)
    if child.head == "zone" and child.find("keepout") is not None:
        return _build_rule_area(child)
    if f"gr_{child.head[3:]}" in KINDS and child.head.startswith("fp_"):
        return _build_shape(child, lambda p: to_board(footprint, p), rotation_of(footprint))
    if child.head in _SILENT:
        return None
    raise OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        f"KiCad's API cannot create this footprint, because it contains a {child.head}.",
        capability=f"ipc_footprint_{child.head}",
        hint="Close the board in KiCad and retry, or place the footprint in KiCad.",
    )


def _build_field(field: Any, footprint: Node, node: Node, number: int) -> None:
    field.id.id = number
    field.name = node.get(0) or ""
    if node.head == "fp_text":
        field.name = field.name.capitalize()
    field.text.CopyFrom(_build_text(footprint, node))
    field.visible = not is_yes(node, "hide")


def _build_text(footprint: Node, node: Node) -> Message:
    box = node.head == "fp_text_box"
    kind = KINDS["gr_text_box" if box else "gr_text"]
    facts = kind.read(node)
    if box:
        for name in ("start", "end"):
            facts[name] = to_board(footprint, facts[name])
    else:
        facts = {k: v for k, v in facts.items() if k not in ("start", "end", "border", "margins")}
        facts |= {
            "type": "text",
            "text": node.get(1) or "",
            "position": to_board(footprint, point_of(node, "at")),
            "rotation": rotation_of(node) % 360,
        }
    message: Any = types.BoardTextBox() if box else types.BoardText()
    message.id.value = item_id(node) or new_uuid()
    assert kind.fill is not None
    kind.fill(message, facts)
    attributes = (message.textbox if box else message.text).attributes
    attributes.multiline = True
    attributes.visible = not is_yes(node, "hide")
    attributes.keep_upright = not box and not is_yes(node, "unlocked")
    if box:
        turn = float(node.value_of("angle") or 0) + rotation_of(footprint)
        attributes.angle.value_degrees = turn % 360
    words = [a.raw for n in node.walk() if n.head == "justify" for a in n.atoms()]
    vertical = next((w for w in words if w in ("top", "bottom")), "center")
    attributes.vertical_alignment = enums.VerticalAlignment.Value(f"VA_{vertical.upper()}")
    size = next((n for n in node.walk() if n.head == "size"), None)
    if size is not None:
        height, width = size.get_float(0) or 1, size.get_float(1) or size.get_float(0) or 1
        _set_xy(attributes.size, (width, height))
    return message


def _build_shape(node: Node, board: Callable[[Point], Point], turn: float) -> Message:
    """A graphic, or a primitive of a custom pad when ``board`` changes nothing."""
    kind = KINDS[f"gr_{node.head[3:]}"]
    assert kind.fill is not None
    if node.value_of("fill") not in _PLAIN_FILLS:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad's API cannot create a hatched fill.",
            capability="ipc_hatched_fill",
            hint="Close the board in KiCad and retry.",
        )
    facts = kind.read(node)
    layer = facts.pop("layer")
    if kind.name == "rect" and turn % 90:
        (x0, y0), (x1, y1) = facts.pop("start"), facts.pop("end")
        kind = KINDS["gr_poly"]
        facts |= {"type": "poly", "points": [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]}
    for name in ("start", "mid", "end", "center"):
        if name in facts:
            facts[name] = board(facts[name])
    if "points" in facts:
        facts["points"] = [board(p) for p in facts["points"]]
    message: Any = types.BoardGraphicShape()
    message.id.value = item_id(node) or new_uuid()
    assert kind.fill is not None
    kind.fill(message, facts)
    message.layer = layer_to_ipc(layer or "F.Cu")
    stroke = node.find("stroke")
    style = stroke.value_of("type") if stroke is not None else "solid"
    message.shape.attributes.stroke.style = _STROKES.get(style or "", _STROKES["solid"])
    if facts["type"] == "rect" and (radius := node.value_of("radius")) is not None:
        message.shape.rectangle.corner_radius.value_nm = to_nm(float(radius))
    if facts["type"] == "poly" and any(n.head == "arc" for n in node.walk()):
        outline = message.shape.polygon.polygons[0].outline
        del outline.nodes[:]
        _add_outline(outline, node, board)
    return message


def _add_outline(outline: Any, node: Node, board: Callable[[Point], Point]) -> None:
    """The corners and arcs of the ``pts`` list."""
    outline.closed = True
    pts = node.find("pts")
    for part in pts.nodes() if pts is not None else ():
        if part.head == "arc":
            arc = outline.nodes.add().arc
            for name in ("start", "mid", "end"):
                _set_xy(getattr(arc, name), board(point_of(part, name)))
        else:
            _set_xy(
                outline.nodes.add().point,
                board((part.get_float(0) or 0.0, part.get_float(1) or 0.0)),
            )


def _build_pad(footprint: Node, pad: Node, board: BoardDoc) -> Message:
    message: Any = types.Pad()
    message.id.value = item_id(pad) or new_uuid()
    message.number = pad.get(0) or ""
    message.locked = _lock(is_locked(pad))
    kind = pad.get(1) or ""
    message.type = _PAD_TYPES[kind]
    message.net.name = board.net_of(pad) or ""
    _set_xy(message.position, to_board(footprint, point_of(pad, "at")))
    stack = message.pad_stack
    stack.angle.value_degrees = rotation_of(pad) % 360
    for layer in LAYER_IDS:
        if any(_covers(pattern, layer) for pattern in words_of(pad.find("layers"))):
            stack.layers.append(layer_to_ipc(layer))

    drill = pad.find("drill")
    stack.drill.start_layer, stack.drill.end_layer = layer_to_ipc("F.Cu"), layer_to_ipc("B.Cu")
    sizes = [float(a.raw) for a in drill.atoms() if a.raw != "oval"] if drill is not None else []
    if sizes:
        _set_xy(stack.drill.diameter, (sizes[0], sizes[-1]))
    oval = drill is not None and "oval" in words_of(drill)
    stack.drill.shape = types.DrillShape.DS_OBLONG if oval else types.DrillShape.DS_CIRCLE

    removal = types.UnconnectedLayerRemoval
    stack.unconnected_layer_removal = removal.ULR_KEEP
    if is_yes(pad, "remove_unused_layers"):
        keep_ends = is_yes(pad, "keep_end_layers")
        stack.unconnected_layer_removal = (
            removal.ULR_REMOVE_EXCEPT_START_AND_END if keep_ends else removal.ULR_REMOVE
        )
    padstack = pad.find("padstack")
    mode = (padstack.value_of("mode") if padstack is not None else None) or "normal"
    stack.type = types.PadStackType.Value(f"PST_{mode.upper()}")
    for layer, shape in copper_shapes(pad).items():
        _build_copper(stack.copper_layers.add(), shape, "In1.Cu" if layer == "Inner" else layer)

    for side in (stack.front_outer_layers, stack.back_outer_layers):
        side.solder_mask_mode = types.SolderMaskMode.SMM_FROM_DESIGN_RULES
        side.solder_paste_mode = types.SolderPasteMode.SPM_FROM_DESIGN_RULES
        if (margin := number_of(pad, "solder_mask_margin")) is not None:
            side.solder_mask_settings.solder_mask_margin.value_nm = to_nm(margin)
        if (margin := number_of(pad, "solder_paste_margin")) is not None:
            side.solder_paste_settings.solder_paste_margin.value_nm = to_nm(margin)
        if (ratio := number_of(pad, "solder_paste_margin_ratio")) is not None:
            side.solder_paste_settings.solder_paste_margin_ratio.value = ratio
    zone = stack.zone_settings
    connection = _CONNECTION_CODES.get(pad.value_of("zone_connect") or "", "inherit")
    zone.zone_connection = _CONNECTIONS[connection]
    angle = number_of(pad, "thermal_bridge_angle")
    if angle is None:
        shape = pad.get(2)
        angle = 45.0 if shape == "circle" else 90.0
        if shape == "custom":
            options = pad.find("options")
            anchor = options.value_of("anchor") if options is not None else None
            angle = 90.0 if anchor == "rect" else 45.0
    zone.thermal_spokes.angle.value_degrees = angle
    if (width := number_of(pad, "thermal_bridge_width")) is not None:
        zone.thermal_spokes.width.value_nm = to_nm(width)
    if (gap := number_of(pad, "thermal_gap")) is not None:
        zone.thermal_spokes.gap.value_nm = to_nm(gap)
    if (clearance := number_of(pad, "clearance")) is not None:
        message.copper_clearance_override.value_nm = to_nm(clearance)
    if (length := number_of(pad, "die_length")) is not None:
        message.pad_to_die_length.value_nm = to_nm(length)
    if (delay := number_of(pad, "die_delay")) is not None:
        message.pad_to_die_delay.value_as = round(delay * 1e6)
    for head, drilled in (
        ("backdrill", stack.secondary_drill),
        ("tertiary_drill", stack.tertiary_drill),
    ):
        if (node := pad.find(head)) is not None:
            diameter = number_of(node, "size") or 0
            _set_xy(drilled.diameter, (diameter, diameter))
            first, last = words_of(node.find("layers"))
            drilled.start_layer, drilled.end_layer = layer_to_ipc(first), layer_to_ipc(last)
    for side in ("front", "back"):
        if (node := pad.find(f"{side}_post_machining")) is not None:
            machined = getattr(stack, f"{side}_post_machining")
            machined.mode = types.ViaDrillPostMachiningMode.Value(
                f"VDPM_{(node.get(0) or '').upper()}"
            )
            machined.size = to_nm(number_of(node, "size") or 0)
            machined.depth = to_nm(number_of(node, "depth") or 0)
            machined.angle = round((number_of(node, "angle") or 0) * 10)
    return message


def _covers(pattern: str, layer: str) -> bool:
    side, _, rest = pattern.partition(".")
    own, _, kind = layer.partition(".")
    return rest == kind and (side in ("*", own) or (side == "F&B" and own in ("F", "B")))


def _build_copper(message: Any, shape: Facts, layer: str) -> None:
    message.layer = layer_to_ipc(layer)
    message.shape = _SHAPES[shape["shape"]]
    _set_xy(message.size, shape["size"])
    _set_xy(message.offset, shape["offset"])
    _set_xy(message.trapezoid_delta, shape["delta"])
    message.corner_rounding_ratio = shape["round_ratio"]
    message.chamfer_ratio = shape["chamfer_ratio"]
    for corner in shape["chamfer"]:
        setattr(message.chamfered_corners, corner, True)
    message.custom_anchor_shape = _SHAPES[shape["anchor"]]
    for primitive in shape["primitives"]:
        item: Any = _build_shape(primitive, lambda p: p, 0)
        item.layer = message.layer
        message.custom_shapes.append(item)


def _build_model(node: Node) -> Message:
    message: Any = types.Footprint3DModel()
    message.filename = node.get(0) or ""
    for name, head in (("offset", "offset"), ("scale", "scale"), ("rotation", "rotate")):
        target = getattr(message, name)
        target.x_nm, target.y_nm, target.z_nm = xyz_of(node, head)
    message.visible = not is_yes(node, "hide")
    opacity = number_of(node, "opacity")
    message.opacity = 1.0 if opacity is None else opacity
    return message


def _build_rule_area(node: Node) -> Message:
    message: Any = types.Zone()
    message.id.value = item_id(node) or new_uuid()
    message.type = types.ZoneType.ZT_RULE_AREA
    message.name = node.value_of("name") or ""
    message.locked = _lock(is_locked(node))
    patterns = words_of(node.find("layers")) or words_of(node.find("layer"))
    for layer in LAYER_IDS:
        if any(_covers(pattern, layer) for pattern in patterns):
            message.layers.append(layer_to_ipc(layer))
    for polygon in node.find_all("polygon"):
        _add_outline(message.outline.polygons.add().outline, polygon, lambda p: p)
    rules, keepout = message.rule_area_settings, node.find("keepout")
    assert keepout is not None
    for name, head in (
        ("tracks", "tracks"),
        ("vias", "vias"),
        ("pads", "pads"),
        ("copper", "copperpour"),
        ("footprints", "footprints"),
    ):
        setattr(rules, f"keepout_{name}", keepout.value_of(head) == "not_allowed")
    rules.placement_source_type = types.PlacementRuleSourceType.PRST_SHEET_NAME
    hatch = node.find("hatch")
    style = {"none": "SOLID", "full": "DIAGONAL_FULL"}.get(
        (hatch.get(0) if hatch is not None else None) or "", "DIAGONAL_EDGE"
    )
    message.border.style = types.ZoneBorderStyle.Value(f"ZBS_{style}")
    pitch = hatch.get_float(1) if hatch is not None else None
    message.border.pitch.value_nm = to_nm(pitch or 0.5)
    return message
