# SPDX-License-Identifier: Apache-2.0
"""Everything a pad of a placed footprint says, and the copper that is joined to it."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from ..footprint_items import OVERRIDE_TOKENS, PROPERTY_TOKENS
from ..sexpr import Node
from .contact import TOUCH_MM, CopperMap, PlacedPad, Stroke, gap
from .footprint_model import copper_shapes, normal_angle, number_of, rotation_of, words_of
from .geometry import Box
from .items import Facts, is_yes, item_id, point_of, points_of
from .model import BoardDoc

_ZONE = {"0": "none", "1": "thermal", "2": "solid"}
_TEARDROP = (
    ("best_length_ratio", 0.5),
    ("max_length", 1.0),
    ("best_width_ratio", 1.0),
    ("max_width", 2.0),
)
_PROPERTIES = {token: name for name, token in PROPERTY_TOKENS.items()}


def net_name(pad: Node) -> str:
    """The net as the pad names it: KiCad 9 writes a number before the name."""
    net = pad.find("net")
    return (net.get(1) or net.get(0) or "") if net is not None else ""


def fabrication_property(pad: Node) -> str | None:
    token = pad.value_of("property")
    if token is None:
        return None
    name = token.removeprefix("pad_prop_")
    return _PROPERTIES.get(name, name)


def hole_of(pad: Node) -> Facts | None:
    drill = pad.find("drill")
    sizes = [float(w) for w in words_of(drill) if w != "oval"]
    if drill is None or not sizes:
        return None
    return {
        "shape": "oval" if "oval" in words_of(drill) else "circle",
        "size": (sizes[0], sizes[-1]),
        "plated": pad.get(1) != "np_thru_hole",
    }


def teardrop_of(pad: Node) -> Facts | None:
    node = pad.find("teardrops")
    if node is None:
        return None
    found: Facts = {"enabled": is_yes(node, "enabled")}
    for name, default in _TEARDROP:
        value = number_of(node, name)
        found[name] = default if value is None else value
    found["curved"] = is_yes(node, "curved_edges") or bool(number_of(node, "curve_points"))
    found["allow_two_segments"] = is_yes(node, "allow_two_segments", True)
    found["prefer_zone_connection"] = is_yes(node, "prefer_zone_connections", True)
    return found


def _machining(pad: Node) -> Facts | None:
    found: Facts = {}
    for side in ("front", "back"):
        node = pad.find(f"{side}_post_machining")
        if node is not None:
            found[side] = {
                "mode": node.get(0) or "",
                "diameter": number_of(node, "size"),
                "depth": number_of(node, "depth") or None,
                "angle": number_of(node, "angle") or None,
            }
    return found or None


def _backdrill(pad: Node) -> Facts | None:
    found: Facts = {}
    for side, head in (("top", "backdrill"), ("bottom", "tertiary_drill")):
        node = pad.find(head)
        if node is not None:
            layers = words_of(node.find("layers"))
            cut = layers[-1] if layers else None
            found[side] = {"diameter": number_of(node, "size"), "must_cut_layer": cut}
    return found or None


def removal_of(pad: Node) -> str:
    if not is_yes(pad, "remove_unused_layers"):
        return "keep_all"
    ends = is_yes(pad, "keep_end_layers")
    return "remove_except_start_end" if ends else "remove_all_unconnected"


def plain(node: Node) -> list[Any]:
    """A list without its layout or ids, as nested values."""
    parts: list[Any] = []
    for child in node.children:
        if isinstance(child, Node):
            parts += [plain(child)] if child.head not in ("uuid", "tstamp") else []
            continue
        try:
            parts.append(float(child.value))
        except ValueError:
            parts.append(child.value)
    return parts


def _primitive(node: Node) -> list[Any]:
    """One shape of a custom pad. KiCad may write the default fill and swap corners."""
    solid = node.value_of("fill", "yes" if node.head == "gr_poly" else "no") in ("yes", "solid")
    skipped = ["fill"]
    corners: list[float] = []
    if node.head == "gr_rect" and (
        box := Box.around([point_of(node, "start"), point_of(node, "end")])
    ):
        skipped += ["start", "end"]
        corners = [box.x_min, box.y_min, box.x_max, box.y_max]
    parts = [p for p in plain(node) if not (isinstance(p, list) and p[0] in skipped)]
    return [*parts, *corners, solid]


def _copper(shape: Facts) -> Facts:
    """One copper shape with only the details that its kind uses."""
    kind = shape["shape"]
    found = {name: shape[name] for name in ("shape", "size", "offset")}
    if kind in ("roundrect", "chamfered_rect"):
        found["roundrect_ratio"] = shape["round_ratio"]
    if kind == "chamfered_rect":
        corners = sorted(shape["chamfer"])
        found["chamfer"] = {"ratio": shape["chamfer_ratio"], "corners": corners}
    if kind == "trapezoid":
        found["trapezoid_delta"] = shape["delta"]
    if kind == "custom":
        found["anchor"] = shape["anchor"]
        found["primitives"] = [_primitive(p) for p in shape["primitives"]]
    return found


def read_pad(pad: Node) -> Facts:
    """All settings of a pad. Its position and shapes are in the frame of the footprint."""
    zone = pad.value_of("zone_connect")
    overrides = {name: number_of(pad, token) for name, token in OVERRIDE_TOKENS.items()}
    if overrides["paste_ratio"] is None:
        overrides["paste_ratio"] = number_of(pad, "solder_paste_ratio")  # its older name
    return {
        "number": pad.get(0) or "",
        "type": pad.get(1) or "",
        "position": point_of(pad, "at"),
        "rotation": normal_angle(rotation_of(pad)) % 360,
        "layers": sorted(words_of(pad.find("layers"))),
        "copper": {name: _copper(shape) for name, shape in copper_shapes(pad).items()},
        "hole": hole_of(pad),
        "net": net_name(pad),
        "fabrication_property": fabrication_property(pad),
        "die_length": number_of(pad, "die_length") or 0.0,
        "die_delay": number_of(pad, "die_delay") or 0.0,
        "zone_connection": _ZONE.get(zone or "", "inherit"),
        "overrides": overrides,
        "teardrop": teardrop_of(pad),
        "post_machining": _machining(pad),
        "backdrill": _backdrill(pad),
        "unconnected_layer_removal": removal_of(pad),
    }


def alike(a: Any, b: Any, tolerance: float = 5e-6) -> bool:
    """Equal, but for the last digits of turned positions, which KiCad rounds its own way."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return abs(a - b) <= tolerance
    if isinstance(a, dict) and isinstance(b, dict):
        mine, theirs = cast(Facts, a), cast(Facts, b)
        return mine.keys() == theirs.keys() and all(
            alike(v, theirs[k], tolerance) for k, v in mine.items()
        )
    if isinstance(a, list | tuple) and isinstance(b, list | tuple):
        mine_, theirs_ = cast(Sequence[Any], a), cast(Sequence[Any], b)
        return len(mine_) == len(theirs_) and all(
            alike(x, y, tolerance) for x, y in zip(mine_, theirs_, strict=True)
        )
    return a == b


