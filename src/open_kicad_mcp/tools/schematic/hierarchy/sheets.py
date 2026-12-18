# SPDX-License-Identifier: Apache-2.0
"""Tools that add, change, copy and delete sheet boxes (A-SCH-68)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.documents import blank_schematic, new_uuid
from open_kicad_mcp.kicad.formats import BASELINE_MAJOR, inspect
from open_kicad_mcp.kicad.schematic.connectivity import SheetGraph
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design
from open_kicad_mcp.kicad.schematic.embedding import find_property, new_property, relaid
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, walk_hierarchy
from open_kicad_mcp.kicad.schematic.placement import snap
from open_kicad_mcp.kicad.schematic.sheet_boxes import (
    FLAGS,
    Box,
    add_item,
    boxes,
    check_name,
    escape_name,
    find_box,
    move_box,
    new_box,
    resize_box,
    set_flag,
    unused_name,
)
from open_kicad_mcp.kicad.schematic.sheet_uses import (
    Linker,
    NewPage,
    below,
    child_tree,
    copy_sheet,
    entry_at,
    file_property,
    on_disk,
    prune,
    set_page,
)
from open_kicad_mcp.kicad.schematic.symbols import Point, mm, to_units
from open_kicad_mcp.kicad.schematic.variants import clauses
from open_kicad_mcp.kicad.sexpr import Document
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import Record, ToolInput

from ..common import XY, SheetEditInput, SheetOutput
from .common import (
    BoxEditInput,
    DesignOutput,
    DetachedEnd,
    PageInfo,
    PinPlace,
    ReferenceInfo,
    SheetInfo,
    after,
    box_after,
    box_size,
    child_path,
    missing_file,
    open_parent,
    pair,
    revisions,
    settle_pins,
    sheet_info,
    uses_of,
    warn_overlap,
)

Left = Annotated[float, Field(description="Left edge in mm, put on the 1.27 mm grid.")]
Top = Annotated[float, Field(description="Top edge in mm, put on the 1.27 mm grid.")]


@dataclass
class _Linked:
    """What linking a box to its file did, for the result."""

    parent: SheetEdit
    uses: list[str]
    uuid: str
    child: Path
    pages: list[NewPage]
    linker: Linker

    def references(self) -> list[ReferenceInfo]:
        return [
            ReferenceInfo(
                sheet_file=str(c.sheet_file),
                symbol_uuid=c.symbol_uuid,
                sheet_instance_path=c.sheet_instance_path,
                reference=c.reference,
            )
            for c in self.linker.changes
        ]

    def new_pages(self) -> list[PageInfo]:
        return [
            PageInfo(sheet_instance_path=p.sheet_instance_path, page=p.page) for p in self.pages
        ]


def _warn_about_links(ctx: ToolContext, linker: Linker, parent: SheetEdit, tree: Hierarchy) -> None:
    if linker.clashes:
        ctx.warn(
            "duplicate_references",
            "These designators were kept but are used elsewhere in the design: "
            f"{', '.join(dict.fromkeys(linker.clashes))}. Run annotate_schematic.",
        )
    for problem in tree.problems:
        if problem.kind == "sheet_missing":
            ctx.warn("missing_sheet", problem.message)
    own = parent.info.major or 0
    newer = [p.name for p, f in tree.files.items() if (inspect(f.document).major or 0) > own]
    if newer:
        ctx.warn(
            "child_format_newer",
            f"KiCad {own} cannot read {', '.join(newer)}: the format is newer than the parent's.",
        )


# add_hierarchical_sheet -------------------------------------------------------------------------


class AddSheetInput(SheetEditInput):
    sheet_file: Annotated[
        str, Field(description="Child .kicad_sch, relative to the parent's folder or absolute.")
    ]
    child_mode: Annotated[
        Literal["auto", "create", "link"],
        Field(description="create refuses an existing file, link a missing one."),
    ] = "auto"
    sheet_name: Annotated[
        str | None, Field(description="Unique on the parent; Sheet, Sheet2 ... if omitted.")
    ] = None
    x: Left = 50.8
    y: Top = 50.8
    width: float = 81.28
    height: float = 50.8


class AddSheetOutput(DesignOutput):
    added: str
    child_file: str
    sheetfile_property: str
    created_child_file: bool
    reused_existing_file: bool
    pages: list[PageInfo]
    patched_symbol_instances: int
    reference_changes: list[ReferenceInfo]
    sheet: SheetInfo


async def add_hierarchical_sheet(args: AddSheetInput, ctx: ToolContext) -> AddSheetOutput:
    size = box_size(args.width, args.height)

    def plan(design: DesignEdit) -> tuple[_Linked, bool]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        child = child_path(ctx, parent.path, args.sheet_file)
        exists = os.path.lexists(child)
        if exists and args.child_mode == "create":
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{child.name} already exists.",
                reason="target_exists",
                hint='Use child_mode "link" to use the file as it is.',
                paths=[str(child)],
            )
        if not exists and args.child_mode == "link":
            raise missing_file(child)
        name = unused_name(parent.root) if args.sheet_name is None else args.sheet_name
        check_name(parent.root, name)
        tree = child_tree(parent.path, child, ctx.settings.allowed_roots) if exists else None
        uses, owner = uses_of(parent), parent.hierarchy
        file = file_property(parent.path, child)
        box = new_box(name, file, (snap(args.x), snap(args.y)), size, parent.info)
        parent.place(box.node)
        warn_overlap(parent, box)
        linker = Linker(design, owner)
        linked = _Linked(parent, uses, box.uuid, child, linker.number_pages(box.node, uses), linker)
        if tree is None:
            design.create(child, _blank_child(parent))
        else:
            known = owner.uses(child)
            linker.link(tree, uses, box.uuid, model=known[0].uuid_path if known else None)
            _warn_about_links(ctx, linker, parent, tree)
        return linked, tree is None

    result = await edit_design(ctx, plan)
    linked, created = result.value
    parent = linked.parent
    box = box_after(result, parent, linked.uuid)
    return AddSheetOutput(
        schematic=str(parent.path),
        changed=True,
        revisions=revisions(result, parent),
        added=box.name,
        child_file=str(linked.child),
        sheetfile_property=box.file,
        created_child_file=created,
        reused_existing_file=not created,
        pages=linked.new_pages(),
        patched_symbol_instances=len(linked.linker.changes),
        reference_changes=linked.references(),
        sheet=sheet_info(box, parent.hierarchy, linked.uses[0]),
    )


def _blank_child(parent: SheetEdit) -> Document:
    """An empty sheet in the parent's format and paper size."""
    major = parent.info.major or BASELINE_MAJOR
    document = blank_schematic(major=min(major, BASELINE_MAJOR), page=None)
    if parent.info.version is not None:
        document.root.set_child("version", parent.info.version)
    paper, old = parent.root.find("paper"), document.root.find("paper")
    if paper is not None and old is not None:
        document.root.replace(old, relaid(paper))
    return document


