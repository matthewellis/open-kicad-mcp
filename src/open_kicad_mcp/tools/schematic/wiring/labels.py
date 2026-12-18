# SPDX-License-Identifier: Apache-2.0
"""The label tools: add, delete, edit and batch edit."""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypeAlias

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.checks import point_dict, refuse
from open_kicad_mcp.kicad.schematic.connectivity import (
    BusEntry,
    Label,
    Pin,
    SheetGraph,
    SheetPin,
    Wire,
)
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.hierarchy import load_project, unescape
from open_kicad_mcp.kicad.schematic.labels import (
    KINDS,
    Attachment,
    LabelKind,
    attachment,
    effects,
    fields_of,
    find_labels,
    justification,
    label_node,
    move,
    set_field,
    stored_name,
    turn,
)
from open_kicad_mcp.kicad.schematic.placement import GRID
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, node_point, to_units
from open_kicad_mcp.kicad.schematic.wiring import item_dict
from open_kicad_mcp.kicad.sexpr import Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, Rotation, SheetEditInput, SheetOutput
from .args import (
    ALIASED,
    AllowNetMerge,
    MatchTolerance,
    Mm,
    TargetInput,
    bad_argument,
    describe_mm,
    locate,
    one_form,
    run_items,
)

NetShape: TypeAlias = Literal["input", "output", "bidirectional", "tri_state", "passive"]
Shape: TypeAlias = NetShape | Literal["dot", "round", "diamond", "rectangle"]
_NET_SHAPES = ("input", "output", "bidirectional", "tri_state", "passive")
_OFF_GRID = 10  # 0.001 mm


def check_shape(kind: LabelKind, shape: str | None, at: str = "") -> None:
    if shape is None:
        return
    if kind == "net_label":
        bad_argument("A local net label has no shape.", f"{at}shape", "shape_not_allowed")
    if (shape in _NET_SHAPES) == (kind == "directive"):
        allowed = (
            "dot, round, diamond, rectangle" if kind == "directive" else ", ".join(_NET_SHAPES)
        )
        bad_argument(f"A {kind} takes one of: {allowed}.", f"{at}shape", "shape_not_allowed")


class AttachedTo(Record):
    kind: Attachment
    reference: str | None = None
    pin: str | None = None
    uuid: str | None = None

    @classmethod
    def at(cls, graph: SheetGraph, point: Point) -> AttachedTo:
        kind, item = attachment(graph, point)
        match item:
            case Pin():
                return cls(kind=kind, reference=item.symbol.stored_reference, pin=item.pin.number)
            case Wire() | SheetPin() | BusEntry():
                return cls(kind=kind, uuid=item.uuid)
            case _:
                return cls(kind=kind)


def _shape_of(node: Node) -> str | None:
    return node.value_of("shape")


# add_schematic_net_label ----------------------------------------------------------------------

Fields = Annotated[
    dict[str, str] | None,
    Field(
        description="User fields. On a directive label, Net Class and Component Class assign a "
        "class to what it touches."
    ),
]
Length = Annotated[float, Field(gt=0, le=1000, description="Stem of a directive label, mm.")]


class LabelInput(TargetInput):
    net: Annotated[str | None, Field(description="Label text. Buses: D[0..7] or {SDA SCL}.")] = None
    label_type: LabelKind | None = None
    shape: Shape | None = None
    rotation: Rotation | None = None
    length: Length | None = None
    fields: Fields = None


class AddLabelInput(SheetEditInput, TargetInput):
    net: Annotated[str | None, Field(description="Label text. Buses: D[0..7] or {SDA SCL}.")] = None
    labels: Annotated[
        list[LabelInput] | None, Field(min_length=1, description="Several in one write.")
    ] = None
    label_type: Annotated[LabelKind, Field(description="Also the default for labels.")] = (
        "net_label"
    )
    shape: Annotated[
        Shape | None, Field(description="input by default; round for a directive label.")
    ] = None
    rotation: Annotated[
        Rotation | None, Field(description="By default away from the pin, or 0 without one.")
    ] = None
    length: Length = 2.54
    fields: Fields = None
    allow_net_merge: AllowNetMerge = False


class LabelInfo(Record):
    index: int
    uuid: str
    net: str
    type: LabelKind
    shape: str | None
    x: float
    y: float
    rotation: int
    justify: str
    attached_to: AttachedTo
    fields: dict[str, str]


class AddLabelOutput(SheetOutput):
    added: list[LabelInfo]
    added_count: int


