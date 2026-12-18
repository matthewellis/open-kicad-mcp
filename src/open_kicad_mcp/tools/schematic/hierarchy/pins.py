# SPDX-License-Identifier: Apache-2.0
"""Tools for the pins of sheet boxes (A-SCH-69)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design
from open_kicad_mcp.kicad.schematic.hierarchy import SheetFile, unescape, walk_hierarchy
from open_kicad_mcp.kicad.schematic.sheet_boxes import (
    Box,
    BoxPin,
    PinType,
    Side,
    add_pin,
    boxes,
    check_free,
    escape_name,
    find_box,
    next_pins,
    pin_faults,
    pin_side,
    place_pin,
)
from open_kicad_mcp.kicad.schematic.symbols import mm, to_units
from open_kicad_mcp.kicad.sexpr import Node, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput

from ..common import XY, SheetInput, SheetOutput
from .common import (
    BoxEditInput,
    DetachedEnd,
    EdgeSide,
    PinPlace,
    SheetPinInfo,
    after,
    box_after,
    child_path,
    missing_file,
    open_parent,
    pair,
    pin_info,
    settle_pins,
)
from .tree import open_design

PinName = Annotated[str, Field(description="Name of the pin, as the child's label has it.")]


def hierarchical_labels(sheet: Node) -> dict[str, list[str]]:
    """The names of a sheet's hierarchical labels with the shapes each is drawn with."""
    found: dict[str, list[str]] = {}
    for label in sheet.find_all("hierarchical_label"):
        shape = label.value_of("shape") or "input"
        found.setdefault(unescape(label.get(0) or ""), []).append(shape)
    return found


def _child(ctx: ToolContext, parent: SheetEdit, box: Box) -> SheetFile:
    path = child_path(ctx, parent.path, box.file)
    if not path.is_file():
        raise missing_file(path)
    return walk_hierarchy(path, allowed_roots=ctx.settings.allowed_roots).root


def _has_label(ctx: ToolContext, parent: SheetEdit, box: Box, name: str) -> bool:
    """Whether the child has a label for a pin. Warns if not, or if the child is unreadable."""
    try:
        found = name in hierarchical_labels(_child(ctx, parent, box).root)
    except OkmError as exc:
        ctx.warn("child_unreadable", f"The labels of {box.file} are unknown. {exc.message}")
        return False
    if not found:
        ctx.warn(
            "no_matching_hierarchical_label",
            f"{box.file} has no hierarchical label {name}, so the pin connects nothing yet.",
        )
    return found


def _find_pin(box: Box, name: str) -> BoxPin:
    pin = box.pin(name)
    if pin is None:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{box.name} has no pin {name}.",
            what="sheet_pin",
            name=name,
            available=[p.name for p in box.pins],
        )
    return pin


def _check_pin_name(box: Box, name: str, field: str) -> None:
    if not name.strip() or not name.isprintable():
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A sheet pin needs a printable name.",
            field=field,
            reason="bad_name",
        )
    if box.pin(name) is not None:
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{box.name} already has a pin {name}.",
            reason="duplicate_pin_name",
            name=name,
        )


# import_sheet_pins ------------------------------------------------------------------------------


class ImportPinsInput(BoxEditInput):
    side: EdgeSide = "right"


class ImportedPin(PinPlace):
    pin_type: str


class ImportPinsOutput(SheetOutput):
    sheet: str
    side: Side | None
    imported_pins: list[ImportedPin]
    skipped_existing: list[str]


async def import_sheet_pins(args: ImportPinsInput, ctx: ToolContext) -> ImportPinsOutput:
    def plan(design: DesignEdit) -> tuple[SheetEdit, str, list[str], list[str]]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = find_box(parent.root, args.sheet_name, args.sheet_uuid)
        labels = hierarchical_labels(_child(ctx, parent, box).root)
        new = [name for name in labels if box.pin(name) is None]
        places = next_pins(box, args.side, len(new))
        for name, place in zip(new, places, strict=True):
            add_pin(box, name, labels[name][0], args.side, place)
        if new:
            settle_pins(parent, [])
        return parent, box.uuid, new, [name for name in labels if name not in new]

    result = await edit_design(ctx, plan)
    parent, uuid, new, skipped = result.value
    box = box_after(result, parent, uuid)
    return ImportPinsOutput(
        schematic=str(parent.path),
        revision=after(result, parent).revision,
        changed=bool(result.changed),
        sheet=box.name,
        side=args.side if new else None,
        imported_pins=[
            ImportedPin(name=p.name, pin_type=p.type, x=mm(p.at[0]), y=mm(p.at[1]))
            for p in box.pins
            if p.name in new
        ],
        skipped_existing=skipped,
    )