# edit_hierarchical_sheet and move_hierarchical_sheet --------------------------------------------


class SheetAttributes(ToolInput):
    """Flags for everything inside the sheet."""

    dnp: bool | None = None
    in_bom: bool | None = None
    on_board: bool | None = None
    exclude_from_sim: bool | None = None


class EditSheetInput(BoxEditInput):
    new_name: str | None = None
    new_file: Annotated[
        str | None, Field(description="Show another existing .kicad_sch. Renames no file.")
    ] = None
    x: Left | None = None
    y: Top | None = None
    width: float | None = None
    height: float | None = None
    properties: Annotated[
        dict[str, str | None] | None,
        Field(description="Custom properties to set; null removes one."),
    ] = None
    attributes: SheetAttributes | None = None
    page_number: str | None = None
    sheet_instance_path: Annotated[
        str | None,
        Field(description="Which use gets page_number, when the parent sheet is used repeatedly."),
    ] = None


class PinMove(Record):
    pin: str
    from_: Annotated[XY, Field(alias="from")]
    to: XY


class EditSheetOutput(SheetOutput):
    edited: str
    changed_fields: list[str]
    requested_fields: list[str]
    pins_moved: list[PinMove]
    detached_wire_ends: list[DetachedEnd]
    sheet: SheetInfo
    properties: dict[str, str]
    attributes: dict[str, bool]
    reference_changes: list[ReferenceInfo]
    pruned_instance_entries: int
    revisions: dict[str, str]


