# SPDX-License-Identifier: Apache-2.0
"""Edit the footprints of a library: pads, graphics, metadata and 3D models."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.footprint_cleanup import clean
from open_kicad_mcp.kicad.footprint_edit import (
    AFTER_GRAPHICS,
    FieldSpec,
    FootprintFile,
    FootprintOverrides,
    LayerSpec,
    Metadata,
    graphics_on,
    item_id,
    set_models,
)
from open_kicad_mcp.kicad.footprint_items import (
    ZONE_CODES,
    Attribute,
    Barcode,
    GraphicItem,
    ImageItem,
    ModelSpec,
    RuleArea,
    check_layer,
    graphic_node,
    invalid,
    is_inner,
)
from open_kicad_mcp.kicad.footprint_pads import (
    PadAction,
    PadArray,
    PadChanges,
    PadNumber,
    PadResult,
    Renumber,
    add_pads,
    delete_pads,
    push_properties,
    renumber_pads,
    update_pads,
)
from open_kicad_mcp.kicad.libraries import Libraries, split_lib_id
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.kicad.tracing import load_image, png_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from .common import ProjectPath, library_tool
from .footprints import Model, Pad, read_model, read_pad


class FootprintTarget(ToolInput):
    footprint: Annotated[str, Field(description="Library:Name, or the path of a .kicad_mod file.")]
    project: ProjectPath = None
    expected_revision: Annotated[
        str | None, Field(description="Fail when the file no longer has this revision.")
    ] = None


class EditOutput(ToolOutput):
    footprint: str
    path: str
    revision: str
    changed: bool


def _open(args: FootprintTarget, ctx: ToolContext, libs: Libraries) -> FootprintFile:
    if split_lib_id(args.footprint):
        # Stock libraries can be found, but are outside the allowed roots.
        path = resolve_path(str(libs.footprint_file(args.footprint)), ctx.settings)
    elif args.footprint.endswith(".kicad_mod"):
        path = resolve_path(args.footprint, ctx.settings, base=libs.project_dir)
    else:
        message = "Give Library:Name or the path of a .kicad_mod file."
        raise invalid("footprint", message, "malformed_lib_id")
    file = FootprintFile.open(path, args.expected_revision)
    for code in file.info.warnings:
        ctx.warn(code, f"{path.name} is in a format newer than KiCad 10.")
    return file


def _save(file: FootprintFile, ctx: ToolContext) -> dict[str, Any]:
    changed = file.save(ctx.settings.lock_dir, ctx.settings.backup_policy)
    return {
        "footprint": file.root.get(0) or file.path.stem,
        "path": str(file.path),
        "revision": file.revision,
        "changed": changed,
    }


# Pads


class EditFootprintPadInput(PadChanges, FootprintTarget):
    pad: Annotated[
        PadNumber | None, Field(description="Pad number. Needed for every action but renumber.")
    ] = None
    action: Annotated[
        PadAction,
        Field(
            description="add: a new pad numbered `pad`, or an `array` of them. renumber: all pads, "
            "by `renumber`. push_properties: copy this pad's properties to `push_to`."
        ),
    ] = "update"
    match_all: Annotated[
        bool, Field(description="Edit every pad with that number instead of the first.")
    ] = False
    new_number: PadNumber | None = None
    renumber: Renumber | None = None
    array: PadArray | None = None
    push_to: Annotated[
        Literal["all", "same_shape", "same_type"] | list[PadNumber] | None,
        Field(description="Which pads receive the properties; a list names pad numbers."),
    ] = None


class EditFootprintPadOutput(EditOutput):
    pad: str | None
    matched_count: int
    updated_count: int
    pads: list[Pad]
    zone_connect: str | list[str] | None
    added: list[str]
    deleted: list[str]
    renumbered: dict[str, str]


def _pad_arguments(args: EditFootprintPadInput) -> None:
    """Refuse arguments that the action would ignore, and missing ones."""
    changes = set(PadChanges.model_fields)
    allowed = {
        "update": changes | {"pad", "match_all", "new_number"},
        "add": changes | {"pad", "array"},
        "delete": {"pad", "match_all"},
        "renumber": {"renumber"},
        "push_properties": {"pad", "push_to"},
    }[args.action]
    given = {
        name
        for name in args.model_fields_set
        if (value := getattr(args, name)) is not None and value is not False
    }
    given -= {*FootprintTarget.model_fields, "action"}
    if extra := sorted(given - allowed):
        message = f"The action {args.action} does not use {extra[0]}."
        raise invalid(extra[0], message, "unexpected_argument")
    needed = {"renumber": "renumber", "push_properties": "push_to"}.get(args.action)
    if needed and needed not in given:
        raise invalid(needed, f"The action {args.action} needs {needed}.", "missing")
    if args.action != "renumber" and args.pad is None:
        raise invalid("pad", f"The action {args.action} needs a pad number.", "missing")
    if args.action == "update" and not given - {"pad", "match_all"}:
        raise invalid("pad", "Nothing to change: give at least one new value.", "no_change")


def _zone_connection(node: Node) -> str:
    code = node.value_of("zone_connect")
    if code is None:
        return "inherited"
    names = {str(value): name for name, value in ZONE_CODES.items()}
    return {**names, "3": "thermal"}.get(code, "unrecognized")


def _edit_pads(file: FootprintFile, args: EditFootprintPadInput) -> PadResult:
    number = args.pad or ""
    if args.action == "add":
        return add_pads(file, number, args, args.array)
    if args.action == "delete":
        return delete_pads(file, number, args.match_all)
    if args.action == "renumber":
        return renumber_pads(file, args.renumber or Renumber())
    if args.action == "push_properties":
        return push_properties(file, number, args.push_to or [])
    return update_pads(file, number, args.match_all, args, args.new_number)


@library_tool
def edit_footprint_pad(
    args: EditFootprintPadInput, ctx: ToolContext, libs: Libraries
) -> EditFootprintPadOutput:
    _pad_arguments(args)
    file = _open(args, ctx, libs)
    result = _edit_pads(file, args)
    edited = {id(node) for node in result.edited}
    places = [i for i, node in enumerate(file.pads) if id(node) in edited]
    saved = _save(file, ctx)
    pads = file.pads  # as they are in the file now
    states = [_zone_connection(pads[i]) for i in places]
    agreed = states[0] if states and len(set(states)) == 1 else states or None
    return EditFootprintPadOutput(
        **saved,
        pad=args.pad,
        matched_count=result.matched,
        updated_count=len(places),
        pads=[read_pad(pads[i]) for i in places],
        zone_connect=agreed,
        added=result.added,
        deleted=result.deleted,
        renumbered=result.renumbered,
    )


# Graphics


class SetFootprintGraphicsInput(FootprintTarget):
    layer: Annotated[str, Field(description="KiCad layer name, such as F.SilkS.")]
    mode: Annotated[
        Literal["append", "replace", "delete", "cleanup"],
        Field(
            description="replace and delete act on all lines, arcs, rectangles, circles, polygons "
            "and curves on the layer, or on `uuids`. cleanup: join four lines into a rectangle, "
            "and drop duplicate and zero-length items."
        ),
    ]
    graphics: Annotated[
        list[GraphicItem], Field(description="Needed for append and replace only.")
    ] = []
    uuids: Annotated[
        list[str] | None,
        Field(
            description="Replace or delete only these items; they may also be texts, tables, "
            "dimensions, barcodes, rule areas and images."
        ),
    ] = None
    merge_into_pads: Annotated[
        bool, Field(description="Cleanup: merge closed copper shapes into the pad they overlap.")
    ] = False


class CleanupReport(Record):
    rectangles_created: int
    duplicates_removed: int
    zero_length_removed: int
    merged_into_pads: int


class SetFootprintGraphicsOutput(EditOutput):
    layer: str
    mode: str
    matched_count: int
    added_count: int
    item_ids: list[str]
    cleanup: CleanupReport | None


def _graphic_arguments(args: SetFootprintGraphicsInput) -> None:
    check_layer(args.layer, "layer")
    if args.mode in {"append", "replace"} and not args.graphics:
        raise invalid("graphics", f"The mode {args.mode} needs graphics.", "missing")
    if args.mode in {"delete", "cleanup"} and args.graphics:
        message = f"The mode {args.mode} takes no graphics."
        raise invalid("graphics", message, "unexpected_argument")
    if args.uuids is not None and args.mode not in {"replace", "delete"}:
        raise invalid("uuids", "Only replace and delete use uuids.", "unexpected_argument")
    if args.merge_into_pads and args.mode != "cleanup":
        raise invalid("merge_into_pads", "Only cleanup can merge.", "unexpected_argument")
    for i, item in enumerate(args.graphics):
        for j, layer in enumerate(item.layers if isinstance(item, RuleArea) else ()):
            if layer != "*.Cu":
                check_layer(layer, f"graphics[{i}].layers[{j}]")


def _new_graphics(
    args: SetFootprintGraphicsInput, file: FootprintFile, ctx: ToolContext
) -> list[Node]:
    if is_inner(args.layer) and args.graphics:
        file.info.require("fmt_fp_inner_layers")
    nodes = list[Node]()
    for i, item in enumerate(args.graphics):
        where, png = f"graphics[{i}]", b""
        if isinstance(item, Barcode):
            file.info.require("fmt_barcode")
        if isinstance(item, RuleArea) and any(map(is_inner, item.layers)):
            file.info.require("fmt_fp_inner_layers")
        if isinstance(item, ImageItem):
            png = png_bytes(load_image(resolve_path(item.path, ctx.settings), f"{where}.path"))
        node = graphic_node(item, args.layer, where, png)
        uuid = node.find("uuid")
        if node.head == "table" and uuid and not file.info.supports("fmt_table_uuid"):
            node.remove(uuid)
        nodes.append(node)
    return nodes


@library_tool
def set_footprint_graphics(
    args: SetFootprintGraphicsInput, ctx: ToolContext, libs: Libraries
) -> SetFootprintGraphicsOutput:
    _graphic_arguments(args)
    file = _open(args, ctx, libs)
    report = None
    if args.mode == "cleanup":
        done = clean(file, args.layer, args.merge_into_pads, ctx.warn)
        removed, added = done.removed, done.added
        report = CleanupReport(
            rectangles_created=done.rectangles_created,
            duplicates_removed=done.duplicates_removed,
            zero_length_removed=done.zero_length_removed,
            merged_into_pads=done.merged_into_pads,
        )
    else:
        added = _new_graphics(args, file, ctx)
        doomed = [] if args.mode == "append" else graphics_on(file.root, args.layer, args.uuids)
        file.remove(doomed)
        file.add(added, before=AFTER_GRAPHICS)
        removed = len(doomed)
    ids = [item_id(node) or "" for node in added]
    return SetFootprintGraphicsOutput(
        **_save(file, ctx),
        layer=args.layer,
        mode=args.mode,
        matched_count=removed,
        added_count=len(added),
        item_ids=ids,
        cleanup=report,
    )


# Metadata


class SetFootprintMetadataInput(FootprintTarget):
    description: str | None = None
    tags: Annotated[list[str] | None, Field(description="An empty list removes the tags.")] = None
    attributes: Annotated[
        list[Attribute] | None, Field(description="The full set; an empty list removes them.")
    ] = None
    net_tie_pad_groups: Annotated[
        list[str] | None,
        Field(description='Each group lists pad numbers, such as "1, 2"; an empty list removes.'),
    ] = None
    fields: Annotated[
        dict[str, FieldSpec | None] | None,
        Field(description="Footprint fields by name; null removes a custom field."),
    ] = None
    layers: LayerSpec | None = None
    overrides: FootprintOverrides | None = None
    jumper_pad_groups: Annotated[
        list[list[PadNumber]] | None,
        Field(description="Pads joined by a jumper. KiCad 10. An empty list removes."),
    ] = None
    duplicate_pad_numbers_are_jumpers: Annotated[bool | None, Field(description="KiCad 10.")] = None
    type: Annotated[
        Literal["smd", "through_hole", "unspecified"] | None,
        Field(description="Sets only the mounting attribute; use it without `attributes`."),
    ] = None


class SetFootprintMetadataOutput(EditOutput):
    changed_fields: list[str]


@library_tool
def set_footprint_metadata(
    args: SetFootprintMetadataInput, ctx: ToolContext, libs: Libraries
) -> SetFootprintMetadataOutput:
    if args.type is not None and args.attributes is not None:
        raise invalid("type", "Give type or attributes, not both.", "conflict")
    given = [
        name
        for name in SetFootprintMetadataInput.model_fields
        if name not in FootprintTarget.model_fields and getattr(args, name) is not None
    ]
    if not given:
        raise invalid("description", "Nothing to change: give at least one value.", "no_change")
    file = _open(args, ctx, libs)
    edit = Metadata(file)
    setters = {
        "description": edit.description,
        "tags": edit.tags,
        "attributes": edit.attributes,
        "net_tie_pad_groups": edit.net_tie_groups,
        "fields": edit.fields,
        "layers": edit.layers,
        "overrides": edit.overrides,
        "jumper_pad_groups": edit.jumper_groups,
        "duplicate_pad_numbers_are_jumpers": edit.duplicate_numbers_are_jumpers,
        "type": edit.mounting,
    }
    changed = list[str]()
    before = file.data
    for name in given:
        setters[name](getattr(args, name))
        after = file.document.to_bytes()
        if after != before:
            changed.append(name)
        before = after
    return SetFootprintMetadataOutput(**_save(file, ctx), changed_fields=changed)


# 3D models


class SetFootprintModelsInput(FootprintTarget):
    mode: Annotated[
        Literal["append", "replace", "delete", "upsert"],
        Field(
            description="replace and delete remove all entries first; upsert replaces the entries "
            "with the same path and appends the others."
        ),
    ]
    models: Annotated[list[ModelSpec], Field(description="Needed except for delete.")] = []


class ModelState(Model):
    opacity: float


class SetFootprintModelsOutput(EditOutput):
    mode: str
    matched_count: int
    added_count: int
    replaced_count: int
    model_count: int
    models: list[ModelState]


def _model_state(node: Node) -> ModelState:
    opacity = node.find("opacity")
    value = opacity.get_float(0) if opacity is not None else None
    return ModelState(**read_model(node).model_dump(), opacity=1 if value is None else value)


def _check_model_file(raw: str, ctx: ToolContext, libs: Libraries) -> None:
    """Warn when a model is missing. KiCad only shows the footprint without it."""
    if raw.startswith("kicad-embed:"):
        return
    project = {"KIPRJMOD": str(libs.project_dir)} if libs.project_dir else {}
    text, unresolved = libs.paths.expand(raw, project)
    if unresolved:
        names = ", ".join(unresolved)
        ctx.warn("model_file_missing", f"{raw}: the variable {names} has no value here.")
        return
    stock = libs.paths.stock.get("3DMODEL")
    base = libs.project_dir or stock
    try:
        path = resolve_path(
            text, ctx.settings, base=base, extra_roots=(stock,) if stock is not None else ()
        )
    except OkmError as exc:
        if exc.kind is ErrorKind.PATH_NOT_ALLOWED:
            ctx.warn("model_file_not_checked", f"{raw} is outside the allowed roots.")
        else:
            ctx.warn("model_file_missing", f"{raw} cannot be resolved: {exc.message}")
        return
    if not Path(path).is_file():
        ctx.warn("model_file_missing", f"{raw}: there is no file {path}.")


@library_tool
def set_footprint_models(
    args: SetFootprintModelsInput, ctx: ToolContext, libs: Libraries
) -> SetFootprintModelsOutput:
    if (args.mode == "delete") == bool(args.models):
        wanted = "takes no" if args.mode == "delete" else "needs"
        raise invalid("models", f"The mode {args.mode} {wanted} models.", "models")
    file = _open(args, ctx, libs)
    matched, added, replaced = set_models(file.root, args.mode, args.models)
    saved = _save(file, ctx)
    for model in args.models:
        _check_model_file(model.path, ctx, libs)
    models = [_model_state(node) for node in file.root.find_all("model")]
    return SetFootprintModelsOutput(
        **saved,
        mode=args.mode,
        matched_count=matched,
        added_count=added,
        replaced_count=replaced,
        model_count=len(models),
        models=models,
    )
