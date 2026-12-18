# SPDX-License-Identifier: Apache-2.0
"""Tools that work on many board items at once: groups, deletions and bulk changes."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import (
    BoardDoc,
    BoardEdit,
    Box,
    board_path,
    edit_board,
    facts_of,
    is_locked,
    item_id,
)
from open_kicad_mcp.kicad.board.annotations import require_live_10
from open_kicad_mcp.kicad.board.bulk_edits import change_items
from open_kicad_mcp.kicad.board.footprint_model import reference_of
from open_kicad_mcp.kicad.board.groups import group_by_member, groups_of, new_group
from open_kicad_mcp.kicad.board.layer_edits import remove_items
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.planned import Plan, PlannedInput, PlannedOutput, edit_planned
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
)
from open_kicad_mcp.kicad.board.selecting import (
    board_only,
    group_tree,
    has_net,
    kind_name,
    matches,
)
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

_SAMPLE = 20


def _bad(field: str, reason: str, message: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _missing(what: str, name: str) -> OkmError:
    return OkmError(ErrorKind.NOT_FOUND, f"The board has no {what} {name}.", what=what, name=name)


class Region(ToolInput):
    """Two opposite corners, in mm."""

    x1: Millimetres
    y1: Millimetres
    x2: Millimetres
    y2: Millimetres

    @property
    def box(self) -> Box:
        box = Box.around([(self.x1, self.y1), (self.x2, self.y2)])
        assert box is not None
        return box


# edit_board_group ---------------------------------------------------------------------------------

Action = Literal[
    "create", "ungroup", "add", "remove", "rename", "lock", "unlock", "set_design_block_link"
]


class EditBoardGroupInput(BoardEditInput):
    action: Action
    group: Annotated[
        str | None, Field(description="UUID or unique name. Every action but create.")
    ] = None
    name: Annotated[str | None, Field(min_length=1, description="create and rename.")] = None
    members: Annotated[
        list[str] | None,
        Field(
            min_length=1,
            description="create, add and remove: UUIDs of items or groups, or references of "
            "footprints.",
        ),
    ] = None
    design_block: Annotated[
        str | None, Field(description='set_design_block_link: library:block, or "" for none.')
    ] = None


class Group(Record):
    uuid: str
    name: str
    locked: bool
    member_count: int
    design_block: str | None


class Member(Record):
    uuid: str
    kind: str
    reference: str | None


class EditBoardGroupOutput(BoardEditOutput):
    group: Annotated[Group, Field(description="After ungroup: the group as it was.")]
    members: list[Member]


_NEEDS = {
    "create": ("name", "members"),
    "add": ("group", "members"),
    "remove": ("group", "members"),
    "rename": ("group", "name"),
    "set_design_block_link": ("group", "design_block"),
}


def _find_group(board: BoardDoc, wanted: str) -> Node:
    groups = groups_of(board)
    found = [g for g in groups if item_id(g) == wanted] or [g for g in groups if g.get(0) == wanted]
    if not found:
        raise _missing("group", wanted)
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(found)} groups are called {wanted}. Use a UUID.",
            candidates=[{"uuid": item_id(g), "name": g.get(0)} for g in found],
        )
    return found[0]


def _find_member(board: BoardDoc, wanted: str) -> Node:
    found = board.item(wanted)
    if found is not None and (found.head == "group" or found in list(board.items())):
        return found
    named = [f for f in board.footprints() if reference_of(f) == wanted]
    if not named:
        raise _missing("item", wanted)
    if len(named) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(named)} footprints are called {wanted}. Use a UUID.",
            candidates=[{"uuid": item_id(f), "reference": wanted} for f in named],
        )
    return named[0]


def _describe(node: Node) -> Member:
    reference = reference_of(node) if node.head == "footprint" else None
    return Member(uuid=item_id(node) or "", kind=kind_name(node), reference=reference)


async def edit_board_group(args: EditBoardGroupInput, ctx: ToolContext) -> EditBoardGroupOutput:
    needs = _NEEDS.get(args.action, ("group",))
    for name in ("group", "name", "members", "design_block"):
        given = getattr(args, name) is not None
        if given != (name in needs):
            how = "needs" if name in needs else "does not take"
            raise _bad(name, "wrong_arguments", f"{args.action} {how} {name}.")

    def plan(edit: BoardEdit) -> tuple[Node, Group, list[Member]]:
        board = edit.board
        require_live_10(edit, "ipc_groups", "or change groups")
        group = None if args.group is None else _find_group(board, args.group)
        nodes = [_find_member(board, m) for m in args.members or ()]
        uuids = list(dict.fromkeys(item_id(n) or "" for n in nodes))
        if args.action in ("create", "add"):
            _check_new_members(board, uuids, group)
        if group is None:
            group = edit.add(new_group(args.name or "", sorted(uuids)))
        elif args.action == "ungroup":
            facts = _group(group)
            members = [_describe(n) for n in map(board.item, facts_of(group)["members"]) if n]
            remove_items(edit, [group])
            return group, facts, members
        elif args.action == "add":
            edit.update(group, {"members": sorted({*facts_of(group)["members"], *uuids})})
        elif args.action == "remove":
            left = sorted(set(facts_of(group)["members"]) - set(uuids))
            if not left:
                raise _bad("members", "empty_group", "That would empty the group. Use ungroup.")
            edit.update(group, {"members": left})
        elif args.action == "rename":
            edit.update(group, {"name": args.name})
        elif args.action == "set_design_block_link":
            board.info.require("fmt_design_block_pcb")
            link = args.design_block or ""
            if link and not all(link.partition(":")[::2]):
                raise _bad("design_block", "not_a_library_id", "Give it as library:block.")
            edit.update(group, {"design_block": link or None})
        else:
            edit.update(group, {"locked": args.action == "lock"})
        members = [_describe(n) for n in map(board.item, facts_of(group)["members"]) if n]
        return group, _group(group), members

    result = await edit_board(
        ctx,
        args.board,
        plan,
        operation="edit_board_group",
        expected_revision=args.expected_revision,
    )
    _, facts, members = result.value
    return EditBoardGroupOutput(group=facts, members=members, **result.fields())


def _group(node: Node) -> Group:
    facts = facts_of(node)
    return Group(
        uuid=item_id(node) or "",
        name=facts["name"],
        locked=facts["locked"],
        member_count=len(facts["members"]),
        design_block=facts["design_block"],
    )


def _check_new_members(board: BoardDoc, uuids: list[str], group: Node | None) -> None:
    """An item is in one group at most, and a group is never inside itself."""
    owner, own = group_by_member(board), None if group is None else item_id(group)
    taken = [u for u in uuids if u in owner and owner[u] is not group]
    if taken:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{len(taken)} item(s) are in another group already, the first in "
            f"{owner[taken[0]].get(0)!r}.",
            reason="already_grouped",
            hint="Take them out of that group first.",
            details=[{"uuid": u, "group": item_id(owner[u])} for u in taken],
        )
    if own is not None:
        tree = group_tree(board)
        if any(u == own or own in tree.get(u, ()) for u in uuids):
            raise _bad("members", "group_cycle", "A group cannot be inside itself.")


# delete_board_items -------------------------------------------------------------------------------

DeletedKind = Literal[
    "tracks",
    "arcs",
    "vias",
    "zones",
    "zone_fills",
    "rule_areas",
    "graphics",
    "text",
    "dimensions",
    "footprints",
    "drc_markers",
    "teardrops",
    "reference_images",
    "tables",
    "barcodes",
    "points",
]


class FootprintFilter(ToolInput):
    front: bool = True
    back: bool = True
    board_only: Annotated[
        bool, Field(description="Only footprints that are not in the schematic by design.")
    ] = False


class DeleteBoardItemsInput(PlannedInput):
    kinds: Annotated[
        list[DeletedKind],
        Field(min_length=1, description="zone_fills: empty the zones but keep them."),
    ]
    layers: Annotated[
        list[str] | None,
        Field(min_length=1, description="Only items with all of their layers among these."),
    ] = None
    nets: Annotated[
        list[str] | None, Field(min_length=1, description="Only copper on these nets.")
    ] = None
    region: Annotated[Region | None, Field(description="Only items fully inside.")] = None
    footprint_filter: FootprintFilter | None = None
    include_locked: Annotated[
        bool, Field(description="Select locked items too. One locked item then blocks it all.")
    ] = False
    include_edge_cuts: Annotated[
        bool, Field(description="Also delete graphics on Edge.Cuts, the board's outline.")
    ] = False


class DeletePlan(Record):
    counts: dict[str, int]
    skipped_locked: list[str]
    skipped_edge_cuts: int
    uuids_sample: Annotated[list[str], Field(description=f"The first {_SAMPLE}.")]


class DeleteBoardItemsOutput(PlannedOutput):
    plan: DeletePlan
    deleted: Annotated[dict[str, int] | None, Field(description="By kind. Null on a dry run.")]
    unsupported: Annotated[
        list[dict[str, str]], Field(description="Kinds that a board does not hold where it is.")
    ]


async def delete_board_items(
    args: DeleteBoardItemsInput, ctx: ToolContext
) -> DeleteBoardItemsOutput:
    kinds = {kind.removesuffix("s"): kind for kind in args.kinds}
    if args.nets is not None and not any(map(has_net, kinds)):
        raise _bad("nets", "no_copper_kind", "None of these kinds can be on a net.")
    if args.footprint_filter is not None and "footprint" not in kinds:
        raise _bad("footprint_filter", "not_applicable", "It needs footprints among the kinds.")

    def plan(edit: BoardEdit) -> Plan:
        board = edit.board
        layers = None if args.layers is None else [board.layers.resolve(n) for n in args.layers]
        nets = None if args.nets is None else [resolve_net(board, n, ctx.warn) for n in args.nets]
        region = None if args.region is None else args.region.box
        counts = Counter(dict.fromkeys(kinds.values(), 0))
        gone, locked, edges, sample = list[Node](), list[str](), 0, list[str]()
        for node in board.items():
            kind = kind_name(node)
            unfill = kind == "zone" and kind not in kinds and "zone_fill" in kinds
            if kind not in kinds and not unfill:
                continue
            if kind == "footprint" and not _wanted_footprint(args.footprint_filter, node):
                continue
            if not matches(board, node, layers, nets, region):
                continue
            if unfill and not facts_of(node)["filled"]:
                continue
            uuid = item_id(node) or ""
            if node.value_of("layer") == EDGE and not args.include_edge_cuts:
                edges += 1
                continue
            if is_locked(node) and not args.include_locked:
                locked.append(uuid)
                continue
            counts["zone_fills" if unfill else kinds[kind]] += 1
            sample += [uuid] if len(sample) < _SAMPLE else []
            if unfill:
                edit.update(node, {"filled": False})
            else:
                gone.append(node)
        remove_items(edit, gone)
        return {
            "counts": dict(counts),
            "skipped_locked": locked,
            "skipped_edge_cuts": edges,
            "uuids_sample": sample,
        }

    done = await edit_planned(ctx, args, plan, operation="delete_board_items")
    unsupported = [{"kind": "drc_markers", "reason": "KiCad keeps its markers outside the board."}]
    return DeleteBoardItemsOutput(
        plan=DeletePlan(**done.plan),
        deleted=None if args.dry_run else done.plan["counts"],
        unsupported=unsupported if "drc_markers" in args.kinds else [],
        **done.fields(),
    )


def _wanted_footprint(wanted: FootprintFilter | None, footprint: Node) -> bool:
    if wanted is None:
        return True
    side = wanted.back if footprint.value_of("layer") == "B.Cu" else wanted.front
    return side and (not wanted.board_only or board_only(footprint))


# batch_edit_board_items ---------------------------------------------------------------------------

EditedKind = Literal["track", "arc", "via", "zone", "graphic", "text", "footprint"]
ViaType = Literal["through", "blind_buried", "micro"]


class Between(ToolInput):
    min: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0
    max: Annotated[float | None, Field(ge=0, allow_inf_nan=False)] = None

    def holds(self, value: float | None) -> bool:
        if value is None or value < self.min - 1e-9:
            return False
        return self.max is None or value <= self.max + 1e-9


class ItemFilter(ToolInput):
    """Every condition given must hold. At least one is needed."""

    kinds: Annotated[list[EditedKind] | None, Field(min_length=1)] = None
    nets: Annotated[list[str] | None, Field(min_length=1)] = None
    netclasses: Annotated[list[str] | None, Field(min_length=1)] = None
    layers: Annotated[
        list[str] | None,
        Field(min_length=1, description="Only items with all of their layers among these."),
    ] = None
    width: Annotated[Between | None, Field(description="Of tracks, arcs and graphics.")] = None
    via_diameter: Between | None = None
    via_type: ViaType | None = None
    region: Annotated[Region | None, Field(description="Only items fully inside.")] = None
    uuids: Annotated[list[str] | None, Field(min_length=1)] = None
    locked: bool | None = None


class ItemChanges(ToolInput):
    width: Annotated[PositiveMm | None, Field(description="Tracks, arcs and graphics.")] = None
    layer: Annotated[
        str | None, Field(description="Tracks, arcs, graphics, text, and zones on one layer.")
    ] = None
    via_diameter: PositiveMm | None = None
    via_drill: PositiveMm | None = None
    via_type: ViaType | None = None
    use_netclass_values: Annotated[
        bool, Field(description="Give tracks, arcs and vias the sizes of their net class.")
    ] = False
    locked: bool | None = None


class BatchEditBoardItemsInput(PlannedInput):
    filter: ItemFilter
    set: ItemChanges


class BatchPlan(Record):
    matched: dict[str, int]
    changed_count: Annotated[int, Field(description="Items that get another value.")]
    changes_sample: Annotated[
        list[dict[str, Any]], Field(description=f"The first {_SAMPLE}: uuid, kind and changes.")
    ]
    skipped: Annotated[
        list[dict[str, str]], Field(description="Matches that stay as they are, with the reason.")
    ]


class BatchEditBoardItemsOutput(PlannedOutput):
    plan: BatchPlan
    changed_count: Annotated[int | None, Field(description="Null on a dry run.")]


def _select(
    board: BoardDoc, wanted: ItemFilter, classes: NetClasses, nets: list[str] | None
) -> Iterable[Node]:
    layers = None
    if wanted.layers is not None:
        layers = [board.layers.resolve(name, field="filter.layers") for name in wanted.layers]
    kinds = wanted.kinds or EditedKind.__args__  # pyright: ignore[reportAttributeAccessIssue]
    region = None if wanted.region is None else wanted.region.box
    for node in board.items():
        if kind_name(node) not in kinds or not matches(board, node, layers, nets, region):
            continue
        facts = facts_of(node)
        if wanted.netclasses is not None:
            net = board.net_of(node) if has_net(kind_name(node)) else None
            own = (
                {str(c.get("name")) for c in classes.classes_of(net)} or {"Default"} if net else ()
            )
            if not set(own) & set(wanted.netclasses):
                continue
        width = facts.get("width") if kind_name(node) != "text" else None
        if wanted.width is not None and not wanted.width.holds(width):
            continue
        if wanted.via_diameter is not None and not wanted.via_diameter.holds(facts.get("diameter")):
            continue
        if wanted.via_type is not None and facts.get("via_type") != wanted.via_type:
            continue
        if wanted.uuids is not None and item_id(node) not in wanted.uuids:
            continue
        if wanted.locked is None or is_locked(node) == wanted.locked:
            yield node


async def batch_edit_board_items(
    args: BatchEditBoardItemsInput, ctx: ToolContext
) -> BatchEditBoardItemsOutput:
    if not args.filter.model_dump(exclude_none=True):
        raise _bad("filter", "missing_filter", "Give at least one condition.")
    changes = args.set.model_dump(exclude_none=True, exclude_defaults=True)
    if not changes:
        raise _bad("set", "no_value", "Give at least one value to set.")
    if args.set.use_netclass_values and {"width", "via_diameter", "via_drill"} & changes.keys():
        raise _bad("set", "contradiction", "use_netclass_values sets the sizes itself.")
    classes = NetClasses.of_board(board_path(ctx, args.board))
    for name in args.filter.netclasses or ():
        if name != "Default":
            classes.require(name)
    refill: list[int] = []

    def plan(edit: BoardEdit) -> Plan:
        board = edit.board
        wanted = changes.copy()
        if "layer" in wanted:
            wanted["layer"] = board.layers.resolve(wanted["layer"], field="set.layer")
        nets = args.filter.nets
        if nets is not None:
            nets = [resolve_net(board, n, ctx.warn, field="filter.nets") for n in nets]
        for uuid in args.filter.uuids or ():
            if board.item(uuid) is None:
                raise _missing("item", uuid)
        found = list(_select(board, args.filter, classes, nets))
        done = change_items(edit, found, wanted, classes)
        refill.append(done.zones)
        return {
            "matched": dict(sorted(Counter(map(kind_name, found)).items())),
            "changed_count": len(done.changed),
            "changes_sample": done.changed[:_SAMPLE],
            "skipped": done.skipped,
        }

    done = await edit_planned(ctx, args, plan, operation="batch_edit_board_items")
    if refill[-1]:
        ctx.warn(
            "zones_need_refill",
            f"{refill[-1]} zone(s) change layer and lose their fill. Fill the zones again.",
        )
    return BatchEditBoardItemsOutput(
        plan=BatchPlan(**done.plan),
        changed_count=None if args.dry_run else done.plan["changed_count"],
        **done.fields(),
    )
