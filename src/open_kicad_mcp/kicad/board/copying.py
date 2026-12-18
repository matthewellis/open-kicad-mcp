# SPDX-License-Identifier: Apache-2.0
"""Copying board items within a board or from another one (A-INV-PCB-09)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Atom, Node, build
from .access import BoardEdit
from .footprint_messages import build_message
from .footprint_model import field_node, place, read_footprint, reference_of, rotation_of
from .geometry import Box, Point, rotate
from .groups import GROUP, groups_of
from .items import item_id, point_of
from .layer_edits import refuse_new_contact, touching_pairs
from .model import BoardDoc
from .selecting import extent, kind_name, layers_of, within

References = Literal["keep", "reset", "increment"]
#: Items that only a KiCad 10 board can hold.
_NEWER = {"barcode": "fmt_barcode", "point": "fmt_point"}
_POINTS = frozenset({"at", "start", "end", "mid", "center", "xy"})
#: Items whose ``at`` may carry an angle that a turn changes.
_TURNED = frozenset({"gr_text", "image", "barcode"})
_UNLINK = frozenset({"path", "sheetname", "sheetfile"})


@dataclass(frozen=True)
class Transform:
    """Turn about ``pivot``, then move by ``offset`` (A-INV-PCB-09)."""

    pivot: Point
    rotation: float
    offset: Point

    def __call__(self, p: Point) -> Point:
        x, y = rotate((p[0] - self.pivot[0], p[1] - self.pivot[1]), self.rotation)
        return (
            round(self.pivot[0] + x + self.offset[0], 6),
            round(self.pivot[1] + y + self.offset[1], 6),
        )


def transform(
    chosen: Sequence[Node],
    *,
    offset: Point | None,
    reference_point: Point | None,
    place_at: Point | None,
    rotation: float,
) -> Transform:
    box = Box.union(extent(n) for n in chosen)
    centre = ((box.x_min + box.x_max) / 2, (box.y_min + box.y_max) / 2) if box else (0.0, 0.0)
    pivot = reference_point or centre
    shift = offset or (0.0, 0.0)
    if place_at is not None:
        shift = (place_at[0] - pivot[0], place_at[1] - pivot[1])
    return Transform(pivot, rotation, shift)


@dataclass
class Copied:
    plan: dict[str, Any] = field(default_factory=dict[str, Any])
    uuid_map: dict[str, str] = field(default_factory=dict[str, str])
    footprints: int = 0


def _blocked(reason: str, message: str, **fields: Any) -> OkmError:
    return OkmError(ErrorKind.PLAN_BLOCKED, message, reason=reason, **fields)


# Selecting ---------------------------------------------------------------------------------------


def select(
    board: BoardDoc,
    *,
    uuids: Sequence[str] | None = None,
    region: Box | None = None,
    kinds: Sequence[str] | None = None,
    references: Sequence[str] | None = None,
) -> list[Node]:
    """The top-level items picked by one way of choosing; all of them when none is given."""
    items = list(board.items())
    if uuids is not None:
        known = [*items, *groups_of(board)]
        by_id = {item_id(n): n for n in known}
        if missing := [u for u in uuids if u not in by_id]:
            raise OkmError(
                ErrorKind.NOT_FOUND, f"No item {missing[0]}.", field="selection", missing=missing
            )
        chosen = [by_id[u] for u in dict.fromkeys(uuids)]
        # A group stands for all that is in it.
        for group in [n for n in chosen if n.head == "group"]:
            members = set(GROUP.read(group)["members"])
            chosen += [n for n in known if item_id(n) in members]
        return list(dict.fromkeys(chosen))
    if references is not None:
        by_reference = {reference_of(f): f for f in board.footprints()}
        if missing := [r for r in references if r not in by_reference]:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The source has no {', '.join(missing)}.",
                field="selection",
                missing=missing,
            )
        return [by_reference[r] for r in dict.fromkeys(references)]
    if region is not None:
        return [n for n in items if within(n, region) and (kinds is None or kind_name(n) in kinds)]
    return items


# Copying -----------------------------------------------------------------------------------------


def _renew(node: Node, ids: dict[str, str]) -> Node:
    """A deep copy with a fresh id wherever there was one, recorded in ``ids``."""
    twin = Node()
    for child in node.children:
        twin.insert(len(twin.children), child if isinstance(child, Atom) else _renew(child, ids))
    if node.head in ("uuid", "tstamp") and (old := node.get(0)):
        ids[old] = new_uuid()
        return build("uuid", ids[old])
    return twin


def _move_points(node: Node, move: Transform) -> None:
    """Every point of a top-level item that is not a footprint."""
    for part in node.walk():
        if part.head not in _POINTS or len(part.atoms()) < 2:
            continue
        x, y = move((part.get_float(0) or 0.0, part.get_float(1) or 0.0))
        part.set(0, x)
        part.set(1, y)
        if part.head == "at" and move.rotation and len(part.atoms()) >= 3:
            part.set(2, round(((part.get_float(2) or 0.0) + move.rotation) % 360, 6))
        elif part.head == "at" and move.rotation and node.head in _TURNED:
            part.set(2, round(move.rotation % 360, 6))


def _turned_rectangle(node: Node, move: Transform) -> Node:
    """A rectangle turned by other than right angles becomes a polygon."""
    (x1, y1), (x2, y2) = point_of(node, "start"), point_of(node, "end")
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    poly = build("gr_poly", build("pts", *(build("xy", *move(c)) for c in corners)))
    for part in node.nodes():
        if part.head not in ("start", "end", "radius"):
            poly.append(part)
    return poly


def _map_net(target: BoardDoc, node: Node, net_map: Mapping[str, str], source: BoardDoc) -> None:
    name = source.net_of(node)
    if name is None:
        return
    new = net_map.get(name, name)
    for part in [n for n in node.nodes() if n.head in ("net", "net_name")]:
        node.remove(part)
    node.append(target.net_node(new, pad=node.head == "pad"))
    if node.head == "zone" and target.info.supports("net_table"):
        node.append(build("net_name", new))


class Numbering:
    """New references by the caller's policy, unique on the target board."""

    def __init__(self, board: BoardDoc, policy: References) -> None:
        self.policy = policy
        self.taken = {reference_of(f) for f in board.footprints()}

    def __call__(self, reference: str) -> str:
        prefix = reference.rstrip("0123456789?")
        if self.policy == "reset":
            return f"{prefix}?"
        if self.policy == "keep":
            if reference in self.taken:
                raise _blocked(
                    "duplicate_reference",
                    f"The board has {reference} already.",
                    hint="Use references: increment or reset.",
                    reference=reference,
                )
            new = reference
        else:
            number = 1
            while f"{prefix}{number}" in self.taken:
                number += 1
            new = f"{prefix}{number}"
        self.taken.add(new)
        return new


