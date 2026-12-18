# SPDX-License-Identifier: Apache-2.0
"""Changing what a footprint says: fields, attributes, overrides, variants and groups."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, Facts, facts_of, is_back, item_id
from open_kicad_mcp.kicad.board.footprint_model import (
    VARIANT_FLAGS,
    reference_of,
    user_text_nodes,
)
from open_kicad_mcp.kicad.board.groups import group_by_member, new_group
from open_kicad_mcp.kicad.board.items import differences
from open_kicad_mcp.kicad.board.outline import EDGE
from open_kicad_mcp.kicad.board.placing import new_reference
from open_kicad_mcp.kicad.board.schemas import (
    BoardEditInput,
    BoardEditOutput,
    Millimetres,
    PositiveMm,
    xy,
)
from open_kicad_mcp.kicad.libraries import natural_key
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .footprint_common import (
    Changes,
    Degrees,
    Name,
    Reference,
    Uuid,
    bad,
    edit_footprints,
    pick,
    pick_all,
    pick_some,
)

_BUILT_IN = ("Reference", "Value")
_PERMANENT = ("Datasheet", "Description")


# edit_footprint ---------------------------------------------------------------------------------


class EditFootprintInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    new_reference: Annotated[Name | None, Field(description="Must be free on the board.")] = None
    value: str | None = None
    fields: Annotated[
        dict[str, str | None] | None,
        Field(description="Field name to new text. null removes the field."),
    ] = None
    locked: bool | None = None


class EditFootprintOutput(BoardEditOutput):
    reference: str
    uuid: str
    value: str
    footprint: str
    fields: dict[str, str]
    locked: bool
    changed_fields: list[str]


def _new_field(footprint: Facts, text: str) -> Facts:
    back = is_back(footprint["layer"])
    return {
        "value": text,
        "visible": False,
        "position": footprint["position"],
        "rotation": 0.0,
        "layer": "B.Fab" if back else "F.Fab",
        "size": 1.0,
        "thickness": 0.15,
        "mirrored": back,
        "justify": ["center", "center"],
    }


def _check_fields(fields: dict[str, str | None]) -> None:
    for name, text in fields.items():
        if name.lower() in ("reference", "value", "footprint") or not name.strip():
            raise bad("fields", "reserved_field", f"The field {name!r} cannot be set here.")
        if text is None and name in _PERMANENT:
            message = f"KiCad always has the field {name}. Set it to an empty text instead."
            raise bad("fields", "permanent_field", message)


async def edit_footprint(args: EditFootprintInput, ctx: ToolContext) -> EditFootprintOutput:
    if all(v is None for v in (args.new_reference, args.value, args.locked)) and not args.fields:
        raise bad("value", "no_value", "Give at least one thing to change.")
    _check_fields(args.fields or {})

    def plan(changes: Changes) -> tuple[Node, Facts]:
        node = pick(changes.board, args.reference, args.uuid)
        before = facts_of(node)
        fields: dict[str, Facts | None] = {}
        if args.new_reference not in (None, reference_of(node)):
            new_reference(changes.board, args.new_reference, "")
        texts = {
            name: text
            for name, text in (("Reference", args.new_reference), ("Value", args.value))
            if text is not None
        }
        for name, text in {**texts, **(args.fields or {})}.items():
            old = before["fields"].get(name) or _new_field(before, "")
            fields[name] = None if text is None else {**old, "value": text}
        wanted: Facts = {"fields": fields}
        if args.locked is not None:
            wanted["locked"] = args.locked
        changes.update(node, wanted)
        return node, before

    result = await edit_footprints(ctx, args, plan, "edit_footprint")
    node, before = result.value
    node = result.item(node)
    facts = facts_of(node)
    texts, old = _texts(facts), _texts(before)
    if kept := [n for n, text in (args.fields or {}).items() if text is None and n in texts]:
        raise OkmError(
            ErrorKind.READBACK_MISMATCH,
            f"KiCad kept the field {', '.join(kept)}. Use Undo in KiCad if needed.",
            operation="edit_footprint",
            details=kept,
        )
    changed = [n for n in dict.fromkeys([*texts, *old]) if texts.get(n) != old.get(n)]
    if facts["locked"] != before["locked"]:
        changed.append("locked")
    if "Reference" in changed and facts["symbol_link"][0]:
        ctx.warn(
            "reference_differs_from_schematic",
            f"The schematic still calls this part {old['Reference']}. Change it there too, or "
            "the next update of the board from the schematic may rename it back.",
        )
    return EditFootprintOutput(
        reference=texts.get("Reference", ""),
        uuid=item_id(node) or "",
        value=texts.get("Value", ""),
        footprint=facts["footprint"],
        fields={name: text for name, text in texts.items() if name not in _BUILT_IN},
        locked=facts["locked"],
        changed_fields=changed,
        **result.fields(),
    )


def _texts(facts: Facts) -> dict[str, str]:
    return {name: field["value"] for name, field in facts["fields"].items()}


# set_footprint_attributes -----------------------------------------------------------------------


class Overrides(ToolInput):
    """Design rules of the footprint. null goes back to the board's rules."""

    clearance: Annotated[Millimetres | None, Field(ge=0)] = None
    solder_mask_margin: Millimetres | None = None
    paste_margin: Millimetres | None = None
    paste_ratio: Annotated[float | None, Field(ge=-1, le=1, allow_inf_nan=False)] = None
    zone_connection: Literal["inherit", "solid", "thermal", "none"] | None = None
    thermal_gap: PositiveMm | None = None
    thermal_spoke_width: PositiveMm | None = None


class SetFootprintAttributesInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    references: Annotated[list[str] | None, Field(min_length=1)] = None
    mounting_type: Literal["smd", "through_hole", "unspecified"] | None = None
    exclude_from_pos_files: bool | None = None
    exclude_from_bom: bool | None = None
    board_only: Annotated[bool | None, Field(description="Not in the schematic.")] = None
    dnp: Annotated[bool | None, Field(description="Do not populate.")] = None
    allow_missing_courtyard: bool | None = None
    overrides: Overrides | None = None
    variant: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Set dnp, exclude_from_bom and exclude_from_pos_files for this design "
            "variant only. KiCad 10 boards that are closed in KiCad.",
        ),
    ] = None
    jumper_pad_groups: Annotated[
        list[Annotated[list[str], Field(min_length=2)]] | None,
        Field(description="Pads joined inside the part. KiCad 10."),
    ] = None
    duplicate_pad_numbers_are_jumpers: Annotated[bool | None, Field(description="KiCad 10.")] = None


class OverrideValues(Record):
    clearance: float | None
    solder_mask_margin: float | None
    paste_margin: float | None
    paste_ratio: float | None
    zone_connection: str


class VariantState(Record):
    variant: str
    dnp: bool
    exclude_from_bom: bool
    exclude_from_pos_files: bool


class AttributesItem(Record):
    reference: str
    uuid: str
    mounting_type: str
    exclude_from_pos_files: bool
    exclude_from_bom: bool
    board_only: bool
    dnp: bool
    allow_missing_courtyard: bool
    overrides: OverrideValues
    variant_state: VariantState | None
    jumper_pad_groups: list[list[str]]
    duplicate_pad_numbers_are_jumpers: bool
    changed: bool


class SetFootprintAttributesOutput(BoardEditOutput):
    items: list[AttributesItem]


_ATTRIBUTES = (
    "mounting_type",
    "exclude_from_pos_files",
    "exclude_from_bom",
    "board_only",
    "dnp",
    "allow_missing_courtyard",
)


def _wanted_overrides(overrides: Overrides | None) -> Facts:
    if overrides is None:
        return {}
    given = {name: getattr(overrides, name) for name in overrides.model_fields_set}
    if not given:
        raise bad("overrides", "no_value", "overrides is empty.")
    if thermal := sorted(given.keys() & {"thermal_gap", "thermal_spoke_width"}):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            f"KiCad 9 and 10 do not keep {' or '.join(thermal)} on a whole footprint.",
            capability="fmt_footprint_thermal_overrides",
            hint="Set it on the pads or on the zone instead.",
        )
    if given.get("zone_connection", "inherit") is None:
        given["zone_connection"] = "inherit"
    return given


def _require_variant(board: BoardDoc, name: str) -> None:
    rows = board.root.find("variants")
    names = [v.value_of("name") for v in rows.find_all("variant")] if rows is not None else []
    if name not in names:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"The board has no design variant called {name}.",
            what="variant",
            name=name,
            available=names,
            hint="Make the variant in the project and update the board from the schematic.",
        )


