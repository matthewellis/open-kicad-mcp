# SPDX-License-Identifier: Apache-2.0
"""Edits inside a symbol, in a library or embedded in a schematic, and derived symbols."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Generic, Literal, TypeVar

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.formats import FormatInfo, inspect
from open_kicad_mcp.kicad.libraries import Libraries, nearest
from open_kicad_mcp.kicad.library_edit import (
    SymbolLibraryEdit,
    adopt,
    check_name,
    check_revision,
    find_property,
    flatten,
    library_revision,
    rename_symbol_node,
    set_property_value,
    symbol_name,
)
from open_kicad_mcp.kicad.safety import write_document
from open_kicad_mcp.kicad.schematic.edit import edit_schematic
from open_kicad_mcp.kicad.schematic.embedding import cache, embedded
from open_kicad_mcp.kicad.sexpr import Node, build, read_bytes
from open_kicad_mcp.kicad.symbol_edit import (
    OWN_WHEN_DERIVED,
    SymbolBody,
    invalid,
    read_settings,
    set_text_property,
    write_settings,
)
from open_kicad_mcp.kicad.symbol_graphics import Shape, add_shapes, remove_shapes, shape_ids
from open_kicad_mcp.kicad.symbol_graphics import shape_node as new_shape
from open_kicad_mcp.kicad.symbol_pins import (
    PinEditor,
    PinMatch,
    PinRow,
    PinSpec,
    PushSpec,
    RenumberSpec,
    is_pin_table,
    numbers_of,
    read_csv,
    read_pins,
    table,
    to_csv,
    values_of,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring import ExpectedRevision, already_there, commit, open_library, target_library
from .authoring_symbols import LibraryEditOutput, NewName
from .common import ProjectPath, SymbolLibraryArg, library_tool
from .symbols import Alternate

T = TypeVar("T")
MAX_PINS = 500
DryRun = Annotated[bool, Field(description="Report the result without writing.")]


# One symbol, in a library or embedded in a schematic


class SymbolTarget(ToolInput):
    library: Annotated[
        str | None,
        Field(
            description="Library nickname, .kicad_sym file or .kicad_symdir directory. "
            "Give this or `schematic`."
        ),
    ] = None
    schematic: Annotated[
        str | None,
        Field(description="A .kicad_sch, to edit only the copy of the symbol embedded in it."),
    ] = None
    symbol: Annotated[
        str, Field(description="Symbol name in the library, or Library:Name in the schematic.")
    ]
    project: ProjectPath = None
    expected_revision: ExpectedRevision = None


class SymbolEditOutput(ToolOutput):
    library: str | None = None
    schematic: str | None = None
    symbol: str
    action: str
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"
    revision: str
    changed: bool


@dataclass(frozen=True)
class Edited(Generic[T]):
    value: T
    fields: dict[str, Any]


def _check_revision(edit: SymbolLibraryEdit, symbol: str, expected: str | None) -> None:
    """Accept the revision of the library, or that of the symbol's own file in a folder."""
    if symbol in edit and expected == edit.file_of(symbol).revision:
        return
    check_revision(edit.path, edit.revision, expected)


async def edit_symbol(
    args: SymbolTarget,
    ctx: ToolContext,
    label: str,
    plan: Callable[[Node, FormatInfo, Node | None], T],
    *,
    write: bool = True,
) -> Edited[T]:
    """Run ``plan(symbol, info, sheet)`` and save. ``sheet`` is None for a library."""
    if (args.library is None) == (args.schematic is None):
        raise invalid("Give either `library` or `schematic`.", "library", "exactly_one_of")
    common = {"symbol": args.symbol}
    if args.schematic is not None:
        result = await edit_schematic(
            ctx,
            args.schematic,
            lambda edit: plan(_embedded(edit.root, args.symbol), edit.info, edit.root),
            expected_revision=args.expected_revision,
            project=args.project,
            dry_run=not write,
        )
        changed = result.changed and write
        return Edited(result.value, {**common, **result.fields(), "changed": changed})
    raw = args.library

    @library_tool
    def run(args: SymbolTarget, ctx: ToolContext, libs: Libraries) -> Edited[T]:
        edit = open_library(raw or "", ctx, libs, None)
        _check_revision(edit, args.symbol, args.expected_revision)
        node = edit.symbol(args.symbol)
        value = plan(node, edit.file_of(args.symbol).info, None)
        changes = edit.changes()
        changed = write and commit(ctx, edit.path, changes, label)
        revision = library_revision(edit.path) if changed else edit.revision
        return Edited(
            value, {**common, "library": str(edit.path), "revision": revision, "changed": changed}
        )

    return await run(args, ctx)


