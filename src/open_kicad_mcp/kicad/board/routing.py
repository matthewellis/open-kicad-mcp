# SPDX-License-Identifier: Apache-2.0
"""Tracks, arcs, vias and zones as board items, and the names of their nets and layers.

Importing this module registers the kinds ``track``, ``arc_track``, ``via`` and ``zone``. Make new
ones with :func:`create`; change existing ones with ``edit.update``; then call
``contact.refuse_contact`` so that nothing shorts two nets.

KiCad 9.0.6 and 10.0.6 accept some properties over their API and silently drop them: the free flag
and teardrops of a via, the mask opening of a track, and the lock, corner smoothing and hatch
smoothing of a zone. Here a live edit that asks for one of these, or that would lose one, is
refused. :func:`create` only warns about the free flag, which a via can do without.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from itertools import takewhile
from typing import Any

from kipy.proto.board import board_types_pb2 as pb
from kipy.proto.common.types import enums_pb2

from ...errors import ErrorKind, OkmError
from ..sexpr import Node, build, sym
from .access import BoardEdit
from .contact import expand_layers
from .geometry import Point, snap, snap_point, to_nm
from .items import (
    Facts,
    ItemKind,
    Version,
    _lock_state,  # pyright: ignore[reportPrivateUsage]
    _set_locked,  # pyright: ignore[reportPrivateUsage]
    _set_point,  # pyright: ignore[reportPrivateUsage]
    _set_xy,  # pyright: ignore[reportPrivateUsage]
    is_locked,
    is_yes,
    kind_of,
    point_of,
    points_of,
    register_kind,
)
from .layers import LayerTable, is_copper, layer_to_ipc
from .model import ITEM_HEADS, BoardDoc

Warn = Callable[[str, str], None]


# Names ------------------------------------------------------------------------------------------


def resolve_net(board: BoardDoc, name: str, warn: Warn | None = None, *, field: str = "net") -> str:
    """The board's net called ``name``, or ``/name`` when only that exists (A-RTE-01)."""
    known = board.net_names()
    if name in known:
        return name
    local = f"/{name}"
    if name and local in known:
        if warn is not None:
            warn("net_resolved", f"There is no net {name}; {local} was used.")
        return local
    # A leading "/" comes and goes when a schematic is split into sheets, so it is not compared.
    bare = name.lower().lstrip("/")
    close = sorted(n for n in known if bare and bare in n.lower().lstrip("/"))[:5]
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The board has no net {name!r}.",
        what="net",
        name=name,
        field=field,
        candidates=close or None,
        hint=f"Did you mean {' or '.join(close[:3])}?" if close else None,
    )


def copper_layer(board: BoardDoc, raw: str, *, field: str = "layer") -> str:
    """The canonical name of an enabled copper layer."""
    name = board.layers.resolve(raw, field=field)
    if not is_copper(name):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{raw} is not a copper layer.",
            reason="not_copper",
            field=field,
            value=raw,
        )
    return name


def layer_label(layers: LayerTable, name: str) -> str | None:
    """The board's own name for a layer, when it differs from KiCad's."""
    shown = next((layer.display_name for layer in layers if layer.name == name), name)
    return None if shown == name else shown


# Nets of items ----------------------------------------------------------------------------------


def _root(node: Node) -> Node:
    while node.parent is not None:
        node = node.parent
    return node


def _net_rows(node: Node) -> dict[str, str] | None:
    """Number -> name on a KiCad 9 board, None where nets have no numbers."""
    if node.parent is None:
        return None
    # KiCad only knows a number that comes before its first use, so the items need no search.
    header = takewhile(lambda n: n.head not in ITEM_HEADS, _root(node).nodes())
    rows = [n for n in header if n.head == "net"]
    return {n.get(0) or "": n.get(1) or "" for n in rows} if rows else None


def _read_net(node: Node) -> str | None:
    net = node.find("net")
    if net is None:
        return None
    value, rows = net.get(0) or "", _net_rows(node)
    return (rows.get(value, value) if rows is not None else value) or None


def _write_net(node: Node, name: str | None) -> None:
    rows = _net_rows(node)
    if rows is None:
        if name:
            node.set_child("net", name)
        elif (old := node.find("net")) is not None:
            node.remove(old)
        return
    number = next((n for n, known in rows.items() if known == (name or "")), None)
    if number is None:
        raise AssertionError(f"net {name!r} must be resolved before it is used")
    node.set_child("net", int(number))
    if node.head == "zone":
        node.set_child("net_name", name or "")


def create(edit: BoardEdit, name: str, facts: Facts, warn: Warn | None = None) -> Node:
    """Add a track, arc, via or zone. Its nets and layers must be resolved already."""
    if edit.live:
        facts = _for_api(name, facts, warn)
    return edit.create(name, facts)