async def add_schematic_net_label(args: AddLabelInput, ctx: ToolContext) -> AddLabelOutput:
    batch = args.labels is not None
    single = ("net", "x", "y", "reference", "pin")
    if args.labels is None:
        names = (*single, "shape", "rotation", "length", "fields")
        items = [LabelInput(**{name: getattr(args, name) for name in names})]
    else:
        if any(getattr(args, name) is not None for name in single):
            bad_argument("Give either labels or one label.", "labels", "one_form_required")
        items = args.labels

    def plan(edit: SheetEdit) -> list[LabelInfo]:
        graph = edit.before
        known = {n.text for group in graph.groups for n in group.names}
        made: list[tuple[int, str]] = []

        def add(index: int, item: LabelInput) -> None:
            at = f"labels[{index}]." if batch else ""
            kind = item.label_type or args.label_type
            shape = item.shape or args.shape
            check_shape(kind, shape, at)
            if kind == "directive":
                net = ""
            elif item.net is None:
                bad_argument("A label needs a net.", f"{at}net", "missing")
            else:
                net = stored_name(item.net)
            point, pin = locate(graph, item, at=at)
            rotation = args.rotation if item.rotation is None else item.rotation
            if rotation is None:
                rotation = pin.pin.outward if pin else 0
            fields = item.fields if item.fields is not None else args.fields
            length = args.length if item.length is None else item.length
            node = label_node(
                kind,
                net,
                point,
                rotation,
                edit.info,
                shape=shape,
                length=length,
                fields=fields,
            )
            made.append((index, edit.add(node).value_of("uuid") or ""))
            _warn_about(ctx, graph, net, point, known)
            if kind == "directive":
                _check_net_class(ctx, edit, (fields or {}).get("Net Class"))

        run_items(items, add, batch=batch)
        after = edit.graph()
        labels = {label.uuid: label for label in after.labels}
        return [_info(after, index, labels[uuid]) for index, uuid in made]

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    return AddLabelOutput(added=result.value, added_count=len(result.value), **result.fields())


def _info(graph: SheetGraph, index: int, label: Label) -> LabelInfo:
    return LabelInfo(
        index=index,
        uuid=label.uuid,
        net=label.text,
        type=KINDS[label.type],
        shape=_shape_of(label.node),
        rotation=label.rotation,
        justify=justification(label.node),
        attached_to=AttachedTo.at(graph, label.at),
        fields=fields_of(label.node),
        **point_dict(label.at),
    )


def _warn_about(ctx: ToolContext, graph: SheetGraph, net: str, at: Point, known: set[str]) -> None:
    text = unescape(net)
    if attachment(graph, at)[0] == "none":
        ctx.warn("floating_label", f"The label at {describe_mm(at)} touches nothing.")
        off = max(abs(v - round(v / GRID) * GRID) for v in at)
        if off > _OFF_GRID:
            ctx.warn("off_grid", f"The label at {describe_mm(at)} is off the 1.27 mm grid.")
    alike = sorted(n for n in known if n != text and n.casefold() == text.casefold())
    if text and alike:
        ctx.warn(
            "case_variant",
            f"{text} differs only in case from {', '.join(alike)}, so they are separate nets.",
        )


def _check_net_class(ctx: ToolContext, edit: SheetEdit, name: str | None) -> None:
    if name is None:
        return
    settings: Any = load_project(edit.hierarchy.project_file).get("net_settings")
    classes: Any = settings.get("classes") if isinstance(settings, dict) else None  # pyright: ignore
    known = {c.get("name") for c in classes or () if isinstance(c, dict)}  # pyright: ignore
    if name not in known | {"Default"}:
        ctx.warn("undefined_net_class", f"The project defines no net class {name}.")


# Finding labels -------------------------------------------------------------------------------


class LabelTarget(ToolInput):
    """A label by uuid, or by its text and position."""

    uuid: str | None = None
    net: str | None = None
    x: Annotated[Mm | None, Field(description="Current position of the label.")] = None
    y: Mm | None = None
    label_type: LabelKind | None = None