def _embedded(sheet: Node, name: str) -> Node:
    if (found := embedded(sheet, name)) is not None:
        return found
    names = [symbol_name(node) for node in cache(sheet).find_all("symbol")]
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"The schematic has no embedded copy of {name}.",
        what="symbol",
        name=name,
        suggestions=nearest(name, names),
        hint="Name it as the schematic does, as Library:Name.",
    )


# edit_library_symbol_pins


class EditSymbolPinsInput(SymbolTarget):
    action: Annotated[
        Literal[
            "add",
            "update",
            "delete",
            "move",
            "renumber",
            "push_properties",
            "import_csv",
            "export_csv",
        ],
        Field(description="push_properties copies values of one pin to others."),
    ]
    pins: Annotated[
        list[PinSpec] | None,
        Field(
            min_length=1,
            max_length=2000,
            description="For add, update, delete and move. update: the number and the new values.",
        ),
    ] = None
    match: Annotated[
        PinMatch | None,
        Field(description="Selects pins instead of pins[].number; give the values in one pin."),
    ] = None
    renumber: RenumberSpec | None = None
    push: PushSpec | None = None
    sync_units: Annotated[
        bool,
        Field(
            description="Also edit the pins with the same number in other units and body styles."
        ),
    ] = False
    stacked: Annotated[
        Literal["collapse", "explode"] | None,
        Field(
            description="collapse: merge pins at the same place into one like [1-3] (KiCad 10). "
            "explode: the reverse. Applies to the pins of the action."
        ),
    ] = None
    allow_duplicate_number: bool = False
    csv: Annotated[
        str | None, Field(description="The .csv or .tsv file to read or write, for the CSV actions")
    ] = None
    csv_mode: Annotated[
        Literal["merge", "replace"],
        Field(description="replace also deletes the pins that are not in the file."),
    ] = "merge"
    delimiter: Annotated[
        Literal["comma", "tab"] | None, Field(description="Default: tab for .tsv, else comma.")
    ] = None
    grid: Annotated[
        float, Field(gt=0, le=100, description="Warn about pins that are not on this grid, in mm.")
    ] = 1.27
    dry_run: DryRun = False


class PinRecord(Record):
    number: str
    numbers: Annotated[list[str], Field(description="The pads that the pin stands for.")]
    name: str
    type: str
    style: str
    length: float
    angle: float
    x: float
    y: float
    unit: int
    body_style: int
    hidden: bool
    name_size: float
    number_size: float
    alternates: list[Alternate]


class EditSymbolPinsOutput(SymbolEditOutput):
    pin_count: int
    pins: Annotated[
        list[PinRecord], Field(description="The pin table, or only the edited pins when it is big.")
    ]
    pins_truncated: bool
    added: int
    updated: int
    deleted: int
    csv: str | None = None
    dry_run: bool


def _pin_record(row: PinRow) -> PinRecord:
    pin = row.pin
    return PinRecord(
        number=pin.number,
        numbers=numbers_of(pin.number),
        name=pin.name,
        type=pin.type,
        style=pin.style,
        length=pin.length,
        angle=pin.angle,
        x=pin.x,
        y=pin.y,
        unit=pin.unit,
        body_style=pin.body_style,
        hidden=pin.hidden,
        name_size=row.name_size,
        number_size=row.number_size,
        alternates=[Alternate(name=n, type=t, style=s) for n, t, s in pin.alternates],
    )


_NEEDS = {
    **dict.fromkeys(("add", "update", "move"), "pins"),
    "renumber": "renumber",
    "push_properties": "push",
    "import_csv": "csv",
    "export_csv": "csv",
}


