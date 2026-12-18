# SPDX-License-Identifier: Apache-2.0
"""Groups of board items, as a board item kind (``edit.add(new_group(name, uuids))``)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from kipy.proto.board import board_types_pb2
from kipy.proto.common.types import enums_pb2

from ..documents import new_uuid
from ..sexpr import Node, build
from .items import Facts, ItemKind, Version, is_locked, item_id, register_kind
from .model import BoardDoc


def members_of(group: Node) -> list[str]:
    members = group.find("members")
    return [a.value for a in members.atoms()] if members is not None else []


def groups_of(board: BoardDoc) -> list[Node]:
    return list(board.root.find_all("group"))


def group_by_member(board: BoardDoc) -> dict[str, Node]:
    """The group of every item that is in one."""
    return {uuid: group for group in groups_of(board) for uuid in members_of(group)}


def new_group(name: str, members: Iterable[str]) -> Node:
    return build("group", name, build("uuid", new_uuid()), build("members", *members))


def leave_groups(board: BoardDoc, gone: Iterable[str]) -> None:
    """Take deleted items out of their groups. Like KiCad, drop a group with nothing left."""
    left = set(gone)
    for group in groups_of(board):
        members = group.find("members")
        before = members.atoms() if members is not None else []
        if members is None or not left & {a.value for a in before}:
            continue
        for atom in before:
            if atom.value in left:
                members.remove(atom)
        if not members.atoms():
            left.add(item_id(group) or "")
            board.root.remove(group)


def _read(group: Node) -> Facts:
    return {
        "type": "group",
        "name": group.get(0) or "",
        "members": sorted(members_of(group)),
        "locked": is_locked(group),
        "design_block": group.value_of("lib_id"),
    }


def _write(group: Node, facts: Facts) -> None:
    if "name" in facts:
        group.set(0, facts["name"])
    if "locked" in facts:
        if facts["locked"]:
            _put(group, build("locked", True))
        else:
            _drop(group, "locked")
    if "design_block" in facts:
        if facts["design_block"]:
            _put(group, build("lib_id", facts["design_block"]))
        else:
            _drop(group, "lib_id")
    if "members" in facts:
        _put(group, build("members", *facts["members"]))


def _drop(group: Node, head: str) -> None:
    if (old := group.find(head)) is not None:
        group.remove(old)


def _put(group: Node, new: Node) -> None:
    old, members = group.find(new.head), group.find("members")
    if old is not None:
        group.replace(old, new)
    elif members is not None:  # KiCad writes the members last
        group.insert_before(members, new)
    else:
        group.append(new)


def _fill(message: Any, facts: Facts) -> None:
    if "name" in facts:
        message.name = facts["name"]
    if "members" in facts:
        del message.items[:]
        for uuid in facts["members"]:
            message.items.add().value = uuid


def _loss(group: Node, version: Version) -> str | None:
    if version is None or version[0] < 10:
        return "the group, because only KiCad 10 can make or change one"
    if is_locked(group):
        return "its lock"
    return "its design block link" if group.value_of("lib_id") else None


GROUP = register_kind(
    ItemKind(
        "group",
        "group",
        read=_read,
        write=_write,
        writable=frozenset({"name", "members", "locked", "design_block"}),
        message=board_types_pb2.Group,
        object_type=enums_pb2.KiCadObjectType.KOT_PCB_GROUP,
        fill=_fill,
        lost_by_api=_loss,
    )
)


def _read_generated(node: Node) -> Facts:
    return {
        "type": "generated",
        "generator": node.value_of("type") or "",
        "members": sorted(members_of(node)),
        "locked": is_locked(node),
    }


def _write_generated(node: Node, facts: Facts) -> None:
    if "members" in facts:
        _put(node, build("members", *facts["members"]))


#: A generator such as a length-tuning pattern: written whole in the file, never through the API.
GENERATED = register_kind(
    ItemKind(
        "generated",
        "generated",
        read=_read_generated,
        write=_write_generated,
        writable=frozenset({"members"}),
    )
)