def find_label(graph: SheetGraph, target: LabelTarget, tolerance: float, *, at: str = "") -> Label:
    """The one label that is meant."""
    if one_form(target, ("uuid",), ("net",), at=at) == ("uuid",):
        found = [label for label in graph.labels if label.uuid == target.uuid]
        name = target.uuid or ""
    else:
        point = None
        if target.x is not None or target.y is not None:
            one_form(target, ("x", "y"), at=at)
            point = to_units(target.x or 0), to_units(target.y or 0)
        name = unescape(target.net or "")
        found = find_labels(graph, name, target.label_type, point, to_units(tolerance))
    if not found:
        elsewhere = [{"uuid": i.uuid, **point_dict(i.at)} for i in graph.labels if i.text == name]
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"There is no label {name}" + (" there." if elsewhere else " on this sheet."),
            what="label",
            name=name,
            candidates=elsewhere or None,
        )
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(found)} labels match {name}. Give a position, a label_type or the uuid.",
            target=name,
            candidates=[{"uuid": i.uuid, "type": KINDS[i.type], **point_dict(i.at)} for i in found],
        )
    return found[0]


# delete_schematic_net_label -------------------------------------------------------------------


class DeleteLabelInput(SheetEditInput, LabelTarget):
    labels: Annotated[list[LabelTarget] | None, Field(min_length=1)] = None
    match_tolerance: MatchTolerance = 0.01
    atomic: Annotated[
        bool, Field(description="false: report what is missing and delete the others.")
    ] = True


class DeletedLabel(Record):
    uuid: str
    net: str
    type: LabelKind
    x: float
    y: float


class DeleteLabelOutput(SheetOutput):
    deleted: list[DeletedLabel]
    deleted_count: int
    not_found: Annotated[list[int], Field(description="Indices of labels that failed.")]


async def delete_schematic_net_label(args: DeleteLabelInput, ctx: ToolContext) -> DeleteLabelOutput:
    batch = args.labels is not None
    if batch and any(v is not None for v in (args.uuid, args.net, args.x, args.y)):
        bad_argument("Give either labels or one label.", "labels", "one_form_required")
    targets: list[LabelTarget] = [args] if args.labels is None else args.labels

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.graph()

        def find(index: int, item: LabelTarget) -> Label:
            at = f"labels[{index}]." if batch else ""
            return find_label(graph, item, args.match_tolerance, at=at)

        done, failed = run_items(targets, find, atomic=args.atomic, batch=batch)
        labels = {label.uuid: label for label in done}
        for label in labels.values():
            edit.remove(label.node)
        return {
            "deleted": [
                DeletedLabel(uuid=i.uuid, net=i.text, type=KINDS[i.type], **point_dict(i.at))
                for i in labels.values()
            ],
            "deleted_count": len(labels),
            "not_found": [f.index for f in failed],
        }

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return DeleteLabelOutput(**result.value, **result.fields())


# Editing --------------------------------------------------------------------------------------


def _detached(graph: SheetGraph, label: Label, at: Point) -> list[dict[str, Any]]:
    """The reason to refuse a move that leaves an attached label touching nothing."""
    if attachment(graph, label.at)[0] == "none" or attachment(graph, at)[0] != "none":
        return []
    return [
        {
            "code": "label_detached",
            "message": f"The label {label.text} would touch nothing at {describe_mm(at)}.",
            "item": item_dict(label),
            "at": point_dict(at),
            "net": label.text,
        }
    ]


_DETACH_HINT = "Pass allow_detach to move it anyway."
AllowDetach = Annotated[
    bool, Field(description="Allow moving an attached label to where it touches nothing.")
]


class EditLabelInput(SheetEditInput, LabelTarget):
    rotation: Rotation | None = None
    new_x: Annotated[Mm | None, Field(description="New anchor; not snapped.")] = None
    new_y: Mm | None = None
    shape: Shape | None = None
    change_type: (
        Literal["local", "global", "hierarchical", "directive", "text", "textbox"] | None
    ) = None
    fields: Annotated[
        dict[str, str | None] | None, Field(description="Fields to set; null removes one.")
    ] = None
    allow_detach: AllowDetach = False
    allow_net_merge: Annotated[
        bool, Field(description="With change_type: allow joining differently named nets.")
    ] = False


class EditLabelOutput(SheetOutput):
    model_config = ALIASED

    uuid: str
    net: str
    type: LabelKind | Literal["text", "textbox"]
    from_: Annotated[XY, Field(alias="from", serialization_alias="from")]
    x: float
    y: float
    rotation: int
    justify: str
    shape: str | None
    attached_to: AttachedTo
    fields: dict[str, str]