def _check_pins_input(args: EditSymbolPinsInput) -> None:
    need = _NEEDS.get(args.action)
    if need and getattr(args, need) is None:
        raise invalid(f"The action {args.action} needs {need}.", need, "missing")
    if args.action == "delete" and args.pins is None and args.match is None:
        raise invalid("Say which pins to delete.", "pins", "missing")
    if args.match is not None:
        if args.action not in {"update", "delete", "move"}:
            raise invalid("match is for update, delete and move.", "match", "unused")
        if not args.match.model_dump(exclude_none=True):
            raise invalid("match needs at least one value.", "match", "empty")
        if args.pins is not None and (len(args.pins) > 1 or args.pins[0].number is not None):
            raise invalid("With match, give one pin without a number.", "pins", "conflict")


def _edit_pins(args: EditSymbolPinsInput, editor: PinEditor) -> None:
    """The actions that work on ``pins``."""
    chosen: list[tuple[str, PinSpec, Any]] = []
    for i, spec in enumerate(args.pins or [PinSpec()]):
        where = f"pins[{i}]"
        if args.action == "add":
            editor.add(spec, where, sync=args.sync_units)
            continue
        if args.match is None and spec.number is None:
            raise invalid("Say which pin: give its number, or use match.", where, "missing")
        match = args.match or PinMatch(
            number=spec.number, unit=spec.unit, body_style=spec.body_style
        )
        pins = editor.find(
            match, where, sync=args.sync_units, unique=args.match is None and spec.unit is None
        )
        chosen.append((where, spec, pins))
    # All pins are chosen before the first change, so that two pins can swap their numbers.
    for where, spec, pins in chosen:
        values = values_of(spec, where)
        extra = [*values, *(["new_number"] if spec.new_number is not None else [])]
        if extra and args.action != "update":
            raise invalid(
                f"The action {args.action} does not use {extra[0]}.",
                f"{where}.{extra[0]}",
                "unused",
            )
        if args.action == "delete":
            here = {id(pin.node) for pin in read_pins(editor.body)}
            editor.delete([pin for pin in pins if id(pin.node) in here])
        elif args.action == "move":
            if spec.dx is None and spec.dy is None:
                raise invalid("A move needs dx or dy.", f"{where}.dx", "missing")
            editor.move(pins, spec.dx or 0, spec.dy or 0)
        elif args.action == "update":
            if not extra and args.stacked is None:
                raise invalid("There is nothing to update.", where, "empty")
            editor.update(pins, values, spec.new_number, f"{where}.new_number")


def _delimiter(args: EditSymbolPinsInput, path: Path) -> str:
    tab = args.delimiter == "tab" or (args.delimiter is None and path.suffix.lower() == ".tsv")
    return "\t" if tab else ","


def _csv_path(args: EditSymbolPinsInput, ctx: ToolContext) -> Path | None:
    if args.csv is None or args.action not in {"import_csv", "export_csv"}:
        return None
    path = resolve_path(args.csv, ctx.settings)
    if path.suffix.lower() not in {".csv", ".tsv"}:
        raise invalid("Name a .csv or .tsv file.", "csv", "unsupported_extension")
    return path


def _write_csv(path: Path, text: str, delimiter: str, ctx: ToolContext) -> None:
    """Write a pin table. Only another pin table may be replaced."""
    data = text.encode()
    if path.exists():
        old = read_bytes(path)
        if old == data:
            return
        if not is_pin_table(old.decode("utf-8", "replace"), delimiter):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{path.name} exists and is not a pin table.",
                reason="exists",
                field="csv",
                paths=[str(path)],
            )
    settings = ctx.settings
    write_document(path, data, lock_dir=settings.lock_dir, backup=settings.backup_policy)