@dataclass
class _Edited:
    parent: SheetEdit
    uses: list[str]
    uuid: str
    use: str
    fields: list[str] = field(default_factory=list[str])
    moves: list[tuple[str, Point, Point]] = field(default_factory=list[tuple[str, Point, Point]])
    detached: list[DetachedEnd] = field(default_factory=list[DetachedEnd])
    linked: _Linked | None = None
    pruned: int = 0


_REQUESTS = {
    "name": "new_name",
    "file": "new_file",
    "position": "x",
    "size": "width",
    "properties": "properties",
    "attributes": "attributes",
    "page_number": "page_number",
}


async def edit_hierarchical_sheet(args: EditSheetInput, ctx: ToolContext) -> EditSheetOutput:
    pair(args.x, args.y, ("x", "y"))
    pair(args.width, args.height, ("width", "height"))
    requested = [name for name, arg in _REQUESTS.items() if getattr(args, arg) not in (None, {})]
    if args.attributes is not None and not args.attributes.model_dump(exclude_none=True):
        requested.remove("attributes")
    if not requested:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "Nothing to change was given.", reason="nothing_to_change"
        )
    if "Sheetname" in (args.properties or {}) or "Sheetfile" in (args.properties or {}):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "Change the name and file with new_name and new_file.",
            field="properties",
            reason="reserved_property",
        )
    if any(not name.strip() for name in args.properties or {}):
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A property needs a name.",
            field="properties",
            reason="bad_name",
        )
    size = box_size(args.width, args.height) if args.width and args.height else None
    if size is None and "size" in requested:
        size = box_size(args.width or 0, args.height or 0)

    def plan(design: DesignEdit) -> _Edited:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = find_box(parent.root, args.sheet_name, args.sheet_uuid)
        uses = uses_of(parent)
        edited = _Edited(parent, uses, box.uuid, uses[0])
        if args.new_name is not None and args.new_name != box.name:
            check_name(parent.root, args.new_name, but=box)
            _set_text(box, ("Sheetname", "Sheet name"), escape_name(args.new_name))
            edited.fields.append("name")
        if args.new_file is not None:
            _repoint(design, edited, box, args.new_file)
        _place(edited, box, args, size)
        if _set_properties(parent, box, args.properties or {}):
            edited.fields.append("properties")
        wanted = args.attributes.model_dump(exclude_none=True) if args.attributes else {}
        if changes := {k: v for k, v in wanted.items() if _flag(box, k) != v}:
            for key, value in changes.items():
                set_flag(box, key, value)
            edited.fields.append("attributes")
        if args.page_number is not None or args.sheet_instance_path is not None:
            edited.use = _use(uses, box, args)
            if args.page_number is not None:
                _check_page(args.page_number, parent)
                project = parent.hierarchy.project_name
                if set_page(box.node, project, edited.use, args.page_number):
                    edited.fields.append("page_number")
        return edited

    result = await edit_design(ctx, plan)
    edited, parent = result.value, result.value.parent
    box = box_after(result, parent, edited.uuid)
    return EditSheetOutput(
        schematic=str(parent.path),
        revision=after(result, parent).revision,
        changed=bool(result.changed),
        edited=box.name,
        changed_fields=edited.fields,
        requested_fields=requested,
        pins_moved=[
            PinMove.model_validate({"pin": name, "from": XY.of(a), "to": XY.of(b)})
            for name, a, b in edited.moves
        ],
        detached_wire_ends=edited.detached,
        sheet=sheet_info(box, parent.hierarchy, edited.use),
        properties=custom_properties(box),
        attributes={flag: _flag(box, flag) for flag in FLAGS},
        reference_changes=edited.linked.references() if edited.linked else [],
        pruned_instance_entries=edited.pruned,
        revisions=revisions(result, parent),
    )


def _flag(box: Box, head: str) -> bool:
    flag = box.node.find(head)
    return head in ("in_bom", "on_board") if flag is None else flag.get(0, "yes") != "no"


def custom_properties(box: Box) -> dict[str, str]:
    own = {"Sheetname", "Sheetfile", "Sheet name", "Sheet file"}
    texts = {p.get(0) or "": p.get(1) or "" for p in box.node.find_all("property")}
    return {name: text for name, text in texts.items() if name not in own}