def update(edit: BoardEdit, node: Node, facts: Facts, warn: Warn | None = None) -> None:
    """Change an item, with the same checks as :func:`create`."""
    edit.update(node, _for_api(kind_of(node).name, facts, warn) if edit.live else facts)


def _for_api(name: str, facts: Facts, warn: Warn | None) -> Facts:
    """Refuse what KiCad's API drops without an error, except the free flag, which is a default."""
    smoothed = (facts.get("hatch") or {}).get("smoothing_level")
    for asked, what, capability in (
        (facts.get("solder_mask_margin") is not None, "a track's mask opening", "ipc_track_mask"),
        (facts.get("teardrop"), "a via's teardrop settings", "ipc_pad_teardrop"),
        (name == "zone" and facts.get("locked"), "a zone's lock", "ipc_zone_lock"),
        (facts.get("corner_smoothing", "none") != "none", "corner smoothing", "ipc_zone_smoothing"),
        (smoothed, "hatch smoothing", "ipc_zone_smoothing"),
    ):
        if asked:
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                f"KiCad's API drops {what}, so it cannot be set while KiCad has the board open.",
                hint="Close the board in KiCad and retry.",
                capability=capability,
            )
    if facts.get("free") and warn is not None:
        warn(
            "free_flag_not_set",
            "KiCad's API drops the free-via flag, so the via was added without it.",
        )
    return {**facts, "free": False} if "free" in facts else facts


def _drop(node: Node, *heads: str) -> None:
    for old in [n for n in node.nodes() if n.head in heads]:
        node.remove(old)


def _mm(node: Node | None, head: str, default: float = 0.0) -> float:
    return float((node.value_of(head) if node is not None else None) or default)


# Tracks and arcs --------------------------------------------------------------------------------


def _read_track(node: Node) -> Facts:
    rows = node.find("layers")
    layers = [a.value for a in rows.atoms()] if rows is not None else [node.value_of("layer") or ""]
    opened = any(layer.endswith(".Mask") for layer in layers)
    facts: Facts = {
        "type": "arc" if node.head == "arc" else "track",
        "start": point_of(node, "start"),
        "end": point_of(node, "end"),
        "width": _mm(node, "width"),
        "layer": layers[0],
        "net": _read_net(node),
        "locked": is_locked(node),
        "solder_mask_margin": _mm(node, "solder_mask_margin") if opened else None,
    }
    if node.head == "arc":
        facts["mid"] = point_of(node, "mid")
    return facts


def _write_track(node: Node, facts: Facts) -> None:
    for name in ("start", "mid", "end"):
        if name in facts:
            _set_point(node, name, facts[name])
    if "width" in facts:
        node.set_child("width", snap(facts["width"]))
    if "layer" in facts or "solder_mask_margin" in facts:
        now = {**_read_track(node), **facts}
        _drop(node, "layer", "layers", "solder_mask_margin")
        if now.get("solder_mask_margin") is None:
            node.append(build("layer", now["layer"]))
        else:
            node.append(build("layers", now["layer"], now["layer"].replace(".Cu", ".Mask")))
            node.append(build("solder_mask_margin", snap(now["solder_mask_margin"])))
    if "net" in facts:
        _write_net(node, facts["net"])
    if "locked" in facts:
        _set_locked(node, facts["locked"])


def _fill_track(message: Any, facts: Facts) -> None:
    for name in ("start", "mid", "end"):
        if name in facts:
            _set_xy(getattr(message, name), facts[name])
    if "width" in facts:
        message.width.value_nm = to_nm(facts["width"])
    if "layer" in facts:
        message.layer = layer_to_ipc(facts["layer"])
    if "net" in facts:
        message.net.Clear()
        message.net.name = facts["net"] or ""
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])


_TRACK_FACTS = frozenset({"start", "end", "width", "layer", "net", "solder_mask_margin"})


def _track_kind(name: str, head: str, extra: set[str], message: Any, object_type: int) -> ItemKind:
    facts = _TRACK_FACTS | extra
    return register_kind(
        ItemKind(
            name,
            head,
            read=_read_track,
            write=_write_track,
            writable=facts | {"locked"},
            message=message,
            object_type=object_type,
            fill=_fill_track,
            lost_by_api=lambda n, _: "its solder mask opening" if n.find("layers") else None,
            geometry=facts,
        )
    )


TRACK = _track_kind("track", "segment", set(), pb.Track, enums_pb2.KOT_PCB_TRACE)
#: Track arcs are ``arc`` in the file; the name ``arc`` belongs to the graphic.
ARC = _track_kind("arc_track", "arc", {"mid"}, pb.Arc, enums_pb2.KOT_PCB_ARC)


# Vias -------------------------------------------------------------------------------------------

_PROTECTED_SIDES = ("tenting", "covering", "plugging")
_PROTECTED = ("filling", "capping")
Flag = bool | str