async def edit_library_symbol_pins(
    args: EditSymbolPinsInput, ctx: ToolContext
) -> EditSymbolPinsOutput:
    _check_pins_input(args)
    path = _csv_path(args, ctx)

    def plan(node: Node, info: FormatInfo, sheet: Node | None) -> tuple[PinEditor, list[PinRow]]:
        body = SymbolBody(node, info)
        editor = PinEditor(body, ctx.warn, allow_duplicates=args.allow_duplicate_number)
        if args.action == "import_csv" and path is not None:
            delimiter = _delimiter(args, path)
            text = read_bytes(path).decode("utf-8", "replace")
            editor.load_csv(read_csv(text, delimiter), replace_all=args.csv_mode == "replace")
        elif args.action == "renumber" and args.renumber is not None:
            editor.renumber(args.renumber)
        elif args.action == "push_properties" and args.push is not None:
            editor.push(args.push)
        elif args.action != "export_csv":
            _edit_pins(args, editor)
        if args.action != "export_csv":
            editor.finish(args.grid, args.stacked)
            if sheet is not None:
                editor.refresh_placed(sheet)
        if sheet is not None and args.action in {"move", "delete"}:
            ctx.warn("check_wires", "Wires do not follow the pins. Check the symbol's connections.")
        return editor, table(body)

    writes = args.action != "export_csv" and not args.dry_run
    result = await edit_symbol(args, ctx, "edit_library_symbol_pins", plan, write=writes)
    editor, rows = result.value
    if args.action == "export_csv" and path is not None and not args.dry_run:
        delimiter = _delimiter(args, path)
        text = to_csv(rows, delimiter)
        await anyio.to_thread.run_sync(_write_csv, path, text, delimiter, ctx)
    shown = rows
    if len(rows) > MAX_PINS:
        shown = [pin.row for pin in editor.touched] if editor.touched else rows
    return EditSymbolPinsOutput(
        **result.fields,
        action=args.action,
        pin_count=len(rows),
        pins=[_pin_record(row) for row in shown[:MAX_PINS]],
        pins_truncated=len(shown[:MAX_PINS]) < len(rows),
        added=editor.added,
        updated=editor.updated,
        deleted=editor.deleted,
        csv=str(path) if args.action == "export_csv" and path is not None else None,
        dry_run=args.dry_run,
    )


# edit_library_symbol_graphics


class Anchor(Record):
    dx: Annotated[float, Field(ge=-2000, le=2000, allow_inf_nan=False)] = 0
    dy: Annotated[float, Field(ge=-2000, le=2000, allow_inf_nan=False)] = 0


class EditSymbolGraphicsInput(SymbolTarget):
    action: Annotated[
        Literal["add", "replace", "delete", "move_anchor"],
        Field(
            description="replace and delete act on all graphics of the unit and body style, or on "
            "`uuids`."
        ),
    ]
    unit: Annotated[int, Field(ge=0, description="0: common to all units.")] = 0
    body_style: Annotated[int, Field(ge=0, description="0: common to all body styles.")] = 0
    private: Annotated[
        bool, Field(description="Show the new shapes only in the symbol editor.")
    ] = False
    shapes: Annotated[
        list[Shape] | None,
        Field(min_length=1, max_length=2000, description="For add and replace. In mm, +Y up."),
    ] = None
    uuids: Annotated[
        list[str] | None,
        Field(min_length=1, description="Ids from an earlier result, for replace and delete."),
    ] = None
    anchor: Annotated[
        Anchor | None, Field(description="For move_anchor: where the new origin is, in mm.")
    ] = None
    dry_run: DryRun = False


class EditSymbolGraphicsOutput(SymbolEditOutput):
    unit: int
    body_style: int
    removed: int
    added: int
    uuids: Annotated[
        list[str],
        Field(
            description="All graphics now in the unit and body style, in drawing order. An id is "
            "valid until its graphic changes."
        ),
    ]
    anchor_moved_by: Anchor | None = None
    dry_run: bool