def _set_text(box: Box, names: tuple[str, ...], text: str) -> None:
    for name in names:
        if (item := find_property(box.node, name)) is not None:
            item.set(1, text)


def _place(edited: _Edited, box: Box, args: EditSheetInput, size: Point | None) -> None:
    before = {id(pin.node): (pin.name, pin.at) for pin in box.pins}
    if args.x is not None and args.y is not None:
        to = (snap(args.x), snap(args.y))
        if to != box.at and (mm(box.at[0]), mm(box.at[1])) != (args.x, args.y):
            move_box(box, to)
            edited.fields.append("position")
    if size is not None and size != box.size:
        resize_box(box, size)
        edited.fields.append("size")
    for pin in box.pins:
        name, old = before[id(pin.node)]
        if pin.at != old:
            edited.moves.append((name, old, pin.at))
    if edited.moves:
        edited.detached = settle_pins(edited.parent, [old for _, old, _ in edited.moves])


def _set_properties(parent: SheetEdit, box: Box, wanted: dict[str, str | None]) -> bool:
    changed = False
    for name, text in wanted.items():
        item = find_property(box.node, name)
        if text is None:
            if item is not None:
                box.node.remove(item)
                changed = True
        elif item is None:
            at = (mm(box.at[0]), mm(box.at[1]), 0)
            add_item(box, new_property(name, text, at, parent.info, hidden=True))
            changed = True
        elif item.get(1) != text:
            item.set(1, text)
            changed = True
    return changed


def _use(uses: list[str], box: Box, args: EditSheetInput) -> str:
    """The use of the parent sheet that ``sheet_instance_path`` or the only one names."""
    paths = {f"{use}/{box.uuid}": use for use in uses}
    if args.sheet_instance_path is None:
        if len(uses) == 1:
            return uses[0]
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{box.name} has {len(uses)} page numbers, one for each use of its sheet. "
            "Give sheet_instance_path.",
            field="sheet_instance_path",
            reason="several_instances",
            candidates=list(paths),
        )
    if args.sheet_instance_path not in paths:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{box.name} has no instance {args.sheet_instance_path}.",
            what="sheet_instance",
            name=args.sheet_instance_path,
            candidates=list(paths),
        )
    return paths[args.sheet_instance_path]


def _check_page(page: str, parent: SheetEdit) -> None:
    if not page.strip() or page != page.strip() or not page.isprintable():
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "A page number needs printable text without spaces around it.",
            field="page_number",
            reason="bad_page_number",
        )
    if any(use.page == page for use in parent.hierarchy.instances):
        parent.ctx.warn("duplicate_page_number", f"Another sheet may also have page {page}.")


def _prune_child(design: DesignEdit, parent: SheetEdit, box: Box, uses: list[str]) -> int:
    """Drop what the sheets below a box store for the uses that go with the box."""
    ctx = design.ctx
    gone = [f"{use}/{box.uuid}" for use in [*uses, f"/{parent.root.value_of('uuid')}"]]
    try:
        child = child_path(ctx, parent.path, box.file)
        tree = walk_hierarchy(child, allowed_roots=ctx.settings.allowed_roots)
    except OkmError as exc:
        ctx.warn(
            "instances_not_pruned",
            f"The sheets below {box.name} were left as they are. {exc.message}",
        )
        return 0
    return prune(design, tree, gone)


def _repoint(design: DesignEdit, edited: _Edited, box: Box, raw: str) -> None:
    parent, ctx = edited.parent, design.ctx
    child = child_path(ctx, parent.path, raw, field="new_file")
    if not child.is_file():
        raise missing_file(child)
    tree = child_tree(parent.path, child, ctx.settings.allowed_roots)
    old = resolve_path(box.file.replace("\\", "/"), ctx.settings, base=parent.path.parent)
    if on_disk(old) == child:
        return
    edited.pruned = _prune_child(design, parent, box, edited.uses)
    _set_text(box, ("Sheetfile", "Sheet file"), file_property(parent.path, child))
    gone = [f"{use}/{box.uuid}" for use in edited.uses]
    linker = Linker(design, parent.hierarchy, gone)
    known = [u.uuid_path for u in parent.hierarchy.uses(child) if not below(u.uuid_path, gone)]
    linker.link(tree, edited.uses, box.uuid, model=known[0] if known else None)
    _warn_about_links(ctx, linker, parent, tree)
    edited.linked = _Linked(parent, edited.uses, box.uuid, child, [], linker)
    edited.fields.append("file")


