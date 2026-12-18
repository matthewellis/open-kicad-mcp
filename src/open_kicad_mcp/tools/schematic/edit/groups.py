# SPDX-License-Identifier: Apache-2.0
"""Groups of schematic items, which KiCad 10 files can hold (A-INV-SCH-06)."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic, read_schematic
from open_kicad_mcp.kicad.schematic.fields import require_units
from open_kicad_mcp.kicad.schematic.groups import (
    drop_empty,
    find_group,
    groups_of,
    members_of,
    new_group,
    refuse_cycle,
    set_design_block,
    set_members,
    take_out,
)
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.items import item_uuid, items_of, kind_of
from open_kicad_mcp.kicad.schematic.symbols import is_set
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..common import SheetEditInput
from .styles import invalid

GroupAction = Literal["create", "ungroup", "add", "remove", "rename", "lock", "unlock", "list"]
_LINK = re.compile(r"[^:\s][^:]*:[^:]+")


class Members(ToolInput):
    uuids: list[str] = Field(default_factory=list[str])
    references: Annotated[
        list[str], Field(description="Symbols by designator, with all units on this sheet.")
    ] = Field(default_factory=list[str])


class SetGroupInput(SheetEditInput):
    action: GroupAction
    group: Annotated[str | None, Field(description="UUID, or a name that is unique.")] = None
    name: str | None = None
    members: Annotated[
        Members | None, Field(description="For create, add and remove. Groups can be members.")
    ] = None
    design_block: Annotated[
        str | None, Field(description="Library:Block to link to; null removes the link.")
    ] = None


class Member(Record):
    uuid: str
    kind: str
    reference: str | None = None


class Group(Record):
    uuid: str
    name: str
    locked: bool
    design_block: str | None
    members: list[Member]
    parent: str | None


class SetGroupOutput(ToolOutput):
    groups: list[Group]
    schematic: str | None = None
    revision: str | None = None
    changed: bool | None = None


async def set_schematic_group(args: SetGroupInput, ctx: ToolContext) -> SetGroupOutput:
    if args.action == "list":
        sheet = await read_schematic(ctx, args.schematic)
        return SetGroupOutput(groups=_describe(sheet.root))
    _check(args)

    def plan(edit: SheetEdit) -> None:
        edit.info.require("fmt_groups_sch")
        if args.action in ("lock", "unlock"):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "KiCad 10 does not load a schematic with a locked group.",
                capability="fmt_group_lock_sch",
            )
        _apply(edit, args, ctx)
        drop_empty(edit.root)

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return SetGroupOutput(groups=_describe(result.root), **result.fields())


def _check(args: SetGroupInput) -> None:
    members = args.members
    if args.action in ("create", "add", "remove"):
        if members is None or not (members.uuids or members.references):
            raise invalid("members", f"{args.action} needs members.", "missing_argument")
    elif members is not None:
        raise invalid("members", f"{args.action} takes no members.", "not_applicable")
    if args.action == "create":
        if args.group is not None:
            raise invalid("group", "Name a new group with name.", "not_applicable")
    elif args.group is None:
        raise invalid("group", f"{args.action} needs the group.", "missing_argument")
    naming = args.model_fields_set & {"name", "design_block"}
    if args.action not in ("create", "rename") and naming:
        raise invalid(min(naming), f"{args.action} takes neither of these.", "not_applicable")
    if args.action == "rename" and args.name is None and "design_block" not in naming:
        raise invalid("name", "rename needs a name or design_block.", "missing_argument")
    if args.design_block is not None and not _LINK.fullmatch(args.design_block):
        raise invalid("design_block", "A design block is named Library:Block.", "bad_library_id")


def _apply(edit: SheetEdit, args: SetGroupInput, ctx: ToolContext) -> None:
    sheet = edit.root
    uuids = _wanted(edit, args.members) if args.members is not None else []
    if args.action == "create":
        _take(sheet, uuids, ctx)
        group = edit.place(new_group(args.name or "", uuids))
        if args.design_block is not None:
            set_design_block(group, args.design_block)
        return
    group = find_group(sheet, args.group or "")
    uuid, members = item_uuid(group), members_of(group)
    match args.action:
        case "add":
            refuse_cycle(sheet, uuid, uuids)
            new = [u for u in uuids if u not in members]
            _take(sheet, new, ctx)
            set_members(group, [*members, *new])
        case "remove":
            if strangers := [u for u in uuids if u not in members]:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{strangers[0]} is not a member of that group.",
                    what="member",
                    name=strangers[0],
                )
            set_members(group, [m for m in members if m not in uuids])
        case "ungroup":
            # The members take the place of the group in the group around it.
            for outer in groups_of(sheet):
                inside = members_of(outer)
                if uuid in inside:
                    at = inside.index(uuid)
                    set_members(outer, [*inside[:at], *members, *inside[at + 1 :]])
            sheet.remove(group)
        case _:
            if args.name is not None:
                group.set(0, args.name)
            if "design_block" in args.model_fields_set:
                set_design_block(group, args.design_block)


def _take(sheet: Node, uuids: list[str], ctx: ToolContext) -> None:
    for uuid, name in take_out(sheet, uuids):
        ctx.warn("moved_from_group", f"{uuid} was in the group {name}.")


def _wanted(edit: SheetEdit, members: Members) -> list[str]:
    items = items_of(edit.root)
    uuids = list(members.uuids)
    for reference in members.references:
        uuids += [item_uuid(n) for n in require_units(edit.root, reference)]
    for uuid in uuids:
        if uuid in items:
            continue
        for path, other in edit.hierarchy.files.items():
            if path != edit.path and uuid in items_of(other.root):
                raise invalid("members", f"{uuid} is on {path.name}.", "member_on_other_sheet")
        raise OkmError(
            ErrorKind.NOT_FOUND, f"The sheet has no item {uuid}.", what="member", name=uuid
        )
    return list(dict.fromkeys(uuids))


def _describe(sheet: Node) -> list[Group]:
    items = items_of(sheet)
    groups = groups_of(sheet)
    parents = {m: item_uuid(g) for g in groups for m in members_of(g)}
    return [
        Group(
            uuid=item_uuid(group),
            name=group.get(0) or "",
            locked=is_set(group, "locked"),
            design_block=group.value_of("lib_id"),
            members=[_member(m, items.get(m)) for m in members_of(group)],
            parent=parents.get(item_uuid(group)),
        )
        for group in groups
    ]


def _member(uuid: str, node: Node | None) -> Member:
    kind = kind_of(node) if node is not None else None
    reference = node_property(node, "Reference") if node is not None and kind == "symbol" else None
    return Member(uuid=uuid, kind=kind or "missing", reference=reference)
