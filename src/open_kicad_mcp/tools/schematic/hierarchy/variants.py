# SPDX-License-Identifier: Apache-2.0
"""Tools for assembly variants, which KiCad 10 introduced (A-SCH-71)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board import variant_list
from open_kicad_mcp.kicad.board.access import open_live_board
from open_kicad_mcp.kicad.board.variant_list import BoardVariant, LiveChange
from open_kicad_mcp.kicad.formats import inspect, inspect_file
from open_kicad_mcp.kicad.json_file import dump_json, parse_json, read_json
from open_kicad_mcp.kicad.schematic import variants
from open_kicad_mcp.kicad.schematic.edit import (
    DesignEdit,
    SheetEdit,
    check_schematic_not_locked,
    edit_design,
    sheet_path,
)
from open_kicad_mcp.kicad.schematic.embedding import find_property
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, walk_hierarchy
from open_kicad_mcp.kicad.schematic.instances import instance_entries
from open_kicad_mcp.kicad.schematic.sheet_boxes import find_box
from open_kicad_mcp.kicad.schematic.sheet_uses import on_disk
from open_kicad_mcp.kicad.schematic.variants import FLAGS, Flag
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.projects import ProjectFiles, resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import after

Project = Annotated[str, Field(description="The .kicad_pro or its directory.")]
VariantName = Annotated[str, Field(description="A variant that the project lists.")]


def _walk(ctx: ToolContext, files: ProjectFiles) -> Hierarchy:
    return walk_hierarchy(
        files.roles["root_schematic"],
        project_file=files.project_file,
        allowed_roots=ctx.settings.allowed_roots,
    )


# list_variants ----------------------------------------------------------------------------------


class ListVariantsInput(ToolInput):
    project: Project
    variant: Annotated[
        str | None, Field(description="Also show every part as this variant has it.")
    ] = None
    references: Annotated[
        list[str] | None, Field(description="Only these parts; needs variant.")
    ] = None


class VariantInfo(Record):
    name: str
    description: str
    extra: dict[str, Any]


class VariantPart(Record):
    reference: str
    sheet_instance_path: str
    sheet_file: str
    unit: int
    value: str
    footprint: str
    fields: dict[str, str]
    dnp: bool
    in_bom: bool
    on_board: bool
    exclude_from_sim: bool
    in_pos_files: bool
    overridden: list[str]


class Fingerprint(Record):
    files: dict[str, str]


class DiagnosticInfo(Record):
    code: str
    message: str
    reference: str | None = None
    sheet_file: str | None = None


class ListVariantsOutput(ToolOutput):
    variants: list[VariantInfo]
    components: list[VariantPart] | None
    fingerprint: Fingerprint
    diagnostics: list[DiagnosticInfo]


async def list_variants(args: ListVariantsInput, ctx: ToolContext) -> ListVariantsOutput:
    if args.references is not None and args.variant is None:
        raise _bad("references only goes with variant.", "missing_variant", "references")
    files = resolve_project(args.project, ctx.settings)
    return await anyio.to_thread.run_sync(_list, args, ctx, files)


def _list(args: ListVariantsInput, ctx: ToolContext, files: ProjectFiles) -> ListVariantsOutput:
    data = read_bytes(files.project_file)
    project = parse_json(data, files.project_file)
    known = variants.registered(project)
    hashes = {str(files.project_file): hashlib.sha256(data).hexdigest()}
    if args.variant is not None:
        variants.find_registered(project, args.variant)
    found: list[variants.Diagnostic] = []
    parts: list[variants.ResolvedPart] | None = None
    try:
        design = _walk(ctx, files)
    except OkmError as exc:
        if args.variant is not None:
            raise
        root = str(files.roles["root_schematic"])
        found.append(variants.Diagnostic("unverified", exc.message, sheet_file=root))
    else:
        found += variants.diagnose(design, {v.name for v in known})
        if args.variant is not None:
            inspect(design.root.document).require("fmt_variants")
            parts, unequal = variants.resolve(design, args.variant)
            found += unequal
        for path, file in design.files.items():
            hashes[str(path)] = hashlib.sha256(file.document.to_bytes()).hexdigest()
    if parts is not None and args.references is not None:
        present = {part.reference for part in parts}
        if missing := [r for r in args.references if r not in present]:
            ctx.warn("references_not_found", f"The design has no {', '.join(missing)}.")
        parts = [part for part in parts if part.reference in args.references]
    return ListVariantsOutput(
        variants=[
            VariantInfo(name=v.name, description=v.description, extra=dict(v.extra)) for v in known
        ],
        components=None if parts is None else [_part(part) for part in parts],
        fingerprint=Fingerprint(files=hashes),
        diagnostics=[
            DiagnosticInfo(
                code=d.code, message=d.message, reference=d.reference, sheet_file=d.sheet_file
            )
            for d in found
        ],
    )


def _part(part: variants.ResolvedPart) -> VariantPart:
    return VariantPart(
        reference=part.reference,
        sheet_instance_path=part.sheet.uuid_path,
        sheet_file=str(part.sheet.path),
        unit=part.unit,
        value=part.value,
        footprint=part.footprint,
        fields=dict(part.fields),
        dnp=part.flags["dnp"],
        in_bom=part.flags["in_bom"],
        on_board=part.flags["on_board"],
        exclude_from_sim=part.flags["exclude_from_sim"],
        in_pos_files=part.flags["in_pos_files"],
        overridden=list(part.overridden),
    )


# create_variant ---------------------------------------------------------------------------------


#: The warning of a variant change made on the board in KiCad only.
LIVE_ONLY_BOARD = "variant_changed_on_board_only"
Target = Annotated[
    Literal["project", "live_board"],
    Field(
        description="'project': the project file, the schematic and a closed board. "
        "'live_board': only the board open in KiCad's PCB editor, through its variant commands."
    ),
]
LiveBoardPath = Annotated[
    str | None,
    Field(description="live_board: the board open in KiCad. Default: the project's board."),
]


def live_board_hint(error: OkmError) -> None:
    """Say how to change the board when KiCad holds the project (no IPC reaches its file)."""
    if error.reason == "file_open_in_kicad":
        error.hint = (
            f"{error.hint or ''} KiCad's editors rewrite the project file when they save, so "
            "the project's variants change only with KiCad closed. To change the variants of "
            'the board open in KiCad now, pass target: "live_board".'
        ).strip()


def validate_live_name(name: str, known: list[BoardVariant], *, field: str) -> None:
    """The project's naming rules, against the board's list; a clash is ``name_in_use``."""
    trial: dict[str, Any] = {
        "schematic": {"variants": [{"name": v.name, "description": v.description} for v in known]}
    }
    try:
        variants.register(trial, name, None)
    except OkmError as exc:
        if exc.kind == ErrorKind.CONFLICT:
            exc.kind, exc.reason = ErrorKind.INVALID_ARGUMENT, "name_in_use"
            exc.message = exc.message.replace("The project", "The board in KiCad")
        exc.fields["field"] = field
        raise


class CreateVariantInput(ToolInput):
    project: Project
    name: str
    description: str | None = None
    expected_revision: Annotated[
        str | None,
        Field(
            description="Refuse if the .kicad_pro (live_board: the board in KiCad) is not at "
            "this revision."
        ),
    ] = None
    target: Target = "project"
    board: LiveBoardPath = None


class NewVariant(Record):
    name: str
    description: str


class CreateVariantOutput(ToolOutput):
    variant: NewVariant
    variant_count: int
    revision: str


async def create_variant(args: CreateVariantInput, ctx: ToolContext) -> CreateVariantOutput:
    if args.target == "live_board":
        return await _create_live(args, ctx)
    files = resolve_project(args.project, ctx.settings)

    def plan(design: DesignEdit) -> None:
        design.anchor = files.directory
        root = files.roles["root_schematic"]
        for path in (root, files.roles["board"]):
            check_schematic_not_locked(path)
        if not root.is_file():
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The project has no schematic {root.name}.",
                what="file",
                name=root.name,
                path=str(root),
            )
        inspect_file(root).require("fmt_variants")
        data = read_bytes(files.project_file)
        revision = file_revision(data)
        if args.expected_revision not in (None, revision):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{files.project_file.name} changed since it was read.",
                reason="revision_mismatch",
                hint="Read the variants again and retry with the current revision.",
                paths=[str(files.project_file)],
                expected_revision=args.expected_revision,
                current_revision=revision,
            )
        project = parse_json(data, files.project_file)
        variants.register(project, args.name, args.description)
        design.file(files.project_file, revision, dump_json(project, like=data))
        board = files.roles["board"]
        if board.is_file():
            # The PCB editor lists the variants of the board's own list, not the project's.
            before = read_bytes(board)
            document = parse(before, path=board)
            if inspect(document).supports("fmt_variants") and variant_list.change_list(
                document.root, "create", args.name, description=args.description
            ):
                design.file(board, file_revision(before), document.to_bytes())

    try:
        await edit_design(ctx, plan)
    except OkmError as exc:
        live_board_hint(exc)
        raise
    data = read_bytes(files.project_file)
    project = parse_json(data, files.project_file)
    saved = variants.find_registered(project, args.name)
    return CreateVariantOutput(
        variant=NewVariant(name=saved.name, description=saved.description),
        variant_count=len(variants.registered(project)),
        revision=file_revision(data),
    )


async def _create_live(args: CreateVariantInput, ctx: ToolContext) -> CreateVariantOutput:
    """Add the variant to the board in KiCad only, with KiCad's AddVariant (10.0.9)."""
    board = args.board
    if board is None:
        board = str(resolve_project(args.project, ctx.settings).roles["board"])
    live = await open_live_board(ctx, board)
    async with variant_list.turn(live):
        known = await variant_list.live_list(live)
        validate_live_name(args.name, known, field="name")
        if args.expected_revision is not None:
            before = await live.snapshot()
            if before.revision != args.expected_revision:
                raise OkmError(
                    ErrorKind.CONFLICT,
                    f"{live.path.name} in KiCad changed since it was read.",
                    reason="revision_mismatch",
                    hint="Read the board again and retry with its current revision.",
                    paths=[str(live.path)],
                    expected_revision=args.expected_revision,
                    current_revision=before.revision,
                )
        change = LiveChange("create", args.name, description=args.description or "")
        known = await variant_list.apply_live(live, change, "create_variant")
        after = await live.snapshot()
    ctx.warn(
        LIVE_ONLY_BOARD,
        "Only the board in KiCad changed: the project file and the schematic did not, and "
        f"{live.path.name} changes on disk when it is saved in KiCad. KiCad's PCB editor has no "
        "undo step for a variant change.",
    )
    saved = variant_list.find(known, args.name)
    assert saved is not None  # apply_live has checked it
    return CreateVariantOutput(
        variant=NewVariant(name=saved.name, description=saved.description),
        variant_count=len(known),
        revision=after.revision,
    )