async def edit_schematic_net_label(args: EditLabelInput, ctx: ToolContext) -> EditLabelOutput:
    changes = (args.rotation, args.new_x, args.new_y, args.shape, args.change_type, args.fields)
    if all(c is None for c in changes):
        bad_argument("Nothing to change was given.", "rotation", "no_change")
    if (args.new_x is None) != (args.new_y is None):
        bad_argument("new_x and new_y belong together.", "new_x", "missing")
    if args.allow_net_merge and args.change_type is None:
        bad_argument(
            "allow_net_merge applies only with change_type.", "allow_net_merge", "not_applicable"
        )

    def plan(edit: SheetEdit) -> dict[str, Any]:
        graph = edit.graph()
        label = find_label(graph, args, 0.01)
        node, at, rotation = label.node, label.at, label.rotation
        if args.new_x is not None and args.new_y is not None:
            at = to_units(args.new_x), to_units(args.new_y)
            if at != label.at:
                if not args.allow_detach:
                    refuse(_detached(graph, label, at), hint=_DETACH_HINT)
                move(node, at)
        if args.rotation is not None:
            turn(node, args.rotation)
            rotation = args.rotation
        kind: Any = KINDS[label.type]
        if args.change_type is not None and _TYPE_NAMES[args.change_type] != kind:
            kind = _TYPE_NAMES[args.change_type]
            node = _change_type(ctx, edit, graph, label, kind, at, rotation)
        is_label = kind in KINDS.values()
        if args.shape is not None:
            if not is_label:
                bad_argument("Text has no shape.", "shape", "shape_not_allowed")
            check_shape(kind, args.shape)
            node.set_child("shape", sym(args.shape))
        if args.fields:
            if not is_label:
                bad_argument("Text has no fields.", "fields", "fields_not_allowed")
            for name, value in args.fields.items():
                set_field(node, name, value, edit.info)
        return {
            "uuid": label.uuid,
            "net": label.text,
            "type": kind,
            "from": XY.of(label.at),
            "rotation": rotation,
            "justify": justification(node),
            "shape": _shape_of(node),
            "attached_to": AttachedTo.at(edit.graph(), at) if is_label else AttachedTo(kind="none"),
            "fields": fields_of(node),
            **point_dict(at),
        }

    result = await edit_schematic(
        ctx,
        args.schematic,
        plan,
        expected_revision=args.expected_revision,
        allow_net_merge=args.allow_net_merge,
    )
    return EditLabelOutput(**result.value, **result.fields())


_TYPE_NAMES = {
    "local": "net_label",
    "global": "global_label",
    "hierarchical": "hierarchical_label",
    "directive": "directive",
    "text": "text",
    "textbox": "textbox",
}


def _change_type(
    ctx: ToolContext,
    edit: SheetEdit,
    graph: SheetGraph,
    label: Label,
    kind: Any,
    at: Point,
    rotation: int,
) -> Node:
    """Replace a label by one of another type, or by text, with the same UUID."""
    old, fields = label.node, fields_of(label.node)
    # A directive label has no text of its own; its net class stands in for it.
    text = old.get(0) or fields.get("Net Class", "")
    if kind in ("text", "textbox"):
        node = _text_node(kind, unescape(text), at, rotation, label.uuid)
    else:
        shape = _shape_of(old)
        if kind == "directive":
            fields = {"Net Class": text, **fields}
            shape = None
        elif label.type == "directive":
            fields.pop("Net Class", None)
            shape = None
        elif kind == "net_label":
            shape = None
        node = label_node(
            kind, text, at, rotation, edit.info, shape=shape, fields=fields, uuid=label.uuid
        )
    look, effect = old.find("effects"), node.find("effects")
    if look is not None and effect is not None:
        font, new = look.find("font"), effect.find("font")
        if font is not None and new is not None:
            effect.replace(new, font.copy())
    edit.remove(old)
    edit.place(node)
    if kind in ("text", "textbox", "directive") and (group := graph.group_of(label)):
        pins = [f"{p.symbol.stored_reference}.{p.pin.number}" for p in group.component_pins]
        if pins:
            ctx.warn(
                "connection_removed",
                f"{label.text} no longer names the net of {', '.join(pins)}.",
            )
    if kind == "hierarchical_label" and not _has_sheet_pin(edit, label.text):
        ctx.warn("no_sheet_pin", f"No sheet pin {label.text} on the parent sheet matches it.")
    return node


