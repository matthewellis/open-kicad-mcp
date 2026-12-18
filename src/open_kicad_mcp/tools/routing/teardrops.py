# SPDX-License-Identifier: Apache-2.0
"""set_teardrops: teardrop flags on many pads and vias at once (A-INV-RTE-07)."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Annotated, Any, Literal

from kipy.board import Board
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardEdit, is_locked, item_id
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.connectivity import CopperGraph
from open_kicad_mcp.kicad.board.contact import Copper
from open_kicad_mcp.kicad.board.routing import TEARDROP, Warn, resolve_net, update
from open_kicad_mcp.kicad.board.schemas import BoardEditOutput
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .common import PlanInput, Row, bad, carry_out_plan

Ratio = Annotated[float, Field(ge=0, le=1)]
_ROUND = ("circle", "oval")
_RECT = ("rect", "roundrect", "chamfered_rect")


class Scope(ToolInput):
    pads: bool = True
    vias: bool = True
    track_to_track: Annotated[
        bool, Field(description="List where a narrower track meets a wider one of its net.")
    ] = False
    smd_pads: Annotated[bool, Field(description="Only SMD pads.")] = False
    round_shapes: Annotated[bool, Field(description="Round and oval pads.")] = False
    rect_shapes: Annotated[bool, Field(description="Rectangular pads, rounded or not.")] = False
    nets: list[str] | None = None
    netclasses: list[str] | None = None
    references: Annotated[list[str] | None, Field(description="Pads of these footprints.")] = None
    include_locked: bool = False


class Params(ToolInput):
    max_length: Annotated[float | None, Field(gt=0, description="mm.")] = None
    max_width_ratio: Ratio | None = None
    length_ratio: Ratio | None = None
    curve_points: Annotated[int | None, Field(ge=0, le=10)] = None
    prefer_zone_connection: bool | None = None
    allow_two_segments: bool | None = None


class SetTeardropsInput(PlanInput):
    action: Literal["add", "remove"]
    scope: Annotated[Scope | None, Field(description="Default: all pads and vias.")] = None
    params: Annotated[
        Params | None, Field(description="With add: the teardrop shape. Default: KiCad's.")
    ] = None


class TeardropPlan(Record):
    targets: list[Row]
    counts: dict[str, int]


class SetTeardropsOutput(BoardEditOutput):
    dry_run: bool
    plan: TeardropPlan
    plan_revision: str
    changed_count: int


def _no_send(_board: Board) -> None:
    raise AssertionError("pad teardrops reached a live board")


def _flag(node: Node) -> bool:
    child = node.find("teardrops")
    return child is not None and child.value_of("enabled") == "yes"


def _settings(node: Node, on: bool, params: Params | None) -> dict[str, Any]:
    """The teardrop facts of a pad or via after the change. Stored parameters are kept."""
    child = node.find("teardrops")
    old: dict[str, Any] = {}
    for name, (token, default) in TEARDROP.items():
        raw = child.value_of(token) if child is not None else None
        if raw is not None:
            old[name] = raw == "yes" if isinstance(default, bool) else float(raw)
    new = {**old, "enabled": on}
    if params is not None and on:
        given = params.model_dump(exclude_none=True)
        if "curve_points" in given:
            new["curved_edges"] = given.pop("curve_points") > 0
        new |= given
    return new


def _write_pad(pad: Node, facts: dict[str, Any]) -> None:
    for old in [n for n in pad.nodes() if n.head == "teardrops"]:
        pad.remove(old)
    new = {name: missing for name, (_, missing) in TEARDROP.items()}
    new |= {"allow_two_segments": True, "prefer_zone_connection": True}  # as in Board Setup
    pad.append(build("teardrops", *(build(TEARDROP[k][0], v) for k, v in (new | facts).items())))


def _wanted_nets(scope: Scope, edit: BoardEdit, path: Path, warn: Warn) -> set[str] | None:
    if not (scope.nets or scope.netclasses):
        return None
    board = edit.board
    found = {resolve_net(board, n, warn, field="scope.nets") for n in scope.nets or ()}
    classes = NetClasses.of_board(path)
    for name in scope.netclasses or ():
        if classes.get(name) is None:
            raise OkmError(
                ErrorKind.NOT_FOUND, f"There is no net class {name}.", what="netclass", name=name
            )
        found |= {
            n for n in board.net_names() if name in (classes.effective_name(n) or "").split(",")
        }
    return found


def _chosen(part: Copper, scope: Scope, references: set[str]) -> bool | None:
    """Whether the scope takes this pad or via, and None when it does not; True when locked."""
    if part.kind == "via" and scope.vias and not references:
        return is_locked(part.node)
    if part.kind != "pad" or not scope.pads or part.pad is None:
        return None
    pad = part.node
    if scope.smd_pads and pad.get(1) != "smd":
        return None
    shapes = (_ROUND if scope.round_shapes else ()) + (_RECT if scope.rect_shapes else ())
    if (shapes and (pad.get(2) or "") not in shapes) or (
        references and part.pad.reference not in references
    ):
        return None
    return is_locked(part.pad.footprint) or is_locked(pad)


def _plan(args: SetTeardropsInput, edit: BoardEdit, path: Path, warn: Warn) -> TeardropPlan:
    scope = args.scope or Scope()
    if not (scope.pads or scope.vias or scope.track_to_track):
        raise bad("scope", "empty_scope", "Choose at least one of pads, vias and track_to_track.")
    board = edit.board
    nets = _wanted_nets(scope, edit, path, warn)
    references = set(scope.references or ())
    graph = CopperGraph(board, through_zones=False)
    if unknown := sorted(references - {p.pad.reference for p in graph.map.items if p.pad}):
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no footprint {unknown[0]}.",
            what="footprint",
            name=unknown[0],
        )
    on = args.action == "add"
    targets: list[Row] = []
    changes: list[tuple[Copper, dict[str, Any]]] = []
    for part in graph.map.items:
        if nets is not None and part.net not in nets:
            continue
        locked = _chosen(part, scope, references)
        if locked is None or (locked and not scope.include_locked):
            continue
        # A teardrop needs a track of the same net.
        if not any(
            isinstance(o, Copper) and o.kind in ("track", "arc") and o.net == part.net
            for o in graph.neighbours(part)
        ):
            continue
        current = _flag(part.node)
        row: Row = {"kind": part.kind, "uuid": item_id(part.node), "net": part.net or ""}
        if part.pad is not None:
            row |= {"reference": part.pad.reference, "pad": part.pad.number}
        targets.append(
            row | {"current": "on" if current else "off", "after": "on" if on else "off"}
        )
        if current != on or (on and args.params is not None):
            changes.append((part, _settings(part.node, on, args.params)))
    if scope.track_to_track:
        targets += _junctions(graph, nets)
    counts = Counter(str(t["kind"]) for t in targets)
    plan = TeardropPlan(targets=targets, counts=dict(counts) | {"changes": len(changes)})
    if changes and edit.live and args.dry_run:
        return plan  # the plan is shown; applying it is refused below
    if changes and edit.live:
        raise OkmError(
            ErrorKind.NOT_PERMITTED,
            "KiCad's API cannot set teardrops, and KiCad has the board open.",
            reason="file_open_in_kicad",
            hint=f"Close {path.name} in KiCad and retry.",
            path=str(path),
        )
    footprints: dict[int, Node] = {}
    for part, settings in changes:
        if part.pad is None:
            update(edit, part.node, {"teardrop": settings}, warn)
        else:
            _write_pad(part.node, settings)
            footprints[id(part.pad.footprint)] = part.pad.footprint
    for footprint in footprints.values():
        edit.command(footprint, _no_send, {})
    return plan


def _junctions(graph: CopperGraph, nets: set[str] | None) -> list[Row]:
    """Where a narrower track ends on a wider one of its net. Board Setup decides these."""
    rows: list[Row] = []
    for part in graph.map.items:
        if part.kind != "track" or (nets is not None and part.net not in nets):
            continue
        width = float(part.node.value_of("width") or 0)
        if any(
            isinstance(o, Copper)
            and o.kind == "track"
            and o.net == part.net
            and float(o.node.value_of("width") or 0) > width
            for o in graph.neighbours(part)
        ):
            row = {"kind": "track_junction", "uuid": item_id(part.node), "net": part.net or ""}
            rows.append(row | {"current": "board", "after": "board"})
    return rows


async def set_teardrops(args: SetTeardropsInput, ctx: ToolContext) -> SetTeardropsOutput:
    path = board_path(ctx, args.board)
    done = await carry_out_plan(
        ctx, args, lambda edit: _plan(args, edit, path, ctx.warn), "set_teardrops"
    )
    plan = done.value
    changes = plan.counts.pop("changes", 0)
    if plan.counts.get("track_junction"):
        ctx.warn(
            "track_to_track_board_setting",
            "Teardrops where tracks meet follow the board's teardrop defaults: change them with "
            "set_board_setup, section teardrop_defaults.",
        )
    if not args.dry_run and changes:
        ctx.warn(
            "refill_needed",
            "KiCad makes the teardrop copper when it fills zones. Run refill_zones.",
        )
    return SetTeardropsOutput(
        dry_run=args.dry_run,
        plan=plan,
        plan_revision=done.fields.pop("plan_revision"),
        changed_count=0 if args.dry_run else changes,
        **done.fields,
    )