def _flag(node: Node | None, head: str) -> Flag:
    """``yes``, ``no`` or the board's default."""
    value = node.value_of(head) if node is not None else None
    return {"yes": True, "no": False}.get(value or "", "default")


def _read_protection(node: Node) -> Facts | None:
    facts: Facts = {}
    for name in _PROTECTED_SIDES:
        child = node.find(name)
        words = {a.raw for a in child.atoms()} if child is not None else set[str]()
        if words:  # KiCad 9: the tented sides, or "none"
            facts[name] = {side: side in words for side in ("front", "back")}
        else:
            facts[name] = {side: _flag(child, side) for side in ("front", "back")}
    facts |= {name: _flag(node, name) for name in _PROTECTED}
    return facts if any(node.find(n) for n in (*_PROTECTED_SIDES, *_PROTECTED)) else None


def _write_protection(node: Node, facts: Facts | None) -> None:
    _drop(node, *_PROTECTED_SIDES, *_PROTECTED)

    def word(flag: Flag) -> Any:
        return sym("none") if flag == "default" else flag

    for name in _PROTECTED_SIDES:
        sides = (facts or {}).get(name, {})
        if any(flag != "default" for flag in sides.values()):
            node.append(build(name, *(build(side, word(flag)) for side, flag in sides.items())))
    for name in _PROTECTED:
        if (facts or {}).get(name, "default") != "default":
            node.append(build(name, word((facts or {})[name])))


def _read_padstack(node: Node, diameter: float) -> Facts | None:
    stack = node.find("padstack")
    if stack is None:
        return None
    mode = stack.value_of("mode") or "custom"
    sizes = {row.get(0) or "": _mm(row, "size") for row in stack.find_all("layer")}
    if mode == "front_inner_back":
        sides = {"inner": sizes.get("Inner"), "back": sizes.get("B.Cu")}
        return {
            "mode": mode,
            "diameters": {"front": diameter, **{k: v or diameter for k, v in sides.items()}},
        }
    return {"mode": mode, "diameters": {"F.Cu": diameter, **sizes}}


def _write_padstack(node: Node, facts: Facts | None) -> None:
    _drop(node, "padstack")
    if facts is None:
        return
    names = {"inner": "Inner", "back": "B.Cu"}
    rows = [
        build("layer", names.get(layer, layer), build("size", snap(size)))
        for layer, size in facts["diameters"].items()
        if layer not in ("front", "F.Cu")
    ]
    node.append(build("padstack", build("mode", sym(facts["mode"])), *rows))


_MACHINED = {"front": "front_post_machining", "back": "back_post_machining"}


def _read_machining(node: Node) -> Facts | None:
    found: Facts = {}
    for side, head in _MACHINED.items():
        child = node.find(head)
        if child is not None and child.get(0):
            extra = "depth" if child.get(0) == "counterbore" else "angle"
            found[side] = {
                "mode": child.get(0),
                "diameter": _mm(child, "size"),
                extra: _mm(child, extra),
            }
    return found or None


def _write_machining(node: Node, facts: Facts | None) -> None:
    _drop(node, *_MACHINED.values())
    for side, cut in (facts or {}).items():
        extra = "depth" if cut["mode"] == "counterbore" else "angle"
        size = build("size", snap(cut["diameter"]))
        node.append(build(_MACHINED[side], sym(cut["mode"]), size, build(extra, cut[extra])))


def _read_backdrill(node: Node) -> Facts | None:
    """Each drilled side by the outer layer where its drill starts."""
    sides: dict[str, tuple[float, str]] = {}
    for head in ("backdrill", "tertiary_drill"):
        child = node.find(head)
        row = child.find("layers") if child is not None else None
        if row is not None and _mm(child, "size"):
            side = "bottom" if row.get(0) == "B.Cu" else "top"
            sides[side] = (_mm(child, "size"), row.get(1) or "")
    if not sides:
        return None
    return {
        "side": "both" if len(sides) == 2 else next(iter(sides)),
        "diameter": max(size for size, _ in sides.values()),
        "must_cut_layer": sides["top"][1] if "top" in sides else None,
        "must_cut_layer_bottom": sides["bottom"][1] if "bottom" in sides else None,
    }


def _write_backdrill(node: Node, facts: Facts | None) -> None:
    _drop(node, "backdrill", "tertiary_drill")
    for head, start, key in (
        ("backdrill", "B.Cu", "must_cut_layer_bottom"),
        ("tertiary_drill", "F.Cu", "must_cut_layer"),
    ):
        if facts is not None and facts.get(key):
            size = build("size", snap(facts["diameter"]))
            node.append(build(head, size, build("layers", start, facts[key])))