def _check_fits(target: BoardDoc, chosen: Sequence[Node]) -> None:
    names = {name for n in chosen for name in layers_of(n) if "*" not in name}
    if missing := sorted(name for name in names if name not in target.layers):
        raise _blocked(
            "layer_missing_in_target",
            f"The board has no layer {', '.join(missing)}.",
            hint="Enable the layers with set_board_layers first.",
            layers=missing,
        )
    for node in chosen:
        if node.head in _NEWER:
            target.info.require(_NEWER[node.head])


def copy_items(
    edit: BoardEdit,
    source: BoardDoc,
    chosen: Iterable[Node],
    *,
    move: Transform,
    net_map: Mapping[str, str],
    references: References,
    include_zones: bool,
    include_groups: bool,
) -> Copied:
    """Add copies of ``chosen`` to the edited board. Refuses copies that would join nets."""
    target = edit.board
    picked = [
        n
        for n in chosen
        if (include_zones or n.head != "zone") and (include_groups or n.head != "group")
    ]
    _check_fits(target, picked)
    before = touching_pairs(target)
    numbering = Numbering(target, references)
    nets_before = target.net_names()
    counts: Counter[str] = Counter()
    renames: list[dict[str, str]] = []
    ids: dict[str, str] = {}
    made: list[tuple[Node, Node]] = []
    copied = Copied()
    for node in [n for n in picked if n.head != "group"]:
        copy = _renew(node, ids)
        if node.head == "footprint":
            for part in [n for n in copy.nodes() if n.head in _UNLINK]:
                copy.remove(part)
            old = reference_of(node)
            new = numbering(old)
            if new != old:
                renames.append({"from": old, "to": new})
            field = field_node(copy, "Reference")
            assert field is not None
            field.set(1, new)
            place(copy, move(point_of(node, "at")), rotation_of(node) + move.rotation)
            for pad in copy.find_all("pad"):
                _map_net(target, pad, net_map, source)
            copied.footprints += 1
        else:
            if node.head == "gr_rect" and move.rotation % 90:
                copy = _turned_rectangle(copy, move)
            else:
                _move_points(copy, move)
            # A copied zone is unfilled until it is filled again.
            for part in [n for n in copy.nodes() if n.head in ("filled_polygon", "fill_segments")]:
                copy.remove(part)
            _map_net(target, copy, net_map, source)
        made.append((node, copy))
        counts[kind_name(node)] += 1
    for group in [n for n in picked if n.head == "group"]:
        copy = _renew(group, ids)
        members = copy.find("members")
        assert members is not None
        for i, member in enumerate(members.atoms()):
            members.set(i, ids.get(member.value, member.value))
        if any(m in ids.values() for m in GROUP.read(copy)["members"]):
            made.append((group, copy))
            counts["group"] += 1
    for node, copy in made:
        message = None
        if edit.live and copy.head == "footprint":
            message = build_message(copy, read_footprint(copy), target)
        edit.add(copy, message)
        copied.uuid_map[item_id(node) or ""] = item_id(copy) or ""
    try:
        refuse_new_contact(target, before, "copy_board_items")
    except OkmError as exc:
        raise _blocked(
            "net_merge",
            "The copies would touch copper of another net. Nothing was changed.",
            hint="Change net_map or the offset.",
            reasons=exc.fields.get("reasons"),
        ) from exc
    copied.plan = {
        "counts": dict(sorted(counts.items())),
        "reference_renames": renames,
        "nets_created": sorted(target.net_names() - nets_before),
        "conflicts": [],
    }
    return copied
