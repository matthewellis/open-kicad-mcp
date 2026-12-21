# SPDX-License-Identifier: Apache-2.0
"""edit_board_net: rename, merge or delete a net of a board (A-INV-RTE-12)."""

from __future__ import annotations

from collections import Counter
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from typing import Annotated, Literal

from kipy.board import Board
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, facts_of, is_locked
from open_kicad_mcp.kicad.board.access import board_path, refuse_locked
from open_kicad_mcp.kicad.board.contact import reference_of
from open_kicad_mcp.kicad.board.footprint_messages import changed_by_api
from open_kicad_mcp.kicad.board.placed_pads import same_pads
from open_kicad_mcp.kicad.board.routing import Warn, resolve_net, update
from open_kicad_mcp.kicad.board.schemas import BoardEditOutput
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import TRACKS, PlanInput, Row, bad, carry_out_plan

_COPPER = (*TRACKS, "via", "zone")


class EditBoardNetInput(PlanInput):
    action: Literal["rename", "delete", "merge"]
    net: Annotated[str, Field(description="A net of the board.")]
    new_name: Annotated[
        str | None, Field(description="rename: a name not in use. merge: the net to merge into.")
    ] = None
    delete_copper: Annotated[
        bool,
        Field(description="delete: also delete the tracks, vias and zones of the net."),
    ] = False


class NetEditPlan(Record):
    affected: Annotated[
        dict[str, int], Field(description="Items per kind: pad, track, via, zone, graphic.")
    ]
    pads: list[Row]
    netclass_patterns_matching_old: list[Row]
    schematic_mismatch: Annotated[
        bool, Field(description="The board will no longer agree with its schematic.")
    ]


class EditBoardNetOutput(BoardEditOutput):
    dry_run: bool
    plan: NetEditPlan
    plan_revision: str


def _carriers(board: BoardDoc, net: str) -> tuple[list[Node], list[tuple[Node, Node]]]:
    """The top-level items that carry ``net``, and its pads with their footprints."""
    items = [n for n in board.items() if n.head != "footprint" and board.net_of(n) == net]
    pads = [
        (footprint, pad)
        for footprint in board.footprints()
        for pad in footprint.find_all("pad")
        if board.net_of(pad) == net
    ]
    return items, pads


def _set_table(board: BoardDoc, change: dict[str, str | None]) -> None:
    """Rename (to a name) or remove (to None) rows of a KiCad 9 net table."""
    for row in [n for n in board.root.nodes() if n.head == "net"]:
        name = row.get(1)
        if name in change:
            if (new := change[name]) is None:
                board.root.remove(row)
            else:
                row.set(1, new)
    board._nets = None  # pyright: ignore[reportPrivateUsage]


def _no_send(_board: Board) -> None:
    """Never sent: a KiCad 9 board with a net table refuses on a live board before it gets here."""
    raise AssertionError("a zone name edit reached a live board")


def _kind(node: Node) -> str:
    if node.head in TRACKS:
        return "track"
    return node.head if node.head in _COPPER else "graphic"


