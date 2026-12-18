# SPDX-License-Identifier: Apache-2.0
"""Footprints as board items: changing them, and placing copies from a library.

Importing this module registers the ``footprint`` item kind, so ``edit.update(footprint, facts)``
works for ``position``, ``rotation``, ``locked``, ``attributes``, ``overrides``, ``jumpers``,
``variants`` (files only), ``fields`` and ``texts`` (the footprint's own ``fp_text user`` items,
by the keys of :func:`user_texts_of`). Use :func:`instantiate` to place a library footprint
and :func:`flip_footprint` to change its side. ``fields`` only has to name the fields that change,
each with all of its facts, or with None to remove it.
"""

from __future__ import annotations

from typing import Any

from google.protobuf.message import Message
from kipy.board import Board
from kipy.proto.board import board_commands_pb2, board_types_pb2
from kipy.proto.common.commands import editor_commands_pb2
from kipy.proto.common.types import enums_pb2

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Atom, Node, build, sym
from .access import BoardEdit
from .footprint_messages import build_message, fill, lost_by_api
from .footprint_model import (
    CONNECTIONS,
    FLAGS,
    cannot,
    field_node,
    flip,
    flip_problem,
    place,
    read_footprint,
    to_local,
    user_text_nodes,
    user_texts_of,
    words_of,
)
from .geometry import Point, snap
from .items import Facts, ItemKind, item_id, register_kind
from .layers import LayerTable
from .model import BoardDoc

# Writing facts to the file ----------------------------------------------------------------------

#: The order in which KiCad writes the parts of a footprint that come before its items.
_ORDER = (
    "locked",
    "layer",
    "uuid",
    "at",
    "descr",
    "tags",
    "property",
    "component_classes",
    "path",
    "sheetname",
    "sheetfile",
    "units",
    "solder_mask_margin",
    "solder_paste_margin",
    "solder_paste_margin_ratio",
    "clearance",
    "zone_connect",
    "attr",
    "stackup",
    "private_layers",
    "net_tie_pad_groups",
    "duplicate_pad_numbers_are_jumpers",
    "jumper_pad_groups",
    "variant",
)


def put_part(footprint: Node, part: Node) -> Node:
    """Insert a part where KiCad writes it, after its equals."""
    rank = _ORDER.index(part.head)
    later = next(
        (n for n in footprint.nodes() if n.head not in _ORDER[: rank + 1]),
        None,
    )
    return footprint.append(part) if later is None else footprint.insert_before(later, part)


def _set_part(footprint: Node, head: str, *values: Any) -> None:
    """Set a value, or remove the part when there is none."""
    node = footprint.find(head)
    if not values or values[0] is None:
        if node is not None:
            footprint.remove(node)
    elif node is not None:
        footprint.set_child(head, *values)
    else:
        put_part(footprint, build(head, *values))


def write_footprint(footprint: Node, facts: Facts) -> None:
    """Write facts of a footprint, as ``BoardEdit.update`` does, without recording an edit."""
    if "position" in facts or "rotation" in facts:
        place(footprint, facts.get("position"), facts.get("rotation"))
    if "locked" in facts:
        _set_part(footprint, "locked", True if facts["locked"] else None)
        for bare in [a for a in footprint.atoms() if a.raw == "locked"]:
            footprint.remove(bare)
    if "attributes" in facts:
        _write_attributes(footprint, facts["attributes"])
    if "overrides" in facts:
        _write_overrides(footprint, facts["overrides"])
    if "jumpers" in facts:
        _write_jumpers(footprint, facts["jumpers"])
    if "variants" in facts:
        _write_variants(footprint, facts["variants"])
    if "fields" in facts:
        _write_fields(footprint, facts["fields"])
    if "texts" in facts:
        _write_texts(footprint, facts["texts"])


def _write_attributes(footprint: Node, wanted: Facts) -> None:
    known = {"smd", "through_hole", "virtual", *FLAGS}
    words = [] if wanted["mounting_type"] == "unspecified" else [wanted["mounting_type"]]
    words += [flag for flag in FLAGS if wanted[flag]]
    words += [w for w in words_of(footprint.find("attr")) if w not in known]
    _set_part(footprint, "attr", *map(sym, words))