class MoveSheetInput(BoxEditInput):
    x: Left
    y: Top


class MoveSheetOutput(SheetOutput):
    moved: str
    x: float
    y: float
    pins: list[PinPlace]
    detached_wire_ends: list[DetachedEnd]


async def move_hierarchical_sheet(args: MoveSheetInput, ctx: ToolContext) -> MoveSheetOutput:
    edited = await edit_hierarchical_sheet(
        EditSheetInput(
            schematic=args.schematic,
            sheet_name=args.sheet_name,
            sheet_uuid=args.sheet_uuid,
            x=args.x,
            y=args.y,
            expected_revision=args.expected_revision,
        ),
        ctx,
    )
    sheet = edited.sheet
    return MoveSheetOutput(
        schematic=edited.schematic,
        revision=edited.revision,
        changed=edited.changed,
        moved=edited.edited,
        x=sheet.x,
        y=sheet.y,
        pins=[PinPlace(name=p.name, x=p.x, y=p.y) for p in sheet.pins],
        detached_wire_ends=edited.detached_wire_ends,
    )


# delete_hierarchical_sheet ----------------------------------------------------------------------


class DeleteSheetInput(BoxEditInput):
    sheet_file: Annotated[
        str | None, Field(description="Child file of the box, if only one box shows it.")
    ] = None
    prune_instances: Annotated[
        bool, Field(description="Also remove what the child sheets stored for this use.")
    ] = True


class DeleteSheetOutput(DesignOutput):
    deleted: str
    sheet_uuid: str
    child_file_preserved: bool = True
    pruned_instance_entries: int
    detached_wire_ends: list[DetachedEnd]
    note: str


async def delete_hierarchical_sheet(args: DeleteSheetInput, ctx: ToolContext) -> DeleteSheetOutput:
    def plan(design: DesignEdit) -> tuple[SheetEdit, str, str, int, list[DetachedEnd]]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        box = _select(ctx, parent, args)
        name, uuid, left = box.name, box.uuid, [pin.at for pin in box.pins]
        pruned = 0
        if args.prune_instances:
            pruned = _prune_child(design, parent, box, uses_of(parent))
        parent.remove(box.node)
        for pages in parent.root.find_all("sheet_instances"):
            for entry in list(pages.find_all("path")):
                if uuid and uuid in (entry.get(0) or "").split("/"):
                    pages.remove(entry)
        return parent, name, uuid, pruned, settle_pins(parent, left) if left else []

    result = await edit_design(ctx, plan)
    parent, name, uuid, pruned, detached = result.value
    return DeleteSheetOutput(
        schematic=str(parent.path),
        changed=True,
        revisions=revisions(result, parent),
        deleted=name,
        sheet_uuid=uuid,
        pruned_instance_entries=pruned,
        detached_wire_ends=detached,
        note="Page numbers can have a gap now; renumber_sheet_pages closes it.",
    )


def _select(ctx: ToolContext, parent: SheetEdit, args: DeleteSheetInput) -> Box:
    if args.sheet_file is None:
        return find_box(parent.root, args.sheet_name, args.sheet_uuid)

    def target(file: str) -> str:
        return os.path.normpath(parent.path.parent / file.replace("\\", "/"))

    wanted = str(child_path(ctx, parent.path, args.sheet_file))
    found = [
        box
        for box in boxes(parent.root)
        if wanted in (target(box.file), str(on_disk(Path(target(box.file)).resolve())))
        and args.sheet_name in (None, box.name)
        and args.sheet_uuid in (None, box.uuid)
    ]
    if len(found) > 1:
        raise OkmError(
            ErrorKind.AMBIGUOUS_TARGET,
            f"{len(found)} sheet boxes show {args.sheet_file}. Use sheet_name.",
            target=args.sheet_file,
            candidates=[box.name for box in found],
        )
    if not found:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No sheet box here shows {args.sheet_file}.",
            what="sheet",
            name=args.sheet_file,
            available=[box.file for box in boxes(parent.root)],
        )
    return found[0]