def same_parts(a: Sequence[Any], b: Sequence[Any]) -> bool:
    """Whether two lists hold the same things in any order."""
    left = list(b)
    for part in a:
        match = next((i for i, other in enumerate(left) if alike(part, other)), None)
        if match is None:
            return False
        del left[match]
    return not left


def same_pads(a: Node, b: Node) -> bool:
    """Whether two footprints have the same pads, whatever their order and ids."""
    return same_parts(*([read_pad(pad) for pad in n.find_all("pad")] for n in (a, b)))


# Joined copper ----------------------------------------------------------------------------------


class Joined:
    """Finds the tracks, vias and zone fills of the same net that touch a pad."""

    def __init__(self, board: BoardDoc) -> None:
        self._board = board
        self._map = CopperMap(board)
        self._zones = [z for z in board.items() if z.head == "zone" and z.find("keepout") is None]

    def to(self, pad: PlacedPad) -> list[Node]:
        net = self._board.net_of(pad.node)
        shapes = {name: pad.shape(name) for name in pad.layers}
        box = Box.union(stroke.box for shape in shapes.values() for stroke in shape)
        if net is None or box is None:
            return []
        found = [
            other.node
            for other in self._map.near(box.grown(TOUCH_MM))
            if other.kind in ("track", "arc", "via")
            and net in other.nets
            and any(
                gap(shapes[name], other.shapes[name], TOUCH_MM) <= TOUCH_MM
                for name in shapes.keys() & other.shapes.keys()
            )
        ]
        for zone in self._zones:
            if self._board.net_of(zone) != net:
                continue
            for fill in zone.find_all("filled_polygon"):
                shape = shapes.get(fill.value_of("layer") or "")
                points = tuple(points_of(fill))
                if shape and points and gap(shape, (Stroke(points, 0.0, True),), 1) <= TOUCH_MM:
                    found.append(zone)
                    break
        return found


def describe_joined(node: Node) -> dict[str, str]:
    kinds = {"segment": "track"}
    return {"kind": kinds.get(node.head, node.head), "uuid": item_id(node) or ""}
