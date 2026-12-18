# SPDX-License-Identifier: Apache-2.0
"""Giving a placed footprint the contents of a library footprint (A-PCB-15 and A-PCB-16).

What belongs to the library (pads, graphics, models, description, mounting type, clearances) is
replaced. What belongs to the board (place, side, fields, nets, schematic link, flags) is kept.
A part that is already the same keeps its node, and so its id and its text in the file.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..sexpr import Node, build, sym
from .access import BoardEdit
from .contact import PlacedPad, expand_layers, pads_of
from .footprint_model import read_footprint, reference_of, words_of, xyz_of
from .footprints import instantiate, put_part
from .geometry import Box
from .items import KINDS, Facts, in_order, is_yes, item_id, point_of, points_of
from .model import BoardDoc
from .placed_pads import Joined, alike, net_name, plain, read_pad, same_parts

#: A pad has moved when its centre is further away than this (A-PCB-15).
MOVED_MM = 0.001
_DOMAINS = {
    "pad": "pads",
    "net_tie_pad_groups": "pads",
    "jumper_pad_groups": "pads",
    "duplicate_pad_numbers_are_jumpers": "pads",
    "model": "models",
    "embedded_files": "models",
    "descr": "description",
    "tags": "description",
    "solder_mask_margin": "clearances",
    "solder_paste_margin": "clearances",
    "solder_paste_margin_ratio": "clearances",
    "solder_paste_ratio": "clearances",
    "clearance": "clearances",
    "zone_connect": "clearances",
}
DOMAINS = ("pads", "graphics", "models", "description", "attributes", "clearances")
#: What belongs to the board. ``attr`` belongs to both.
_OWN = frozenset(
    {"locked", "layer", "uuid", "tstamp", "at", "property", "path", "sheetname", "sheetfile"}
    | {"units", "component_classes", "variant", "attr", "version", "generator"}
    | {"generator_version", "tedit", "embedded_fonts", "autoplace_cost90", "autoplace_cost180"}
)
_OWN_FLAGS = ("board_only", "exclude_from_pos_files", "exclude_from_bom", "dnp")
_PAD_OWN = ("net", "pinfunction", "pintype", "teardrops")


def _library_parts(footprint: Node) -> list[Node]:
    """Without the board's own parts. Old boards keep reference and value as texts."""
    return [
        n
        for n in footprint.nodes()
        if n.head not in _OWN and not (n.head == "fp_text" and n.get(0) in ("reference", "value"))
    ]


# Comparing --------------------------------------------------------------------------------------


def read_graphic(node: Node) -> Facts:
    """A graphic of a footprint in the frame of the footprint, without its id."""
    facts = dict(KINDS[f"gr_{node.head[3:]}"].read(node))
    if node.head == "fp_text":  # its first word is the kind of text
        facts["text"] = node.get(1) or ""
        facts["position"] = point_of(node, "at")
    hidden = is_yes(node, "hide") or any(is_yes(n, "hide") for n in node.find_all("effects"))
    facts["hidden"] = hidden
    facts["fill"] = {"yes": "solid", "no": "none", None: "none"}.get(
        node.value_of("fill"), node.value_of("fill")
    )
    stroke = node.find("stroke")
    style = stroke.value_of("type") if stroke is not None else None
    facts["style"] = "solid" if style in (None, "default") else style
    if "border" in facts and facts["border"]["style"] == "default":
        facts["border"] = {**facts["border"], "style": "solid"}
    return _corners(in_order(facts))


def _corners(facts: Facts) -> Facts:
    """A rectangle and the same shape as a polygon alike: KiCad turns one into the other."""
    points: list[Any] = facts.get("points", [])
    if facts["type"] == "rect":
        if facts.get("corner_radius"):  # rounded corners: no polygon is the same
            return facts
        (x0, y0), (x1, y1) = facts["start"], facts["end"]
    elif facts["type"] == "poly" and len(points) == 4:
        box = Box.around(points)
        assert box is not None
        x0, y0, x1, y1 = box.x_min, box.y_min, box.x_max, box.y_max
        found = [[min(abs(x - x0), abs(x - x1)), min(abs(y - y0), abs(y - y1))] for x, y in points]
        if not alike(found, [[0.0, 0.0]] * 4) or _repeats(points):
            return facts
    else:
        return facts
    rest = {k: v for k, v in facts.items() if k not in ("start", "end", "points", "corner_radius")}
    return {**rest, "type": "poly", "box": [x0, y0, x1, y1]}


def _repeats(points: Sequence[Any]) -> bool:
    return any(alike(a, b) for i, a in enumerate(points) for b in points[:i])


def _kind(node: Node) -> str:
    """Parts of the same kind can be equal. The contents of a graphic say its shape."""
    graphic = node.head.startswith("fp_") and f"gr_{node.head[3:]}" in KINDS
    return "graphic" if graphic else node.head


