# SPDX-License-Identifier: Apache-2.0
"""What a footprint in a board file says, and how to move, turn and mirror it there.

In a board file the children of a footprint keep their positions in the footprint's own frame,
before its rotation. The angles of pads, fields and texts are absolute, and so are the outlines of
zones that belong to the footprint (A-PCB-09).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from ...errors import ErrorKind, OkmError
from ..libraries import is_hidden
from ..sexpr import Atom, Node, build, sym
from .geometry import Point, rotate, snap_point
from .items import Facts, is_locked, is_yes, item_id, point_of
from .layers import LayerTable, is_copper

#: The children whose angle includes the footprint's rotation.
_ANGLED = frozenset({"pad", "property", "fp_text"})
#: The children that keep board coordinates.
_ABSOLUTE = frozenset({"zone", "point", "dimension"})
#: Graphics that only have coordinates and a layer.
_SHAPES = frozenset({"fp_line", "fp_rect", "fp_arc", "fp_circle", "fp_poly", "fp_curve"})
_OPPOSITE = {"left": "right", "right": "left", "top": "bottom", "bottom": "top"}
_TWO_SIDED = frozenset({"Cu", "Adhes", "Paste", "Mask", "SilkS", "CrtYd", "Fab"})


def normal_angle(degrees: float) -> float:
    """Normalised to (-180, 180], as KiCad stores a footprint's rotation."""
    turned = round(degrees % 360, 6) % 360
    return turned - 360 if turned > 180 else turned


def rotation_of(node: Node) -> float:
    at = node.find("at")
    return (at.get_float(2) if at is not None else None) or 0.0


def to_board(footprint: Node, local: Point) -> Point:
    """A position in the footprint's frame as a board position."""
    x, y = rotate(local, rotation_of(footprint))
    ox, oy = point_of(footprint, "at")
    return ox + x, oy + y


def to_local(footprint: Node, position: Point) -> Point:
    ox, oy = point_of(footprint, "at")
    return rotate((position[0] - ox, position[1] - oy), -rotation_of(footprint))


def words_of(node: Node | None) -> list[str]:
    return [] if node is None else [a.value for a in node.atoms()]


def number_of(node: Node, head: str) -> float | None:
    child = node.find(head)
    return None if child is None else child.get_float(0)


# Transforms -------------------------------------------------------------------------------------


def _set_turn(node: Node, degrees: float) -> None:
    """Write the angle of an ``(at x y angle)`` child without touching the position."""
    at = node.find("at")
    assert at is not None
    if at.get(2) is None and not degrees:
        return
    at.set(2, degrees)


def _points(node: Node) -> Iterator[Node]:
    """Every coordinate list of an outline or a shape, at any depth."""
    for child in node.nodes():
        if child.head in ("xy", "start", "mid", "end", "center"):
            yield child
        elif child.head in ("pts", "arc", "polygon", "filled_polygon"):
            yield from _points(child)


def _change_points(node: Node, change: Callable[[Point], Point]) -> None:
    for point in _points(node):
        _put(point, change((point.get_float(0) or 0.0, point.get_float(1) or 0.0)))


def _put(node: Node, point: Point) -> None:
    for index, value in enumerate(snap_point(point)):
        node.set(index, value)


def _turned(text: Node, delta: float) -> None:
    """Turn a text. KiCad keeps it readable: from 180 degrees on it is anchored the other way.

    A field without a position, such as a hidden one, has nothing to turn.
    """
    if text.find("at") is None:
        return
    angle = round(rotation_of(text) + delta, 6) % 360
    if angle >= 180 and not is_yes(text, "unlocked"):
        angle -= 180
        effects = text.find("effects")
        justify = effects.find("justify") if effects is not None else None
        for i, word in enumerate(justify.atoms() if justify is not None else ()):
            assert justify is not None
            justify.set(i, _OPPOSITE.get(word.raw, word.raw))
    _set_turn(text, angle)