# add_sheet_pin ----------------------------------------------------------------------------------


class AddPinInput(BoxEditInput):
    pin_name: PinName
    pin_type: PinType
    x: Annotated[float, Field(description="In mm, on an edge of the box.")]
    y: Annotated[float, Field(description="In mm, on an edge of the box.")]
    side: Annotated[
        Side | None, Field(description="Edge of the box; found from the position if omitted.")
    ] = None


class AddPinOutput(SheetOutput):
    added_pin: str
    pin_type: str
    sheet: str
    side: Side
    x: float
    y: float
    child_label_exists: bool


async def add_sheet_pin(args: AddPinInput, ctx: ToolContext) -> AddPinOutput:
    point = (to_units(args.x), to_units(args.y))

    def plan(design: DesignEdit) -> tuple[SheetEdit, str, bool]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = find_box(parent.root, args.sheet_name, args.sheet_uuid)
        _check_pin_name(box, args.pin_name, "pin_name")
        side = pin_side(box, point, args.side)
        check_free(box, point)
        add_pin(box, args.pin_name, args.pin_type, side, point)
        settle_pins(parent, [])
        return parent, box.uuid, _has_label(ctx, parent, box, args.pin_name)

    result = await edit_design(ctx, plan)
    parent, uuid, labelled = result.value
    box = box_after(result, parent, uuid)
    pin = _find_pin(box, args.pin_name)
    return AddPinOutput(
        schematic=str(parent.path),
        revision=after(result, parent).revision,
        changed=True,
        added_pin=pin.name,
        pin_type=pin.type,
        sheet=box.name,
        side=pin.side,
        x=mm(pin.at[0]),
        y=mm(pin.at[1]),
        child_label_exists=labelled,
    )


# edit_sheet_pin ---------------------------------------------------------------------------------


class EditPinInput(BoxEditInput):
    pin_name: PinName
    new_name: str | None = None
    pin_type: PinType | None = None
    side: Annotated[
        Side | None,
        Field(description="Edge to move to. Without x and y: after the last pin there."),
    ] = None
    x: float | None = None
    y: float | None = None


class EditPinOutput(SheetOutput):
    edited_pin: str
    changed_fields: list[str]
    requested_fields: list[str]
    pin: SheetPinInfo
    sheet: str
    detached_wire_ends: list[DetachedEnd]


async def edit_sheet_pin(args: EditPinInput, ctx: ToolContext) -> EditPinOutput:
    placed = pair(args.x, args.y, ("x", "y"))
    given = {
        "name": args.new_name is not None,
        "pin_type": args.pin_type is not None,
        "side": args.side is not None,
        "position": placed,
    }
    requested = [name for name, asked in given.items() if asked]
    if not requested:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "Nothing to change was given.", reason="nothing_to_change"
        )

    def plan(
        design: DesignEdit,
    ) -> tuple[SheetEdit, str, str, list[str], list[DetachedEnd]]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = find_box(parent.root, args.sheet_name, args.sheet_uuid)
        pin = _find_pin(box, args.pin_name)
        changed: list[str] = []
        if args.new_name is not None and args.new_name != pin.name:
            _check_pin_name(box, args.new_name, "new_name")
            pin.node.set(0, escape_name(args.new_name))
            changed.append("name")
            _has_label(ctx, parent, box, args.new_name)
        if args.pin_type is not None and args.pin_type != pin.type:
            pin.node.set(1, sym(args.pin_type))
            changed.append("pin_type")
        side, old = pin.side, pin.at
        if args.x is not None and args.y is not None:
            point = (to_units(args.x), to_units(args.y))
            new_side = pin_side(box, point, args.side)
        elif args.side is not None and args.side != side:
            new_side, point = args.side, next_pins(box, args.side, 1)[0]
        else:
            new_side, point = side, old
        detached: list[DetachedEnd] = []
        if (new_side, point) != (side, old):
            check_free(box, point, but=pin)
            place_pin(pin, new_side, point)
            changed += [
                name
                for name, differs in (("side", new_side != side), ("position", point != old))
                if differs
            ]
            detached = settle_pins(parent, [old])
        return parent, box.uuid, pin.name, changed, detached

    result = await edit_design(ctx, plan)
    parent, uuid, name, changed, detached = result.value
    box = box_after(result, parent, uuid)
    return EditPinOutput(
        schematic=str(parent.path),
        revision=after(result, parent).revision,
        changed=bool(result.changed),
        edited_pin=args.pin_name,
        changed_fields=changed,
        requested_fields=requested,
        pin=next(p for p in pin_info(box) if p.name == name),
        sheet=box.name,
        detached_wire_ends=detached,
    )