# duplicate_hierarchical_sheet -------------------------------------------------------------------


class DuplicateSheetInput(SheetEditInput):
    source_sheet_name: Annotated[str | None, Field(description="Sheet box to copy.")] = None
    source_sheet_uuid: Annotated[str | None, Field(description="Its UUID, instead.")] = None
    new_sheet_name: str
    new_file: Annotated[
        str, Field(description="New .kicad_sch, relative to the parent's folder or absolute.")
    ]
    x: Annotated[float | None, Field(description="Default: 20.32 mm right of the source.")] = None
    y: Annotated[float | None, Field(description="Default: 20.32 mm below the source.")] = None


class DuplicateSheetOutput(DesignOutput):
    duplicated_from: str
    child_file: str
    pages: list[PageInfo]
    patched_symbol_instances: int
    reference_changes: list[ReferenceInfo]
    sheet: SheetInfo


_OFFSET = to_units(20.32)


async def duplicate_hierarchical_sheet(
    args: DuplicateSheetInput, ctx: ToolContext
) -> DuplicateSheetOutput:
    placed = pair(args.x, args.y, ("x", "y"))

    def plan(design: DesignEdit) -> tuple[_Linked, str]:
        parent = open_parent(design, args.schematic, args.expected_revision)
        source = find_box(parent.root, args.source_sheet_name, args.source_sheet_uuid)
        check_name(parent.root, args.new_sheet_name)
        new_file = child_path(ctx, parent.path, args.new_file, field="new_file")
        if os.path.lexists(new_file):
            raise OkmError(
                ErrorKind.CONFLICT,
                f"{new_file.name} already exists.",
                reason="target_exists",
                paths=[str(new_file)],
            )
        old_file = child_path(ctx, parent.path, source.file)
        if not old_file.is_file():
            raise missing_file(old_file)
        tree = child_tree(parent.path, old_file, ctx.settings.allowed_roots)
        copy = copy_sheet(tree, new_file)
        uses, owner = uses_of(parent), parent.hierarchy

        box = Box(relaid(source.node))
        for node in (box.node, *box.node.find_all("pin")):
            node.set_child("uuid", new_uuid())
        for data in list(box.node.find_all("instances")):
            box.node.remove(data)
        _set_text(box, ("Sheetname", "Sheet name"), escape_name(args.new_sheet_name))
        _set_text(box, ("Sheetfile", "Sheet file"), file_property(parent.path, new_file))
        x, y = source.at
        to = (snap(args.x or 0), snap(args.y or 0)) if placed else (x + _OFFSET, y + _OFFSET)
        move_box(box, to)
        parent.place(box.node)
        warn_overlap(parent, box)

        linker = Linker(design, owner)
        pages = linker.number_pages(box.node, uses)
        for use in uses:
            old = entry_at(source.node, use, owner.project_name)
            new = entry_at(box.node, use, owner.project_name)
            for clause in old.find_all("variant") if old is not None and new is not None else ():
                if new is not None and not clauses(new, clause.value_of("name") or ""):
                    new.append(relaid(clause))
        design.create(new_file, copy.document, source=SheetGraph(tree.root.root, parent.variables))
        linker.link(tree, uses, box.uuid, model=f"{uses[0]}/{source.uuid}", copy=copy)
        _warn_about_links(ctx, linker, parent, tree)
        if box.pins:
            settle_pins(parent, [])
        if shared := sorted({p.name for p in tree.files if p != old_file}):
            ctx.warn(
                "nested_sheets_shared",
                f"Sheets inside the copy were not copied. Both use {', '.join(shared)}.",
            )
        return _Linked(parent, uses, box.uuid, new_file, pages, linker), source.name

    result = await edit_design(ctx, plan)
    linked, name = result.value
    parent = linked.parent
    box = box_after(result, parent, linked.uuid)
    return DuplicateSheetOutput(
        schematic=str(parent.path),
        changed=True,
        revisions=revisions(result, parent),
        duplicated_from=name,
        child_file=str(linked.child),
        pages=linked.new_pages(),
        patched_symbol_instances=len(linked.linker.changes),
        reference_changes=linked.references(),
        sheet=sheet_info(box, parent.hierarchy, linked.uses[0]),
    )
