# SPDX-License-Identifier: Apache-2.0
"""The same change to many board items at once, as one plan."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ...errors import ErrorKind, OkmError
from ..netclasses import NetClasses
from ..sexpr import Node
from .access import BoardEdit, refuse_locked
from .contact import TOUCH_MM, CopperMap, distance_to
from .items import Facts, differences, facts_of, is_locked, item_id, kind_of
from .layer_edits import refuse_new_contact, touching_pairs, written_layers
from .layers import is_copper
from .selecting import kind_name

#: What can be set on each kind of item.
_APPLIES = {
    "track": {"width", "layer", "use_netclass_values", "locked"},
    "arc": {"width", "layer", "use_netclass_values", "locked"},
    "via": {"via_diameter", "via_drill", "via_type", "use_netclass_values", "locked"},
    "zone": {"layer", "locked"},
    "graphic": {"width", "layer", "locked"},
    "text": {"layer", "locked"},
    "footprint": {"locked"},
}


@dataclass
class Done:
    changed: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    skipped: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    #: Zones that lost their fill.
    zones: int = 0


class _SkipError(Exception):
    """The reason why an item stays as it is."""


def change_items(
    edit: BoardEdit, nodes: Sequence[Node], wanted: Facts, classes: NetClasses
) -> Done:
    """Give every item the values that apply to it.

    An item that cannot take a value is skipped as a whole and reported. A locked item blocks
    the plan when its geometry would change, unless the same call unlocks it.
    """
    done = Done()
    kinds = {kind_name(n) for n in nodes}
    if nodes and (wrong := sorted(wanted.keys() - set[str]().union(*(_APPLIES[k] for k in kinds)))):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"None of the matching items has a {wrong[0]}.",
            field=f"set.{wrong[0]}",
            reason="property_not_applicable",
        )
    planned: list[tuple[Node, Facts]] = []
    for node in nodes:
        try:
            facts = _facts_for(edit, node, wanted, classes)
        except _SkipError as exc:
            done.skipped.append(_skip(node, str(exc)))
            continue
        names = set(differences(facts, facts_of(node)))
        if facts := {name: value for name, value in facts.items() if name in names}:
            planned.append((node, facts))
    if "layer" in wanted:
        planned = _keep_connected(edit, planned, done)
    locked = [
        node
        for node, facts in planned
        if is_locked(node) and kind_of(node).geometry & facts.keys() and facts.get("locked", True)
    ]
    refuse_locked(locked, "changed")
    shapes = any({"width", "layer", "diameter"} & facts.keys() for _, facts in planned)
    before = touching_pairs(edit.board) if shapes else None
    for node, facts in planned:
        old = facts_of(node)
        _apply(edit, node, facts)
        done.zones += node.head == "zone" and "layers" in facts
        done.changed.append(
            {
                "uuid": item_id(node) or "",
                "kind": kind_name(node),
                "changes": {
                    name: {"from": old[name], "to": value} for name, value in sorted(facts.items())
                },
            }
        )
    if before is not None:
        refuse_new_contact(edit.board, before, "batch_edit_board_items")
    return done


def _apply(edit: BoardEdit, node: Node, facts: Facts) -> None:
    """Unlock first and lock last, because a lock refuses the other changes."""
    lock = {"locked": facts["locked"]} if "locked" in facts else {}
    rest = {name: value for name, value in facts.items() if name != "locked"}
    for step in (lock, rest) if lock.get("locked") is False else (rest, lock):
        if step:
            edit.update(node, step)


def _skip(node: Node, reason: str) -> dict[str, str]:
    return {"uuid": item_id(node) or "", "reason": reason}


def _facts_for(edit: BoardEdit, node: Node, wanted: Facts, classes: NetClasses) -> Facts:
    kind = kind_name(node)
    if not wanted.keys() <= _APPLIES[kind]:
        raise _SkipError("not_applicable")
    facts: Facts = {name: wanted[name] for name in ("locked", "width") if name in wanted}
    if kind == "via":
        return facts | _via_facts(edit, node, wanted, classes)
    if "layer" in wanted:
        named = written_layers(node)
        if is_copper(named[0]) != is_copper(wanted["layer"]):
            raise _SkipError("other_layer_class")
        if kind == "zone":
            if len(named) > 1:
                raise _SkipError("zone_on_several_layers")
            facts["layers"] = [wanted["layer"]]
        elif len(named) > 1 and wanted["layer"] not in ("F.Cu", "B.Cu"):
            raise _SkipError("opens_the_solder_mask")
        else:
            facts["layer"] = wanted["layer"]
    if wanted.get("use_netclass_values"):
        facts["width"] = classes.setting(edit.board.net_of(node) or "", "track_width").value
    return facts


def _via_facts(edit: BoardEdit, node: Node, wanted: Facts, classes: NetClasses) -> Facts:
    old = facts_of(node)
    facts: Facts = {}
    for name in ("diameter", "drill"):
        if f"via_{name}" in wanted:
            facts[name] = wanted[f"via_{name}"]
    if "via_type" in wanted:
        facts["via_type"] = wanted["via_type"]
    now = old | facts
    if wanted.get("use_netclass_values"):
        prefix = "microvia" if now["via_type"] == "micro" else "via"
        net = edit.board.net_of(node) or ""
        try:
            facts |= {n: classes.setting(net, f"{prefix}_{n}").value for n in ("diameter", "drill")}
        except KeyError:  # there is no fallback for microvias
            raise _SkipError("no_netclass_value") from None
        now |= facts
    if "diameter" in facts and old["padstack"]:
        raise _SkipError("has_its_own_padstack")
    if now["drill"] >= now["diameter"]:
        raise _SkipError("drill_not_smaller_than_diameter")
    copper = edit.board.layers.copper
    ends = [copper.index(now["start_layer"]), copper.index(now["end_layer"])]
    whole, apart = sorted(ends) == [0, len(copper) - 1], abs(ends[0] - ends[1])
    if "via_type" in facts and (
        (now["via_type"] == "through") != whole or (now["via_type"] == "micro" and apart != 1)
    ):
        raise _SkipError("span_does_not_fit_via_type")
    return facts


def _keep_connected(
    edit: BoardEdit, planned: list[tuple[Node, Facts]], done: Done
) -> list[tuple[Node, Facts]]:
    """Leave out tracks of which an end would lose copper that it touches now.

    A track that stays can hold back its neighbour, so this repeats until nothing changes.
    """
    everything = CopperMap(edit.board)
    while True:
        moving = {id(node) for node, facts in planned if "layer" in facts}
        loose = {id(n) for n, f in planned if "layer" in f and _loses(everything, n, f, moving)}
        if not loose:
            return planned
        done.skipped += [_skip(n, "would_disconnect") for n, _ in planned if id(n) in loose]
        planned = [(n, f) for n, f in planned if id(n) not in loose]


def _loses(everything: CopperMap, node: Node, facts: Facts, moving: set[int]) -> bool:
    if node.head not in ("segment", "arc"):
        return False
    old, new = written_layers(node)[0], facts["layer"]
    now = facts_of(node)
    own = next(item for item in everything.items if item.node is node)
    for end in (now["start"], now["end"]):
        for other in everything.near(own.box):
            if (
                other.node is not node
                and other.nets & own.nets
                and old in other.shapes
                and new not in other.shapes
                and id(other.node) not in moving
                and distance_to(other.shapes[old], end) <= TOUCH_MM
            ):
                return True
    return False