#: Teardrop fact -> file token and the value KiCad takes when the token is missing.
TEARDROP: dict[str, tuple[str, Any]] = {
    "enabled": ("enabled", False),
    "length_ratio": ("best_length_ratio", 0.5),
    "max_length": ("max_length", 1.0),
    "max_width_ratio": ("best_width_ratio", 1.0),
    "max_width": ("max_width", 2.0),
    "curved_edges": ("curved_edges", False),
    "track_width_ratio": ("filter_ratio", 0.9),
    "allow_two_segments": ("allow_two_segments", False),
    "prefer_zone_connection": ("prefer_zone_connections", False),
}


def _read_teardrop(node: Node) -> Facts | None:
    child = node.find("teardrops")
    if child is None:
        return None
    return {
        name: is_yes(child, token, default)
        if isinstance(default, bool)
        else _mm(child, token, default)
        for name, (token, default) in TEARDROP.items()
    }


def _write_teardrop(node: Node, facts: Facts | None) -> None:
    _drop(node, "teardrops")
    if facts is not None:
        new = {name: missing for name, (_, missing) in TEARDROP.items()}
        new |= {"allow_two_segments": True, "prefer_zone_connection": True}  # as in Board Setup
        rows = (build(TEARDROP[name][0], value) for name, value in (new | facts).items())
        node.append(build("teardrops", *rows))


_RINGS: dict[str, dict[str, bool]] = {
    "keep_all": {},
    "remove_unconnected": {"remove_unused_layers": True, "keep_end_layers": False},
    "keep_outer": {"remove_unused_layers": True, "keep_end_layers": True},
    "start_end_only": {"start_end_only": True},
}


def _read_via(node: Node) -> Facts:
    words = [a.raw for a in node.atoms()]
    row = node.find("layers")
    ends = [a.value for a in row.atoms()] if row is not None else []
    diameter = _mm(node, "size")
    rings = "keep_all"
    if is_yes(node, "start_end_only"):
        rings = "start_end_only"
    elif is_yes(node, "remove_unused_layers"):
        rings = "keep_outer" if is_yes(node, "keep_end_layers") else "remove_unconnected"
    return {
        "type": "via",
        "position": point_of(node, "at"),
        "diameter": diameter,
        "drill": _mm(node, "drill"),
        "start_layer": ends[0] if ends else "F.Cu",
        "end_layer": ends[-1] if ends else "B.Cu",
        "via_type": "micro"
        if "micro" in words
        else "blind_buried"
        if {"blind", "buried"} & set(words)
        else "through",
        "net": _read_net(node),
        "locked": is_locked(node),
        "free": is_yes(node, "free"),
        "padstack": _read_padstack(node, diameter),
        "unconnected_layer_removal": rings,
        "protection": _read_protection(node),
        "backdrill": _read_backdrill(node),
        "post_machining": _read_machining(node),
        "teardrop": _read_teardrop(node),
    }


def _write_via(node: Node, facts: Facts) -> None:
    if "via_type" in facts and facts["via_type"] != _read_via(node)["via_type"]:
        for old in [a for a in node.atoms() if a.raw in ("blind", "buried", "micro")]:
            node.remove(old)
        if facts["via_type"] != "through":
            # "blind" also stands for buried vias, in every format.
            node.insert(1, sym("micro" if facts["via_type"] == "micro" else "blind"))
    if "position" in facts:
        _set_point(node, "at", facts["position"])
    for name, head in (("diameter", "size"), ("drill", "drill")):
        if name in facts:
            node.set_child(head, snap(facts[name]))
    if "start_layer" in facts or "end_layer" in facts:
        now = {**_read_via(node), **facts}
        node.set_child("layers", now["start_layer"], now["end_layer"])
    if "unconnected_layer_removal" in facts:
        _drop(node, "remove_unused_layers", "keep_end_layers", "start_end_only")
        flags = _RINGS[facts["unconnected_layer_removal"]]
        for head, value in flags.items():
            node.append(build(head, value))
        if flags and node.find("zone_layer_connections") is None:
            node.append(build("zone_layer_connections"))
    if "net" in facts:
        _write_net(node, facts["net"])
    if "locked" in facts:
        _set_locked(node, facts["locked"])
    if "free" in facts:
        _drop(node, "free")
        if facts["free"]:
            node.append(build("free", True))
    for name, write in (
        ("padstack", _write_padstack),
        ("protection", _write_protection),
        ("backdrill", _write_backdrill),
        ("post_machining", _write_machining),
        ("teardrop", _write_teardrop),
    ):
        if name in facts:
            write(node, facts[name])


def _fill_drill(drill: Any, size: float, start: str, end: str) -> None:
    _set_xy(drill.diameter, (size, size))
    drill.start_layer, drill.end_layer = layer_to_ipc(start), layer_to_ipc(end)
    drill.shape = pb.DS_CIRCLE