def _text_node(kind: str, text: str, at: Point, rotation: int, uuid: str) -> Node:
    x, y = mm(at[0]), mm(at[1])
    quiet = build("exclude_from_sim", False)
    identity = build("uuid", uuid)
    if kind == "text":
        place = build("at", x, y, rotation)
        return build("text", text, quiet, place, effects(rotation, "bottom"), identity)
    width = max(5.08, round(1.27 * len(text) + 2.54, 4))
    size = (width, 2.54) if rotation in (0, 180) else (2.54, width)
    return build(
        "text_box",
        text,
        quiet,
        build("at", x, y, rotation),
        build("size", *size),
        build("margins", 0.9525, 0.9525, 0.9525, 0.9525),
        build("stroke", build("width", 0), build("type", sym("default"))),
        build("fill", build("type", sym("none"))),
        effects(rotation, "top"),
        identity,
    )


def _has_sheet_pin(edit: SheetEdit, name: str) -> bool:
    boxes = [use.box for use in edit.hierarchy.uses(edit.path) if use.box is not None]
    return any(unescape(pin.get(0) or "") == name for box in boxes for pin in box.find_all("pin"))


# batch_edit_schematic_net_labels --------------------------------------------------------------


class LabelEditItem(LabelTarget):
    rotation: Rotation | None = None
    new_x: Mm | None = None
    new_y: Mm | None = None


class LabelOffset(ToolInput):
    net: str
    dx: Mm
    dy: Mm


class BatchEditLabelsInput(SheetEditInput):
    items: Annotated[
        list[LabelEditItem] | None, Field(min_length=1, description="Labels to rotate or move.")
    ] = None
    offset: Annotated[LabelOffset | None, Field(description="Move every label with this name.")] = (
        None
    )
    allow_detach: AllowDetach = False


class EditedLabel(Record):
    model_config = ALIASED

    uuid: str
    net: str
    from_: Annotated[XY, Field(alias="from", serialization_alias="from")]
    x: float
    y: float
    rotation: int
    justify: str


class BatchEditLabelsOutput(SheetOutput):
    edited: list[EditedLabel]
    edited_count: int


async def batch_edit_schematic_net_labels(
    args: BatchEditLabelsInput, ctx: ToolContext
) -> BatchEditLabelsOutput:
    one_form(args, ("items",), ("offset",))

    def plan(edit: SheetEdit) -> list[EditedLabel]:
        graph = edit.graph()
        changes = _changes(args, graph)
        if not args.allow_detach:
            reasons = [
                {**reason, "index": i}
                for i, (label, at, _) in enumerate(changes)
                for reason in _detached(graph, label, at)
            ]
            refuse(reasons, hint=_DETACH_HINT)
        edited: list[EditedLabel] = []
        for label, at, rotation in changes:
            if at != label.at:
                move(label.node, at)
            if rotation is not None:
                turn(label.node, rotation)
            spot = point_dict(node_point(label.node.find("at")))
            values: dict[str, Any] = {
                "uuid": label.uuid,
                "net": label.text,
                "from": XY.of(label.at),
                "rotation": label.rotation if rotation is None else rotation,
                "justify": justification(label.node),
                **spot,
            }
            edited.append(EditedLabel(**values))
        return edited

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return BatchEditLabelsOutput(
        edited=result.value, edited_count=len(result.value), **result.fields()
    )


def _changes(
    args: BatchEditLabelsInput, graph: SheetGraph
) -> list[tuple[Label, Point, int | None]]:
    if args.offset is not None:
        offset = args.offset
        name = unescape(offset.net)
        if not (found := find_labels(graph, name, None, None, 0)):
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no label {name} on this sheet.",
                what="label",
                name=name,
            )
        dx, dy = to_units(offset.dx), to_units(offset.dy)
        return [(label, (label.at[0] + dx, label.at[1] + dy), None) for label in found]
    seen: dict[str, int] = {}

    def resolve(index: int, item: LabelEditItem) -> tuple[Label, Point, int | None]:
        at = f"items[{index}]."
        if item.rotation is None and item.new_x is None and item.new_y is None:
            bad_argument("Nothing to change was given.", f"{at}rotation", "no_change")
        if (item.new_x is None) != (item.new_y is None):
            bad_argument("new_x and new_y belong together.", f"{at}new_x", "missing")
        label = find_label(graph, item, 0.01, at=at)
        if label.uuid in seen:
            bad_argument(
                f"Items {seen[label.uuid]} and {index} are the same label.",
                f"{at}uuid" if item.uuid else f"{at}net",
                "duplicate_item",
            )
        seen[label.uuid] = index
        if item.new_x is None or item.new_y is None:
            return label, label.at, item.rotation
        return label, (to_units(item.new_x), to_units(item.new_y)), item.rotation

    return run_items(args.items or [], resolve)[0]