def place(footprint: Node, position: Point | None = None, rotation: float | None = None) -> None:
    """Move a footprint and set its rotation. Without ``rotation`` every angle keeps its text."""
    at = footprint.find("at") or footprint.append(build("at", 0, 0))
    old = point_of(footprint, "at")
    new = old if position is None else snap_point(position)
    delta = 0.0 if rotation is None else normal_angle(rotation - rotation_of(footprint))
    if new == old and not delta:
        return
    if delta % 90 and footprint.find("fp_text_box") is not None:
        # KiCad 10.0.6 stops responding when it opens a footprint text box at such an angle.
        why = "its text box only works at multiples of 90 degrees"
        raise cannot(footprint, "turn", "text_box_angle", why, "Use a multiple of 90 degrees.")

    def moved(p: Point) -> Point:
        x, y = rotate((p[0] - old[0], p[1] - old[1]), delta)
        return new[0] + x, new[1] + y

    for child in footprint.nodes():
        if child.head in _ABSOLUTE:
            if child.head == "dimension" and delta:
                raise cannot(footprint, "turn", "footprint_dimension", "it contains a dimension")
            parts = [child, *child.find_all("gr_text")]
            for spot in (n for part in parts if (n := part.find("at")) is not None):
                _put(spot, moved((spot.get_float(0) or 0.0, spot.get_float(1) or 0.0)))
            _change_points(child, moved)
        elif delta and child.head == "pad":
            _set_turn(child, round(rotation_of(child) + delta, 6))
        elif delta and child.head in _ANGLED:
            _turned(child, delta)
    _put(at, new)
    if delta:
        _set_turn(footprint, normal_angle(rotation_of(footprint) + delta))


def flip_layer(name: str, inner: int) -> str:
    """The layer on the other side of a board with ``inner`` inner copper layers."""
    side, _, rest = name.partition(".")
    if side in ("F", "B") and rest in _TWO_SIDED:
        return f"{'B' if side == 'F' else 'F'}.{rest}"
    if rest == "Cu" and side.startswith("In"):
        return f"In{inner + 1 - int(side[2:])}.Cu"
    return name


def flip_problem(footprint: Node, layers: LayerTable) -> tuple[str, str] | None:
    """Why :func:`flip` cannot mirror this footprint exactly, as a code and a reason."""
    if footprint.find("private_layers") is not None:
        return "private_layers", "it has private layers"
    if footprint.find("stackup") is not None:
        return "custom_stackup", "it has its own copper layers"
    for child in footprint.nodes():
        if child.head == "dimension" or child.head in ("image", "barcode", "table"):
            return f"footprint_{child.head}", f"it contains a {child.head}"
        if child.head.startswith("fp_") and child.head not in _SHAPES | {"fp_text", "fp_text_box"}:
            return "unknown_item", f"it contains a {child.head}"
        for name in _layer_names(child):
            if is_copper(name) and name.startswith("In") and name not in layers:
                return "layer_not_enabled", f"it uses {name}, which this board does not have"
    return None


def xyz_of(model: Node, head: str) -> tuple[float, float, float]:
    node = model.find(head)
    xyz = None if node is None else node.find("xyz")
    if xyz is None:
        return (1.0, 1.0, 1.0) if head == "scale" else (0.0, 0.0, 0.0)
    return xyz.get_float(0) or 0.0, xyz.get_float(1) or 0.0, xyz.get_float(2) or 0.0


def _layer_names(item: Node) -> list[str]:
    return [
        a.value
        for node in item.walk()
        if node.head in ("layer", "layers", "zone_layer_connections")
        for a in node.atoms()
    ]