# get_component_variant and set_component_variant ------------------------------------------------


class ComponentVariantInput(ToolInput):
    project: Project
    schematic: Annotated[str, Field(description="The .kicad_sch that holds the part.")]
    reference: Annotated[str, Field(description="Designator in any use of the sheet.")]
    variant: VariantName


class UnitVariant(Record):
    """Null means that the variant does not change the flag."""

    #: Null for a sheet box.
    unit: int | None
    sheet_instance_path: str
    dnp: bool | None
    in_bom: bool | None
    on_board: bool | None
    exclude_from_sim: bool | None
    in_pos_files: bool | None
    fields: dict[str, str]


class ComponentVariantOutput(ToolOutput):
    reference: str | None
    variant: str
    units: list[UnitVariant]
    revision: str


class _Target:
    """The entries of one part, or of one sheet box, on a sheet of a project."""

    def __init__(
        self,
        ctx: ToolContext,
        files: ProjectFiles,
        path: Path,
        variant: str,
        reference: str | None,
        find: Callable[[Node], list[Node]],
    ) -> None:
        self.variant, self.reference, self._find = variant, reference, find
        self.what = reference or "the sheet box"
        variants.find_registered(read_json(files.project_file), variant)
        self.design = _walk(ctx, files)
        if path not in self.design.files:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The project {files.name} does not use {path.name}.",
                what="sheet",
                name=path.name,
                path=str(path),
            )
        inspect(self.design.files[path].document).require("fmt_variants")
        self._uses = [use.uuid_path for use in self.design.uses(path)]

    def entries(self, sheet: Node) -> list[tuple[Node, str, Node]]:
        """Item, use and entry, for every use of the sheet where the part has the reference."""
        found = [
            (item, path, entry)
            for item in self._find(sheet)
            for path, entry in instance_entries(item, self.design.project_name)
            if path in self._uses and self.reference in (None, entry.value_of("reference"))
        ]
        if not found:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"This sheet has no instance data of {self.what} in the project.",
                what="component" if self.reference else "sheet",
                name=self.what,
            )
        places = [(_unit(item), path) for item, path, _ in found]
        if twice := next((p for p in places if places.count(p) > 1), None):
            raise OkmError(
                ErrorKind.AMBIGUOUS_TARGET,
                f"Unit {twice[0]} of {self.what} is there twice in {twice[1]}.",
                target=self.what,
                candidates=[i.value_of("uuid") for i, p, _ in found if (_unit(i), p) == twice],
            )
        return found

    def units(self, sheet: Node) -> list[UnitVariant]:
        found: list[UnitVariant] = []
        for item, path, entry in self.entries(sheet):
            change = variants.overrides(entry, self.variant)
            found.append(
                UnitVariant(
                    unit=_unit(item),
                    sheet_instance_path=_use_path(item, path),
                    dnp=change.flags.get("dnp"),
                    in_bom=change.flags.get("in_bom"),
                    on_board=change.flags.get("on_board"),
                    exclude_from_sim=change.flags.get("exclude_from_sim"),
                    in_pos_files=change.flags.get("in_pos_files"),
                    fields=dict(change.fields),
                )
            )
        return sorted(found, key=lambda u: (u.unit or 0, u.sheet_instance_path))