def _write_overrides(footprint: Node, wanted: Facts) -> None:
    def number(name: str) -> float | None:
        return None if wanted[name] is None else snap(wanted[name])

    _set_part(footprint, "clearance", number("clearance"))
    _set_part(footprint, "solder_mask_margin", number("solder_mask_margin"))
    _set_part(footprint, "solder_paste_margin", number("paste_margin"))
    _set_part(footprint, "solder_paste_margin_ratio", wanted["paste_ratio"])
    _set_part(footprint, "solder_paste_ratio")  # an older name for the same thing
    _set_part(footprint, "zone_connect", CONNECTIONS.get(wanted["zone_connection"]))


def _write_jumpers(footprint: Node, wanted: Facts) -> None:
    _set_part(footprint, "duplicate_pad_numbers_are_jumpers", wanted["duplicate_pad_numbers"])
    if (old := footprint.find("jumper_pad_groups")) is not None:
        footprint.remove(old)
    if wanted["groups"]:
        groups = (_list(*group) for group in wanted["groups"])
        put_part(footprint, build("jumper_pad_groups", *groups))


def _write_variants(footprint: Node, wanted: dict[str, dict[str, bool]]) -> None:
    known = {variant.value_of("name"): variant for variant in footprint.find_all("variant")}
    for name, flags in wanted.items():
        variant = known.get(name) or put_part(footprint, build("variant", build("name", name)))
        for flag, value in flags.items():
            variant.set_child(flag, value)


def _list(*values: str) -> Node:
    """A list without a head, such as the pad numbers of one jumper group."""
    node = Node()
    for value in values:
        node.insert(len(node.children), build("x", value).atoms()[0])
    return node


def _write_fields(footprint: Node, wanted: dict[str, Facts | None]) -> None:
    """Change the named fields. None removes one."""
    before = read_footprint(footprint)["fields"]
    for name, facts in wanted.items():
        node = field_node(footprint, name)
        if facts is None:
            if node is not None:
                footprint.remove(node)
            continue
        if node is None:
            node = put_part(
                footprint,
                build(
                    "property",
                    name,
                    facts["value"],
                    build("at", 0, 0, 0),
                    build("layer", facts["layer"]),
                    build("uuid", new_uuid()),
                    build("effects", build("font", build("size", 1, 1))),
                ),
            )
            before[name] = {}
        _write_field(footprint, node, facts, before[name])


def _write_texts(footprint: Node, wanted: dict[str, Facts]) -> None:
    """Change the footprint's own texts named by key. They are never added or removed here."""
    nodes, before = user_text_nodes(footprint), user_texts_of(footprint)
    for key, facts in wanted.items():
        _write_field(footprint, nodes[key], facts, before[key])


def _write_field(footprint: Node, node: Node, facts: Facts, old: Facts) -> None:
    changed = {name for name, value in facts.items() if old.get(name) != value}
    if "value" in changed:
        node.set(1, facts["value"])
    if changed & {"position", "rotation"}:
        at = node.find("at")
        assert at is not None
        if "position" in changed:
            for i, value in enumerate(to_local(footprint, facts["position"])):
                at.set(i, snap(value))
        at.set(2, facts["rotation"])
    if "layer" in changed:
        node.set_child("layer", facts["layer"])
    if "visible" in changed:
        effects = node.find("effects")
        for holder in (node, effects):
            hidden = holder.find("hide") if holder is not None else None
            if holder is not None and hidden is not None:
                holder.remove(hidden)
            for bare in [a for a in (holder.atoms() if holder else ()) if a.raw == "hide"]:
                assert holder is not None
                holder.remove(bare)
        if not facts["visible"]:
            hide = build("hide", True)
            anchor = node.find("uuid") or node.find("effects")
            node.append(hide) if anchor is None else node.insert_before(anchor, hide)
    if changed & {"size", "thickness"}:
        effects = node.find("effects") or node.append(build("effects"))
        font = effects.find("font") or effects.append(build("font"))
        if "size" in changed:
            font.set_child("size", snap(facts["size"]), snap(facts["size"]))
        font.set_child("thickness", snap(facts["thickness"]))
    if changed & {"mirrored", "justify"}:
        words = [w for w in facts["justify"] if w != "center"]
        words += ["mirror"] if facts["mirrored"] else []
        effects = node.find("effects") or node.append(build("effects"))
        if (justify := effects.find("justify")) is not None:
            effects.remove(justify)
        if words:
            effects.append(build("justify", *map(sym, words)))
    if (cache := node.find("render_cache")) is not None and changed:
        node.remove(cache)


