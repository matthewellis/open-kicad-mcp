# SPDX-License-Identifier: Apache-2.0
"""Taking layers off a board, and moving items between layers (A-INV-PCB-05)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ...errors import ErrorKind, OkmError
from ..sexpr import Node
from .access import BoardEdit, refuse_locked
from .contact import CopperMap
from .footprint_model import reference_of
from .footprints import flip_footprint, require_flip
from .groups import leave_groups
from .items import KINDS, facts_of, is_locked, item_id
from .layers import LAYER_ORDER, is_copper
from .model import BoardDoc

_FOOTPRINT = ("footprint", "module")


def written_layers(node: Node) -> list[str]:
    """The layer names that an item states itself, wildcards such as ``*.Cu`` included."""
    row = node.find("layers") or node.find("layer")
    atoms = row.atoms() if row is not None else []
    return [a.value for a in atoms if a.raw != "knockout"]


def remove_items(edit: BoardEdit, nodes: Iterable[Node]) -> list[str]:
    """Delete items and take them out of their groups. Returns their UUIDs."""
    found = list(nodes)
    edit.delete(found)
    gone = [item_id(n) or "" for n in found]
    leave_groups(edit.board, gone)
    for tuned in list(edit.board.root.find_all("generated")):  # length tuning patterns
        members = tuned.find("members")
        listed = members.atoms() if members is not None else []
        left = [a for a in listed if a.value not in gone]
        if members is None or len(left) == len(listed):
            continue
        if not left:
            edit.board.root.remove(tuned)
        for atom in listed if left else ():
            if atom not in left:
                members.remove(atom)
    return gone


def touch(edit: BoardEdit, footprint: Node) -> None:
    """Record a change inside a footprint that the file route made directly."""
    assert not edit.live
    if all(node is not footprint for node, _ in edit.updated):
        edit.updated.append((footprint, {}))


# Removing layers ----------------------------------------------------------------------------------


def items_on(board: BoardDoc, layers: Collection[str]) -> dict[str, int]:
    """How many items, footprint children included, are on each of the layers."""
    counts: Counter[str] = Counter()
    for item in board.items():
        parts = item.nodes() if item.head in _FOOTPRINT else (item,)
        for node in parts:
            counts.update(set(layers) & set(written_layers(node)))
    return {name: counts[name] for name in sorted(counts, key=LAYER_ORDER.__getitem__)}


def clear_layers(edit: BoardEdit, layers: Collection[str]) -> None:
    """Delete what is only on these layers, and take them off the items that are on others too."""
    layers, gone = set(layers), list[Node]()

    def affected(item: Node) -> bool:
        if item.head in _FOOTPRINT:
            return _strip_footprint(item, layers, write=False)
        return bool(layers & set(written_layers(item)))

    refuse_locked([n for n in edit.board.items() if affected(n) and is_locked(n)], "deleted")
    for item in list(edit.board.items()):
        if item.head in _FOOTPRINT:
            if _strip_footprint(item, layers, write=True):
                touch(edit, item)
            continue
        named = written_layers(item)
        kept = [name for name in named if name not in layers]
        if item.head == "zone":
            if len(kept) < len(named) and kept:
                edit.update(item, {"layers": kept})
            elif len(kept) == len(named):
                filled = (n.value_of("layer") for n in item.find_all("filled_polygon"))
                if layers & set(filled):
                    edit.update(item, {"filled": False})
            else:
                gone.append(item)
        elif len(kept) < len(named):
            gone.append(item)
    remove_items(edit, gone)


def _strip_footprint(footprint: Node, layers: Collection[str], *, write: bool) -> bool:
    """Take the layers off the children of a footprint. Returns whether any was there."""
    found = False
    for child in list(footprint.nodes()):
        row = child.find("layers") or child.find("layer")
        if row is None:
            continue
        named = written_layers(child)
        kept = [name for name in named if name not in layers]
        if len(kept) == len(named):
            continue
        if child.head == "property":
            raise OkmError(
                ErrorKind.PLAN_BLOCKED,
                f"{reference_of(footprint)} has its field {child.get(0)} on {named[0]}, and a "
                "field cannot be deleted with its layer.",
                reason="layer_has_fields",
                hint="Move the fields to another layer first.",
                operation="set_board_layers",
                reasons=[
                    {
                        "code": "layer_has_fields",
                        "layer": named[0],
                        "reference": reference_of(footprint),
                        "uuid": item_id(footprint),
                    }
                ],
            )
        found = True
        if not write:
            continue
        if not kept:
            footprint.remove(child)
            continue
        for atom in [a for a in row.atoms() if a.value in layers]:
            row.remove(atom)
        stack = child.find("padstack")
        for part in list(stack.find_all("layer")) if stack is not None else ():
            if part.get(0) in layers:
                assert stack is not None
                stack.remove(part)
    return found


# Moving items between layers ----------------------------------------------------------------------

#: What the tools call a top-level item.
_KIND_OF = {
    "segment": "tracks",
    "arc": "arcs",
    "via": "vias",
    "zone": "zones",
    "gr_text": "text",
    "gr_text_box": "text",
    "dimension": "dimensions",
    "footprint": "footprints",
}


def kind_word(node: Node) -> str:
    return _KIND_OF.get(node.head, "graphics")


@dataclass
class Moves:
    """What :func:`move_items` did, by ``from→to`` and kind."""

    counts: dict[str, Counter[str]] = field(default_factory=dict[str, Counter[str]])
    skipped_locked: list[str] = field(default_factory=list[str])
    blind_vias: list[str] = field(default_factory=list[str])
    not_moved: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    zones: int = 0

    def add(self, old: str, new: str, kind: str) -> None:
        self.counts.setdefault(f"{old}→{new}", Counter())[kind] += 1


def move_items(
    edit: BoardEdit, where: Mapping[str, str], kinds: Collection[str], include_locked: bool
) -> Moves:
    """Move the items on each key of ``where`` to its value, all at once."""
    moves, copper = Moves(), edit.board.layers.copper
    before = touching_pairs(edit.board) if any(map(is_copper, where)) else None
    bad_vias: list[dict[str, Any]] = []
    for item in list(edit.board.items()):
        kind = kind_word(item)
        if kind == "footprints":
            _move_footprint(edit, item, where, kinds, include_locked, moves)
            continue
        if kind not in kinds:
            continue
        if kind == "vias":
            changes = _via_changes(item, where, copper, bad_vias)
        else:
            changes = _layer_changes(item, where)
        if not changes:
            continue
        uuid = item_id(item) or ""
        if is_locked(item) and not include_locked:
            moves.skipped_locked.append(uuid)
            continue
        if item.head not in KINDS:
            moves.not_moved.append({"uuid": uuid, "kind": item.head, "reason": "unsupported_item"})
            continue
        named = written_layers(item)
        edit.update(item, changes)
        if kind == "vias":
            moves.blind_vias.append(uuid)
        moves.zones += kind == "zones"
        for old in named:
            if old in where:
                moves.add(old, where[old], kind)
    if bad_vias:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{len(bad_vias)} via(s) would no longer join two layers as their type needs.",
            reason="invalid_via_span",
            hint="Change or delete these vias first, or leave vias out of kinds.",
            operation="swap_board_layers",
            reasons=bad_vias,
        )
    if before is not None:
        refuse_new_contact(edit.board, before, "swap_board_layers")
    return moves


def _layer_changes(item: Node, where: Mapping[str, str]) -> dict[str, Any]:
    named = written_layers(item)
    if not where.keys() & set(named):
        return {}
    if item.head == "zone":
        return {"layers": sorted({where.get(n, n) for n in named}, key=_order)}
    target = where.get(named[0])
    if target is None:
        return {}
    if len(named) > 1 and target not in ("F.Cu", "B.Cu"):
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"An item with its own solder mask opening cannot move to {target}.",
            reason="multi_layer_graphic",
            operation="swap_board_layers",
            reasons=[{"code": "multi_layer_graphic", "uuid": item_id(item), "kind": item.head}],
        )
    return {"layer": target}


def _order(name: str) -> int:
    return LAYER_ORDER.get(name, len(LAYER_ORDER))


def _via_changes(
    via: Node, where: Mapping[str, str], copper: list[str], bad: list[dict[str, Any]]
) -> dict[str, Any]:
    facts = facts_of(via)
    changes: dict[str, Any] = {}
    if facts["via_type"] != "through":
        old = facts["start_layer"], facts["end_layer"]
        new = [where.get(name, name) for name in old]
        if new != list(old):
            new.sort(key=copper.index)
            whole = new == [copper[0], copper[-1]]
            apart = copper.index(new[1]) - copper.index(new[0])
            if not apart or whole or (facts["via_type"] == "micro" and apart > 1):
                bad.append(
                    {
                        "code": "invalid_via_span",
                        "uuid": item_id(via),
                        "from": list(old),
                        "to": new,
                        "via_type": facts["via_type"],
                    }
                )
            changes = {"start_layer": new[0], "end_layer": new[1]}
    stack = facts["padstack"]
    if stack and stack["mode"] == "custom" and where.keys() & stack["diameters"].keys() - {"F.Cu"}:
        sizes = {where.get(n, n) if n != "F.Cu" else n: d for n, d in stack["diameters"].items()}
        changes["padstack"] = stack | {"diameters": sizes}
    drilled = facts["backdrill"]
    if drilled:
        cuts = {k: where.get(drilled[k], drilled[k]) for k in drilled if k.startswith("must_cut")}
        if cuts.items() - drilled.items():
            changes["backdrill"] = drilled | cuts
    return changes


def _move_footprint(
    edit: BoardEdit,
    footprint: Node,
    where: Mapping[str, str],
    kinds: Collection[str],
    include_locked: bool,
    moves: Moves,
) -> None:
    side = footprint.value_of("layer") or ""
    flips = "footprints" in kinds and {side, where.get(side)} == {"F.Cu", "B.Cu"}
    children = [
        child
        for child in (footprint.nodes() if "footprint_items" in kinds and not flips else ())
        if child.head.startswith("fp_") or child.head == "property"
        if where.keys() & set(written_layers(child))
    ]
    if not flips and not children:
        return
    if is_locked(footprint) and not include_locked:
        moves.skipped_locked.append(item_id(footprint) or "")
        return
    refuse_locked([footprint] if is_locked(footprint) else [], "moved to other layers")
    if flips:
        if edit.live:
            require_flip(edit.version)
        flip_footprint(edit, footprint)
        moves.add(side, where[side], "footprints")
        return
    if edit.live:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad's API cannot move the graphics of a footprint to other layers.",
            capability="ipc_footprint_graphics",
            hint="Leave footprint_items out of kinds, or close the board in KiCad and retry.",
        )
    for child in children:
        row = child.find("layers") or child.find("layer")
        assert row is not None
        for i, atom in enumerate(row.atoms()):
            if atom.value in where:
                moves.add(atom.value, where[atom.value], "footprint_items")
                row.set(i, where[atom.value])
    touch(edit, footprint)


# Contact ------------------------------------------------------------------------------------------


#: Two conductors, by the identity of their nodes, and one layer on which they touch.
Contacts = dict[tuple[int, int], tuple[Node, Node, str]]


def touching_pairs(board: BoardDoc) -> Contacts:
    """Every pair of conductors of different nets that touch."""
    everything, found = CopperMap(board), Contacts()
    for item in everything.items:
        for other, layer in everything.touching(item):
            a, b = sorted((id(item.node), id(other.node)))
            found.setdefault((a, b), (item.node, other.node, layer))
    return found


def refuse_new_contact(board: BoardDoc, before: Contacts, operation: str) -> None:
    """Moving copper must not join two nets that were apart. Old contacts are not our business."""
    new = [pair for key, pair in touching_pairs(board).items() if key not in before]
    if new:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{len(new)} item(s) would touch copper of another net on {new[0][2]}. Nothing was "
            "changed.",
            reason="other_net_contact",
            operation=operation,
            reasons=[
                {
                    "code": "other_net_contact",
                    "uuids": [item_id(a), item_id(b)],
                    "nets": [board.net_of(a), board.net_of(b)],
                    "layer": layer,
                }
                for a, b, layer in new
            ],
        )