def _fill_via(message: Any, facts: Facts) -> None:
    stack = message.pad_stack
    if "position" in facts:
        _set_xy(message.position, facts["position"])
    if "net" in facts:
        message.net.Clear()
        message.net.name = facts["net"] or ""
    if "locked" in facts:
        message.locked = _lock_state(facts["locked"])
    if "drill" in facts:  # with its layers, because all of them are geometry
        kinds = {"through": pb.VT_THROUGH, "blind_buried": pb.VT_BLIND_BURIED, "micro": pb.VT_MICRO}
        buried = facts["via_type"] == "blind_buried" and message.type in (pb.VT_BLIND, pb.VT_BURIED)
        if not buried:
            message.type = kinds[facts["via_type"]]
        ends = facts["start_layer"], facts["end_layer"]
        _fill_drill(stack.drill, facts["drill"], *ends)
        del stack.layers[:]
        stack.layers.extend(map(layer_to_ipc, ends))
        _fill_sizes(stack, facts["diameter"], facts["padstack"])
    if "unconnected_layer_removal" in facts:
        rings = pb.UnconnectedLayerRemoval
        stack.unconnected_layer_removal = {
            "keep_all": rings.ULR_KEEP,
            "remove_unconnected": rings.ULR_REMOVE,
            "keep_outer": rings.ULR_REMOVE_EXCEPT_START_AND_END,
            "start_end_only": rings.ULR_START_END_ONLY,
        }[facts["unconnected_layer_removal"]]
    if "protection" in facts:
        _fill_protection(stack, facts["protection"] or {})
    if "backdrill" in facts:
        for drill, start, key in (
            (stack.secondary_drill, "B.Cu", "must_cut_layer_bottom"),
            (stack.tertiary_drill, "F.Cu", "must_cut_layer"),
        ):
            drill.Clear()
            back: Facts = facts["backdrill"] or {}
            if back.get(key):
                _fill_drill(drill, back["diameter"], start, back[key])
    if "post_machining" in facts:
        for side, head in _MACHINED.items():
            cut, target = (facts["post_machining"] or {}).get(side), getattr(stack, head)
            target.Clear()
            modes = pb.ViaDrillPostMachiningMode
            target.mode = modes.VDPM_NOT_POST_MACHINED
            if cut:
                target.mode = modes.Value(f"VDPM_{cut['mode'].upper()}")
                target.size = to_nm(cut["diameter"])
                target.depth = to_nm(cut.get("depth", 0))
                target.angle = round(cut.get("angle", 0) * 10)


def _fill_sizes(stack: Any, diameter: float, padstack: Facts | None) -> None:
    modes = {"front_inner_back": pb.PST_FRONT_INNER_BACK, "custom": pb.PST_CUSTOM}
    stack.type = modes[padstack["mode"]] if padstack else pb.PST_NORMAL
    sizes = {"F.Cu": diameter}
    if padstack:
        names = {"front": "F.Cu", "inner": "In1.Cu", "back": "B.Cu"}
        for layer, size in padstack["diameters"].items():
            sizes[names.get(layer) or layer] = size
    del stack.copper_layers[:]
    for layer, size in sizes.items():
        row = stack.copper_layers.add()
        row.layer, row.shape = layer_to_ipc(layer), pb.PSS_CIRCLE
        _set_xy(row.size, (size, size))


def _fill_protection(stack: Any, facts: Facts) -> None:
    def pick(flag: Flag, default: Any, yes: Any, no: Any) -> Any:
        return default if flag == "default" else yes if flag else no

    for side in ("front", "back"):
        outer = getattr(stack, f"{side}_outer_layers")
        tent, cover, plug = (facts.get(name, {}).get(side, "default") for name in _PROTECTED_SIDES)
        outer.solder_mask_mode = pick(
            tent, pb.SMM_FROM_DESIGN_RULES, pb.SMM_MASKED, pb.SMM_UNMASKED
        )
        outer.covering_mode = pick(
            cover, pb.VCM_FROM_DESIGN_RULES, pb.VCM_COVERED, pb.VCM_UNCOVERED
        )
        outer.plugging_mode = pick(plug, pb.VPM_FROM_DESIGN_RULES, pb.VPM_PLUGGED, pb.VPM_UNPLUGGED)
    stack.drill.filled = pick(
        facts.get("filling", "default"), pb.VDFM_FROM_DESIGN_RULES, pb.VDFM_FILLED, pb.VDFM_UNFILLED
    )
    stack.drill.capped = pick(
        facts.get("capping", "default"), pb.VDCM_FROM_DESIGN_RULES, pb.VDCM_CAPPED, pb.VDCM_UNCAPPED
    )


def _via_loss(node: Node, _version: Version) -> str | None:
    if node.find("teardrops") is not None:
        return "its teardrop settings"
    return "its free-via flag" if is_yes(node, "free") else None


