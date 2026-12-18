# SPDX-License-Identifier: Apache-2.0
"""Moving, turning, flipping, aligning and deleting footprints."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.kicad.board import Point, facts_of, item_id, refuse_locked
from open_kicad_mcp.kicad.board.footprint_model import (
    reference_of,
    xyz_of,
)
from open_kicad_mcp.kicad.board.geometry import snap
from open_kicad_mcp.kicad.board.groups import leave_groups
from open_kicad_mcp.kicad.board.items import is_locked
from open_kicad_mcp.kicad.board.schemas import XY, BoardEditInput, BoardEditOutput, Millimetres
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .footprint_common import (
    Changes,
    Degrees,
    Placement,
    PlanOutput,
    Reference,
    Side,
    Uuid,
    bad,
    edit_footprints,
    pick,
    pick_all,
    placement,
    plan_or_edit,
)


class _OneFootprint(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None


class _PlacedOutput(BoardEditOutput):
    reference: str
    uuid: str
    x: float
    y: float
    rotation: float
    layer: str


# move_footprint ---------------------------------------------------------------------------------


class RelativeTo(ToolInput):
    reference: str | None = None
    point: XY | None = None


class MoveFootprintInput(_OneFootprint):
    x: Annotated[
        Millimetres | None, Field(description="New position, or with relative_to the distance.")
    ] = None
    y: Millimetres | None = None
    rotation: Annotated[Degrees | None, Field(description="Absolute. Default: keep.")] = None
    dx: Annotated[Millimetres | None, Field(description="Move by this much instead.")] = None
    dy: Millimetres | None = None
    relative_to: Annotated[
        RelativeTo | None, Field(description="Measure x and y from this footprint or point.")
    ] = None


class MoveFootprintOutput(_PlacedOutput):
    pass


async def move_footprint(args: MoveFootprintInput, ctx: ToolContext) -> MoveFootprintOutput:
    absolute = args.x is not None or args.y is not None or args.relative_to is not None
    if absolute == (args.dx is not None or args.dy is not None):
        raise bad("x", "one_of", "Give either x and y, or dx and dy.")
    if absolute and (args.x is None or args.y is None):
        raise bad("x" if args.x is None else "y", "missing", "Give both x and y.")
    origin = args.relative_to
    if origin is not None and (origin.reference is None) == (origin.point is None):
        raise bad("relative_to", "one_of", "Give either a reference or a point.")

    def plan(changes: Changes) -> Node:
        node = pick(changes.board, args.reference, args.uuid)
        if origin is not None and origin.reference is not None:
            anchor = pick_all(changes.board, [origin.reference], "relative_to")[0]
            if anchor is node:
                raise bad("relative_to", "same_footprint", "A footprint cannot be its own origin.")
            x, y = facts_of(anchor)["position"]
        elif origin is not None and origin.point is not None:
            x, y = origin.point.point
        else:
            x, y = (0.0, 0.0) if absolute else facts_of(node)["position"]
        dx, dy = (args.x, args.y) if absolute else (args.dx, args.dy)
        changes.put(node, (x + (dx or 0.0), y + (dy or 0.0)), args.rotation)
        return node

    result = await edit_footprints(ctx, args, plan, "move_footprint")
    return MoveFootprintOutput(**placement(result.item(result.value)), **result.fields())


# rotate_footprint -------------------------------------------------------------------------------


class RotateFootprintInput(_OneFootprint):
    rotation: Annotated[Degrees, Field(description="Absolute, counter-clockwise.")]


class RotateFootprintOutput(_PlacedOutput):
    pass


async def rotate_footprint(args: RotateFootprintInput, ctx: ToolContext) -> RotateFootprintOutput:
    def plan(changes: Changes) -> Node:
        node = pick(changes.board, args.reference, args.uuid)
        changes.put(node, None, args.rotation)
        return node

    result = await edit_footprints(ctx, args, plan, "rotate_footprint")
    return RotateFootprintOutput(**placement(result.item(result.value)), **result.fields())


# flip_footprint ---------------------------------------------------------------------------------


class FlipFootprintInput(_OneFootprint):
    layer: Annotated[Side, Field(description="The side it has to be on.")]


class Model(Record):
    path: str
    offset: list[float]
    rotation: list[float]
    scale: list[float]


class FlipFootprintOutput(_PlacedOutput):
    previous_layer: str
    already_on_layer: bool
    models: list[Model]


async def flip_footprint(args: FlipFootprintInput, ctx: ToolContext) -> FlipFootprintOutput:
    def plan(changes: Changes) -> tuple[Node, str]:
        node = pick(changes.board, args.reference, args.uuid)
        before: str = facts_of(node)["layer"]
        changes.put(node, None, None, args.layer)
        return node, before

    result = await edit_footprints(ctx, args, plan, "flip_footprint")
    node, before = result.value
    node = result.item(node)
    models = [
        Model(
            path=model.get(0) or "",
            offset=list(xyz_of(model, "offset")),
            rotation=list(xyz_of(model, "rotate")),
            scale=list(xyz_of(model, "scale")),
        )
        for model in node.find_all("model")
    ]
    return FlipFootprintOutput(
        **placement(node),
        previous_layer=before,
        already_on_layer=before == args.layer,
        models=models,
        **result.fields(),
    )


# set_footprint_placements -----------------------------------------------------------------------


class PlacementItem(ToolInput):
    reference: Reference = None
    uuid: Uuid = None
    x: Millimetres
    y: Millimetres
    rotation: Annotated[Degrees | None, Field(description="Absolute. Default: keep.")] = None
    layer: Annotated[Side | None, Field(description="Default: keep.")] = None


class SetFootprintPlacementsInput(BoardEditInput):
    items: Annotated[list[PlacementItem], Field(min_length=1)]
    dry_run: Annotated[bool, Field(description="Check and report without changing.")] = False


class PlacedItem(Placement):
    flipped: bool


class SetFootprintPlacementsOutput(PlanOutput):
    count: int
    items: list[PlacedItem]


def _targets(changes: Changes, items: list[PlacementItem]) -> list[Node]:
    for i, item in enumerate(items):
        if (item.reference is None) == (item.uuid is None):
            raise bad(f"items[{i}].reference", "one_of", "Give either reference or uuid.")
    references = [item.reference for item in items if item.reference is not None]
    named = iter(pick_all(changes.board, references, "items"))
    nodes = [next(named) if i.uuid is None else pick(changes.board, None, i.uuid) for i in items]
    for i, node in enumerate(nodes):
        if any(node is other for other in nodes[:i]):
            message = f"{reference_of(node)} is listed twice."
            raise bad(f"items[{i}].reference", "duplicate", message)
    refuse_locked([n for n in nodes if is_locked(n)], "moved")
    return nodes


async def set_footprint_placements(
    args: SetFootprintPlacementsInput, ctx: ToolContext
) -> SetFootprintPlacementsOutput:
    def plan(changes: Changes) -> list[tuple[Node, bool]]:
        nodes = _targets(changes, args.items)
        return [
            (node, changes.put(node, (item.x, item.y), item.rotation, item.layer))
            for node, item in zip(nodes, args.items, strict=True)
        ]

    done, fields, result = await plan_or_edit(
        ctx, args, plan, "set_footprint_placements", dry_run=args.dry_run
    )
    items = [
        PlacedItem(**placement(n if result is None else result.item(n)), flipped=f) for n, f in done
    ]
    return SetFootprintPlacementsOutput(
        count=len(items), items=items, dry_run=args.dry_run, **fields
    )


# align_footprints -------------------------------------------------------------------------------


class AlignFootprintsInput(BoardEditInput):
    references: Annotated[list[str], Field(min_length=2)]
    axis: Annotated[
        Literal["x", "y"], Field(description="The coordinate to make equal. y gives a row.")
    ]
    value: Annotated[
        Millimetres | None, Field(description="Default: the mean of the footprints.")
    ] = None
    align_to: Annotated[
        str | None, Field(description="Use the coordinate of this footprint instead of value.")
    ] = None
    distribution: Annotated[
        Literal["none", "equal", "spacing"],
        Field(description="Along the other axis: equal keeps the two outer footprints."),
    ] = "none"
    spacing: Annotated[Millimetres | None, Field(description="Pitch for spacing.")] = None


class AlignedFootprint(Record):
    reference: str
    uuid: str
    x: float
    y: float


class AlignFootprintsOutput(BoardEditOutput):
    aligned_count: int
    footprints: list[AlignedFootprint]


async def align_footprints(args: AlignFootprintsInput, ctx: ToolContext) -> AlignFootprintsOutput:
    if args.value is not None and args.align_to is not None:
        raise bad("align_to", "one_of", "Give value or align_to, not both.")
    if (args.spacing is not None) != (args.distribution == "spacing"):
        raise bad("spacing", "one_of", "spacing and distribution: spacing go together.")
    if args.spacing == 0:
        raise bad("spacing", "zero_step", "The footprints would be on top of each other.")
    axis, other = (0, 1) if args.axis == "x" else (1, 0)

    def plan(changes: Changes) -> list[Node]:
        nodes = pick_all(changes.board, args.references)
        refuse_locked([n for n in nodes if is_locked(n)], "moved")
        at: dict[int, Point] = {id(n): facts_of(n)["position"] for n in nodes}
        if args.align_to is not None:
            anchor = pick_all(changes.board, [args.align_to], "align_to")[0]
            target = facts_of(anchor)["position"][axis]
        elif args.value is not None:
            target = args.value
        else:
            target = snap(sum(p[axis] for p in at.values()) / len(at))
        nodes.sort(key=lambda n: at[id(n)][other])
        first, last = at[id(nodes[0])][other], at[id(nodes[-1])][other]
        pitch = args.spacing or (last - first) / (len(nodes) - 1)
        for i, node in enumerate(nodes):
            along = at[id(node)][other]
            if args.distribution == "spacing" or (
                args.distribution == "equal" and 0 < i < len(nodes) - 1
            ):
                along = first + i * pitch
            changes.put(node, (target, along) if axis == 0 else (along, target), None)
        return nodes

    result = await edit_footprints(ctx, args, plan, "align_footprints")
    found = [placement(result.item(n)) for n in result.value]
    found.sort(key=lambda item: item["y" if other else "x"])
    keys = ("reference", "uuid", "x", "y")
    return AlignFootprintsOutput(
        aligned_count=len(found),
        footprints=[AlignedFootprint(**{k: item[k] for k in keys}) for item in found],
        **result.fields(),
    )


# delete_footprint -------------------------------------------------------------------------------


class DeleteFootprintInput(_OneFootprint):
    pass


class DeletedFootprint(Placement):
    footprint: str
    symbol_path: str | None


class DeleteFootprintOutput(BoardEditOutput):
    deleted: DeletedFootprint


async def delete_footprint(args: DeleteFootprintInput, ctx: ToolContext) -> DeleteFootprintOutput:
    def plan(changes: Changes) -> DeletedFootprint:
        node = pick(changes.board, args.reference, args.uuid)
        facts = facts_of(node)
        before = DeletedFootprint(
            **placement(node),
            footprint=facts["footprint"],
            symbol_path=facts["symbol_link"][0] or None,
        )
        changes.edit.delete([node])
        leave_groups(changes.board, [item_id(node) or ""])
        return before

    result = await edit_footprints(ctx, args, plan, "delete_footprint")
    return DeleteFootprintOutput(deleted=result.value, **result.fields())