async def edit_library_symbol_graphics(
    args: EditSymbolGraphicsInput, ctx: ToolContext
) -> EditSymbolGraphicsOutput:
    moves = args.action == "move_anchor"
    for name, needed in (("shapes", args.action in {"add", "replace"}), ("anchor", moves)):
        if needed != (getattr(args, name) is not None):
            verb, reason = ("needs", "missing") if needed else ("does not use", "unused")
            raise invalid(f"The action {args.action} {verb} {name}.", name, reason)
    if args.uuids is not None and args.action not in {"replace", "delete"}:
        raise invalid("uuids is for replace and delete.", "uuids", "unused")

    def plan(node: Node, info: FormatInfo, sheet: Node | None) -> tuple[int, int, list[str]]:
        body = SymbolBody(node, info)
        body.check_place(args.unit, args.body_style)
        new = [
            new_shape(shape, body, f"shapes[{i}]", ctx.warn, private=args.private)
            for i, shape in enumerate(args.shapes or ())
        ]
        removed = 0
        if args.action in {"replace", "delete"}:
            removed = remove_shapes(body, args.unit, args.body_style, args.uuids)
        if new:
            add_shapes(body, args.unit, args.body_style, new)
        if args.anchor is not None:
            body.move_anchor(args.anchor.dx, args.anchor.dy)
            if sheet is not None:
                ctx.warn(
                    "check_wires",
                    "The pins of placed symbols moved and the wires did not. Check them.",
                )
        ids = [
            key
            for key, (unit, style, _, _) in shape_ids(body).items()
            if unit == args.unit and body.same_style(style, args.body_style)
        ]
        return removed, len(new), ids

    label = "edit_library_symbol_graphics"
    result = await edit_symbol(args, ctx, label, plan, write=not args.dry_run)
    removed, added, ids = result.value
    return EditSymbolGraphicsOutput(
        **result.fields,
        action=args.action,
        unit=args.unit,
        body_style=args.body_style,
        removed=removed,
        added=added,
        uuids=ids,
        anchor_moved_by=args.anchor,
        dry_run=args.dry_run,
    )


# set_library_symbol_metadata


class Exclusions(Record):
    exclude_from_sim: bool | None = None
    in_bom: bool | None = None
    on_board: bool | None = None
    in_pos_files: Annotated[bool | None, Field(description="KiCad 10.")] = None


class SetSymbolMetadataInput(ToolInput):
    library: SymbolLibraryArg
    symbol: str
    project: ProjectPath = None
    keywords: str | None = None
    description: str | None = None
    show_pin_names: bool | None = None
    show_pin_numbers: bool | None = None
    pin_name_offset: Annotated[
        float | None,
        Field(ge=0, le=1000, allow_inf_nan=False, description="mm. 0: names outside the body."),
    ] = None
    exclusions: Exclusions | None = None
    units_interchangeable: bool | None = None
    unit_names: Annotated[
        dict[str, str] | None,
        Field(
            description='Names by unit number, as {"1": "A"}. An empty name removes it. KiCad 10.'
        ),
    ] = None
    body_style_names: Annotated[
        list[str] | None,
        Field(min_length=1, max_length=100, description="All body styles, in order. KiCad 10."),
    ] = None
    footprint_filters: Annotated[
        list[str] | None, Field(description="Footprint name patterns. [] removes them.")
    ] = None
    jumper_pin_groups: Annotated[
        list[list[str]] | None,
        Field(description="Pin numbers that are joined inside the part. KiCad 10."),
    ] = None
    duplicate_pin_numbers_are_jumpers: Annotated[bool | None, Field(description="KiCad 10.")] = None
    power: Annotated[
        Literal["none", "global", "local"] | None,
        Field(description="Kind of power symbol. local: not joined across sheets, KiCad 10."),
    ] = None
    delete_orphaned_items: Annotated[
        bool, Field(description="Delete the pins and graphics of body styles that go away.")
    ] = False
    expected_revision: ExpectedRevision = None


class ExclusionValues(Record):
    exclude_from_sim: bool
    in_bom: bool
    on_board: bool
    in_pos_files: bool


class SetSymbolMetadataOutput(LibraryEditOutput):
    symbol: str
    extends: str | None
    changed_fields: list[str]
    keywords: str
    description: str
    show_pin_names: bool
    show_pin_numbers: bool
    pin_name_offset: float
    exclusions: ExclusionValues
    units_interchangeable: bool
    unit_names: dict[str, str]
    body_style_names: list[str]
    footprint_filters: list[str]
    jumper_pin_groups: list[list[str]]
    duplicate_pin_numbers_are_jumpers: bool
    power: str


def _settings_now(edit: SymbolLibraryEdit, name: str) -> dict[str, Any]:
    """The settings of a symbol. A derived one takes all but its own from its root."""
    own = read_settings(edit.symbol(name))
    root = edit.chain(name)[-1]
    inherited = read_settings(root)
    return inherited | {key: own[key] or inherited[key] for key in OWN_WHEN_DERIVED}