def _contents(node: Node, copper: Sequence[str]) -> Any:
    """What a part is, without its id and layout, so that two can be compared."""
    if node.head == "pad":
        facts = read_pad(node)
        facts["layers"] = sorted(expand_layers(facts["layers"], copper))
        return {name: value for name, value in facts.items() if name not in ("net", "teardrop")}
    if _kind(node) == "graphic":
        return read_graphic(node)
    if node.head == "model":
        return model_facts(node)
    if node.head == "group":  # its members have other ids in the library
        members = node.find("members")
        return [node.get(0), len(members.atoms()) if members is not None else 0]
    if node.head == "zone":
        keep = node.find("keepout")
        names = words_of(node.find("layers")) or words_of(node.find("layer"))
        return {
            "layers": sorted(expand_layers(names, copper)),
            "points": [points_of(p) for p in node.find_all("polygon")],
            "keepout": [plain(n) for n in keep.nodes()] if keep is not None else None,
        }
    return plain(node)


def model_facts(node: Node) -> Facts:
    """A 3D model entry of a footprint."""
    opacity = node.value_of("opacity")
    return {
        "path": node.get(0) or "",
        "hidden": is_yes(node, "hide"),
        "opacity": float(opacity) if opacity else 1.0,
        **{name: list(xyz_of(node, name)) for name in ("offset", "scale", "rotate")},
    }


def same_library_part(a: Node, b: Node, copper: Sequence[str]) -> bool:
    """Whether two footprints agree on everything that belongs to the library, and on nets."""

    def parts(footprint: Node) -> list[Any]:
        found: list[Any] = []
        for node in _library_parts(footprint):
            contents = _contents(node, copper)
            if _is_default(node.head, contents):
                continue
            if node.head == "fp_text_box":  # KiCad's API resets these, which is only a warning
                contents = {k: v for k, v in contents.items() if k not in ("border", "margins")}
            net = net_name(node) if node.head == "pad" else ""
            found.append([_kind(node), contents, net])
        return found

    return (
        a.get(0) == b.get(0)
        and alike(read_footprint(a)["attributes"], read_footprint(b)["attributes"])
        and same_parts(parts(a), parts(b))
    )


def _is_default(head: str, contents: Any) -> bool:
    if head in ("descr", "tags"):
        return contents == [head, ""]
    plain_defaults = ([head, "no"], [head])
    return (
        head in ("duplicate_pad_numbers_are_jumpers", "embedded_files")
        and contents in plain_defaults
    )


# Planning ---------------------------------------------------------------------------------------


@dataclass
class Exchange:
    """A planned change of one footprint. ``apply`` carries it out."""

    footprint: Node
    lib_id: str
    remove: list[Node]
    add: list[Node]
    attr: list[str]
    domains: list[str]
    old_pads: list[PlacedPad]
    new_pads: list[PlacedPad]
    issues: list[dict[str, str]] = field(default_factory=list[dict[str, str]])

    @property
    def changed(self) -> bool:
        return bool(self.domains) or self.footprint.get(0) != self.lib_id

    @property
    def moves_anything(self) -> bool:
        return bool({"pads", "graphics"} & set(self.domains))

    def numbers(self, pads: Sequence[PlacedPad]) -> list[str]:
        return list(dict.fromkeys(p.number for p in pads if p.number))

    @property
    def added(self) -> list[str]:
        old = set(self.numbers(self.old_pads))
        return [n for n in self.numbers(self.new_pads) if n not in old]

    @property
    def removed(self) -> list[str]:
        new = set(self.numbers(self.new_pads))
        return [n for n in self.numbers(self.old_pads) if n not in new]

    def apply(self) -> None:
        self.footprint.set(0, self.lib_id)
        for node in self.remove:
            self.footprint.remove(node)
        for node in self.add:
            if node.parent is not None:
                node.parent.remove(node)
            _insert(self.footprint, node)
        if self.attr != words_of(self.footprint.find("attr")):
            if (old := self.footprint.find("attr")) is not None:
                self.footprint.remove(old)
            if self.attr:
                put_part(self.footprint, build("attr", *map(sym, self.attr)))


_LAST = ("embedded_fonts", "embedded_files", "model")


def _insert(footprint: Node, node: Node) -> None:
    """Put a part after its equals, or where KiCad reads it as well."""
    same = list(footprint.find_all(node.head))
    if same:
        footprint.insert_after(same[-1], node)
        return
    later = next((n for n in footprint.nodes() if n.head in _LAST), None)
    if node.head in _LAST or later is None:
        footprint.append(node)
    else:
        footprint.insert_before(later, node)