def _unit(item: Node) -> int | None:
    if item.head != "symbol":
        return None
    unit = item.value_of("unit") or "1"
    return int(unit) if unit.isdecimal() else 1


def _use_path(item: Node, path: str) -> str:
    """A box is named by its own path, while its entry has that of the sheet around it."""
    return f"{path}/{item.value_of('uuid')}" if item.head == "sheet" else path


def _symbols(sheet: Node) -> list[Node]:
    return list(sheet.find_all("symbol"))


async def get_component_variant(
    args: ComponentVariantInput, ctx: ToolContext
) -> ComponentVariantOutput:
    files = resolve_project(args.project, ctx.settings)
    path = on_disk(sheet_path(ctx, args.schematic, project=args.project))

    def read() -> ComponentVariantOutput:
        target = _Target(ctx, files, path, args.variant, args.reference, _symbols)
        sheet = target.design.files[path]
        return ComponentVariantOutput(
            reference=args.reference,
            variant=args.variant,
            units=target.units(sheet.root),
            revision=sheet.revision,
        )

    return await anyio.to_thread.run_sync(read)


Inherit = Field(description="null removes the override.")


class SetVariantInput(ToolInput):
    project: Project
    schematic: Annotated[str, Field(description="The .kicad_sch that holds the part or box.")]
    reference: Annotated[
        str | None, Field(description="Designator of the part, in any use of the sheet.")
    ] = None
    sheet_name: Annotated[str | None, Field(description="Sheet box to set instead of a part.")] = (
        None
    )
    sheet_uuid: Annotated[str | None, Field(description="UUID of that box, instead.")] = None
    variant: VariantName
    sheet_instance_path: Annotated[
        str | None, Field(description="Change only this use of the sheet; all uses if omitted.")
    ] = None
    dnp: bool | None = None
    in_bom: Annotated[bool | None, Inherit] = None
    on_board: Annotated[bool | None, Inherit] = None
    exclude_from_sim: Annotated[bool | None, Inherit] = None
    in_pos_files: Annotated[bool | None, Inherit] = None
    fields: Annotated[
        dict[str, str | None] | None,
        Field(description="Existing fields to change; null goes back to the base value."),
    ] = None
    reset: Annotated[bool, Field(description="Remove all that the variant changes here.")] = False
    expected_revision: Annotated[
        str | None, Field(description="Refuse if the schematic is not at this revision.")
    ] = None