@library_tool
def set_library_symbol_metadata(
    args: SetSymbolMetadataInput, ctx: ToolContext, libs: Libraries
) -> SetSymbolMetadataOutput:
    options = {"library", "symbol", "project", "delete_orphaned_items", "expected_revision"}
    wanted = args.model_dump(exclude_none=True, exclude=options)
    if not wanted.get("exclusions", True):
        del wanted["exclusions"]
    if not wanted:
        raise invalid("Give at least one setting to change.", "symbol", "empty")
    edit = open_library(args.library, ctx, libs, None)
    _check_revision(edit, args.symbol, args.expected_revision)
    node = edit.symbol(args.symbol)
    info = edit.file_of(args.symbol).info
    before = _settings_now(edit, args.symbol)
    write_settings(node, info, wanted, delete_orphans=args.delete_orphaned_items)
    after = _settings_now(edit, args.symbol)
    if args.jumper_pin_groups:
        numbers = {n for pin in read_pins(SymbolBody(node, info)) for n in numbers_of(pin.number)}
        missing = {n for group in args.jumper_pin_groups for n in group} - numbers
        if missing:
            listed = ", ".join(sorted(missing))
            ctx.warn("jumper_pin_not_found", f"{args.symbol} has no pin numbered {listed}.")
    changed = commit(ctx, edit.path, edit.changes(), "set_library_symbol_metadata")
    return SetSymbolMetadataOutput(
        library=str(edit.path),
        symbol=args.symbol,
        extends=edit.parent(args.symbol),
        changed_fields=[name for name in wanted if before[name] != after[name]],
        **after,
        revision=library_revision(edit.path),
        changed=changed,
    )


# derive_library_symbol


class DeriveSymbolInput(ToolInput):
    library: SymbolLibraryArg
    action: Annotated[
        Literal["derive", "flatten"],
        Field(
            description="derive: make a variant that shares the pins and graphics of its base. "
            "flatten: make a derived symbol stand alone."
        ),
    ]
    symbol: Annotated[str, Field(description="The base symbol, or the derived one to flatten.")]
    new_name: NewName | None = None
    fields: Annotated[
        dict[str, str] | None,
        Field(description="For derive: property values that differ. Value is the name by default."),
    ] = None
    target_library: Annotated[
        str | None,
        Field(description="For flatten: write the result to this .kicad_sym or .kicad_symdir."),
    ] = None
    keep_derived: Annotated[
        bool, Field(description="For flatten with new_name: keep the derived symbol too.")
    ] = False
    project: ProjectPath = None
    expected_revision: ExpectedRevision = None


class DeriveSymbolOutput(LibraryEditOutput):
    action: str
    symbol: str
    new_symbol: str
    extends: str | None
    inheritance_depth: int


@library_tool
def derive_library_symbol(
    args: DeriveSymbolInput, ctx: ToolContext, libs: Libraries
) -> DeriveSymbolOutput:
    source = open_library(args.library, ctx, libs, None)
    _check_revision(source, args.symbol, args.expected_revision)
    source.symbol(args.symbol)
    if args.new_name is not None:
        check_name(args.new_name, "new_name")
    target = source
    if args.target_library is not None:
        base = libs.project_dir
        found = target_library(args.target_library, "target_library", ctx, None, base=base)[0]
        target = source if found.path.resolve() == source.path.resolve() else found
    made = (_derive if args.action == "derive" else _flatten)(args, source, target)
    changed = commit(ctx, target.path, target.changes(), "derive_library_symbol")
    return DeriveSymbolOutput(
        library=str(target.path),
        action=args.action,
        symbol=args.symbol,
        new_symbol=made,
        extends=target.parent(made),
        inheritance_depth=len(target.chain(made)) - 1,
        revision=library_revision(target.path),
        changed=changed,
    )