def _check_jumpers(node: Node, groups: list[list[str]]) -> None:
    numbers = {pad.get(0) for pad in node.find_all("pad")}
    flat = [number for group in groups for number in group]
    if unknown := sorted(set(flat) - numbers):  # type: ignore[arg-type]
        message = f"{reference_of(node)} has no pad {', '.join(unknown)}."
        raise bad("jumper_pad_groups", "unknown_pad", message)
    if len(set(flat)) != len(flat):
        raise bad("jumper_pad_groups", "duplicate", "A pad can be in one jumper group only.")


async def set_footprint_attributes(
    args: SetFootprintAttributesInput, ctx: ToolContext
) -> SetFootprintAttributesOutput:
    flags = {name: v for name in _ATTRIBUTES if (v := getattr(args, name)) is not None}
    overrides = _wanted_overrides(args.overrides)
    jumpers = {
        name: value
        for name, value in (
            ("groups", args.jumper_pad_groups),
            ("duplicate_pad_numbers", args.duplicate_pad_numbers_are_jumpers),
        )
        if value is not None
    }
    if not (flags or overrides or jumpers):
        raise bad("dnp", "no_value", "Give at least one attribute to change.")
    per_variant: dict[str, Any] = {}
    if args.variant is not None:
        per_variant = {name: flags.pop(name) for name in VARIANT_FLAGS if name in flags}
        if not per_variant:
            message = f"A variant needs one of {', '.join(VARIANT_FLAGS)}."
            raise bad("variant", "no_value", message)

    def plan(changes: Changes) -> list[tuple[Node, Facts]]:
        board = changes.board
        nodes = pick_some(board, args.reference, args.uuid, args.references, optional=False)
        if jumpers:
            board.info.require("fmt_jumper_pins")
        if args.variant is not None:
            if not board.info.supports("nets_by_name"):  # the KiCad 10 format
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    "A KiCad 9 board cannot hold design variants.",
                    capability="fmt_variants",
                    required_version="10.0",
                )
            if changes.edit.live:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    "Variants of a footprint cannot be changed through KiCad's API here.",
                    capability="ipc_footprint_variant",
                    hint="Close the board in KiCad and retry.",
                )
            _require_variant(board, args.variant)
        before = [(node, facts_of(node)) for node in nodes]
        for node, facts in before:
            _check_jumpers(node, args.jumper_pad_groups or [])
            wanted: Facts = {
                "attributes": {**facts["attributes"], **flags},
                "overrides": {**facts["overrides"], **overrides},
                "jumpers": {**facts["jumpers"], **jumpers},
            }
            if args.variant is not None:
                base = {name: facts["attributes"][name] for name in VARIANT_FLAGS}
                state = {**facts["variants"].get(args.variant, base), **per_variant}
                wanted["variants"] = {**facts["variants"], args.variant: state}
            changes.update(node, wanted)
        return before

    result = await edit_footprints(ctx, args, plan, "set_footprint_attributes")
    return SetFootprintAttributesOutput(
        items=[
            _attributes_item(result.item(node), before, args.variant)
            for node, before in result.value
        ],
        **result.fields(),
    )


def _attributes_item(node: Node, before: Facts, variant: str | None) -> AttributesItem:
    facts = facts_of(node)
    state = facts["variants"].get(variant)
    compared = {n: facts[n] for n in ("attributes", "overrides", "jumpers", "variants")}
    return AttributesItem(
        reference=reference_of(node),
        uuid=item_id(node) or "",
        **facts["attributes"],
        overrides=OverrideValues(**facts["overrides"]),
        variant_state=VariantState(variant=variant, **state) if variant and state else None,
        jumper_pad_groups=facts["jumpers"]["groups"],
        duplicate_pad_numbers_are_jumpers=facts["jumpers"]["duplicate_pad_numbers"],
        changed=bool(differences(compared, before)),
    )


# group_footprints -------------------------------------------------------------------------------


class GroupFootprintsInput(BoardEditInput):
    references: Annotated[list[str], Field(min_length=1)]
    name: Name


class GroupInfo(Record):
    uuid: str
    name: str


class GroupFootprintsOutput(BoardEditOutput):
    group: GroupInfo
    references: list[str]


