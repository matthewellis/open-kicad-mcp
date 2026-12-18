# SPDX-License-Identifier: Apache-2.0
"""Lines, circles, arcs, curves and rule areas on a sheet (A-INV-SCH-02)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.items import find_item, item_uuid
from open_kicad_mcp.kicad.schematic.labels import fields_of
from open_kicad_mcp.kicad.schematic.shapes import (
    area_flags,
    contained_references,
    corners_of,
    directives_on,
    new_rule_area,
    new_shape,
    points_node,
    set_area_flags,
)
from open_kicad_mcp.kicad.schematic.styles import set_fill, set_stroke
from open_kicad_mcp.kicad.schematic.symbols import node_point
from open_kicad_mcp.kicad.sexpr import Node, build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, SheetEditInput, SheetOutput
from .styles import (
    ColourIn,
    ColourOut,
    LineIn,
    LineOut,
    PointIn,
    check_target,
    given,
    invalid,
    refuse_fields,
    require,
)

ShapeKind = Literal["polyline", "circle", "arc", "bezier", "rule_area"]
FillKind = Literal["none", "outline", "background", "color"]
#: The arguments that describe each kind.
_GEOMETRY: dict[ShapeKind, tuple[str, ...]] = {
    "polyline": ("points",),
    "circle": ("center", "radius"),
    "arc": ("start", "mid", "end"),
    "bezier": ("control_points",),
    "rule_area": ("points",),
}
_OWN = {"polyline": {"closed"}, "rule_area": {"rule_area"}}
_ALL = {n for names in _GEOMETRY.values() for n in names} | {"closed", "rule_area"}
_FLAT = 1e-9


class AreaFlags(ToolInput):
    exclude_from_sim: bool | None = None
    in_bom: Annotated[
        bool | None, Field(description="false keeps the symbols inside out of the BOM.")
    ] = None
    on_board: Annotated[
        bool | None, Field(description="false keeps the symbols inside off the board.")
    ] = None
    dnp: bool | None = None


class SetShapeInput(SheetEditInput):
    uuid: Annotated[
        str | None, Field(description="The shape to change. Omit it to draw a new one.")
    ] = None
    kind: ShapeKind | None = None
    points: Annotated[
        list[PointIn] | None,
        Field(description="Of a polyline, or of a rule area, which closes by itself. In mm."),
    ] = None
    closed: Annotated[bool, Field(description="End a polyline where it starts.")] = False
    center: PointIn | None = None
    radius: Annotated[float | None, Field(gt=0, le=100_000)] = None
    start: Annotated[PointIn | None, Field(description="An arc goes through three points.")] = None
    mid: PointIn | None = None
    end: PointIn | None = None
    control_points: Annotated[
        list[PointIn] | None,
        Field(min_length=4, max_length=4, description="Start, two controls, end of a bezier."),
    ] = None
    stroke: LineIn | None = None
    fill: FillKind | None = None
    fill_color: Annotated[ColourIn | None, Field(description="For the fill color.")] = None
    rule_area: Annotated[
        AreaFlags | None,
        Field(description="Attributes for the symbols in a rule area. KiCad 10 files only."),
    ] = None
    delete: bool = False


class RuleArea(Record):
    exclude_from_sim: bool
    in_bom: bool
    on_board: bool
    dnp: bool
    #: What the directive labels on the outline say, as field and value.
    directives: list[str]
    contained_references: list[str]


class FillOut(Record):
    type: str
    color: ColourOut | None


class SetShapeOutput(SheetOutput):
    uuid: str
    kind: ShapeKind
    points: list[XY] | None = None
    closed: bool | None = None
    center: XY | None = None
    radius: float | None = None
    start: XY | None = None
    mid: XY | None = None
    end: XY | None = None
    control_points: list[XY] | None = None
    stroke: LineOut
    fill: FillOut
    rule_area: RuleArea | None = None
    deleted: bool


async def set_schematic_shape(args: SetShapeInput, ctx: ToolContext) -> SetShapeOutput:
    check_target(args, args.uuid, args.delete)
    if args.uuid is None:
        if args.kind is None:
            raise invalid("kind", "A new shape needs a kind.", "missing_argument")
        require(args, args.kind, *_GEOMETRY[args.kind])

    def plan(edit: SheetEdit) -> tuple[str, Node, dict[str, Any]]:
        if args.uuid is None:
            assert args.kind is not None
            node = _new(args.kind, args, edit)
            _change(edit, node, args)
            edit.place(node)
        else:
            node = find_item(edit.root, args.uuid, "shape")
            if node.head not in _GEOMETRY or args.kind not in (None, node.head):
                raise invalid(
                    "kind",
                    f"That item is a {node.head}, not a {args.kind or 'shape of this tool'}.",
                    "kind_mismatch",
                )
            if args.delete:
                before = _describe(node, edit.graph())
                edit.remove(node)
                return args.uuid, node, before
            _change(edit, node, args)
        return item_uuid(node), node, _describe(node, edit.graph())

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    uuid, _, described = result.value
    return SetShapeOutput(**result.fields(), **described, uuid=uuid, deleted=args.delete)


def _new(kind: ShapeKind, args: SetShapeInput, edit: SheetEdit) -> Node:
    if kind == "rule_area":
        return new_rule_area([p.pair() for p in args.points or ()], edit.info)
    parts = {
        "polyline": lambda: [points_node([])],
        "bezier": lambda: [points_node([])],
        "circle": lambda: [build("center", 0, 0), build("radius", 0)],
        "arc": lambda: [build(head, 0, 0) for head in ("start", "mid", "end")],
    }
    return new_shape(kind, *parts[kind]())


def _change(edit: SheetEdit, node: Node, args: SetShapeInput) -> None:
    kind: Any = node.head
    allowed = set(_GEOMETRY[kind]) | _OWN.get(kind, set())
    refuse_fields(args, kind.replace("_", " "), _ALL - allowed)
    drawn = _drawn(node)
    _set_geometry(kind, drawn, args)
    if args.stroke is not None:
        set_stroke(_holder(drawn, "stroke"), given(args.stroke, "width", "style", "color"))
    _set_fill(drawn, args)
    if args.rule_area is not None and (flags := args.rule_area.model_dump(exclude_none=True)):
        set_area_flags(node, flags, edit.info)


def _set_geometry(kind: ShapeKind, node: Node, args: SetShapeInput) -> None:
    if kind in ("polyline", "rule_area"):
        if args.points is not None or "closed" in args.model_fields_set:
            points = [p.pair() for p in args.points or ()] or _pairs(node)
            _set_points(node, _outline(kind, points, args))
    elif args.control_points is not None:
        _set_points(node, [p.pair() for p in args.control_points])
    for head, point in (
        ("center", args.center),
        ("start", args.start),
        ("mid", args.mid),
        ("end", args.end),
    ):
        if point is not None:
            node.set_child(head, *point.pair())
    if args.radius is not None:
        node.set_child("radius", args.radius)
    if kind == "arc":
        (ax, ay), (bx, by), (cx, cy) = (_pair(node.find(h)) for h in ("start", "mid", "end"))
        if abs((bx - ax) * (cy - ay) - (by - ay) * (cx - ax)) <= _FLAT:
            raise invalid("mid", "The three points of the arc are in a line.", "collinear_points")


def _set_points(node: Node, points: Sequence[tuple[float, float]]) -> None:
    old, new = node.find("pts"), points_node(points)
    first = next(node.nodes(), None)
    if old is not None:
        node.replace(old, new)
    elif first is not None:
        node.insert_before(first, new)
    else:
        node.append(new)


def _outline(
    kind: ShapeKind, points: list[tuple[float, float]], args: SetShapeInput
) -> Sequence[tuple[float, float]]:
    """A closed line stores its first point twice; a rule area never does."""
    closed = len(points) > 1 and points[0] == points[-1]
    open_ = points[:-1] if closed else points
    if kind == "rule_area":
        _need(open_, 3, "A rule area")
        return open_
    if "closed" not in args.model_fields_set:
        _need(points, 2, "A polyline")
        return points
    if not args.closed:
        _need(open_, 2, "A polyline")
        return open_
    _need(open_, 3, "A closed polyline")
    return [*open_, open_[0]]


def _need(points: Sequence[object], count: int, what: str) -> None:
    if len(set(points)) < count:
        raise invalid("points", f"{what} needs {count} different points.", "too_few_points")


def _set_fill(node: Node, args: SetShapeInput) -> None:
    fill = _holder(node, "fill")
    kind = args.fill or fill.value_of("type") or "none"
    if kind != "color":
        if args.fill_color is not None:
            raise invalid("fill_color", "Only the fill color takes a fill_color.", "colour_unused")
        if args.fill is not None:
            set_fill(fill, kind, None)
    elif args.fill_color is not None:
        set_fill(fill, kind, args.fill_color.channels())
    elif fill.find("color") is None:
        raise invalid("fill_color", "The fill color needs a fill_color.", "missing_argument")


def _drawn(node: Node) -> Node:
    """The line of a rule area has its geometry and style."""
    if node.head != "rule_area":
        return node
    line = node.find("polyline")
    if line is None:
        raise OkmError(ErrorKind.CONFLICT, "That rule area has no outline.", reason="damaged_item")
    return line


def _holder(node: Node, head: str) -> Node:
    if (found := node.find(head)) is not None:
        return found
    anchor = node.find("stroke") or list(node.nodes())[-1]
    return node.insert_after(anchor, build(head))


def _pair(node: Node | None) -> tuple[float, float]:
    return XY.of(node_point(node)).x, XY.of(node_point(node)).y


def _pairs(node: Node) -> list[tuple[float, float]]:
    pts = node.find("pts")
    return [_pair(p) for p in pts.find_all("xy")] if pts is not None else []


def _describe(node: Node, graph: SheetGraph) -> dict[str, Any]:
    drawn = _drawn(node)
    fill = drawn.find("fill")
    found: dict[str, Any] = {
        "kind": node.head,
        "stroke": LineOut.of(drawn),
        "fill": FillOut(
            type=(fill.value_of("type") if fill is not None else None) or "none",
            color=ColourOut.of(fill),
        ),
    }
    pairs = _pairs(drawn)
    points = [XY(x=x, y=y) for x, y in pairs]
    if node.head == "bezier":
        return found | {"control_points": points}
    if node.head == "polyline":
        closed = len(pairs) > 2 and pairs[0] == pairs[-1]
        return found | {"points": points, "closed": closed}
    if node.head != "rule_area":
        heads = [h for h in ("center", "start", "mid", "end") if drawn.find(h) is not None]
        found |= {h: XY.of(node_point(drawn.find(h))) for h in heads}
        if (radius := drawn.find("radius")) is not None:
            found["radius"] = radius.get_float(0)
        return found
    corners = corners_of(node)
    directives = [
        f"{name} = {value}"
        for label in directives_on(graph, corners)
        for name, value in fields_of(label.node).items()
    ]
    area = RuleArea(
        **area_flags(node),
        directives=directives,
        contained_references=contained_references(graph, corners),
    )
    return found | {"points": points, "closed": True, "rule_area": area}