_VIA_SHAPE = frozenset(
    {"position", "diameter", "drill", "start_layer", "end_layer", "via_type", "padstack", "net"}
)
VIA = register_kind(
    ItemKind(
        "via",
        "via",
        read=_read_via,
        write=_write_via,
        writable=_VIA_SHAPE
        | {"locked", "free", "unconnected_layer_removal", "protection", "backdrill"}
        | {"post_machining", "teardrop"},
        message=pb.Via,
        object_type=enums_pb2.KOT_PCB_VIA,
        fill=_fill_via,
        lost_by_api=_via_loss,
        geometry=_VIA_SHAPE,
    )
)


# Zones ------------------------------------------------------------------------------------------

_KEEPOUT = {
    "copper_fill": ("copperpour", "keepout_copper"),
    "tracks": ("tracks", "keepout_tracks"),
    "vias": ("vias", "keepout_vias"),
    "pads": ("pads", "keepout_pads"),
    "footprints": ("footprints", "keepout_footprints"),
}
_SOURCES = {
    "sheet": ("sheetname", pb.PRST_SHEET_NAME),
    "component_class": ("component_class", pb.PRST_COMPONENT_CLASS),
    "group": ("group", pb.PRST_GROUP),
}
_CONNECTIONS = {
    "thermal": (None, pb.ZCS_THERMAL),
    "solid": ("yes", pb.ZCS_FULL),
    "none": ("no", pb.ZCS_NONE),
    "thermal_tht_only": ("thru_hole_only", pb.ZCS_PTH_THERMAL),
}
_ISLANDS = {
    "always": (0, pb.IRM_ALWAYS),
    "never": (1, pb.IRM_NEVER),
    "below_area": (2, pb.IRM_AREA),
}
#: Hatch fact -> file token and KiCad's value when the token is missing.
HATCH: dict[str, tuple[str, Any]] = {
    "orientation": ("hatch_orientation", 0.0),
    "width": ("hatch_thickness", 1.0),
    "gap": ("hatch_gap", 1.5),
    "smoothing_level": ("hatch_smoothing_level", 0),
    "smoothing_ratio": ("hatch_smoothing_value", 0.1),
    "min_hole_area": ("hatch_min_hole_area", 0.3),
}
_BORDERS = {"solid": "min_thickness", "hatch": "hatch_thickness"}
#: What a new copper zone has unless told otherwise, as in KiCad's own dialog.
ZONE_DEFAULTS: Facts = {
    "name": "",
    "priority": 0,
    "clearance": 0.5,
    "min_width": 0.25,
    "pad_connection": "thermal",
    "thermal_gap": 0.5,
    "spoke_width": 0.5,
    "island_removal": "always",
    "min_island_area": None,
    "fill_mode": "solid",
    "hatch": None,
    "corner_smoothing": "none",
    "corner_radius": 0.0,
    "layer_overrides": {},
    "keepouts": None,
    "placement": None,
}


def _key(table: Mapping[str, tuple[Any, Any]], value: Any, default: str) -> str:
    return next((name for name, (token, _) in table.items() if token == value), default)


def zone_layers(node: Node) -> list[str]:
    rows = node.find("layers") or node.find("layer")
    names = [a.value for a in rows.atoms()] if rows is not None else []
    if not any("*" in n or "&" in n for n in names):
        return expand_layers(names, ())
    return expand_layers(names, LayerTable(_root(node)).copper)


def _read_zone(node: Node) -> Facts:
    connect, fill = node.find("connect_pads"), node.find("fill")
    keepout, placement = node.find("keepout"), node.find("placement")
    polygons = [points_of(p) for p in node.find_all("polygon")]
    island = _key(_ISLANDS, int(_mm(fill, "island_removal_mode")), "always")
    hatched = fill is not None and fill.value_of("mode") in ("hatch", "hatched")
    facts: Facts = {
        "type": "zone",
        "name": node.value_of("name") or "",
        "net": _read_net(node),
        "layers": zone_layers(node),
        "priority": int(node.value_of("priority") or 0),
        "locked": is_locked(node),
        "outline": polygons[0] if polygons else [],
        "cutouts": polygons[1:],
        "clearance": _mm(connect, "clearance"),
        "min_width": _mm(node, "min_thickness"),
        "pad_connection": _key(
            _CONNECTIONS, connect.get(0) if connect is not None else None, "thermal"
        ),
        "thermal_gap": _mm(fill, "thermal_gap"),
        "spoke_width": _mm(fill, "thermal_bridge_width"),
        "island_removal": island,
        "min_island_area": _mm(fill, "island_area_min") if island == "below_area" else None,
        "fill_mode": "hatch" if hatched else "solid",
        "hatch": None,
        "corner_smoothing": (fill.value_of("smoothing") if fill is not None else None) or "none",
        "corner_radius": _mm(fill, "radius"),
        "layer_overrides": _read_overrides(node),
        "keepouts": None,
        "placement": None,
        "filled": node.find("filled_polygon") is not None,
    }
    if hatched:
        assert fill is not None
        hatch: Facts = {name: _mm(fill, token, d) for name, (token, d) in HATCH.items()}
        border = fill.value_of("hatch_border_algorithm")
        facts["hatch"] = hatch | {"border": "solid" if border == "min_thickness" else "hatch"}
    if keepout is not None:
        facts["keepouts"] = {
            name: keepout.value_of(token) == "not_allowed" for name, (token, _) in _KEEPOUT.items()
        }
    if placement is not None and is_yes(placement, "enabled"):
        for kind, (token, _) in _SOURCES.items():
            if placement.value_of(token) is not None:
                facts["placement"] = {"source_type": kind, "source": placement.value_of(token)}
    return facts