class SetVariantOutput(ComponentVariantOutput):
    #: Name of the sheet box, when one was set.
    sheet: str | None
    changed: bool


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _bad(message: str, reason: str, field: str | None = None) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason)


def _wanted_flags(args: SetVariantInput) -> dict[Flag, bool | None]:
    given: dict[Flag, bool | None] = {
        flag: getattr(args, flag) for flag in FLAGS if flag in args.model_fields_set
    }
    if "dnp" in given and given["dnp"] is None:
        raise _bad("dnp is true or false.", "null_not_allowed", "dnp")
    changes = bool(given or args.fields)
    if args.reset and changes:
        raise _bad("reset cannot go with other changes.", "reset_combined", "reset")
    if not args.reset and not changes:
        raise _bad("Give at least one change.", "nothing_to_change")
    return given


def _check_fields(fields: Mapping[str, str | None]) -> None:
    for name, text in fields.items():
        if name == "Reference":
            raise _bad("A variant cannot change the Reference.", "reference_not_allowed", "fields")
        if text is not None and _CONTROL.search(text):
            raise _bad(f"The new text of {name} has control characters.", "bad_text", "fields")


async def set_component_variant(args: SetVariantInput, ctx: ToolContext) -> SetVariantOutput:
    of_sheet = args.sheet_name is not None or args.sheet_uuid is not None
    if of_sheet == (args.reference is not None):
        raise _bad("Give reference, or else sheet_name or sheet_uuid.", "one_target", "reference")
    flags, fields = _wanted_flags(args), args.fields or {}
    _check_fields(fields)
    if of_sheet and fields:
        raise _bad("A variant cannot change the fields of a sheet.", "fields_of_sheet", "fields")
    if of_sheet and "in_pos_files" in flags:
        raise _bad("A sheet has no in_pos_files flag.", "flag_of_sheet", "in_pos_files")
    files = resolve_project(args.project, ctx.settings)
    path = on_disk(sheet_path(ctx, args.schematic, project=args.project))

    def box(sheet: Node) -> list[Node]:
        return [find_box(sheet, args.sheet_name, args.sheet_uuid).node]

    def plan(design: DesignEdit) -> tuple[SheetEdit, _Target]:
        find = box if of_sheet else _symbols
        target = _Target(ctx, files, path, args.variant, args.reference, find)
        sheet = design.sheet(path, args.expected_revision, project=files.project_file)
        only = args.sheet_instance_path
        chosen = [
            (item, entry)
            for item, at, entry in target.entries(sheet.root)
            if only in (None, _use_path(item, at))
        ]
        if not chosen:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"{target.what} has no instance {only}.",
                what="sheet_instance",
                name=only,
            )
        for item, entry in chosen:
            for name in fields:
                if find_property(item, name) is None:
                    raise OkmError(
                        ErrorKind.NOT_FOUND,
                        f"{target.what} has no field {name}.",
                        what="field",
                        name=name,
                    )
            variants.set_overrides(
                item, entry, args.variant, flags=flags, fields=fields, reset=args.reset
            )
        if of_sheet and flags.get("on_board") is not None:
            ctx.warn(
                "sheet_on_board_ignored",
                "KiCad 10.0.6 ignores on_board in a sheet's variant data, and drops it when it "
                "saves the file. Set it on the parts instead.",
            )
        return sheet, target

    result = await edit_design(ctx, plan)
    sheet, target = result.value
    saved = after(result, sheet)
    name = find_box(saved.root, args.sheet_name, args.sheet_uuid).name if of_sheet else None
    return SetVariantOutput(
        reference=args.reference,
        sheet=name,
        variant=args.variant,
        units=target.units(saved.root),
        revision=saved.revision,
        changed=bool(result.changed),
    )