WRITABLE = frozenset(
    {
        "position",
        "rotation",
        "locked",
        "attributes",
        "overrides",
        "jumpers",
        "fields",
        "texts",
        "variants",
    }
)
FOOTPRINT = register_kind(
    ItemKind(
        "footprint",
        "footprint",
        read=read_footprint,
        write=write_footprint,
        writable=WRITABLE,
        message=board_types_pb2.FootprintInstance,
        object_type=enums_pb2.KiCadObjectType.KOT_PCB_FOOTPRINT,
        fill=fill,
        lost_by_api=lost_by_api,
        build=lambda node, board: build_message(node, read_footprint(node), board),
        geometry=frozenset({"position", "rotation"}),
    )
)


# Library footprints -----------------------------------------------------------------------------

_LIBRARY_ONLY = frozenset({"version", "generator", "generator_version", "at", "uuid", "tstamp"})
#: What a KiCad 9 board cannot hold, with the capability that names it.
_KICAD_10 = {
    "units": "footprint_units",
    "jumper_pad_groups": "fmt_jumper_pins",
    "stackup": "fmt_fp_stackup",
    "barcode": "fmt_barcode",
    "point": "fmt_fp_points",
    "variant": "fmt_variants",
    "radius": "rectangle_radius",
    "die_delay": "fmt_pad_die_delay",
    "backdrill": "fmt_backdrill",
    "tertiary_drill": "fmt_backdrill",
    "front_post_machining": "fmt_pad_post_machining",
    "back_post_machining": "fmt_pad_post_machining",
}


def instantiate(
    library: Node,
    edit: BoardEdit,
    *,
    lib_id: str | None,
    reference: str,
    at: Point,
    value: str | None = None,
    rotation: float = 0,
    side: str = "F.Cu",
    locked: bool = False,
    message: bool = True,
) -> tuple[Node, Message | None]:
    """A copy of a ``.kicad_mod`` root for this board, with fresh ids (A-PCB-10).

    Returns the arguments of ``edit.add``: the footprint, and KiCad's message for it when the
    edit is live and ``message`` is wanted. ``lib_id`` None keeps the name in the library file.
    On the back ("B.Cu") it is placed on the front and then flipped. KiCad cannot flip an item in
    the commit that creates it, so it gets the flipped footprint; tests compare that flip with
    KiCad's own.
    """
    board = edit.board
    ids: dict[str, str] = {}
    footprint = _copy(library, ids)
    for part in [n for n in footprint.nodes() if n.head in _LIBRARY_ONLY]:
        footprint.remove(part)
    footprint.set(0, lib_id or footprint.get(0) or "")
    _fit_format(footprint, board)
    put_part(footprint, build("uuid", new_uuid()))
    put_part(footprint, build("at", 0, 0))
    _fit_zones(footprint, board.layers)
    for group in footprint.find_all("group"):
        members = group.find("members")
        for i, member in enumerate(members.atoms() if members is not None else ()):
            assert members is not None
            members.set(i, ids.get(member.value, member.value))
    for node in footprint.nodes():
        if node.head in _IDENTIFIED and node.find("uuid") is None:
            node.append(build("uuid", new_uuid()))
    for name, text in (("Reference", reference), ("Value", value)):
        node = field_node(footprint, name)
        if node is not None and text is not None:
            node.set(1, text)
        elif node is None:
            layer = "F.SilkS" if name == "Reference" else "F.Fab"
            fresh = build("property", name, text or footprint.get(0) or "", build("at", 0, 0, 0))
            for part in (
                build("layer", layer),
                build("uuid", new_uuid()),
                build("effects", build("font", build("size", 1, 1), build("thickness", 0.15))),
            ):
                fresh.append(part)
            put_part(footprint, fresh)
    place(footprint, at, rotation)
    if side == "B.Cu":
        _flip(edit, footprint)
    if locked:
        _set_part(footprint, "locked", True)
    if not edit.live or not message:
        return footprint, None
    return footprint, build_message(footprint, read_footprint(footprint), board)


_IDENTIFIED = frozenset(
    {"property", "pad", "zone", "point", "group", "dimension", "barcode", "image"}
    | {"fp_line", "fp_rect", "fp_arc", "fp_circle", "fp_poly", "fp_curve"}
    | {"fp_text", "fp_text_box"}
)


def _copy(node: Node, ids: dict[str, str]) -> Node:
    """A copy that takes the board's layout, with fresh ids recorded in ``ids``."""
    twin = Node()
    for child in node.children:
        twin.insert(len(twin.children), child if isinstance(child, Atom) else _copy(child, ids))
    if node.head in ("uuid", "tstamp") and (old := node.get(0)):
        ids[old] = new_uuid()
        return build("uuid", ids[old])
    return twin