def flip(footprint: Node, inner: int, *, text_box_angles: bool = True) -> None:
    """Move a footprint to the other side, mirrored about its own X axis as KiCad does.

    3D models keep their offset, scale and rotation: KiCad 10.0.6's flip leaves them as they
    are and mirrors the model when it draws a footprint on the back.

    Check :func:`flip_problem` first. The anchor stays where it is.
    """
    anchor_y = point_of(footprint, "at")[1]
    _set_turn(footprint, normal_angle(-rotation_of(footprint)))
    for node in footprint.walk():
        if node.head in ("layer", "layers", "zone_layer_connections"):
            for i, atom in enumerate(node.atoms()):
                node.set(i, flip_layer(atom.value, inner))

    def local(p: Point) -> Point:
        return p[0], -p[1]

    def absolute(p: Point) -> Point:
        return p[0], 2 * anchor_y - p[1]

    for child in footprint.nodes():
        mirror = absolute if child.head in _ABSOLUTE else local
        at = child.find("at")
        if at is not None:
            _put(at, mirror((at.get_float(0) or 0.0, at.get_float(1) or 0.0)))
        _change_points(child, mirror)
        if child.head == "pad":
            _flip_pad(child, local)
        elif child.head == "fp_arc":
            _swap_ends(child)
        elif child.head in ("property", "fp_text"):
            if at is not None:  # a field without a position passes through (A-PCB-09)
                _set_turn(child, round(180 - rotation_of(child), 6) % 360)
            _toggle_mirror(child)
        elif child.head == "fp_text_box":
            if text_box_angles:  # relative to the footprint; KiCad 9 leaves them alone
                turn = 180 - float(child.value_of("angle") or 0)
                _angle_after_corners(child, normal_angle(turn))
            _toggle_mirror(child)


def _angle_after_corners(box: Node, degrees: float) -> None:
    if box.find("angle") is not None:
        box.set_child("angle", degrees)
        return
    corners = box.find("margins") or box.find("end") or box.find("pts")
    assert corners is not None
    box.insert_after(corners, build("angle", degrees))


def _swap_ends(arc: Node) -> None:
    start, end = point_of(arc, "start"), point_of(arc, "end")
    for head, point in (("start", end), ("end", start)):
        node = arc.find(head)
        assert node is not None
        _put(node, point)


def _flip_pad(pad: Node, local: Callable[[Point], Point]) -> None:
    _set_turn(pad, normal_angle(-rotation_of(pad)) % 360)
    for node in pad.walk():
        if node.head == "offset":
            _put(node, local((node.get_float(0) or 0.0, node.get_float(1) or 0.0)))
        elif node.head == "rect_delta":
            # (height, width) differences: only the one across the mirror axis changes sides.
            node.set(1, -(node.get_float(1) or 0.0))
        elif node.head == "chamfer":
            for i, corner in enumerate(node.atoms()):
                vertical, _, side = corner.raw.partition("_")
                node.set(i, f"{_OPPOSITE[vertical]}_{side}")
        elif node.head == "primitives":
            for shape in node.nodes():
                _change_points(shape, local)
                if shape.head == "gr_arc":
                    _swap_ends(shape)


def _toggle_mirror(text: Node) -> None:
    """Text on a two-sided layer reads mirrored on the back. Its layer is already the new one."""
    layer = text.value_of("layer") or ""
    if flip_layer(layer, 0) == layer:
        return
    effects = text.find("effects") or text.append(build("effects"))
    justify = effects.find("justify")
    mirrored = (
        None if justify is None else next((a for a in justify.atoms() if a.raw == "mirror"), None)
    )
    if justify is None:
        effects.append(build("justify", sym("mirror")))
    elif mirrored is None:
        justify.insert(len(justify.children), sym("mirror"))
    elif len(justify.atoms()) == 1:
        effects.remove(justify)
    else:
        justify.remove(mirrored)


def cannot(footprint: Node, verb: str, code: str, why: str, hint: str | None = None) -> OkmError:
    name = reference_of(footprint) or "The footprint"
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        f"Cannot {verb} {name}, because {why}. Nothing was changed.",
        reason=code,
        hint=hint or f"Open the board in KiCad and {verb} it there.",
        operation=verb,
        reasons=[
            {
                "code": code,
                "message": why,
                "uuid": item_id(footprint),
                "reference": name,
                "kind": "footprint",
            }
        ],
    )


# Content ----------------------------------------------------------------------------------------

#: Inclusion flags, as tools name them and as the file does, apart from ``board_only``.
FLAGS = (
    "exclude_from_pos_files",
    "exclude_from_bom",
    "board_only",
    "dnp",
    "allow_missing_courtyard",
)
CONNECTIONS = {"none": 0, "thermal": 1, "solid": 2}
#: The symbol's footprint filters, which KiCad keeps as a property without a layer or a position.
#: It is not a field: KiCad's API carries it as ``symbol_footprint_filters``.
FOOTPRINT_FILTERS = "ki_fp_filters"