def _read_overrides(node: Node) -> Facts:
    found: Facts = {}
    for row in node.find_all("property"):
        offset = row.find("hatch_position")
        if offset is not None:
            found[row.value_of("layer") or ""] = {"hatch_offset": point_of(offset, "xy")}
    return found


def _ring(points: list[Point]) -> Node:
    return build("polygon", build("pts", *(build("xy", *snap_point(p)) for p in points)))


#: Tokens of a zone that its facts say all about. Others, such as KiCad 11's, are kept.
_ZONE_TOKENS = (
    *("net", "net_name", "locked", "layer", "layers", "name", "priority", "connect_pads"),
    *("min_thickness", "keepout", "placement", "fill", "polygon"),
)
_FILL_TOKENS = frozenset(
    {"mode", "thermal_gap", "thermal_bridge_width", "smoothing", "radius"}
    | {"island_removal_mode", "island_area_min", "hatch_border_algorithm"}
    | {token for token, _ in HATCH.values()}
)


def _write_zone(node: Node, facts: Facts) -> None:
    """Fill in an empty node, or change an existing zone, whose stored fill is then out of date."""
    old_fill = node.find("fill")
    if old_fill is None and node.find("polygon") is None:
        _new_zone(node, {**ZONE_DEFAULTS, **facts})
        return
    if facts.keys() <= {"locked"}:  # the lock alone leaves the fill as it is
        _set_locked(node, facts["locked"])
        return
    _drop(node, "filled_polygon", "fill_segments")
    if old_fill is not None:
        for old in [a for a in old_fill.atoms() if a.raw == "yes"]:
            old_fill.remove(old)
    if facts.keys() <= {"filled"}:
        return
    f = _read_zone(node) | facts
    if "layers" in facts and "layer_overrides" not in facts:  # settings of layers it left go
        f["layer_overrides"] = {
            k: v for k, v in f["layer_overrides"].items() if k in facts["layers"]
        }
    _drop(node, *_ZONE_TOKENS)
    for row in [r for r in node.find_all("property") if r.find("hatch_position") is not None]:
        node.remove(row)
    for old in [a for a in node.atoms() if a.raw == "locked"]:
        node.remove(old)
    _new_zone(node, f)
    fill = node.find("fill")
    assert fill is not None
    for kept in (n for n in (old_fill.nodes() if old_fill else ()) if n.head not in _FILL_TOKENS):
        fill.append(kept.copy())


def _new_zone(node: Node, f: Facts) -> None:
    _write_net(node, f["net"])
    _set_locked(node, f["locked"])
    layers = f["layers"]
    node.append(build("layer" if len(layers) == 1 else "layers", *layers))
    if f["name"]:
        node.append(build("name", f["name"]))
    if node.find("hatch") is None:
        node.append(build("hatch", sym("edge"), 0.5))
    if f["priority"]:
        node.append(build("priority", f["priority"]))
    word, _ = _CONNECTIONS[f["pad_connection"]]
    clearance = build("clearance", snap(f["clearance"]))
    node.append(build("connect_pads", sym(word) if word else None, clearance))
    node.append(build("min_thickness", snap(f["min_width"])))
    if _net_rows(node) is not None and node.find("filled_areas_thickness") is None:
        node.append(build("filled_areas_thickness", False))
    if f["keepouts"] is not None:
        allowed = {True: sym("not_allowed"), False: sym("allowed")}
        rows = (build(token, allowed[f["keepouts"][name]]) for name, (token, _) in _KEEPOUT.items())
        node.append(build("keepout", *rows))
    if f["placement"]:
        token, _ = _SOURCES[f["placement"]["source_type"]]
        source = build(token, f["placement"]["source"])
        node.append(build("placement", build("enabled", True), source))
    node.append(_fill_node(f))
    for layer, values in f["layer_overrides"].items():
        if values is None:  # a layer whose settings are taken away
            continue
        offset = build("hatch_position", build("xy", *snap_point(values["hatch_offset"])))
        node.append(build("property", build("layer", layer), offset))
    for points in (f["outline"], *f.get("cutouts", [])):
        node.append(_ring(points))