def duplicate(
    source: Node, edit: BoardEdit, *, reference: str, at: Point, rotation: float | None = None
) -> tuple[Node, Message | None]:
    """A copy of a placed footprint with fresh ids and no link to the schematic."""
    copy = _copy(source, {})
    # KiCad writes the file stamps into footprints too when it returns an open board.
    dropped = {"path", "sheetname", "sheetfile", "locked"} | (_LIBRARY_ONLY - {"at", "uuid"})
    for part in [n for n in copy.nodes() if n.head in dropped]:
        copy.remove(part)
    node = field_node(copy, "Reference")
    assert node is not None
    node.set(1, reference)
    place(copy, at, rotation)
    if not edit.live:
        return copy, None
    return copy, build_message(copy, read_footprint(copy), edit.board)


def _fit_zones(footprint: Node, layers: LayerTable) -> None:
    """Rule areas in libraries name every copper layer; keep those that the board has."""
    for zone in footprint.find_all("zone"):
        listed = zone.find("layers")
        for name in listed.atoms() if listed is not None else ():
            if "*" not in name.value and "&" not in name.value and name.value not in layers:
                assert listed is not None
                listed.remove(name)


def _fit_format(footprint: Node, board: BoardDoc) -> None:
    """Drop what is a default, and refuse what the board's format cannot hold."""
    if board.info.supports("nets_by_name"):
        for zone in footprint.find_all("zone"):
            for part in [n for n in zone.nodes() if n.head in ("net", "net_name")]:
                zone.remove(part)
        return
    jumpers = footprint.find("duplicate_pad_numbers_are_jumpers")
    if jumpers is not None and jumpers.get(0) != "yes":
        footprint.remove(jumpers)
    elif jumpers is not None:
        raise _needs_10("duplicate_pad_numbers_are_jumpers", "fmt_jumper_pins")
    for node in footprint.walk():
        if node.head in _KICAD_10:
            raise _needs_10(node.head, _KICAD_10[node.head])
        if node.head == "property" and node.get(0) == "pad_prop_pressfit":
            raise _needs_10("pad_prop_pressfit", "fmt_pad_pressfit")
        if node.head == "fill" and node.get(0) in ("hatch", "reverse_hatch", "cross_hatch"):
            raise _needs_10("hatched fill", "fmt_hatched_fill")


def _needs_10(token: str, capability: str) -> OkmError:
    return OkmError(
        ErrorKind.UNSUPPORTED_CAPABILITY,
        f"This footprint uses {token}, which a KiCad 9 board cannot hold.",
        capability=capability,
        required_version="10.0",
        token=token,
    )


# Flipping ---------------------------------------------------------------------------------------


def _flip(edit: BoardEdit, footprint: Node) -> None:
    layers = edit.board.layers
    if not edit.live and (problem := flip_problem(footprint, layers)) is not None:
        raise cannot(footprint, "flip", *problem)
    flip(footprint, len(layers.copper) - 2, text_box_angles=(edit.board.info.major or 10) >= 10)


def flip_footprint(edit: BoardEdit, footprint: Node) -> None:
    """Turn a footprint over about its own X axis, through KiCad's own command when live.

    Live, KiCad must be 10.0.6 or later; check with :func:`require_flip` before editing.
    """
    uuid = item_id(footprint) or ""
    _flip(edit, footprint)
    check = read_footprint(footprint)

    def send(board: Board) -> None:
        request = board_commands_pb2.FlipItems()
        request.header.document.CopyFrom(board.document)
        request.direction = board_commands_pb2.BoardFlipDirection.BFD_TOP_BOTTOM
        request.items.add().value = uuid
        reply = board.client.send(request, board_commands_pb2.FlipItemsResponse)
        codes = editor_commands_pb2.ItemStatusCode
        if [r.status.code for r in reply.flipped_items] != [codes.ISC_OK]:
            raise cannot(footprint, "flip", "kicad_refused_item", "KiCad refused it")

    names = ("type", "position", "rotation", "layer", "locked", "symbol_link", "pads")
    edit.command(footprint, send, {name: check[name] for name in names})


def require_flip(version: tuple[int, ...] | None) -> None:
    """Refuse a live flip that the connected KiCad has no command for (pcb.md P12)."""
    if version is None or version < (10, 0, 6):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "The running KiCad's API cannot flip footprints.",
            capability="flip_items",
            required_version="10.0.6",
            hint="Update KiCad, flip it in the editor, or close the board in KiCad and retry.",
        )