def field_node(footprint: Node, name: str) -> Node | None:
    """A field by name. Boards from before KiCad 8 keep reference and value as texts."""
    found = next((p for p in footprint.find_all("property") if p.get(0) == name), None)
    if found is None and name in ("Reference", "Value"):
        kind = name.lower()
        found = next((t for t in footprint.find_all("fp_text") if t.get(0) == kind), None)
    return found


def field_value(footprint: Node, name: str) -> str:
    node = field_node(footprint, name)
    return (node.get(1) if node is not None else None) or ""


def reference_of(footprint: Node) -> str:
    return field_value(footprint, "Reference")


def _read_field(footprint: Node, node: Node) -> Facts:
    words = [a.raw for n in node.walk() if n.head == "justify" for a in n.atoms()]
    font = next((n for n in node.walk() if n.head == "font"), node)
    size = number_of(font, "size") or 1.0
    thickness = number_of(font, "thickness")
    if not thickness:
        thickness = round(size * (0.2 if is_yes(font, "bold") else 0.15), 6)
    return {
        "value": node.get(1) or "",
        "visible": not is_hidden(node),
        "position": to_board(footprint, point_of(node, "at")),
        "rotation": rotation_of(node) % 360,
        "layer": words_of(node.find("layer"))[0] if node.find("layer") is not None else "F.Fab",
        "size": size,
        "thickness": thickness,
        "mirrored": "mirror" in words,
        "justify": [
            next((w for w in words if w in ("left", "right")), "center"),
            next((w for w in words if w in ("top", "bottom")), "center"),
        ],
    }


def fields_of(footprint: Node) -> dict[str, Facts]:
    """Every field by name, with board positions. Reference and Value come first."""
    names = ["Reference", "Value", *(p.get(0) or "" for p in footprint.find_all("property"))]
    return {
        name: _read_field(footprint, node)
        for name in dict.fromkeys(names)
        if name != FOOTPRINT_FILTERS and (node := field_node(footprint, name)) is not None
    }


def user_text_nodes(footprint: Node) -> dict[str, Node]:
    """The footprint's own texts (``fp_text user``) by UUID, or ``#<n>`` in file order if none."""
    texts = [t for t in footprint.find_all("fp_text") if t.get(0) == "user"]
    return {item_id(text) or f"#{n}": text for n, text in enumerate(texts)}


def user_texts_of(footprint: Node) -> dict[str, Facts]:
    """The footprint's own texts with board positions, as fields are read."""
    return {key: _read_field(footprint, node) for key, node in user_text_nodes(footprint).items()}


def read_footprint(footprint: Node) -> Facts:
    """The facts that edits change and that are compared after an edit."""
    attr = words_of(footprint.find("attr"))
    mounting = next((w for w in attr if w in ("smd", "through_hole")), "unspecified")
    connect = number_of(footprint, "zone_connect")
    ratio = number_of(footprint, "solder_paste_margin_ratio")
    groups = footprint.find("jumper_pad_groups")
    return {
        "type": "footprint",
        "footprint": footprint.get(0) or "",
        "position": point_of(footprint, "at"),
        "rotation": normal_angle(rotation_of(footprint)),
        "layer": footprint.value_of("layer") or "F.Cu",
        "locked": is_locked(footprint),
        "attributes": {"mounting_type": mounting, **{flag: flag in attr for flag in FLAGS}},
        "overrides": {
            "clearance": number_of(footprint, "clearance"),
            "solder_mask_margin": number_of(footprint, "solder_mask_margin"),
            "paste_margin": number_of(footprint, "solder_paste_margin"),
            "paste_ratio": number_of(footprint, "solder_paste_ratio") if ratio is None else ratio,
            "zone_connection": next(
                (name for name, code in CONNECTIONS.items() if code == connect), "inherit"
            ),
        },
        "jumpers": {
            "duplicate_pad_numbers": is_yes(footprint, "duplicate_pad_numbers_are_jumpers"),
            "groups": [
                [pad.value for pad in group.children if isinstance(pad, Atom)]  # it has no head
                for group in (groups.nodes() if groups is not None else ())
            ],
        },
        "variants": variants_of(footprint),
        "symbol_link": [footprint.value_of(h) or "" for h in ("path", "sheetname", "sheetfile")],
        "fields": fields_of(footprint),
        "texts": user_texts_of(footprint),
        "pads": [
            {
                "number": pad.get(0) or "",
                "position": to_board(footprint, point_of(pad, "at")),
                "rotation": rotation_of(pad) % 360,
                "layers": sorted(words_of(pad.find("layers"))),
                "drill": _drill(pad),
            }
            for pad in sorted(footprint.find_all("pad"), key=_pad_order)
        ],
    }


