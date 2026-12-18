# SPDX-License-Identifier: Apache-2.0
"""get_sheet_hierarchy and renumber_sheet_pages."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

import anyio.to_thread
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.hierarchy import (
    Hierarchy,
    SheetInstance,
    find_hierarchy,
    unescape,
)
from open_kicad_mcp.kicad.schematic.sheet_boxes import Box, boxes
from open_kicad_mcp.kicad.schematic.sheet_uses import (
    depth_first,
    on_disk,
    open_for_entries,
    set_page,
)
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.kicad.sexpr import build
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput

from ..common import SheetEditInput, SheetInput
from .common import DesignOutput, SheetPinInfo, open_parent, pin_info, revisions


async def open_design(ctx: ToolContext, raw: str) -> tuple[Path, Hierarchy]:
    """A sheet's canonical path and the design that it belongs to."""
    path = on_disk(sheet_path(ctx, raw))

    def read() -> Hierarchy:
        return find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)

    return path, await anyio.to_thread.run_sync(read)


# get_sheet_hierarchy ----------------------------------------------------------------------------


class HierarchyInput(SheetInput):
    recursive: Annotated[bool, Field(description="Also list the sheets inside the sheets.")] = True
    sheet_name: Annotated[
        str | None, Field(description="Only this sheet box of the given file, and what it holds.")
    ] = None
    include_properties: bool = True


Status = Literal["ok", "missing_file", "cycle", "unparseable"]


class SheetNode(Record):
    name: str
    file: str
    uuid: str
    x: float
    y: float
    width: float
    height: float
    page: str
    sheet_instance_path: str
    pins: list[SheetPinInfo]
    properties: dict[str, str] | None
    status: Status
    children: list[SheetNode]


class RootSheet(Record):
    file: str
    uuid: str
    page: str
    children: list[SheetNode]


class HierarchyOutput(ToolOutput):
    root: RootSheet
    #: Uses of readable sheets in the answer, with the given one.
    sheet_count: int
    revisions: dict[str, str]


async def get_sheet_hierarchy(args: HierarchyInput, ctx: ToolContext) -> HierarchyOutput:
    path, design = await open_design(ctx, args.schematic)
    top = design.uses(path)[0]
    tree = _Tree(design, args.recursive, args.include_properties)
    children = tree.children(top, args.sheet_name)
    if args.sheet_name is not None and not children:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"{path.name} has no sheet box {args.sheet_name}.",
            what="sheet",
            name=args.sheet_name,
            available=[box.name for box in boxes(top.root)],
        )
    for problem in design.problems:
        if problem.kind == "sheet_path_not_allowed":
            ctx.warn("sheet_path_not_allowed", problem.message)
    return HierarchyOutput(
        root=RootSheet(file=str(path), uuid=top.file.uuid, page=top.page, children=children),
        sheet_count=tree.count,
        revisions=tree.revisions | {str(path): top.file.revision},
    )


class _Tree:
    def __init__(self, design: Hierarchy, recursive: bool, properties: bool) -> None:
        self.design, self.recursive, self.properties = design, recursive, properties
        self.count = 1
        self.revisions: dict[str, str] = {}
        self._below = {(use.parent, id(use.box)): use for use in design.instances}

    def children(self, parent: SheetInstance, name: str | None = None) -> list[SheetNode]:
        return [self._node(parent, box) for box in boxes(parent.root) if name in (None, box.name)]

    def _node(self, parent: SheetInstance, box: Box) -> SheetNode:
        use = self._below.get((parent.uuid_path, id(box.node)))
        if use is not None:
            self.count += 1
            self.revisions[str(use.path)] = use.file.revision
        texts = {
            unescape(p.get(0) or ""): unescape(p.get(1) or "")
            for p in box.node.find_all("property")
        }
        return SheetNode(
            name=box.name,
            file=box.file if use is None else str(use.path),
            uuid=box.uuid,
            x=mm(box.at[0]),
            y=mm(box.at[1]),
            width=mm(box.size[0]),
            height=mm(box.size[1]),
            page=use.page if use is not None else "",
            sheet_instance_path=f"{parent.uuid_path}/{box.uuid}",
            pins=pin_info(box),
            properties=texts if self.properties else None,
            status="ok" if use is not None else self._status(parent.path, box),
            children=self.children(use) if use is not None and self.recursive else [],
        )

    def _status(self, parent: Path, box: Box) -> Status:
        for problem in self.design.problems:
            if (problem.parent, problem.sheet_name, problem.file) == (parent, box.name, box.file):
                if problem.kind in ("sheet_missing", "sheet_without_file"):
                    return "missing_file"
                return "cycle" if problem.kind == "sheet_cycle" else "unparseable"
        return "unparseable"


# renumber_sheet_pages ---------------------------------------------------------------------------


class RenumberInput(SheetEditInput):
    dry_run: Annotated[bool, Field(description="Report the new numbers without saving.")] = False


class RenumberedPage(Record):
    sheet_name: str
    file: str
    sheet_instance_path: str
    old_page: str
    page: str


class RenumberOutput(DesignOutput):
    pages: list[RenumberedPage]
    renumbered_count: int
    files_written: list[str]


async def renumber_sheet_pages(args: RenumberInput, ctx: ToolContext) -> RenumberOutput:
    def plan(design: DesignEdit) -> tuple[SheetEdit, list[RenumberedPage]]:
        root = open_parent(design, args.schematic, args.expected_revision)
        tree = root.hierarchy
        if tree.root.path != root.path:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"{root.path.name} is used by {tree.root.path.name}. Give the root sheet.",
                field="schematic",
                reason="not_a_root_sheet",
                root=str(tree.root.path),
            )
        for problem in tree.problems:
            ctx.warn("incomplete_hierarchy", f"{problem.message}. It has no page number here.")
        pages: list[RenumberedPage] = []
        files = {use.uuid_path: use.path for use in tree.instances}
        for number, use in enumerate(depth_first(tree), 1):
            page = str(number)
            pages.append(
                RenumberedPage(
                    sheet_name=Box(use.box).name if use.box is not None else "",
                    file=str(use.path),
                    sheet_instance_path=use.uuid_path,
                    old_page=use.page,
                    page=page,
                )
            )
            if use.page == page:
                continue
            if use.box is None or use.parent is None:
                _set_root_page(root, page)
                continue
            holder = open_for_entries(design, files[use.parent])
            uuid = use.box.value_of("uuid")
            box = next(b for b in boxes(holder.root) if b.uuid == uuid)
            set_page(box.node, tree.project_name, use.parent, page)
        return root, pages

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    root, pages = result.value
    return RenumberOutput(
        schematic=str(root.path),
        changed=bool(result.changed) and not args.dry_run,
        revisions={str(root.path): root.revision} if args.dry_run else revisions(result, root),
        pages=pages,
        renumbered_count=sum(page.page != page.old_page for page in pages),
        files_written=[] if args.dry_run else [str(path) for path in result.changed],
    )


def _set_root_page(sheet: SheetEdit, page: str) -> None:
    pages = sheet.root.find("sheet_instances")
    if pages is None:
        pages = sheet.place(build("sheet_instances"))
    entry = next((e for e in pages.find_all("path") if e.get(0) == "/"), None)
    if entry is None:
        pages.append(build("path", "/", build("page", page)))
    else:
        entry.set_child("page", page)