# delete_sheet_pin -------------------------------------------------------------------------------


class DeletePinInput(BoxEditInput):
    pin_name: PinName


class DeletePinOutput(SheetOutput):
    deleted_pin: str
    sheet: str
    detached_wire_ends: list[DetachedEnd]


async def delete_sheet_pin(args: DeletePinInput, ctx: ToolContext) -> DeletePinOutput:
    def plan(design: DesignEdit) -> tuple[SheetEdit, str, list[DetachedEnd]]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = find_box(parent.root, args.sheet_name, args.sheet_uuid)
        pin = _find_pin(box, args.pin_name)
        at = pin.at
        box.node.remove(pin.node)
        return parent, box.name, settle_pins(parent, [at])

    result = await edit_design(ctx, plan)
    parent, sheet, detached = result.value
    return DeletePinOutput(
        schematic=str(parent.path),
        revision=after(result, parent).revision,
        changed=True,
        deleted_pin=args.pin_name,
        sheet=sheet,
        detached_wire_ends=detached,
    )


# validate_sheet_pins ----------------------------------------------------------------------------


class TypeMismatch(Record):
    name: str
    pin_type: str
    label_shape: str


class GeometryFault(Record):
    pin: str
    x: float
    y: float
    expected_side: Side
    problem: Literal["off_edge", "past_corner"]
    suggested: XY


class BoxIssues(Record):
    sheet: str
    sheet_uuid: str
    #: The child file.
    file: str
    #: The file that holds the box.
    parent_file: str
    labels_without_pins: list[str]
    pins_without_labels: list[str]
    type_mismatches: list[TypeMismatch]
    geometry: list[GeometryFault]


class ValidatePinsOutput(ToolOutput):
    issue_count: int
    issues: list[BoxIssues]
    sheets_checked: int
    revisions: dict[str, str]


async def validate_sheet_pins(args: SheetInput, ctx: ToolContext) -> ValidatePinsOutput:
    path, design = await open_design(ctx, args.schematic)
    files = list(design.files.values()) if design.root.path == path else [design.files[path]]
    children = {id(use.box): use.file for use in design.instances if use.box is not None}
    read = {str(file.path): file.revision for file in files}
    issues: list[BoxIssues] = []
    checked = 0
    for file in files:
        for box in boxes(file.root):
            child = children.get(id(box.node))
            if child is None:
                ctx.warn("child_unreadable", f"The sheet {box.name} ({box.file}) was not checked.")
                continue
            checked += 1
            read[str(child.path)] = child.revision
            found = _issues(box, file, child)
            if (
                found.labels_without_pins
                or found.pins_without_labels
                or found.type_mismatches
                or found.geometry
            ):
                issues.append(found)
    return ValidatePinsOutput(
        issue_count=len(issues), issues=issues, sheets_checked=checked, revisions=read
    )


def _issues(box: Box, parent: SheetFile, child: SheetFile) -> BoxIssues:
    labels, pins = hierarchical_labels(child.root), box.pins
    return BoxIssues(
        sheet=box.name,
        sheet_uuid=box.uuid,
        file=str(child.path),
        parent_file=str(parent.path),
        labels_without_pins=[name for name in labels if box.pin(name) is None],
        pins_without_labels=[pin.name for pin in pins if pin.name not in labels],
        type_mismatches=[
            TypeMismatch(name=pin.name, pin_type=pin.type, label_shape=labels[pin.name][0])
            for pin in pins
            if pin.name in labels and pin.type not in labels[pin.name]
        ],
        geometry=[
            GeometryFault(
                pin=fault.pin.name,
                x=mm(fault.pin.at[0]),
                y=mm(fault.pin.at[1]),
                expected_side=fault.pin.side,
                problem=fault.problem,
                suggested=XY(x=mm(fault.suggested[0]), y=mm(fault.suggested[1])),
            )
            for fault in pin_faults(box)
        ],
    )