def plan_exchange(edit: BoardEdit, footprint: Node, library: Node, lib_id: str) -> Exchange:
    """Compare a placed footprint with its library footprint at the same place."""
    board = edit.board
    facts = read_footprint(footprint)
    side = facts["layer"]
    turn = facts["rotation"]
    fresh, _ = instantiate(
        library,
        edit,
        lib_id=lib_id,
        reference=reference_of(footprint),
        at=facts["position"],
        rotation=-turn if side == "B.Cu" else turn,  # it is turned first and flipped then
        side=side,
        message=False,
    )
    old_pads, new_pads = (pads_of(n, board.layers.copper) for n in (footprint, fresh))
    _carry_nets(footprint, fresh)

    left = _library_parts(footprint)
    copper = board.layers.copper
    contents = [_contents(n, copper) for n in left]
    add: list[Node] = []
    same_ids: dict[str, str] = {}
    for node in _library_parts(fresh):
        wanted = _contents(node, copper)
        match = next(
            (
                i
                for i, n in enumerate(left)
                if _kind(n) == _kind(node) and alike(wanted, contents[i])
            ),
            None,
        )
        if match is not None:
            same_ids[item_id(node) or ""] = item_id(left[match]) or ""
            del left[match], contents[match]
        elif not _is_default(node.head, wanted):
            add.append(node)
    remove = [n for n, c in zip(left, contents, strict=True) if not _is_default(n.head, c)]
    _keep_ids(remove, add)
    for members in [m for n in add if n.head == "group" for m in n.find_all("members")]:
        for i, atom in enumerate(members.atoms()):
            members.set(i, same_ids.get(atom.value, atom.value))
    attr = _attributes(footprint, fresh)
    found = {_DOMAINS.get(n.head, "graphics") for n in (*add, *remove)}
    if set(attr) != set(words_of(footprint.find("attr"))):
        found.add("attributes")
    return Exchange(
        footprint=footprint,
        lib_id=lib_id,
        remove=remove,
        add=add,
        attr=attr,
        domains=[name for name in DOMAINS if name in found],
        old_pads=old_pads,
        new_pads=new_pads,
    )


def _carry_nets(old: Node, new: Node) -> None:
    """Give each new pad what the board says about the old pad with its number."""
    known: dict[str, list[Node]] = {}
    for pad in old.find_all("pad"):
        known.setdefault(pad.get(0) or "", []).append(pad)
    seen: dict[str, int] = {}
    for pad in new.find_all("pad"):
        number = pad.get(0) or ""
        twins = known.get(number, [])
        index = seen.get(number, 0)
        seen[number] = index + 1
        for head in _PAD_OWN:
            if (stray := pad.find(head)) is not None:
                pad.remove(stray)
        if not twins:
            continue
        twin = twins[min(index, len(twins) - 1)]
        anchor = pad.find("uuid")
        for head in _PAD_OWN:
            part = twin.find(head) or (twins[0].find(head) if head != "teardrops" else None)
            if part is None or (head == "net" and (not number or pad.get(1) == "np_thru_hole")):
                continue
            pad.append(part.copy()) if anchor is None else pad.insert_before(anchor, part.copy())


def _keep_ids(old: list[Node], new: list[Node]) -> None:
    """A changed pad keeps the id of the pad it replaces, so that others can still name it."""
    free = [n for n in old if n.head == "pad" and item_id(n)]
    for pad in (n for n in new if n.head == "pad"):
        twin = next((n for n in free if n.get(0) == pad.get(0)), None)
        if twin is not None:
            free.remove(twin)
            pad.set_child("uuid", item_id(twin) or "")


def _attributes(old: Node, new: Node) -> list[str]:
    mine, theirs = words_of(old.find("attr")), words_of(new.find("attr"))
    mounting = [w for w in theirs if w in ("smd", "through_hole")]
    kept = [w for w in mine if w in _OWN_FLAGS]
    other = [w for w in theirs if w not in (*_OWN_FLAGS, *mounting)]
    return [*mounting, *kept, *other]


# Routed pads ------------------------------------------------------------------------------------


class Routes:
    """Which nets of a board have copper that a change of pads could leave behind."""

    def __init__(self, board: BoardDoc) -> None:
        self._board = board
        items = list(board.items())
        self._nets = {board.net_of(n) for n in items if n.head in ("segment", "arc", "via")}
        for zone in (n for n in items if n.head == "zone" and n.find("keepout") is None):
            if zone.find("filled_polygon") is None:  # not filled yet: assume it reaches the pads
                self._nets.add(board.net_of(zone))
        self._joined = Joined(board)

    def routed(self, net: str, pads: Sequence[PlacedPad]) -> bool:
        return net in self._nets or any(
            self._joined.to(p) for p in pads if self._board.net_of(p.node) == net
        )

    def check(self, change: Exchange) -> None:
        """Note every pad of a routed net that goes away, moves or loses a copper layer."""
        left = list(change.new_pads)
        numbers = set(change.numbers(change.new_pads))
        for pad in change.old_pads:
            net = self._board.net_of(pad.node)
            same = sorted(
                (p for p in left if p.number == pad.number),
                key=lambda p, pad=pad: math.dist(p.position, pad.position),
            )
            twin = same[0] if same else None
            if twin is not None and math.dist(twin.position, pad.position) <= MOVED_MM:
                left.remove(twin)
                if pad.layers <= twin.layers:
                    continue
                code, what = "routed_pad_layers_lost", "would lose copper layers"
            elif pad.number in numbers:
                code, what = "routed_pad_moved", "would move"
            else:
                code, what = "routed_pad_removed", "would go away"
            if net is not None and self.routed(net, change.old_pads):
                message = (
                    f"Pad {pad.number} of {pad.reference} {what}, and its net {net} is routed."
                )
                change.issues.append(
                    {"code": code, "reference": pad.reference, "pad": pad.number, "net": net}
                    | {"message": message}
                )