async def group_footprints(args: GroupFootprintsInput, ctx: ToolContext) -> GroupFootprintsOutput:
    references = list(dict.fromkeys(args.references))
    if not args.name.strip():
        raise bad("name", "empty", "The group needs a name.")

    def plan(changes: Changes) -> Node:
        nodes = pick_all(changes.board, references)
        grouped = group_by_member(changes.board)
        taken = {reference_of(n): g for n in nodes if (g := grouped.get(item_id(n) or ""))}
        if taken:
            names = {r: g.get(0) or item_id(g) or "" for r, g in taken.items()}
            listed = ", ".join(f"{r} (in {group})" for r, group in names.items())
            raise OkmError(
                ErrorKind.CONFLICT,
                f"Already in a group: {listed}. Nothing was changed.",
                reason="already_grouped",
                groups=names,
            )
        version = changes.edit.version
        if changes.edit.live and (version is None or version[0] < 10):
            raise OkmError(
                ErrorKind.UNSUPPORTED_CAPABILITY,
                "The running KiCad's API cannot make groups.",
                capability="ipc_groups",
                required_version="10.0",
                hint="Make the group in KiCad, or close the board there and retry.",
            )
        return changes.edit.add(new_group(args.name, [item_id(n) or "" for n in nodes]))

    result = await edit_footprints(ctx, args, plan, "group_footprints")
    group = result.item(result.value)
    return GroupFootprintsOutput(
        group=GroupInfo(uuid=item_id(group) or "", name=group.get(0) or ""),
        references=references,
        **result.fields(),
    )


# Field text -------------------------------------------------------------------------------------

_SHORT = {"reference": "Reference", "ref": "Reference", "value": "Value", "val": "Value"}


def _field_name(raw: str) -> str:
    return _SHORT.get(raw.lower(), raw)


class SetFootprintFieldVisibilityInput(BoardEditInput):
    field: Annotated[Name, Field(description="Reference, Value or another field.")] = "Reference"
    visible: bool = True
    references: Annotated[
        list[str] | None, Field(min_length=1, description="Default: every footprint.")
    ] = None


class SetFootprintFieldVisibilityOutput(BoardEditOutput):
    field: str
    visible: bool
    scope: Literal["all"] | list[str]
    changed_footprints: list[str]
    changed_count: int
    already: list[str]
    already_count: int
    missing_field: list[str]
    verified: bool


async def set_footprint_field_visibility(
    args: SetFootprintFieldVisibilityInput, ctx: ToolContext
) -> SetFootprintFieldVisibilityOutput:
    name = _field_name(args.field)

    def plan(changes: Changes) -> tuple[list[str], list[str], list[str]]:
        board = changes.board
        nodes = board.footprints()
        if args.references is not None:
            nodes = pick_all(board, args.references)
        changed, already, missing = list[str](), list[str](), list[str]()
        for node in nodes:
            fields = facts_of(node)["fields"]
            reference = reference_of(node)
            if name not in fields:
                missing.append(reference)
            elif fields[name]["visible"] == args.visible:
                already.append(reference)
            else:
                shown = {name: {**fields[name], "visible": args.visible}}
                changes.update(node, {"fields": shown})
                changed.append(reference)
        for found in (changed, already, missing):  # KiCad lists footprints in another order
            found.sort(key=natural_key)
        return changed, already, missing

    result = await edit_footprints(ctx, args, plan, "set_footprint_field_visibility")
    changed, already, missing = result.value
    return SetFootprintFieldVisibilityOutput(
        field=name,
        visible=args.visible,
        scope="all" if args.references is None else args.references,
        changed_footprints=changed,
        changed_count=len(changed),
        already=already,
        already_count=len(already),
        missing_field=missing,
        verified=True,  # edit_board compares every change with what it reads back
        **result.fields(),
    )


class SetFootprintFieldPositionInput(BoardEditInput):
    reference: Reference = None
    uuid: Uuid = None
    field: Annotated[
        Name | None,
        Field(
            description="Reference, Value or another field. Or give user_text or user_text_uuid."
        ),
    ] = None
    user_text: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Instead of field: the footprint's own text item (fp_text user) with "
            "this text, on this footprint only. It must be the only one with that text.",
        ),
    ] = None
    user_text_uuid: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Instead of field: the footprint's own text item with this UUID, as "
            "list_placed_footprint_graphics gives it.",
        ),
    ] = None
    x: Annotated[Millimetres | None, Field(description="Board position.")] = None
    y: Millimetres | None = None
    rotation: Annotated[Degrees | None, Field(description="Absolute.")] = None
    layer: str | None = None
    visible: bool | None = None
    size: Annotated[PositiveMm | None, Field(description="Text height and width.")] = None
    mirror: Annotated[
        bool | None,
        Field(
            description="Mirror the text. KiCad mirrors text on back layers when it flips a "
            "footprint; false leaves one there unmirrored."
        ),
    ] = None