def _fill_node(f: Facts) -> Node:
    fill = build("fill")
    if f["fill_mode"] == "hatch":
        fill.append(build("mode", sym("hatch")))
    fill.append(build("thermal_gap", snap(f["thermal_gap"])))
    fill.append(build("thermal_bridge_width", snap(f["spoke_width"])))
    if f["corner_smoothing"] != "none":
        fill.append(build("smoothing", sym(f["corner_smoothing"])))
        fill.append(build("radius", snap(f["corner_radius"])))
    if f["island_removal"] != "always":
        fill.append(build("island_removal_mode", _ISLANDS[f["island_removal"]][0]))
        fill.append(build("island_area_min", f["min_island_area"] or 0))
    if f["hatch"]:
        for name, (token, _) in HATCH.items():
            if f["hatch"][name] or not name.startswith("smoothing"):
                fill.append(build(token, f["hatch"][name]))
        fill.append(build("hatch_border_algorithm", sym(_BORDERS[f["hatch"]["border"]])))
    return fill


def _fill_zone(message: Any, facts: Facts) -> None:
    if facts.get("filled") is False:
        message.filled = False
        del message.filled_polygons[:]
    if "outline" not in facts:
        return
    f = facts
    message.name, message.priority = f["name"], f["priority"]
    del message.layers[:]
    message.layers.extend(map(layer_to_ipc, f["layers"]))
    message.outline.Clear()
    polygon = message.outline.polygons.add()
    for points, line in (
        (f["outline"], polygon.outline),
        *((hole, polygon.holes.add()) for hole in f["cutouts"]),
    ):
        line.closed = True
        for point in points:
            _set_xy(line.nodes.add().point, point)
    message.border.style = pb.ZBS_DIAGONAL_EDGE
    message.border.pitch.value_nm = to_nm(0.5)
    if f["keepouts"] is not None:
        message.type, rules = pb.ZT_RULE_AREA, message.rule_area_settings
        for name, (_, attribute) in _KEEPOUT.items():
            setattr(rules, attribute, f["keepouts"][name])
        if f["placement"]:
            rules.placement_enabled = True
            rules.placement_source_type = _SOURCES[f["placement"]["source_type"]][1]
            rules.placement_source = f["placement"]["source"]
        return
    message.type, copper = pb.ZT_COPPER, message.copper_settings
    copper.net.name = f["net"] or ""
    copper.clearance.value_nm = to_nm(f["clearance"])
    copper.min_thickness.value_nm = to_nm(f["min_width"])
    copper.connection.zone_connection = _CONNECTIONS[f["pad_connection"]][1]
    copper.connection.thermal_spokes.gap.value_nm = to_nm(f["thermal_gap"])
    copper.connection.thermal_spokes.width.value_nm = to_nm(f["spoke_width"])
    copper.island_mode = _ISLANDS[f["island_removal"]][1]
    copper.min_island_area = round((f["min_island_area"] or 0) * 1e12)
    copper.fill_mode = pb.ZFM_HATCHED if f["fill_mode"] == "hatch" else pb.ZFM_SOLID
    if hatch := f["hatch"]:
        target = copper.hatch_settings
        target.thickness.value_nm, target.gap.value_nm = to_nm(hatch["width"]), to_nm(hatch["gap"])
        target.orientation.value_degrees = hatch["orientation"]
        target.hatch_hole_min_area_ratio = hatch["min_hole_area"]
        target.border_mode = (
            pb.ZHFBM_USE_MIN_ZONE_THICKNESS
            if hatch["border"] == "solid"
            else pb.ZHFBM_USE_HATCH_THICKNESS
        )
    del message.layer_properties[:]
    for layer, values in f["layer_overrides"].items():
        if values is None:
            continue
        row = message.layer_properties.add()
        row.layer = layer_to_ipc(layer)
        _set_xy(row.hatching_offset, values["hatch_offset"])


def _zone_loss(node: Node, _version: Version) -> str | None:
    if is_locked(node):
        return "its lock"
    fill = node.find("fill")
    if fill is not None and fill.value_of("smoothing") not in (None, "none"):
        return "its corner smoothing"
    if _mm(fill, "hatch_smoothing_level"):
        return "its hatch smoothing"
    return None


# The lock is not among them, so that a locked zone can be unlocked.
_ZONE_FACTS = frozenset({*ZONE_DEFAULTS, "net", "layers", "outline", "cutouts"})
ZONE = register_kind(
    ItemKind(
        "zone",
        "zone",
        read=_read_zone,
        write=_write_zone,
        writable=_ZONE_FACTS | {"filled", "locked"},
        message=pb.Zone,
        object_type=enums_pb2.KOT_PCB_ZONE,
        fill=_fill_zone,
        lost_by_api=_zone_loss,
        geometry=_ZONE_FACTS,
    )
)
