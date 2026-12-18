# SPDX-License-Identifier: Apache-2.0
"""Changing fields, designators and attributes of placed components."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import SheetEdit, edit_schematic
from open_kicad_mcp.kicad.schematic.fields import (
    BUILT_IN,
    FieldPlacement,
    check_renamed,
    definition_of,
    place_field,
    refuse_built_in,
    remove_field,
    rename,
    rename_in_use,
    require_units,
    set_alternate,
    set_attribute,
    set_field,
    set_style,
    unit_number,
)
from open_kicad_mcp.kicad.schematic.hierarchy import node_property
from open_kicad_mcp.kicad.schematic.placement import check_style
from open_kicad_mcp.kicad.schematic.swapping import accept_pin_moves
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from ..arguments import Millimetres, Reference, References, UnitNumber, one_or_many
from ..common import (
    FailedItem,
    Outcome,
    SheetEditInput,
    SheetOutput,
    failed_item,
    refuse_batch,
)
from ..readback import Component, Unit, describe

FieldRotation = Annotated[Literal[0, 90], Field(description="Relative to the symbol.")]
FontSize = Annotated[float, Field(gt=0, le=1000, description="Height in mm.")]
Justify = Annotated[
    str,
    Field(description="left or right and top or bottom, such as 'left top'; or center."),
]


class FieldPlacementInput(ToolInput):
    x: Millimetres | None = None
    y: Millimetres | None = None
    rotation: FieldRotation | None = None
    hide: bool | None = None
    justify: Justify | None = None
    font_size: FontSize | None = None


class Attributes(ToolInput):
    dnp: Annotated[bool | None, Field(description="Do not populate.")] = None
    in_bom: bool | None = None
    on_board: bool | None = None
    exclude_from_sim: bool | None = None
    in_pos_files: Annotated[bool | None, Field(description="KiCad 10 files only.")] = None


class ChangeInput(ToolInput):
    reference: Reference
    new_reference: Annotated[
        str | None,
        Field(pattern=r"^\S+$", description="A new designator, for every unit and sheet use."),
    ] = None
    value: str | None = None
    footprint: str | None = None
    datasheet: str | None = None
    description: str | None = None
    fields: Annotated[
        dict[str, str] | None, Field(description="Fields to set, by name. New ones are hidden.")
    ] = None
    remove_fields: Annotated[list[str] | None, Field(description="Custom fields to delete.")] = None
    field_placements: Annotated[
        dict[str, FieldPlacementInput] | None,
        Field(description="Where texts go, by field name, in sheet mm."),
    ] = None
    attributes: Annotated[Attributes | None, Field(description="For every placed unit.")] = None
    body_style: Annotated[int | None, Field(ge=1)] = None
    pin_alternates: Annotated[
        dict[str, str | None] | None,
        Field(description="Alternate function by pin number; null restores the first one."),
    ] = None
    unit: Annotated[
        UnitNumber | None,
        Field(description="The unit for field_placements and body_style."),
    ] = None

    def set_fields(self) -> dict[str, str]:
        given = {
            "Value": self.value,
            "Footprint": self.footprint,
            "Datasheet": self.datasheet,
            "Description": self.description,
        }
        return {n: v for n, v in given.items() if v is not None} | (self.fields or {})


Action = Literal["set", "created", "removed", "moved"]


class FieldChange(Record):
    field: str
    action: Action
    units: int


@dataclass
class _Log:
    """How many units each change was made on."""

    counts: dict[tuple[str, Action], int] = field(default_factory=lambda: defaultdict(int))

    def add(self, name: str, action: Action | None) -> None:
        if action is not None:
            self.counts[name, action] += 1

    def changes(self) -> list[FieldChange]:
        return [FieldChange(field=f, action=a, units=n) for (f, a), n in self.counts.items()]


_NOT_CHANGES = {
    "schematic",
    "reference",
    "unit",
    "expected_revision",
    "create_missing",
    "sheet_instance_path",
}


def _check_request(change: ChangeInput) -> None:
    asked = change.model_dump(exclude_none=True, exclude=_NOT_CHANGES)
    if all(value in ({}, []) for value in asked.values()):
        raise _invalid("reference", f"No change was asked for {change.reference}.", "no_change")
    names = [
        *(change.fields or {}),
        *(change.remove_fields or ()),
        *(change.field_placements or {}),
    ]
    if any(not n.strip() for n in names):
        raise _invalid("fields", "A field name must not be empty.", "empty_field_name")
    if "Reference" in (change.fields or {}):
        raise _invalid("fields", "Use new_reference to change a designator.", "built_in_field")
    refuse_built_in(change.remove_fields or (), "remove_fields")


def _invalid(name: str, message: str, reason: str) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=name, reason=reason)


class _Editor:
    """Applies changes to a sheet. Call ``finish`` once after the last one."""

    def __init__(self, edit: SheetEdit, *, create_missing: bool, create_built_in: bool) -> None:
        self.edit = edit
        self.create_missing, self.create_built_in = create_missing, create_built_in
        self.restyled: list[Node] = []

    def apply(self, change: ChangeInput, units: list[Node]) -> _Log:
        """Everything but the new designator."""
        _check_request(change)
        log = _Log()
        self._fields(change, units, log)
        chosen = [u for u in units if change.unit in (None, unit_number(u))]
        if change.unit is not None and not chosen:
            require_units(self.edit.root, change.reference, change.unit)  # raises
        self._placements(change, chosen, log)
        self._attributes(change, units, log)
        self._style(change, chosen, log)
        self._alternates(change, units, log)
        return log

    def _fields(self, change: ChangeInput, units: list[Node], log: _Log) -> None:
        for name, value in change.set_fields().items():
            create = self.create_built_in if name in BUILT_IN else self.create_missing
            for unit in units:
                log.add(name, set_field(unit, name, value, self.edit.info, create=create))
        for name in change.remove_fields or ():
            for unit in units:
                log.add(name, "removed" if remove_field(unit, name) else None)

    def _placements(self, change: ChangeInput, units: list[Node], log: _Log) -> None:
        if change.field_placements and len(units) > 1:
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"{change.reference} has several placed units. Say with unit whose texts to move.",
                target=change.reference,
                candidates=[str(unit_number(u)) for u in units],
            )
        for name, wanted in (change.field_placements or {}).items():
            spot = FieldPlacement(**wanted.model_dump())
            for unit in units:
                if place_field(unit, name, spot, self.edit.info):
                    log.add(name, "moved")

    def _attributes(self, change: ChangeInput, units: list[Node], log: _Log) -> None:
        wanted = change.attributes.model_dump(exclude_none=True) if change.attributes else {}
        for head, value in wanted.items():
            for unit in units:
                if set_attribute(unit, head, value, self.edit.info):
                    log.add(head, "set")

    def _style(self, change: ChangeInput, units: list[Node], log: _Log) -> None:
        if change.body_style is None:
            return
        for unit in units:
            definition = definition_of(self.edit.root, unit)
            if definition is None:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"The sheet has no definition of {change.reference}.",
                    what="symbol",
                    name=unit.value_of("lib_id"),
                    hint="Run update_symbols_from_library.",
                )
            lib_id = unit.value_of("lib_id") or ""
            check_style(lib_id, definition, change.body_style, self.edit.info)
            if set_style(unit, change.body_style, self.edit.info):
                log.add("body_style", "set")
                self.restyled.append(unit)

    def _alternates(self, change: ChangeInput, units: list[Node], log: _Log) -> None:
        for pin, name in (change.pin_alternates or {}).items():
            found = [set_alternate(self.edit.root, unit, pin, name) for unit in units]
            if all(changed is None for changed in found):
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{change.reference} has no pin {pin} on this sheet.",
                    what="pin",
                    name=f"{change.reference}.{pin}",
                )
            for changed in found:
                if changed:
                    log.add(f"pin {pin}", "set")

    def finish(self) -> None:
        if self.restyled:
            accept_pin_moves(self.edit, self.restyled, allow=False, code="pin_moved")


def _rename(change: ChangeInput, units: list[Node], log: _Log) -> None:
    for unit in units if change.new_reference else ():
        if rename(unit, change.new_reference or ""):
            log.add("Reference", "set")


# One --------------------------------------------------------------------------------------------


class EditComponentInput(SheetEditInput, ChangeInput):
    create_missing: Annotated[
        bool, Field(description="Create fields that do not exist. Otherwise refuse.")
    ] = True
    sheet_instance_path: Annotated[
        str | None,
        Field(
            description="With new_reference: rename the part only in this use of a sheet that "
            "the design uses more than once. The UUID path, as in instance data, or the readable "
            "path such as /ch2/. reference is then the designator in that use."
        ),
    ] = None


class EditComponentOutput(SheetOutput):
    reference: str
    lib_id: str
    fields: dict[str, str]
    units: list[Unit]
    changes: list[FieldChange]


async def edit_schematic_component(
    args: EditComponentInput, ctx: ToolContext
) -> EditComponentOutput:
    if args.sheet_instance_path is not None and not args.new_reference:
        raise _invalid(
            "sheet_instance_path",
            "sheet_instance_path says which use to rename; give new_reference too.",
            "needs_new_reference",
        )

    def plan(edit: SheetEdit) -> tuple[_Log, str]:
        if args.sheet_instance_path is not None and args.new_reference:
            # Everything but the designator applies to the part's units, for every use.
            renamed = rename_in_use(
                edit, args.reference, args.sheet_instance_path, args.new_reference
            )
            units = renamed.units
            editor = _Editor(edit, create_missing=args.create_missing, create_built_in=True)
            log = editor.apply(args, units)
            for _ in units:
                log.add("Reference", "set")
            editor.finish()
            return log, node_property(units[0], "Reference")
        units = require_units(edit.root, args.reference)
        editor = _Editor(edit, create_missing=args.create_missing, create_built_in=True)
        log = editor.apply(args, units)
        _rename(args, units, log)
        if args.new_reference and args.new_reference != args.reference:
            check_renamed(edit, {args.new_reference: units})
            _warn_shared(edit, args.new_reference)
        editor.finish()
        return log, args.new_reference or args.reference

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    log, reference = result.value
    now: Component = describe(result.root, reference)
    return EditComponentOutput(
        **result.fields(),
        reference=now.reference,
        lib_id=now.lib_id,
        fields=now.fields,
        units=now.units,
        changes=log.changes(),
    )


def _warn_shared(edit: SheetEdit, reference: str) -> None:
    """The spec writes one designator to every use; say so when there is more than one."""
    uses = edit.hierarchy.uses(edit.path)
    if len(uses) > 1:
        names = ", ".join(f"{u.sheet_path} ({u.uuid_path})" for u in uses)
        edit.ctx.warn(
            "reference_shared_across_uses",
            f"{edit.path.name} is used {len(uses)} times ({names}), and every use now calls this "
            f"part {reference}, so KiCad sees duplicates. To rename it in one use, give "
            "sheet_instance_path.",
        )


# Many -------------------------------------------------------------------------------------------


class BatchEditInput(SheetEditInput):
    items: Annotated[list[ChangeInput], Field(min_length=1, max_length=1000)]
    create_missing: Annotated[
        bool, Field(description="Create custom fields that do not exist. Otherwise refuse.")
    ] = True
    atomic: Annotated[
        bool, Field(description="Change nothing if any item fails. Otherwise do the rest.")
    ] = True


class FieldCount(Record):
    name: str
    updated_units: int
    created_units: int


class Updated(Record):
    reference: str
    changes: list[FieldChange]
    fields: list[FieldCount]


class BatchEditOutput(SheetOutput):
    updated: list[Updated]
    updated_count: int
    outcome: Outcome


class _BatchEdit:
    """Edits items one by one and can take a failed one back."""

    def __init__(self, edit: SheetEdit, args: BatchEditInput) -> None:
        self.edit, self.args = edit, args
        self.editor = _Editor(edit, create_missing=args.create_missing, create_built_in=False)
        self.units: dict[int, list[Node]] = {}
        self.saved: dict[int, list[Node]] = {}
        self.logs: dict[int, _Log] = {}
        self.errors: dict[int, OkmError] = {}

    def run(self) -> None:
        seen: set[str] = set()
        for index, item in enumerate(self.args.items):
            try:
                if item.reference in seen:
                    raise _invalid(
                        "items", f"{item.reference} has more than one item.", "duplicate_item"
                    )
                seen.add(item.reference)
                units = require_units(self.edit.root, item.reference)
            except OkmError as exc:
                self.errors[index] = exc
                continue
            self.units[index], self.saved[index] = units, [u.copy() for u in units]
        for index, units in list(self.units.items()):
            try:
                self.logs[index] = self.editor.apply(self.args.items[index], units)
            except OkmError as exc:
                self._undo(index, exc)
        for index, units in self.units.items():
            _rename(self.args.items[index], units, self.logs[index])
        while self._undo_one_conflict():
            pass
        if self.errors and (self.args.atomic or not self.units):
            first = self.errors[min(self.errors)]
            raise refuse_batch(len(self.args.items), self.failed(), first)
        self.editor.finish()

    def failed(self) -> list[FailedItem]:
        return [failed_item(i, self.errors[i]) for i in sorted(self.errors)]

    def _undo(self, index: int, error: OkmError) -> None:
        self.errors[index] = error
        for now, before in zip(self.units.pop(index), self.saved[index], strict=True):
            self.edit.root.replace(now, before)
            self.editor.restyled = [n for n in self.editor.restyled if n is not now]

    def _undo_one_conflict(self) -> bool:
        """Taking an item back can make its designator clash with another, so this repeats."""
        for index, units in self.units.items():
            item = self.args.items[index]
            if item.new_reference and item.new_reference != item.reference:
                try:
                    check_renamed(self.edit, {item.new_reference: units})
                except OkmError as exc:
                    self._undo(index, exc)
                    return True
        return False


async def batch_edit_schematic_components(
    args: BatchEditInput, ctx: ToolContext
) -> BatchEditOutput:
    def plan(edit: SheetEdit) -> _BatchEdit:
        batch = _BatchEdit(edit, args)
        batch.run()
        return batch

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    batch = result.value
    updated = [
        _updated(args.items[i].new_reference or args.items[i].reference, batch.logs[i])
        for i in sorted(batch.units)
    ]
    return BatchEditOutput(
        **result.fields(),
        updated=updated,
        updated_count=len(updated),
        outcome=Outcome.of(len(args.items), batch.failed()),
    )


def _updated(reference: str, log: _Log) -> Updated:
    names = dict.fromkeys(name for name, action in log.counts if action in ("set", "created"))
    return Updated(
        reference=reference,
        changes=log.changes(),
        fields=[
            FieldCount(
                name=name,
                updated_units=log.counts.get((name, "set"), 0),
                created_units=log.counts.get((name, "created"), 0),
            )
            for name in names
        ],
    )


# One field --------------------------------------------------------------------------------------


class SetPropertyInput(SheetEditInput):
    reference: Reference | None = None
    references: References | None = None
    name: Annotated[str, Field(pattern=r"\S", description="The field, such as MPN.")]
    value: Annotated[str, Field(description="The new text. An empty string clears it.")]
    x: Millimetres | None = None
    y: Millimetres | None = None
    rotation: FieldRotation | None = None
    hide: Annotated[
        bool | None, Field(description="New fields are hidden unless this is false.")
    ] = None
    font_size: FontSize | None = None
    justify: Justify | None = None


class PropertyUnits(Record):
    reference: str
    added_units: int
    updated_units: int


class SetPropertyOutput(SheetOutput):
    name: str
    value: str
    components: list[PropertyUnits]


async def set_schematic_component_property(
    args: SetPropertyInput, ctx: ToolContext
) -> SetPropertyOutput:
    references = one_or_many(args.reference, args.references)
    spot = FieldPlacement(args.x, args.y, args.rotation, args.hide, args.justify, args.font_size)

    def plan(edit: SheetEdit) -> list[PropertyUnits]:
        parts = {r: require_units(edit.root, r) for r in references}
        found: list[PropertyUnits] = []
        for reference, units in parts.items():
            added = updated = 0
            for unit in units:
                if args.name == "Reference":
                    action = "set" if rename(unit, args.value) else None
                else:
                    action = set_field(unit, args.name, args.value, edit.info)
                moved = place_field(unit, args.name, spot, edit.info)
                added += action == "created"
                updated += action == "set" or (moved and action is None)
            found.append(
                PropertyUnits(reference=reference, added_units=added, updated_units=updated)
            )
        if args.name == "Reference":
            check_renamed(edit, {args.value: [u for units in parts.values() for u in units]})
        return found

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return SetPropertyOutput(
        **result.fields(), name=args.name, value=args.value, components=result.value
    )


class RemovePropertyInput(SheetEditInput):
    reference: Reference
    name: Annotated[str, Field(min_length=1, description="The custom field to delete.")]


class RemovePropertyOutput(SheetOutput):
    name: str
    removed_units: int


async def remove_schematic_component_property(
    args: RemovePropertyInput, ctx: ToolContext
) -> RemovePropertyOutput:
    refuse_built_in([args.name], "name")

    def plan(edit: SheetEdit) -> int:
        return sum(remove_field(u, args.name) for u in require_units(edit.root, args.reference))

    result = await edit_schematic(
        ctx, args.schematic, plan, expected_revision=args.expected_revision
    )
    return RemovePropertyOutput(**result.fields(), name=args.name, removed_units=result.value)
