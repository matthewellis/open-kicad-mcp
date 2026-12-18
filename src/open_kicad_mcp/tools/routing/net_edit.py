# SPDX-License-Identifier: Apache-2.0
"""edit_board_net: rename, merge or delete a net of a board (A-INV-RTE-12)."""

from __future__ import annotations

from collections import Counter
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Annotated, Literal

from kipy.board import Board
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, BoardEdit, is_locked
from open_kicad_mcp.kicad.board.access import board_path, refuse_locked
from open_kicad_mcp.kicad.board.contact import reference_of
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
    affected: Annotated[dict[str, int], Field(description="Items per kind: pad, track, via, zone.")]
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
    """The copper items of ``net``, and its pads with their footprints."""
    copper = [n for n in board.items() if n.head in _COPPER and board.net_of(n) == net]
    pads = [
        (footprint, pad)
        for footprint in board.footprints()
        for pad in footprint.find_all("pad")
        if board.net_of(pad) == net
    ]
    return copper, pads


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
    """Never sent: an edit that has one refuses on a live board before it gets here."""
    raise AssertionError("a pad or zone name edit reached a live board")


def _plan(args: EditBoardNetInput, edit: BoardEdit, path: Path, warn: Warn) -> NetEditPlan:
    board = edit.board
    net = resolve_net(board, args.net, warn)
    copper, pads = _carriers(board, net)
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
    nine_rename = board.info.supports("net_table") and args.action == "rename"
    if edit.live and (pads or (nine_rename and any(n.head == "zone" for n in copper))):
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "KiCad's API cannot change the net of a pad or rename a net, and KiCad has the board "
            "open.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry.",
        )
    refuse_locked([n for n in copper if is_locked(n)], "changed")
    counts = Counter("track" if n.head in TRACKS else n.head for n in copper)
    counts["pad"] = len(pads)
    rows = [{"reference": reference_of(f), "pad": p.get(0) or ""} for f, p in pads]
    table = board.info.supports("net_table")
    # The net table first, so that items that refer to it by number follow it.
    if table and args.action != "merge":
        edit.set(lambda b: _set_table(b, {net: target}), read=lambda b: sorted(b.net_names()))
    if args.action == "delete":
        edit.delete(copper)
    else:
        assert target is not None
        for node in copper:
            update(edit, node, {"net": target}, warn)
            if table and node.head == "zone" and args.action == "rename":
                node.set_child("net_name", target)  # the number stays; the name goes with it
                edit.command(node, _no_send, {})
    touched: dict[int, Node] = {}
    for footprint, pad in pads:
        old = pad.find("net")
        assert old is not None
        if target is None:
            pad.remove(old)
        else:
            pad.replace(old, board.net_node(target, pad=True))
        touched[id(footprint)] = footprint
    for footprint in touched.values():
        edit.command(footprint, _no_send, {})
    if table and args.action == "merge":
        edit.set(lambda b: _set_table(b, {net: None}), read=lambda b: sorted(b.net_names()))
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


async def edit_board_net(args: EditBoardNetInput, ctx: ToolContext) -> EditBoardNetOutput:
    path = board_path(ctx, args.board)
    done = await carry_out_plan(
        ctx, args, lambda edit: _plan(args, edit, path, ctx.warn), "edit_board_net"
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