#: The flags that a design variant can change.
VARIANT_FLAGS = ("dnp", "exclude_from_bom", "exclude_from_pos_files")


def variants_of(footprint: Node) -> dict[str, dict[str, bool]]:
    """The inclusion flags per design variant. A flag that is not stored is the base one."""
    attr = words_of(footprint.find("attr"))
    return {
        variant.value_of("name") or "": {
            flag: is_yes(variant, flag) if variant.find(flag) is not None else flag in attr
            for flag in VARIANT_FLAGS
        }
        for variant in footprint.find_all("variant")
    }


def _pad_order(pad: Node) -> tuple[Any, ...]:
    """An order that KiCad cannot change.

    It sorts pads that share a number by position when it writes them, and KiCad 10 gives the
    pads of a created footprint new ids. The odd offset keeps coordinates that differ by a
    rounded nanometre on the same side of the rounding step.
    """
    x, y = point_of(pad, "at")
    place = (round(x + 0.00037, 2), round(y + 0.00037, 2))
    return pad.get(0) or "", sorted(words_of(pad.find("layers"))), place, _drill(pad) or []


def _drill(pad: Node) -> list[Any] | None:
    drill = pad.find("drill")
    sizes = [float(w) for w in words_of(drill) if w != "oval"]
    return ["oval" in words_of(drill), sizes[0], sizes[-1]] if sizes else None


def copper_shapes(pad: Node) -> dict[str, Facts]:
    """The copper of a pad per layer of its padstack: ``F.Cu``, then ``Inner`` or layer names.

    A pad without a padstack has one shape, listed as ``F.Cu``, for all its copper layers.
    """
    drill = pad.find("drill")
    base = {
        "shape": pad.get(2) or "circle",
        "size": _size(pad) or (0.0, 0.0),
        "offset": point_of(drill, "offset") if drill is not None else (0.0, 0.0),
        "anchor": "circle",
        **_details(pad),
    }
    shapes = {"F.Cu": base}
    padstack = pad.find("padstack")
    for layer in padstack.find_all("layer") if padstack is not None else ():
        own = {**base, "offset": point_of(layer, "offset"), **_details(layer)}
        own["shape"] = layer.value_of("shape") or base["shape"]
        own["size"] = _size(layer) or base["size"]
        shapes[layer.get(0) or ""] = own
    for shape in shapes.values():
        if shape["shape"] == "roundrect" and shape["chamfer"]:
            shape["shape"] = "chamfered_rect"
    return shapes


def _size(node: Node) -> Point | None:
    size = node.find("size")
    if size is None:
        return None
    width = size.get_float(0) or 0.0
    return width, size.get_float(1, width) or 0.0


def _details(node: Node) -> Facts:
    delta, options, primitives = (node.find(h) for h in ("rect_delta", "options", "primitives"))
    round_ratio, chamfer_ratio = (
        number_of(node, "roundrect_rratio"),
        number_of(node, "chamfer_ratio"),
    )
    return {
        "round_ratio": 0.25 if round_ratio is None else round_ratio,
        "chamfer_ratio": 0.2 if chamfer_ratio is None else chamfer_ratio,
        "chamfer": words_of(node.find("chamfer")),
        "delta": (delta.get_float(0) or 0.0, delta.get_float(1) or 0.0) if delta else (0.0, 0.0),
        "anchor": (options.value_of("anchor") if options is not None else None) or "circle",
        "primitives": list(primitives.nodes()) if primitives is not None else [],
    }