def _derive(args: DeriveSymbolInput, source: SymbolLibraryEdit, target: SymbolLibraryEdit) -> str:
    if args.new_name is None:
        raise invalid("A derived symbol needs new_name.", "new_name", "missing")
    if target is not source:
        raise invalid(
            "KiCad only lets a symbol derive from one in the same library.",
            "target_library",
            "cross_library_derive",
            hint="Copy the base symbol into that library with copy_symbol first.",
        )
    if (parent := source.parent(args.symbol)) is not None:
        raise invalid(
            f"{args.symbol} is itself derived, from {parent}. KiCad allows one level.",
            "symbol",
            "base_is_derived",
            parent=parent,
            hint=f"Derive from {parent}.",
        )
    if args.new_name in source:
        raise already_there(args.new_name, source.path, "new_name")
    document = source.document_of(args.new_name)
    info = inspect(document)
    original = source.symbol(args.symbol)
    node = build("symbol", args.new_name, build("extends", args.symbol))
    for item in original.find_all("property"):
        if item is not find_property(original, "ki_locked"):
            node.append(item.copy())
    values = {"Value": args.new_name, **(args.fields or {})}
    for name, value in values.items():
        if not name.strip() or name in {"ki_locked", "extends"}:
            raise invalid(f"{name!r} is not a field name.", "fields", "invalid_name")
        set_text_property(node, info, name, value)
    source.put(node, document)
    return args.new_name


def _flatten(args: DeriveSymbolInput, source: SymbolLibraryEdit, target: SymbolLibraryEdit) -> str:
    if args.fields:
        raise invalid("fields is for derive.", "fields", "unused")
    if source.parent(args.symbol) is None:
        raise invalid(f"{args.symbol} is not derived from anything.", "symbol", "not_derived")
    name = args.new_name or args.symbol
    here = target is source
    if here and args.keep_derived and name == args.symbol:
        raise invalid("keep_derived needs a new_name.", "new_name", "missing")
    if name in target and not (here and name == args.symbol):
        raise already_there(name, target.path, "new_name")
    flat = flatten(source.chain(args.symbol))
    if name != args.symbol:
        rename_symbol_node(flat, name)
        value = find_property(flat, "Value")
        if value is not None and value.get(1) == args.symbol:
            set_property_value(value, name)
    if here and not args.keep_derived and name != args.symbol:
        if children := source.children(args.symbol):
            raise invalid(
                f"{len(children)} symbols are derived from {args.symbol}.",
                "symbol",
                "has_derived_symbols",
                hint="Set keep_derived, or flatten them first.",
                items=children,
            )
        source.rename(args.symbol, name)
    version = source.file_of(name if here and name in source else args.symbol).info.version
    document = target.document_of(name)
    target.put(adopt(flat, version, document), document)
    return name


# Declarations


def _spec(name: str, description: str, models: Any, handler: Any, **options: Any) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=description,
        input=models[0],
        output=models[1],
        handler=handler,
        mode_class="write",
        access="write-file",
        **options,
    )


SYMBOL_EDIT_TOOLS: tuple[ToolSpec, ...] = (
    _spec(
        "edit_library_symbol_pins",
        "Add, change, move, renumber or delete pins of a library symbol, or of the copy embedded "
        "in a schematic, and read or write the pin table as CSV. Coordinates have +Y up; angle "
        "0 is a pin on the left side. Use list_symbol_pins to only look.",
        (EditSymbolPinsInput, EditSymbolPinsOutput),
        edit_library_symbol_pins,
        destructive=True,
        idempotent=False,
    ),
    _spec(
        "edit_library_symbol_graphics",
        "Add, replace or delete the graphics of a library symbol, or of the copy embedded in a "
        "schematic, for one unit and body style; or move the symbol's origin. Coordinates have "
        "+Y up.",
        (EditSymbolGraphicsInput, EditSymbolGraphicsOutput),
        edit_library_symbol_graphics,
        destructive=True,
        idempotent=False,
    ),
    _spec(
        "set_library_symbol_metadata",
        "Change the settings of a library symbol: keywords, description, pin name and number "
        "display, BOM and board flags, unit and body style names, footprint filters, jumper "
        "pins and the kind of power symbol. Returns all of them.",
        (SetSymbolMetadataInput, SetSymbolMetadataOutput),
        set_library_symbol_metadata,
    ),
    _spec(
        "derive_library_symbol",
        "Make a symbol that is derived from another and shares its pins and graphics, such as "
        "one for each value of a part; or flatten a derived symbol so that it stands alone.",
        (DeriveSymbolInput, DeriveSymbolOutput),
        derive_library_symbol,
        idempotent=False,
    ),
)