class SetFootprintFieldPositionOutput(BoardEditOutput):
    reference: str
    field: str = Field(description="The field's name, or a user text's own text.")
    user_text_uuid: str | None = Field(description="Null for a field.")
    x: float
    y: float
    rotation: float
    layer: str
    visible: bool
    size: float
    mirrored: bool


def _user_text_key(node: Node, text: str | None, uuid: str | None) -> str:
    """The key of the footprint's own text that the caller named."""
    nodes = user_text_nodes(node)
    if uuid is not None:
        keys = [uuid] if uuid in nodes else []
    else:
        keys = [key for key, found in nodes.items() if found.get(1) == text]
    listed = [{"uuid": key, "text": found.get(1) or ""} for key, found in nodes.items()]
    if not keys:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{reference_of(node)} has no user text {uuid or repr(text)}.",
            what="user_text",
            name=uuid or text,
            available=listed,
        )
    if len(keys) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{reference_of(node)} has {len(keys)} user texts {text!r}. Give user_text_uuid.",
            candidates=[item for item in listed if item["uuid"] in keys],
        )
    return keys[0]


async def set_footprint_field_position(
    args: SetFootprintFieldPositionInput, ctx: ToolContext
) -> SetFootprintFieldPositionOutput:
    if (args.x is None) != (args.y is None):
        raise bad("x" if args.x is None else "y", "missing", "Give both x and y, or neither.")
    targets = [n for n in ("field", "user_text", "user_text_uuid") if getattr(args, n) is not None]
    if len(targets) != 1:
        raise bad(
            "field",
            "missing" if not targets else "conflicting_arguments",
            "Give one of field, user_text or user_text_uuid.",
        )
    wanted: Facts = {
        name: value
        for name, value in (
            ("position", None if args.x is None else (args.x, args.y)),
            ("rotation", None if args.rotation is None else args.rotation % 360),
            ("visible", args.visible),
            ("size", args.size),
            ("layer", args.layer),
            ("mirrored", args.mirror),
        )
        if value is not None
    }
    if not wanted:
        raise bad("x", "no_value", "Give at least one thing to change.")
    name = None if args.field is None else _field_name(args.field)

    def plan(changes: Changes) -> tuple[Node, str]:
        board = changes.board
        node = pick(board, args.reference, args.uuid)
        if args.layer is not None:
            wanted["layer"] = board.layers.resolve(args.layer, allowed=lambda n: n != EDGE)
        if name is None:
            key = _user_text_key(node, args.user_text, args.user_text_uuid)
            texts = facts_of(node)["texts"]
            if changes.edit.live and args.visible is False and texts[key]["visible"]:
                raise OkmError(
                    ErrorKind.UNSUPPORTED_CAPABILITY,
                    "KiCad's API cannot hide a footprint's own text; KiCad keeps it shown.",
                    capability="ipc_footprint_text_visibility",
                    hint="Close the board in KiCad and retry, or hide the text in KiCad.",
                )
            changes.update(node, {"texts": {key: {**texts[key], **wanted}}})
            return node, key
        fields = facts_of(node)["fields"]
        if name not in fields:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{reference_of(node)} has no field {name}.",
                what="field",
                name=name,
                available=list(fields),
            )
        changes.update(node, {"fields": {name: {**fields[name], **wanted}}})
        return node, name

    result = await edit_footprints(ctx, args, plan, "set_footprint_field_position")
    node, key = result.value
    node = result.item(node)
    facts = facts_of(node)
    text = facts["fields"][key] if name is not None else facts["texts"][key]
    return SetFootprintFieldPositionOutput(
        reference=reference_of(node),
        field=key if name is not None else text["value"],
        user_text_uuid=None if name is not None else key,
        **xy(text["position"]),
        rotation=text["rotation"],
        layer=text["layer"],
        visible=text["visible"],
        size=text["size"],
        mirrored=text["mirrored"],
        **result.fields(),
    )