def _plan(
    args: EditBoardNetInput, edit: BoardEdit, path: Path, warn: Warn, lossy: dict[str, list[str]]
) -> NetEditPlan:
    board = edit.board
    net = resolve_net(board, args.net, warn)
    items, pads = _carriers(board, net)
    copper = [n for n in items if n.head in _COPPER]
    target: str | None = None
    if args.action == "delete":
        if args.new_name is not None:
            raise bad("new_name", "not_applicable", "delete takes no new_name.")
    elif not args.new_name:
        raise bad("new_name", "missing", f"{args.action} needs new_name.")
    elif args.action == "rename":
        if args.new_name in board.net_names():
            raise OkmError(
                ErrorKind.CONFLICT,
                f"The board already has a net {args.new_name}.",
                reason="net_exists",
                hint="Use action merge to join the two nets.",
            )
        if not args.new_name.isprintable():
            raise bad("new_name", "invalid_net_name", "A net name cannot have control characters.")
        target = args.new_name
    else:
        target = resolve_net(board, args.new_name, warn, field="new_name")
        if target == net:
            raise bad("new_name", "same_net", "A net cannot be merged into itself.")
    if args.action == "delete" and copper and not args.delete_copper:
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{len(copper)} tracks, vias or zones carry {net}. Nothing was changed.",
            reason="net_has_copper",
            hint="Pass delete_copper: true to delete them too.",
        )
    table = board.info.supports("net_table")
    if edit.live and table:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "This board keeps a net table (KiCad 9), which KiCad's API cannot change, and KiCad "
            "has the board open.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry.",
            path=str(path),
        )
    refuse_locked([n for n in copper if is_locked(n)], "changed")
    counts = Counter(_kind(n) for n in items)
    counts["pad"] = len(pads)
    rows = [{"reference": reference_of(f), "pad": p.get(0) or ""} for f, p in pads]
    # The net table first, so that items that refer to it by number follow it.
    if table and args.action != "merge":
        edit.set(lambda b: _set_table(b, {net: target}), read=lambda b: sorted(b.net_names()))
    if args.action == "delete":
        edit.delete(copper)
    unfilled = False
    for node in items:
        if args.action == "delete" and node.head in _COPPER:
            continue
        if node.head == "zone":
            unfilled |= facts_of(node)["filled"]
            # A zone keeps no fill when its net changes, in the file as in KiCad.
            update(edit, node, {"net": target, "filled": False}, warn)
        else:
            update(edit, node, {"net": target}, warn)
        if table and node.head == "zone" and args.action == "rename" and target:
            node.set_child("net_name", target)  # the number stays; the name goes with it
            edit.command(node, _no_send, {})
    footprints: dict[int, tuple[Node, list[Node]]] = {}
    for footprint, pad in pads:
        footprints.setdefault(id(footprint), (footprint, []))[1].append(pad)
    for footprint, own in footprints.values():
        # Live, KiCad takes a pad's net only with its whole footprint: an update of the pad
        # alone is refused (ISC_INVALID_TYPE on 10.0.6).
        edit.rebuild(footprint, partial(_set_pad_nets, board, own, target), same_pads)
        if edit.live and (altered := changed_by_api(footprint)):
            lossy[reference_of(footprint)] = altered
    if table and args.action == "merge":
        edit.set(lambda b: _set_table(b, {net: None}), read=lambda b: sorted(b.net_names()))
    if unfilled:
        warn(
            "zone_unfilled",
            "Zones whose net changed lose their fill. Run refill_zones before you check or "
            "manufacture the board.",
        )
    patterns = [
        {"netclass": row.get("netclass"), "pattern": pattern}
        for row in NetClasses.of_board(path).patterns
        if isinstance(pattern := row.get("pattern"), str) and fnmatchcase(net, pattern)
    ]
    return NetEditPlan(
        affected=dict(counts),
        pads=rows,
        netclass_patterns_matching_old=patterns,
        schematic_mismatch=path.with_suffix(".kicad_sch").is_file(),
    )


def _set_pad_nets(board: BoardDoc, pads: list[Node], target: str | None) -> None:
    for pad in pads:
        old = pad.find("net")
        assert old is not None
        if target is None:
            pad.remove(old)
        else:
            pad.replace(old, board.net_node(target, pad=True))


def _check_names(board: BoardDoc, args: EditBoardNetInput, plan: NetEditPlan) -> None:
    """No item carries the old name any more, and the new one is in use if anything moved."""
    names = board.net_names()
    wrong = [f"net {args.net} is still in use"] if args.net in names else []
    if args.new_name and sum(plan.affected.values()) and args.new_name not in names:
        wrong.append(f"no item carries {args.new_name}")
    if wrong:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"The result does not match the request: {wrong[0]}. Check the board and use Undo "
            "if needed.",
            operation="edit_board_net",
            details=wrong,
        )


async def edit_board_net(args: EditBoardNetInput, ctx: ToolContext) -> EditBoardNetOutput:
    path = board_path(ctx, args.board)
    lossy: dict[str, list[str]] = {}
    done = await carry_out_plan(
        ctx, args, lambda edit: _plan(args, edit, path, ctx.warn, lossy), "edit_board_net"
    )
    if not args.dry_run and done.fields.get("changed"):
        _check_names(done.board, args, done.value)
    if lossy:
        details = sorted({detail for found in lossy.values() for detail in found})
        ctx.warn(
            "api_rewrite_lossy",
            f"KiCad's API takes a pad's net only with its whole footprint, and does not keep "
            f"every detail of {', '.join(sorted(lossy))}: {'; '.join(details)}.",
        )
    if not args.dry_run and done.value.schematic_mismatch:
        ctx.warn(
            "schematic_parity",
            "The board no longer agrees with its schematic. Change the schematic too, or DRC "
            "will report it; update_pcb_from_schematic would undo this change.",
        )
    return EditBoardNetOutput(
        dry_run=args.dry_run,
        plan=done.value,
        plan_revision=done.fields.pop("plan_revision"),
        **done.fields,
    )
