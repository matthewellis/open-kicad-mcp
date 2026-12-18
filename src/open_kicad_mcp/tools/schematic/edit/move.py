# SPDX-License-Identifier: Apache-2.0
"""Moving and turning components with their wiring."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.connectivity import Junction, Label, NoConnect, Wire
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import require_units
from open_kicad_mcp.kicad.schematic.moving import Loose, Moved, Pose, move_symbols, travelling
from open_kicad_mcp.kicad.schematic.placement import snap, snap_point
from open_kicad_mcp.kicad.schematic.symbols import (
    PlacedSymbol,
    Point,
    mm,
    node_point,
    to_units,
)
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..arguments import Millimetres, Reference, References, UnitNumber
from ..common import XY, Rotation, SheetEditInput, SheetOutput
from ..readback import FromTo, WiringChange, by_uuid, mirror_of


class MoveInput(SheetEditInput):
    wire_mode: Annotated[
        Literal["drag", "detach"],
        Field(description="drag: wires and labels on the pins follow. detach: they stay."),
    ] = "drag"
    straighten: Annotated[
        bool, Field(description="Keep dragged wires horizontal and vertical.")
    ] = True

    def follow(self) -> dict[str, bool]:
        return {"drag": self.wire_mode == "drag", "straighten": self.straighten}


class Diagonal(Record):
    uuid: str
    reason: str


class FlagMove(FromTo):
    uuid: str
    from_: XY = Field(alias="from")
    to: XY


class LeftBehind(Record):
    item: str
    uuid: str
    at: XY


class MoveOutput(SheetOutput):
    wires_moved: int
    wires_removed: int
    wires_added: int
    wires_straightened: int
    wires_left_diagonal: list[Diagonal]
    labels_moved: int
    no_connects_moved: list[FlagMove]
    detached: list[LeftBehind]
    junctions_added: list[XY]
    junctions_removed: list[XY]


def _wiring(moved: Moved) -> dict[str, Any]:
    settled = WiringChange.of(moved.settled)
    return {
        "wires_moved": moved.wires_moved,
        "wires_removed": moved.wires_removed,
        "wires_added": moved.wires_added,
        "wires_straightened": moved.wires_straightened,
        "wires_left_diagonal": [Diagonal(uuid=u, reason=r) for u, r in moved.left_diagonal],
        "labels_moved": moved.labels_moved,
        "no_connects_moved": [flag_move(*f) for f in moved.flags_moved],
        "detached": [LeftBehind(item=i, uuid=u, at=XY.of(p)) for i, u, p in moved.detached],
        "junctions_added": settled.junctions_added,
        "junctions_removed": settled.junctions_removed,
    }


def flag_move(uuid: str, old: Point, new: Point) -> FlagMove:
    return FlagMove(uuid=uuid, **{"from": XY.of(old), "to": XY.of(new)})


def _units(edit: SheetEdit, reference: str, unit: int | None = None) -> list[PlacedSymbol]:
    """The placed units as saved, by unit number."""
    wanted = {n.value_of("uuid") for n in require_units(edit.root, reference, unit)}
    return sorted((s for s in edit.before.symbols if s.uuid in wanted), key=lambda s: s.unit)


def _move(
    edit: SheetEdit,
    poses: dict[str, Pose],
    args: MoveInput,
    rigid: Iterable[Loose] = (),
    by: Point = (0, 0),
) -> Moved:
    rigid = list(rigid)
    old = {s.uuid: Pose.of(s) for s in edit.before.symbols}
    if not rigid and all(old[uuid] == pose for uuid, pose in poses.items()):
        return Moved()
    follow = args.follow()
    return move_symbols(
        edit, poses, drag=follow["drag"], straighten=follow["straighten"], rigid=rigid, offset=by
    )


# One component ----------------------------------------------------------------------------------


class MoveComponentInput(MoveInput):
    reference: Reference
    x: Annotated[
        Millimetres | None,
        Field(description="New origin of the lowest placed unit, or of unit. Snapped to the grid."),
    ] = None
    y: Millimetres | None = None
    dx: Annotated[Millimetres | None, Field(description="Distance to the right in mm.")] = None
    dy: Annotated[Millimetres | None, Field(description="Distance downwards in mm.")] = None
    unit: Annotated[UnitNumber | None, Field(description="Move only this unit.")] = None


class UnitMove(FromTo):
    unit: int
    from_: XY = Field(alias="from")
    to: XY


class MoveComponentOutput(MoveOutput):
    reference: str
    moved_units: list[UnitMove]


async def move_schematic_component(
    args: MoveComponentInput, ctx: ToolContext
) -> MoveComponentOutput:
    absolute = (args.x, args.y) != (None, None)
    relative = (args.dx, args.dy) != (None, None)
    if absolute == relative:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Give a position with x and y, or an offset with dx and dy.",
            field="x",
            reason="exactly_one_of",
        )

    def plan(edit: SheetEdit) -> tuple[list[tuple[str, Point]], Moved]:
        units = _units(edit, args.reference, args.unit)
        x, y = units[0].at
        target = snap_point(
            mm(x) + (args.dx or 0) if args.x is None else args.x,
            mm(y) + (args.dy or 0) if args.y is None else args.y,
        )
        # The axis that was not given stays as it is, even when it is off the grid.
        dx = target[0] - x if (args.x, args.dx) != (None, None) else 0
        dy = target[1] - y if (args.y, args.dy) != (None, None) else 0
        poses = {u.uuid: Pose((u.at[0] + dx, u.at[1] + dy), u.rotation, u.mirror) for u in units}
        return [(u.uuid, u.at) for u in units], _move(edit, poses, args)

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    units, moved = result.value
    placed = by_uuid(result.root)
    return MoveComponentOutput(
        **result.fields(),
        **_wiring(moved),
        reference=args.reference,
        moved_units=[
            UnitMove(
                unit=placed[uuid].unit,
                **{"from": XY.of(old), "to": XY.of(placed[uuid].at)},
            )
            for uuid, old in units
            if placed[uuid].at != old
        ],
    )


class RotateComponentInput(MoveInput):
    reference: Reference
    rotation: Annotated[
        Rotation, Field(description="For the lowest placed unit, or for unit. Others turn along.")
    ]
    mirror: Annotated[
        Literal["none", "x", "y"] | None,
        Field(description="x flips top and bottom, y left and right. Kept if omitted."),
    ] = None
    unit: Annotated[UnitNumber | None, Field(description="Turn only this unit.")] = None


class UnitTurn(Record):
    unit: int
    rotation: int
    mirror: Literal["none", "x", "y"]


class RotateComponentOutput(MoveOutput):
    reference: str
    rotated_units: list[UnitTurn]


async def rotate_schematic_component(
    args: RotateComponentInput, ctx: ToolContext
) -> RotateComponentOutput:
    def plan(edit: SheetEdit) -> tuple[list[str], Moved]:
        units = _units(edit, args.reference, args.unit)
        turn = args.rotation - units[0].rotation
        poses: dict[str, Pose] = {}
        for unit in units:
            mirror = unit.mirror if args.mirror is None else args.mirror
            poses[unit.uuid] = Pose(
                unit.at, (unit.rotation + turn) % 360, None if mirror == "none" else mirror
            )
        return list(poses), _move(edit, poses, args)

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuids, moved = result.value
    placed = by_uuid(result.root)
    return RotateComponentOutput(
        **result.fields(),
        **_wiring(moved),
        reference=args.reference,
        rotated_units=[
            UnitTurn(unit=u.unit, rotation=u.rotation, mirror=mirror_of(u))
            for u in (placed[uuid] for uuid in uuids)
        ],
    )


# Several components -----------------------------------------------------------------------------


class GroupInput(MoveInput):
    dx: Annotated[Millimetres, Field(description="To the right in mm, in steps of 1.27.")]
    dy: Annotated[Millimetres, Field(description="Downwards in mm, in steps of 1.27.")]

    def offset(self, ctx: ToolContext) -> Point:
        dx, dy = snap(self.dx), snap(self.dy)
        if (dx, dy) != (to_units(self.dx), to_units(self.dy)):
            ctx.warn("offset_snapped", f"The offset was rounded to ({mm(dx)}, {mm(dy)}).")
        return dx, dy


class BatchMoveInput(GroupInput):
    references: References


class Placement(Record):
    unit: int
    old_x: float
    old_y: float
    new_x: float
    new_y: float


class MovedComponent(Record):
    reference: str
    units: int
    placements: list[Placement]


class InternalItems(Record):
    """What moved along as it is, because it is only connected within the group."""

    wires: int = 0
    labels: int = 0
    junctions: int = 0
    no_connects: int = 0


class GroupOutput(MoveOutput):
    dx: float
    dy: float
    moved: list[MovedComponent]
    moved_count: int
    internal_items_moved: InternalItems


@dataclass
class _Group:
    units: list[PlacedSymbol]
    rigid: set[Loose]
    moved: Moved = field(default_factory=Moved)


def _group_output(group: _Group, by: Point, root: Node) -> dict[str, Any]:
    placed = by_uuid(root)
    parts: dict[str, list[Placement]] = {}
    for unit in group.units:
        now = placed[unit.uuid].at
        parts.setdefault(unit.stored_reference, []).append(
            Placement(
                unit=unit.unit,
                old_x=mm(unit.at[0]),
                old_y=mm(unit.at[1]),
                new_x=mm(now[0]),
                new_y=mm(now[1]),
            )
        )
    moved = [MovedComponent(reference=r, units=len(p), placements=p) for r, p in parts.items()]
    return {
        **_wiring(group.moved),
        "dx": mm(by[0]),
        "dy": mm(by[1]),
        "moved": moved,
        "moved_count": len(moved),
        "internal_items_moved": InternalItems(
            wires=sum(isinstance(i, Wire) for i in group.rigid),
            labels=sum(isinstance(i, Label) for i in group.rigid),
            junctions=sum(isinstance(i, Junction) for i in group.rigid),
            no_connects=len(group.moved.flags_moved),
        ),
    }


def _shifted(units: Iterable[PlacedSymbol], by: Point) -> dict[str, Pose]:
    return {u.uuid: Pose((u.at[0] + by[0], u.at[1] + by[1]), u.rotation, u.mirror) for u in units}


async def batch_move_schematic_components(args: BatchMoveInput, ctx: ToolContext) -> GroupOutput:
    by = args.offset(ctx)

    def plan(edit: SheetEdit) -> _Group:
        references = dict.fromkeys(args.references)
        units = [u for r in references for u in _units(edit, r)]
        if by == (0, 0):
            return _Group(units, set())
        group = _Group(units, travelling(edit.before, (u.uuid for u in units)))
        group.moved = _move(edit, _shifted(units, by), args, group.rigid, by)
        return group

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return GroupOutput(**result.fields(), **_group_output(result.value, by, result.root))


class MoveRegionInput(GroupInput):
    x1: Annotated[Millimetres, Field(description="A corner of the box in mm.")]
    y1: Millimetres
    x2: Annotated[Millimetres, Field(description="The opposite corner.")]
    y2: Millimetres
    include: Annotated[
        Literal["symbols", "all"],
        Field(
            description="symbols: components whose origin is inside. all: also wires, labels, "
            "junctions, no-connect flags, texts and rectangles that lie wholly inside."
        ),
    ] = "all"


class Selected(Record):
    symbols: int
    wires: int
    labels: int
    junctions: int
    no_connects: int
    texts: int
    rectangles: int


class MoveRegionOutput(GroupOutput):
    selected: Selected


async def move_schematic_region(args: MoveRegionInput, ctx: ToolContext) -> MoveRegionOutput:
    by = args.offset(ctx)
    low = to_units(min(args.x1, args.x2)), to_units(min(args.y1, args.y2))
    high = to_units(max(args.x1, args.x2)), to_units(max(args.y1, args.y2))

    def inside(*points: Point) -> bool:
        return all(low[0] <= x <= high[0] and low[1] <= y <= high[1] for x, y in points)

    def plan(edit: SheetEdit) -> tuple[_Group, Selected]:
        graph = edit.before
        units = [s for s in graph.symbols if inside(s.at)]
        chosen = {u.uuid for u in units}
        rigid: set[Loose] = set()
        drawn: list[Node] = []
        if args.include == "all":
            held = {p.at for p in graph.pins if p.symbol.uuid not in chosen}
            held |= {p.at for p in graph.sheet_pins}
            rigid = {
                *(w for w in graph.wires if inside(*w.points) and not held.intersection(w.ends)),
                *(i for i in graph.labels if inside(i.at) and i.at not in held),
                *(i for i in graph.junctions if inside(i.at) and i.at not in held),
                *(i for i in graph.no_connects if inside(i.at) and i.at not in held),
            }
            drawn = [n for n in edit.root.nodes() if _drawn_points(n) and inside(*_drawn_points(n))]
        else:
            rigid = travelling(graph, chosen) if args.wire_mode == "drag" else set()
        group = _Group(units, rigid)
        selected = Selected(
            symbols=len(units),
            wires=sum(isinstance(i, Wire) for i in rigid),
            labels=sum(isinstance(i, Label) for i in rigid),
            junctions=sum(isinstance(i, Junction) for i in rigid),
            no_connects=sum(isinstance(i, NoConnect) for i in rigid),
            texts=sum(n.head == "text" for n in drawn),
            rectangles=sum(n.head == "rectangle" for n in drawn),
        )
        if by == (0, 0):
            return group, selected
        if units or rigid:
            group.moved = _move(edit, _shifted(units, by), args, rigid, by)
        for node in drawn:
            _shift_drawn(node, by)
        return group, selected

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    group, selected = result.value
    return MoveRegionOutput(
        **result.fields(), **_group_output(group, by, result.root), selected=selected
    )


def _drawn_points(node: Node) -> list[Point]:
    heads = {"text": ("at",), "rectangle": ("start", "end")}.get(node.head, ())
    return [node_point(node.find(h)) for h in heads]


def _shift_drawn(node: Node, by: Point) -> None:
    for head in ("at", "start", "end"):
        if (spot := node.find(head)) is not None:
            x, y = node_point(spot)
            spot.set(0, mm(x + by[0]))
            spot.set(1, mm(y + by[1]))
