# SPDX-License-Identifier: Apache-2.0
"""Groups of items on a sheet, which KiCad 10 files can hold (A-INV-SCH-06)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from ...errors import ErrorKind, OkmError
from ..documents import new_uuid
from ..sexpr import Node, build
from .items import item_uuid, items_of


def groups_of(sheet: Node) -> list[Node]:
    return list(sheet.find_all("group"))


def members_of(group: Node) -> list[str]:
    members = group.find("members")
    return [a.value for a in members.atoms()] if members is not None else []


def set_members(group: Node, uuids: Sequence[str]) -> None:
    new = build("members", *uuids)
    if (old := group.find("members")) is not None:
        group.replace(old, new)
    else:
        group.append(new)


def find_group(sheet: Node, key: str) -> Node:
    """A group by UUID, or by a name that only one group has."""
    groups = groups_of(sheet)
    found = [g for g in groups if item_uuid(g) == key] or [g for g in groups if g.get(0) == key]
    if len(found) == 1:
        return found[0]
    if found:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(found)} groups are named {key}. Use a UUID.",
            what="group",
            candidates=[item_uuid(g) for g in found],
        )
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The sheet has no group {key}.",
        what="group",
        name=key,
        available=[g.get(0) or item_uuid(g) for g in groups],
    )


def new_group(name: str, uuids: Sequence[str]) -> Node:
    return build("group", name, build("uuid", new_uuid()), build("members", *uuids))


def set_design_block(group: Node, link: str | None) -> None:
    old = group.find("lib_id")
    if link is None:
        if old is not None:
            group.remove(old)
    elif old is not None:
        old.set(0, link)
    elif (anchor := group.find("uuid")) is not None:
        group.insert_after(anchor, build("lib_id", link))


def take_out(sheet: Node, uuids: Iterable[str]) -> list[tuple[str, str]]:
    """Remove items from the groups that they are in. Returns each item and its old group."""
    wanted = set(uuids)
    left: list[tuple[str, str]] = []
    for group in groups_of(sheet):
        members = members_of(group)
        if gone := [m for m in members if m in wanted]:
            set_members(group, [m for m in members if m not in wanted])
            left += [(m, group.get(0) or item_uuid(group)) for m in gone]
    return left


def drop_empty(sheet: Node) -> None:
    """Delete groups without members, and then those that held only such groups."""
    while empty := [g for g in groups_of(sheet) if not members_of(g)]:
        for group in empty:
            sheet.remove(group)
            take_out(sheet, [item_uuid(group)])


def forget_removed(sheet: Node, before: Iterable[str]) -> None:
    """Take the items of ``before`` that are gone out of their groups."""
    if gone := set(before) - items_of(sheet).keys():
        take_out(sheet, gone)
        drop_empty(sheet)


def refuse_cycle(sheet: Node, group: str, members: Iterable[str]) -> None:
    """A group must not come to lie inside itself."""
    nested = {item_uuid(g): members_of(g) for g in groups_of(sheet)}
    waiting = list(members)
    seen: set[str] = set()
    while waiting:
        uuid = waiting.pop()
        if uuid == group:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                "A group cannot be a member of itself, directly or through another group.",
                field="members",
                reason="nesting_cycle",
            )
        if uuid not in seen:
            seen.add(uuid)
            waiting += nested.get(uuid, [])
