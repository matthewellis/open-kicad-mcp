# SPDX-License-Identifier: Apache-2.0
"""Authoring of symbols: create, delete, rename, copy, export, and edit properties and pins."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import plan_revision
from open_kicad_mcp.kicad.documents import blank_symbol_library
from open_kicad_mcp.kicad.formats import (
    BASELINE_MAJOR,
    FileType,
    FormatInfo,
    inspect,
    major_for,
    stamp,
)
from open_kicad_mcp.kicad.libraries import Kind, Libraries, Symbol, is_hidden, load_symbols
from open_kicad_mcp.kicad.library_edit import (
    MANDATORY_PROPERTIES,
    EditedFile,
    SymbolLibraryEdit,
    add_property,
    adopt,
    check_name,
    find_property,
    flatten,
    library_revision,
    pin_node,
    property_node,
    property_value,
    rename_symbol_node,
    repair_flat,
    same_content,
    set_hidden,
    set_property_value,
    symbol_name,
    symbol_pins,
)
from open_kicad_mcp.kicad.sexpr import Document, Node, build, sym
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput, ToolSpec

from .authoring import (
    ExpectedRevision,
    PlanRevision,
    already_there,
    check_plan,
    commit,
    open_library,
    target_library,
)
from .common import ProjectPath, SymbolLibraryArg, library_tool, locate
from .symbol_layout import (
    GlyphName,
    Graphic,
    PinInput,
    PinStyle,
    PinType,
    Unit,
    UnitInput,
    build_units,
    check_style,
    check_type,
)

TEXT_GAP = 2.54
MAX_CHANGES = 200
NewName = Annotated[str, Field(description='Without < > : " / \\ | ? * and control characters.')]


class LibraryEditOutput(ToolOutput):
    library: str
    revision: str
    changed: bool


# create_symbol


class CreateSymbolInput(ToolInput):
    library: Annotated[
        str,
        Field(description="Path of a .kicad_sym file or .kicad_symdir directory; made if missing."),
    ]
    name: NewName
    reference_prefix: Annotated[
        str, Field(description="Reference letter. Power symbols default to #PWR.")
    ] = "U"
    value: Annotated[str | None, Field(description="Default: the name.")] = None
    footprint: Annotated[str, Field(description="Default footprint, as Library:Name.")] = ""
    datasheet: str = ""
    description: str = ""
    keywords: str | None = None
    footprint_filters: Annotated[
        list[str] | None, Field(description="Footprint name patterns, such as SOIC*.")
    ] = None
    properties: Annotated[
        dict[str, str] | None, Field(description="More hidden properties, such as MPN or LCSC.")
    ] = None
    in_bom: bool = True
    on_board: bool = True
    exclude_from_sim: bool = False
    power: Annotated[
        bool | Literal["global", "local"],
        Field(description="A power symbol. true means global; local needs KiCad 10."),
    ] = False
    show_pin_names: bool = True
    show_pin_numbers: bool = True
    pin_name_offset: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 1.016
    glyph: Annotated[
        GlyphName, Field(description="Body shape. A shape that does not fit the pins is replaced.")
    ] = "rectangle"
    graphics: Annotated[
        list[Graphic] | None,
        Field(description="Your own body, instead of a glyph. Not with units."),
    ] = None
    pins: Annotated[list[PinInput] | None, Field(description="Pins of a one-unit symbol.")] = None
    units: Annotated[
        list[UnitInput] | None, Field(description="Units of a multi-unit symbol, instead of pins.")
    ] = None
    power_pins: Annotated[
        list[PinInput] | None, Field(description="Pins for an extra last unit that holds power.")
    ] = None
    library_layout: Annotated[
        Literal["file", "symdir"] | None,
        Field(description="Layout of a new library; must agree with the path's suffix."),
    ] = None
    body_style_names: Annotated[
        list[str] | None,
        Field(min_length=2, description="Names of alternate body styles. Needs KiCad 10."),
    ] = None
    overwrite: Annotated[bool, Field(description="Replace a symbol of the same name.")] = False
    expected_revision: ExpectedRevision = None


class XY(Record):
    x: float
    y: float


class CreatedPin(Record):
    number: str
    name: str
    type: str
    style: str
    x: float
    y: float
    angle: float
    length: float
    requested: XY | None = None


class BodyBox(Record):
    min_x: float
    min_y: float
    max_x: float
    max_y: float


class CreatedUnit(Record):
    unit: int
    glyph_used: str
    pins: list[CreatedPin]
    body: BodyBox | None


class CreateSymbolOutput(LibraryEditOutput):
    symbol: str
    path: str
    format_version: int | None
    unit_count: int
    power_pin_count: int
    units: list[CreatedUnit]
    replaced: bool
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"


def _check_create(args: CreateSymbolInput) -> None:
    check_name(args.name, "name")
    for key in args.properties or {}:
        if key in MANDATORY_PROPERTIES or key in {"ki_keywords", "ki_fp_filters"}:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{key} has an argument of its own.",
                field=f"properties.{key}",
                reason="reserved_property",
            )
        _check_key(key, "properties")
    if args.library_layout is not None:
        wanted = ".kicad_symdir" if args.library_layout == "symdir" else ".kicad_sym"
        if not args.library.endswith(wanted):
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"A library with the layout {args.library_layout} ends in {wanted}.",
                field="library_layout",
                reason="layout_mismatch",
            )


def _check_key(key: str, field: str) -> None:
    if not key.strip() or any(ord(c) < 32 for c in key):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A property name is not empty and has no control characters.",
            field=field,
            reason="invalid_name",
        )


def _symbol_properties(
    args: CreateSymbolInput, info: FormatInfo, units: Sequence[Unit]
) -> list[Node]:
    tops = [u.body.y_max for u in units if u.body] or [p.pin.y for u in units for p in u.pins]
    lows = [u.body.y_min for u in units if u.body] or [p.pin.y for u in units for p in u.pins]
    body = units[0].body
    x = round((body.x_min + body.x_max) / 2, 4) if body else 0
    top, y = max(tops, default=0) + TEXT_GAP, min(lows, default=0) - TEXT_GAP
    prefix = args.reference_prefix
    if args.power and "reference_prefix" not in args.model_fields_set:
        prefix = "#PWR"
    value = args.name if args.value is None else args.value
    nodes = [
        property_node(info, "Reference", prefix, x, top, hidden=prefix.startswith("#")),
        property_node(info, "Value", value, x, y, hidden=False),
    ]
    hidden = {
        "Footprint": args.footprint,
        "Datasheet": "" if args.datasheet == "~" else args.datasheet,
        "Description": args.description,
        **(args.properties or {}),
    }
    if args.keywords is not None:
        hidden["ki_keywords"] = args.keywords
    if args.footprint_filters is not None:
        hidden["ki_fp_filters"] = " ".join(args.footprint_filters)
    for name, text in hidden.items():
        y -= TEXT_GAP
        nodes.append(property_node(info, name, text, x, round(y, 4), hidden=True))
    return nodes


def _symbol_node(args: CreateSymbolInput, info: FormatInfo, units: Sequence[Unit]) -> Node:
    power = None
    if args.power:
        scope = "local" if args.power == "local" else "global"
        power = build("power", sym(scope)) if (info.major or 0) >= 10 else build("power")
    styles = args.body_style_names
    # Body style 0 is common to all styles, so each named style starts with the same drawing.
    style = 0 if styles else 1
    if len(units) == 1:
        pins = [pin_node(p.pin, text_size=units[0].pin_text) for p in units[0].pins]
        drawn = [
            build("symbol", f"{args.name}_0_{style}", *units[0].graphics),
            build("symbol", f"{args.name}_1_{style}", *pins),
        ]
    else:
        drawn = [
            build(
                "symbol",
                f"{args.name}_{number}_{style}",
                *unit.graphics,
                *(pin_node(p.pin, text_size=unit.pin_text) for p in unit.pins),
            )
            for number, unit in enumerate(units, 1)
        ]
    hide = build("hide", True)
    names = build(
        "pin_names", build("offset", args.pin_name_offset), None if args.show_pin_names else hide
    )
    return build(
        "symbol",
        args.name,
        power,
        build("body_styles", *styles) if styles else None,
        None if args.show_pin_numbers else build("pin_numbers", build("hide", True)),
        names,
        build("exclude_from_sim", args.exclude_from_sim),
        build("in_bom", args.in_bom),
        build("on_board", args.on_board),
        build("in_pos_files", True) if info.supports("fmt_in_pos_files") else None,
        build("duplicate_pin_numbers_are_jumpers", False)
        if info.supports("jumper_pin_numbers")
        else None,
        *_symbol_properties(args, info, units),
        *drawn,
        build("embedded_fonts", False) if info.supports("embedded_files") else None,
    )


def _created_unit(number: int, unit: Unit) -> CreatedUnit:
    return CreatedUnit(
        unit=number,
        glyph_used=unit.glyph,
        pins=[
            CreatedPin(
                number=pin.number,
                name=pin.name,
                type=pin.type,
                style=pin.style,
                x=pin.x,
                y=pin.y,
                angle=pin.angle,
                length=pin.length,
                requested=XY(x=entry.requested[0], y=entry.requested[1])
                if entry.requested
                else None,
            )
            for entry in unit.pins
            for pin in (entry.pin,)
        ],
        body=BodyBox(
            min_x=unit.body.x_min,
            min_y=unit.body.y_min,
            max_x=unit.body.x_max,
            max_y=unit.body.y_max,
        )
        if unit.body
        else None,
    )


@library_tool
def create_symbol(args: CreateSymbolInput, ctx: ToolContext, libs: Libraries) -> CreateSymbolOutput:
    _check_create(args)
    units, power_pins = build_units(
        pins=args.pins,
        units=args.units,
        power_pins=args.power_pins or [],
        glyph=args.glyph,
        graphics=args.graphics,
        name_offset=args.pin_name_offset if args.show_pin_names else None,
        warn=ctx.warn,
    )
    edit, new = target_library(args.library, "library", ctx, args.expected_revision)
    replaced = args.name in edit
    if replaced and not args.overwrite:
        raise already_there(args.name, edit.path, "name")
    document = edit.document_of(args.name)
    info = inspect(document)
    if args.power == "local":
        info.require("fmt_local_power")
    if args.body_style_names:
        info.require("fmt_body_styles")
    if not new and not info.supports("fmt_in_pos_files"):
        ctx.warn(
            "field_dropped_for_format",
            "in_pos_files is left out, because the library is in the KiCad 9 format.",
        )
    edit.put(_symbol_node(args, info, units), document)
    changed = commit(ctx, edit.path, edit.changes(), "create_symbol")
    return CreateSymbolOutput(
        symbol=args.name,
        library=str(edit.path),
        path=str(edit.file_of(args.name).path),
        format_version=info.version,
        unit_count=len(units),
        power_pin_count=power_pins,
        units=[_created_unit(i, unit) for i, unit in enumerate(units, 1)],
        replaced=replaced,
        revision=library_revision(edit.path),
        changed=changed,
    )


# delete_symbol and rename_symbol


class DeleteSymbolInput(ToolInput):
    library: SymbolLibraryArg
    name: str
    project: ProjectPath = None
    cascade: Annotated[
        bool, Field(description="Also delete the symbols that are derived from it.")
    ] = False
    expected_revision: ExpectedRevision = None


class DeleteSymbolOutput(LibraryEditOutput):
    deleted: list[str]


@library_tool
def delete_symbol(args: DeleteSymbolInput, ctx: ToolContext, libs: Libraries) -> DeleteSymbolOutput:
    edit = open_library(args.library, ctx, libs, args.expected_revision)
    edit.symbol(args.name)
    doomed = [args.name]
    for name in doomed:  # grows while it runs
        doomed += [child for child in edit.children(name) if child not in doomed]
    if len(doomed) > 1 and not args.cascade:
        dependents = doomed[1:]
        raise OkmError(
            ErrorKind.PLAN_BLOCKED,
            f"{len(dependents)} other symbols are derived from {args.name}.",
            operation="delete_symbol",
            reasons=[
                {
                    "code": "derived_symbols",
                    "message": f"Derived from {args.name}: {', '.join(dependents)}",
                    "items": dependents,
                }
            ],
            hint="Set cascade to delete them too.",
        )
    for name in doomed:
        edit.remove(name)
    changed = commit(ctx, edit.path, edit.changes(), "delete_symbol")
    return DeleteSymbolOutput(
        library=str(edit.path),
        deleted=doomed,
        revision=library_revision(edit.path),
        changed=changed,
    )


class RenameSymbolInput(ToolInput):
    library: SymbolLibraryArg
    old_name: str
    new_name: NewName
    project: ProjectPath = None
    update_value: Annotated[
        bool, Field(description="Also change the Value when it equals the old name.")
    ] = True
    expected_revision: ExpectedRevision = None


class RenameSymbolOutput(LibraryEditOutput):
    old_name: str
    new_name: str
    units_renamed: int
    extends_updated: int
    value_updated: bool


def _update_value(node: Node, old: str, new: str) -> bool:
    value = find_property(node, "Value")
    if value is None or property_value(value) != old:
        return False
    set_property_value(value, new)
    return True


@library_tool
def rename_symbol(args: RenameSymbolInput, ctx: ToolContext, libs: Libraries) -> RenameSymbolOutput:
    check_name(args.new_name, "new_name")
    edit = open_library(args.library, ctx, libs, args.expected_revision)
    node = edit.symbol(args.old_name)
    if args.new_name in edit:
        raise already_there(args.new_name, edit.path, "new_name")
    children = edit.children(args.old_name)
    for child in children:
        edit.symbol(child).set_child("extends", args.new_name)
    units = edit.rename(args.old_name, args.new_name)
    value_updated = args.update_value and _update_value(node, args.old_name, args.new_name)
    changed = commit(ctx, edit.path, edit.changes(), "rename_symbol")
    ctx.warn(
        "schematics_not_updated",
        "Symbols already placed in schematics keep the old library id. "
        "Use remap_symbol_lib_ids to change them.",
    )
    return RenameSymbolOutput(
        library=str(edit.path),
        old_name=args.old_name,
        new_name=args.new_name,
        units_renamed=units,
        extends_updated=len(children),
        value_updated=value_updated,
        revision=library_revision(edit.path),
        changed=changed,
    )


# copy_symbol and export_symbol


class CopySymbolInput(ToolInput):
    source_library: SymbolLibraryArg
    symbol: str
    target_library: Annotated[
        str,
        Field(description="Path of a .kicad_sym file or .kicad_symdir directory; made if missing."),
    ]
    project: ProjectPath = None
    new_name: NewName | None = None
    include_parents: Annotated[
        Literal["copy", "flatten", "none"],
        Field(
            description="For a derived symbol: copy its parents too, flatten it into a symbol "
            "of its own, or expect the parent to be in the target."
        ),
    ] = "copy"
    overwrite: Annotated[bool, Field(description="Replace a symbol of the same name.")] = False
    expected_revision: ExpectedRevision = None


class CopySymbolOutput(ToolOutput):
    symbol: str
    copied: list[str]
    source_library: str
    target_library: str
    created_library: bool
    revision: str
    changed: bool


def _parent_missing(name: str, parent: str, where: str, hint: str | None = None) -> OkmError:
    message = f"{name} is derived from {parent}, which is not in {where}."
    return OkmError(
        ErrorKind.PLAN_BLOCKED,
        message,
        operation="copy_symbol",
        reasons=[{"code": "missing_parent", "message": message, "items": [parent]}],
        hint=hint,
    )


def _require_parents(symbol: Symbol) -> None:
    if symbol.chain.missing is not None:
        raise _parent_missing(symbol.chain.names[-1], symbol.chain.missing, "its library")


def _renamed(node: Node, new: str | None) -> Node:
    if new is not None:
        old = symbol_name(node)
        rename_symbol_node(node, new)
        _update_value(node, old, new)
    return node


def _to_copy(args: CopySymbolInput, source: Symbol, target: SymbolLibraryEdit) -> list[Node]:
    """The symbols to write, parents first."""
    if args.include_parents == "none":
        parent = source.nodes[0].value_of("extends")
        if parent is not None and parent not in target:
            raise _parent_missing(args.symbol, parent, "the target", "Use include_parents copy.")
        return [source.nodes[0]]
    _require_parents(source)
    if args.include_parents == "flatten":
        return [flatten(source.nodes)]
    return list(reversed(source.nodes))


@library_tool
def copy_symbol(args: CopySymbolInput, ctx: ToolContext, libs: Libraries) -> CopySymbolOutput:
    if args.new_name is not None:
        check_name(args.new_name, "new_name")
    _, path = locate(args.source_library, Kind.SYMBOL, ctx, libs)
    library = load_symbols(path)
    source = libs.symbol_in(library, args.symbol)
    target, created = target_library(
        args.target_library,
        "target_library",
        ctx,
        args.expected_revision,
        base=libs.project_dir,
    )
    major = major_for(FileType.SYMBOL_LIBRARY, library.format_version or 0)[0] or 0
    if major > (target.info.major or 0):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} is in the KiCad {major} format, which is newer than the target's.",
            field="target_library",
            reason="source_newer_than_target",
        )
    name = args.new_name or args.symbol
    if name in target and not args.overwrite:
        raise already_there(name, target.path, "new_name" if args.new_name else "symbol")
    nodes = _to_copy(args, source, target)
    copied: list[str] = []
    for node in nodes:
        wanted = symbol_name(node) if node is not nodes[-1] else name
        if node is not nodes[-1] and wanted in target:
            if not same_content(node, target.symbol(wanted)):
                ctx.warn(
                    "parent_kept", f"The target already has a different {wanted}, which is kept."
                )
            continue
        document = target.document_of(wanted)
        twin = adopt(node, library.format_version, document)
        target.put(_renamed(twin, wanted if wanted != symbol_name(twin) else None), document)
        copied.append(wanted)
    changed = commit(ctx, target.path, target.changes(), "copy_symbol")
    return CopySymbolOutput(
        symbol=name,
        copied=copied,
        source_library=str(path),
        target_library=str(target.path),
        created_library=created,
        revision=library_revision(target.path),
        changed=changed,
    )


class ExportSymbolInput(ToolInput):
    library: SymbolLibraryArg
    symbol: str
    output: Annotated[str, Field(description="Path of the new .kicad_sym file.")]
    project: ProjectPath = None
    overwrite: Annotated[bool, Field(description="Replace the whole output file.")] = False
    flatten_derived: Annotated[
        bool, Field(description="Merge a derived symbol with its parents, so the file is complete.")
    ] = True


class ExportSymbolOutput(ToolOutput):
    symbol: str
    output: str
    format_version: int | None
    flattened: bool
    revision: str
    changed: bool


@library_tool
def export_symbol(args: ExportSymbolInput, ctx: ToolContext, libs: Libraries) -> ExportSymbolOutput:
    if not args.output.endswith(".kicad_sym"):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "The output is a .kicad_sym file.",
            field="output",
            reason="unsupported_extension",
        )
    output = resolve_path(args.output, ctx.settings, base=libs.project_dir)
    _, path = locate(args.library, Kind.SYMBOL, ctx, libs)
    library = load_symbols(path)
    source = libs.symbol_in(library, args.symbol)
    derived = source.nodes[0].find("extends") is not None
    flattened = derived and args.flatten_derived
    if flattened:
        _require_parents(source)
    elif derived:
        ctx.warn("extends_unresolved", "The file lacks the symbol that this one is derived from.")
    old = output.read_bytes() if output.is_file() else None
    if output.exists() and not (args.overwrite and old is not None):
        raise OkmError(
            ErrorKind.CONFLICT,
            f"{output} already exists.",
            reason="exists",
            field="output",
            paths=[str(output)],
        )
    version = library.format_version or stamp(FileType.SYMBOL_LIBRARY, BASELINE_MAJOR)
    document = blank_symbol_library()
    document.root.set_child("version", version)
    node = flatten(source.nodes) if flattened else source.nodes[0]
    document.root.append(adopt(node, version, document))
    edit = SymbolLibraryEdit(output, [EditedFile(output, document, old)], directory=False)
    changed = commit(ctx, output, edit.changes(), "export_symbol")
    return ExportSymbolOutput(
        symbol=args.symbol,
        output=str(output),
        format_version=version,
        flattened=flattened,
        revision=library_revision(output),
        changed=changed,
    )


# set_symbol_property


class SetSymbolPropertyInput(ToolInput):
    library: SymbolLibraryArg
    symbol: Annotated[str | None, Field(description="The symbol to change.")] = None
    symbols: Annotated[
        list[str] | Literal["*"] | None,
        Field(description="Several symbols instead of one, or * for all that are not derived."),
    ] = None
    name: Annotated[str, Field(description="Property name, such as MPN or Manufacturer.")]
    value: str | None = None
    project: ProjectPath = None
    x: Annotated[
        float | None,
        Field(allow_inf_nan=False, description="Text position; also turns the text level."),
    ] = None
    y: Annotated[float | None, Field(allow_inf_nan=False)] = None
    hidden: Annotated[
        bool | None, Field(description="Default: unchanged; a new extra property is hidden.")
    ] = None
    remove: bool = False
    include_derived: Annotated[bool, Field(description="With *, derived symbols too.")] = False
    only_if_missing: Annotated[
        bool, Field(description="Leave symbols alone that have the property.")
    ] = False
    expected_revision: ExpectedRevision = None


Action = Literal["added", "updated", "removed", "unchanged"]


class PropertyResult(Record):
    symbol: str
    action: Action


class SetSymbolPropertyOutput(LibraryEditOutput):
    """``symbol`` and ``action`` describe a single symbol; ``results`` covers every one."""

    symbol: str | None
    property: str
    action: Action | None
    value: str | None
    hidden: bool | None
    results: list[PropertyResult]
    coordinate_space: Literal["symbol_local_y_up"] = "symbol_local_y_up"


def _set_property(
    node: Node, args: SetSymbolPropertyInput, info: FormatInfo
) -> tuple[Action, Node | None]:
    found = find_property(node, args.name)
    if args.remove:
        if found is None:
            return "unchanged", None
        node.remove(found)
        return "removed", None
    assert args.value is not None
    if found is None:
        hidden = args.name not in {"Reference", "Value"} if args.hidden is None else args.hidden
        found = property_node(info, args.name, args.value, args.x or 0, args.y or 0, hidden=hidden)
        add_property(node, found)
        return "added", found
    if args.only_if_missing:
        return "unchanged", found
    before = Document(found.copy()).to_bytes()
    set_property_value(found, args.value)
    if args.x is not None or args.y is not None:
        at = found.find("at")
        x = args.x if args.x is not None else (at.get_float(0, 0) if at else 0) or 0
        y = args.y if args.y is not None else (at.get_float(1, 0) if at else 0) or 0
        found.set_child("at", x, y, 0)
    set_hidden(found, is_hidden(found) if args.hidden is None else args.hidden, info)
    same = Document(found.copy()).to_bytes() == before
    return "unchanged" if same else "updated", found


def _chosen(args: SetSymbolPropertyInput, edit: SymbolLibraryEdit) -> list[str]:
    if args.symbol is not None:
        return [args.symbol]
    if args.symbols == "*":
        return [n for n in edit.names if args.include_derived or edit.parent(n) is None]
    return list(dict.fromkeys(args.symbols or []))


@library_tool
def set_symbol_property(
    args: SetSymbolPropertyInput, ctx: ToolContext, libs: Libraries
) -> SetSymbolPropertyOutput:
    _check_key(args.name, "name")
    problem = None
    if (args.symbol is None) == (args.symbols is None) or args.symbols == []:
        problem = ("symbol", "Give either `symbol` or `symbols`.", "exactly_one_of")
    elif args.remove and args.name in MANDATORY_PROPERTIES:
        problem = ("name", f"Every symbol needs its {args.name}.", "mandatory_property")
    elif args.remove == (args.value is not None):
        problem = ("value", "Give a value, or set `remove`.", "exactly_one_of")
    if problem is not None:
        raise OkmError(ErrorKind.INVALID_ARGUMENT, problem[1], field=problem[0], reason=problem[2])
    edit = open_library(args.library, ctx, libs, args.expected_revision)
    results: list[PropertyResult] = []
    last: Node | None = None
    for name in _chosen(args, edit):
        node = edit.symbol(name)
        action, last = _set_property(node, args, edit.file_of(name).info)
        results.append(PropertyResult(symbol=name, action=action))
    if args.remove and args.symbol is not None and results[0].action == "unchanged":
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{args.symbol} has no property called {args.name}.",
            what="property",
            name=args.name,
        )
    changed = commit(ctx, edit.path, edit.changes(), "set_symbol_property")
    one = args.symbol is not None
    return SetSymbolPropertyOutput(
        library=str(edit.path),
        symbol=args.symbol,
        property=args.name,
        action=results[0].action if one else None,
        value=property_value(last) if last is not None else None,
        hidden=is_hidden(last) if last is not None else None,
        results=results,
        revision=library_revision(edit.path),
        changed=changed,
    )


# set_symbol_pin_type


class SetSymbolPinTypeInput(ToolInput):
    library: SymbolLibraryArg
    project: ProjectPath = None
    type: Annotated[PinType | None, Field(description="New electrical type.")] = None
    style: Annotated[PinStyle | None, Field(description="New graphic style.")] = None
    symbols: Annotated[list[str] | None, Field(description="Only these symbols. Default: all.")] = (
        None
    )
    pin_numbers: Annotated[list[str] | None, Field(description="Only pins with these numbers.")] = (
        None
    )
    pin_names: Annotated[list[str] | None, Field(description="Only pins with these names.")] = None
    from_type: Annotated[
        PinType | None, Field(description="Only pins that have this type now.")
    ] = None
    dry_run: Annotated[bool, Field(description="Report the changes without writing.")] = True
    expected_plan_revision: PlanRevision = None


class PinChange(Record):
    symbol: str
    unit: int
    number: str
    name: str
    from_type: str
    to_type: str
    from_style: str
    to_style: str


class PinlessSymbol(Record):
    symbol: str
    parent: str | None


class SetSymbolPinTypeOutput(LibraryEditOutput):
    dry_run: bool
    plan_revision: str
    change_count: int
    already_correct: int
    symbols_changed: list[str]
    changes: list[PinChange]
    changes_truncated: bool
    missing_symbols: list[str]
    symbols_without_own_pins: list[PinlessSymbol]
    missing_pin_numbers: list[str]
    missing_pin_names: list[str]
    message: str


def _missing(names: list[str], edit: SymbolLibraryEdit) -> list[str]:
    """Names that are not in the library. The name of a unit is an error."""
    missing: list[str] = []
    for name in names:
        try:
            edit.symbol(name)
        except OkmError as exc:
            if exc.kind is not ErrorKind.NOT_FOUND:
                raise
            missing.append(name)
    return missing


@library_tool
def set_symbol_pin_type(
    args: SetSymbolPinTypeInput, ctx: ToolContext, libs: Libraries
) -> SetSymbolPinTypeOutput:
    if args.type is None and args.style is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "Give a type or a style.", field="type", reason="missing"
        )
    new_type = check_type(args.type, "type") if args.type is not None else None
    new_style = check_style(args.style, "style", ctx.warn) if args.style is not None else None
    if args.from_type is not None:
        check_type(args.from_type, "from_type")
    path = resolve_path(str(locate(args.library, Kind.SYMBOL, ctx, libs)[1]), ctx.settings)
    # Every format has these tokens in the same place, so older libraries can be fixed too.
    edit = SymbolLibraryEdit.open(path, any_version=True)

    wanted = edit.names if args.symbols is None else list(dict.fromkeys(args.symbols))
    missing_symbols = _missing(wanted, edit)
    changes: list[PinChange] = []
    already = 0
    pinless: list[PinlessSymbol] = []
    numbers, names = set[str](), set[str]()
    for symbol in wanted:
        if symbol in missing_symbols:
            continue
        pins = list(symbol_pins(edit.symbol(symbol)))
        if not pins and args.symbols is not None:
            pinless.append(PinlessSymbol(symbol=symbol, parent=edit.parent(symbol)))
        for unit, pin in pins:
            number, name = pin.value_of("number") or "", pin.value_of("name") or ""
            numbers.add(number)
            names.add(name)
            if args.pin_numbers is not None and number not in args.pin_numbers:
                continue
            if args.pin_names is not None and name not in args.pin_names:
                continue
            old_type, old_style = pin.get(0) or "", pin.get(1) or ""
            change = PinChange(
                symbol=symbol,
                unit=unit,
                number=number,
                name=name,
                from_type=old_type,
                to_type=new_type or old_type,
                from_style=old_style,
                to_style=new_style or old_style,
            )
            if (change.to_type, change.to_style) == (old_type, old_style):
                already += 1
            elif args.from_type in {None, old_type}:
                changes.append(change)
                pin.set(0, change.to_type)
                pin.set(1, change.to_style)
    inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision", "library", "project"})
    revision = edit.revision or ""
    plan = plan_revision(
        "set_symbol_pin_type", inputs, {str(path): revision}, [c.model_dump() for c in changes]
    )
    check_plan(args.dry_run, args.expected_plan_revision, plan)
    changed = not args.dry_run and commit(ctx, path, edit.changes(), "set_symbol_pin_type")
    missing_numbers = [n for n in args.pin_numbers or [] if n not in numbers]
    missing_names = [n for n in args.pin_names or [] if n not in names]
    if changes:
        verb = "will change" if args.dry_run else "changed"
        message = f"{len(changes)} pins {verb}."
    elif missing_symbols:
        message = "Nothing to change: some symbols are not in the library."
    elif pinless:
        message = "Nothing to change: derived symbols have no pins of their own. Edit the parent."
    elif already:
        message = "Nothing to change: the pins are already correct."
    elif missing_numbers or missing_names:
        message = "Nothing to change: no pin has these numbers or names."
    else:
        message = "Nothing to change: no pin matches all the filters."
    return SetSymbolPinTypeOutput(
        library=str(path),
        dry_run=args.dry_run,
        plan_revision=plan,
        change_count=len(changes),
        already_correct=already,
        symbols_changed=list(dict.fromkeys(c.symbol for c in changes)),
        changes=changes[:MAX_CHANGES],
        changes_truncated=len(changes) > MAX_CHANGES,
        missing_symbols=missing_symbols,
        symbols_without_own_pins=pinless,
        missing_pin_numbers=missing_numbers,
        missing_pin_names=missing_names,
        message=message,
        revision=library_revision(path) if changed else revision,
        changed=changed,
    )


# repair_flat_symbols


class RepairFlatInput(ToolInput):
    path: Annotated[str, Field(description="A .kicad_sym library or a .kicad_sch schematic.")]
    dry_run: Annotated[bool, Field(description="Report the flat symbols without writing.")] = True
    expected_plan_revision: PlanRevision = None


class SkippedSymbol(Record):
    name: str
    reason: str


class RepairFlatOutput(ToolOutput):
    path: str
    dry_run: bool
    plan_revision: str
    flat_symbols: list[str]
    repaired: list[str]
    skipped: list[SkippedSymbol]
    revision: str
    changed: bool


@library_tool
def repair_flat_symbols(
    args: RepairFlatInput, ctx: ToolContext, libs: Libraries
) -> RepairFlatOutput:
    roots = {".kicad_sym": "kicad_symbol_lib", ".kicad_sch": "kicad_sch"}
    path = resolve_path(args.path, ctx.settings)
    if path.suffix not in roots:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Name a .kicad_sym or a .kicad_sch file.",
            field="path",
            reason="unsupported_extension",
        )
    file = EditedFile.read(path)
    if file.root.head != roots[path.suffix]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{path.name} does not contain a ({roots[path.suffix]} ...) list.",
            field="path",
            reason="wrong_file_type",
            path=str(path),
        )
    library = path.suffix == ".kicad_sym"
    container = file.root if library else file.root.find("lib_symbols")
    # Only whole lists move, so files of every version can be repaired.
    report = repair_flat(container if container is not None else Node())
    revision = file.revision or ""
    plan = plan_revision("repair_flat_symbols", {}, {str(path): revision}, report.flat)
    check_plan(args.dry_run, args.expected_plan_revision, plan)
    changed = False
    if not args.dry_run and (change := file.change()) is not None:
        root = change[1].root
        again = repair_flat(root if library else root.find("lib_symbols") or Node())
        if again.flat:
            raise OkmError(
                ErrorKind.INTERNAL_ERROR,
                "The repair did not work, so nothing was written.",
                reason="postcondition_failed",
            )
        changed = commit(ctx, path, [change[0]], "repair_flat_symbols")
    return RepairFlatOutput(
        path=str(path),
        dry_run=args.dry_run,
        plan_revision=plan,
        flat_symbols=report.flat,
        repaired=report.flat if changed else [],
        skipped=[SkippedSymbol(name=name, reason=reason) for name, reason in report.skipped],
        revision=library_revision(path) if changed else revision,
        changed=changed,
    )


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


SYMBOL_TOOLS: tuple[ToolSpec, ...] = (
    _spec(
        "create_symbol",
        "Create a schematic symbol and add it to a symbol library, which is made if missing. "
        "Pins without a position are laid out around a rectangle that fits their names; op-amp "
        "and logic shapes, custom graphics and several units are also possible. Coordinates "
        "have +Y up.",
        (CreateSymbolInput, CreateSymbolOutput),
        create_symbol,
        idempotent=False,
    ),
    _spec(
        "delete_symbol",
        "Delete a symbol and its units from a library. Symbols derived from it block this "
        "unless `cascade` is set.",
        (DeleteSymbolInput, DeleteSymbolOutput),
        delete_symbol,
        destructive=True,
        idempotent=False,
    ),
    _spec(
        "rename_symbol",
        "Rename a symbol in its library, with its units and the symbols derived from it. "
        "Schematics that already use it are not changed.",
        (RenameSymbolInput, RenameSymbolOutput),
        rename_symbol,
        idempotent=False,
    ),
    _spec(
        "copy_symbol",
        "Copy a symbol from one library into another, which is made if missing, and rename it "
        "if asked. Parents of a derived symbol come along.",
        (CopySymbolInput, CopySymbolOutput),
        copy_symbol,
        idempotent=False,
        aliases=("import_symbol",),
    ),
    _spec(
        "export_symbol",
        "Write one symbol to a new .kicad_sym file of its own, for sharing.",
        (ExportSymbolInput, ExportSymbolOutput),
        export_symbol,
    ),
    _spec(
        "set_symbol_property",
        "Add, change or remove a property, such as MPN, Manufacturer or LCSC, on one, several "
        "or all symbols of a library.",
        (SetSymbolPropertyInput, SetSymbolPropertyOutput),
        set_symbol_property,
        aliases=("add_symbol_property",),
    ),
    _spec(
        "set_symbol_pin_type",
        "Change the electrical type or graphic style of pins across a symbol library, for "
        "example imported symbols whose pins are all unspecified. The default is a dry run; "
        "apply with `dry_run` false and its plan_revision.",
        (SetSymbolPinTypeInput, SetSymbolPinTypeOutput),
        set_symbol_pin_type,
    ),
    _spec(
        "repair_flat_symbols",
        "Find symbols whose pins are not in a unit, as in some vendor downloads, and move the "
        "pins and graphics into one. Works on a library or on the symbols inside a schematic. "
        "The default is a dry run; apply with `dry_run` false and its plan_revision.",
        (RepairFlatInput, RepairFlatOutput),
        repair_flat_symbols,
    ),
)
