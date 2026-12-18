# SPDX-License-Identifier: Apache-2.0
"""update_design_block: linked placements and their library block in step (A-INV-SCH-15)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

import anyio
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.handles import file_revision, plan_revision
from open_kicad_mcp.kicad.schematic import design_blocks as blocks
from open_kicad_mcp.kicad.schematic.design_blocks import Block
from open_kicad_mcp.kicad.schematic.edit import DesignEdit, SheetEdit, edit_design, sheet_path
from open_kicad_mcp.kicad.schematic.embedding import find_property, relaid
from open_kicad_mcp.kicad.schematic.hierarchy import find_hierarchy, node_property
from open_kicad_mcp.kicad.schematic.sheet_uses import on_disk
from open_kicad_mcp.kicad.sexpr import Node, parse, read_bytes
from open_kicad_mcp.projects import resolve_project
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..analysis.common import expect_plan
from ..edit.copying import COPYABLE, copy_into, new_namer
from .common import find_block, open_libraries, project_folder, require_ten
from .placing import origin
from .saving import BoardSource, Built, Source, add_board, build_schematic, write_block


class Target(Record):
    schematic: str
    group: Annotated[str, Field(description="UUID of a group linked to the block.")]


class UpdateBlockInput(ToolInput):
    action: Annotated[
        Literal["save_from_selection", "save_from_sheet", "update_instances"],
        Field(
            description="Save a placement back to the library, or update the placements from it."
        ),
    ]
    block: Annotated[str, Field(description="Library:Block.")]
    project: Annotated[str, Field(description="The .kicad_pro or its folder.")]
    source: Annotated[
        Source | None,
        Field(description="Save actions: usually {schematic, group} of a linked group."),
    ] = None
    board: BoardSource | None = None
    targets: Annotated[
        list[Target] | None,
        Field(description="update_instances; default: every group linked to the block."),
    ] = None
    keep_annotation: Annotated[
        bool, Field(description="Keep the designators of symbols that match the block.")
    ] = True
    allow_net_merge: bool = False
    dry_run: bool = True
    expected_plan_revision: str | None = None


class TargetPlan(Record):
    schematic: str
    group: str
    added: list[str]
    removed: list[str]
    kept: list[str]
    wires_changed: int


class UpdateBlockOutput(ToolOutput):
    changed: bool
    dry_run: bool
    plan: list[TargetPlan]
    plan_revision: str
    files_written: list[str] = Field(default_factory=list[str])
    revisions: dict[str, str]


# update_instances ------------------------------------------------------------------------------


def _at(node: Node) -> tuple[float, float]:
    at = node.find("at")
    return (
        round((at.get_float(0, 0.0) or 0.0) if at else 0.0, 4),
        round((at.get_float(1, 0.0) or 0.0) if at else 0.0, 4),
    )


def _key(symbol: Node) -> tuple[str, str]:
    return symbol.value_of("lib_id") or "", symbol.value_of("unit") or "1"


def _wires(items: list[Node], dx: float, dy: float) -> set[tuple[tuple[float, float], ...]]:
    found: set[tuple[tuple[float, float], ...]] = set()
    for wire in (n for n in items if n.head == "wire"):
        pts = wire.find("pts")
        points = tuple(
            sorted(
                (
                    round((p.get_float(0, 0.0) or 0.0) + dx, 4),
                    round((p.get_float(1, 0.0) or 0.0) + dy, 4),
                )
                for p in (pts.find_all("xy") if pts is not None else ())
            )
        )
        found.add(points)
    return found


@dataclass
class Match:
    offset: tuple[float, float]
    #: Block symbol UUID to the placed symbol it matches.
    pairs: dict[str, Node] = field(default_factory=dict[str, Node])


def match(members: list[Node], block_items: list[Node]) -> Match:
    """The offset of a placement, found by voting, and the symbols that agree with it."""
    placed = [n for n in members if n.head == "symbol"]
    library = [n for n in block_items if n.head == "symbol"]
    votes: Counter[tuple[float, float]] = Counter()
    for p in placed:
        for b in library:
            if _key(p) == _key(b):
                (px, py), (bx, by) = _at(p), _at(b)
                votes[(round(px - bx, 4), round(py - by, 4))] += 1
    if votes:
        offset = votes.most_common(1)[0][0]
    else:
        (mx, my), (bx, by) = origin(members), origin(block_items)
        offset = (round(mx - bx, 4), round(my - by, 4))
    found = Match(offset)
    free = list(placed)
    for b in library:
        (bx, by) = _at(b)
        want = (round(bx + offset[0], 4), round(by + offset[1], 4))
        hit = next((p for p in free if _key(p) == _key(b) and _at(p) == want), None)
        if hit is not None:
            found.pairs[b.value_of("uuid") or ""] = hit
            free.remove(hit)
    return found


def _members(sheet: SheetEdit, group: Node) -> list[Node]:
    node = group.find("members")
    wanted = {a.value for a in node.atoms()} if node is not None else set[str]()
    return [n for n in sheet.root.nodes() if n.value_of("uuid") in wanted]


def _update_group(
    design: DesignEdit,
    sheet: SheetEdit,
    group: Node,
    block: Block,
    block_root: Node,
    keep: bool,
) -> TargetPlan:
    members = _members(sheet, group)
    items = [n for n in block_root.nodes() if n.head in COPYABLE and n.head != "sheet"]
    found = match(members, items)
    matched = {id(n) for n in found.pairs.values()}
    removed = [
        node_property(n, "Reference")
        for n in members
        if n.head == "symbol" and id(n) not in matched
    ]
    added = [
        node_property(b, "Reference")
        for b in items
        if b.head == "symbol" and (b.value_of("uuid") or "") not in found.pairs
    ]
    kept = [node_property(n, "Reference") for n in found.pairs.values()]
    before = _wires(members, 0, 0)
    after = _wires(items, *found.offset)
    wires_changed = len(before ^ after)
    old = {k: relaid(v) for k, v in found.pairs.items()}
    namer = new_namer(sheet, "increment")
    if keep:
        # Matched symbols keep their designators, so they take no new numbers.
        by_block = {b.value_of("uuid"): b for b in items if b.head == "symbol"}
        for block_uuid, placed in found.pairs.items():
            reference = node_property(by_block[block_uuid], "Reference")
            namer.given[reference] = [node_property(placed, "Reference")] * len(namer.uses.paths)
    for node in members:
        sheet.remove(node)
    name, uuid = group.get(0) or block.name, group.value_of("uuid") or ""
    sheet.remove(group)
    copied = copy_into(
        design,
        sheet,
        source=block_root,
        source_path=block.schematic,
        items=items,
        offset=found.offset,
        annotation="increment",
        namer=namer,
    )
    new_ids = {c.source_uuid: c.uuid for c in copied.created}
    by_uuid = {n.value_of("uuid"): n for n in sheet.root.find_all("symbol")}
    for source_uuid, before_node in old.items():
        symbol = by_uuid.get(new_ids.get(source_uuid))
        if symbol is None:
            continue
        own = {p.get(0) for p in symbol.find_all("property")}
        for prop in before_node.find_all("property"):
            if prop.get(0) not in own:
                last = list(symbol.find_all("property"))[-1]
                symbol.insert_after(last, relaid(prop))
        if keep:
            reference = node_property(before_node, "Reference")
            field_node = find_property(symbol, "Reference")
            if field_node is not None:
                field_node.set(1, reference)
            instances, previous = symbol.find("instances"), before_node.find("instances")
            if instances is not None and previous is not None:
                symbol.replace(instances, relaid(previous))
    members_now = [c.uuid for c in copied.created]
    replacement = blocks.make_group(name, block.id, members_now)
    uuid_node = replacement.find("uuid")
    if uuid_node is not None and uuid:
        uuid_node.set(0, uuid)
    sheet.place(replacement)
    sheet.settle()
    return TargetPlan(
        schematic=str(sheet.path),
        group=uuid,
        added=added,
        removed=removed,
        kept=kept,
        wires_changed=wires_changed,
    )


def _linked_groups(root: Path, block_id: str, ctx: ToolContext) -> list[tuple[Path, str]]:
    design = find_hierarchy(root, allowed_roots=ctx.settings.allowed_roots)
    return [
        (path, group.value_of("uuid") or "")
        for path, file in design.files.items()
        for group in file.root.find_all("group")
        if group.value_of("lib_id") == block_id
    ]


async def _update_instances(
    args: UpdateBlockInput, ctx: ToolContext, block: Block
) -> UpdateBlockOutput:
    data = read_bytes(block.schematic)
    if args.targets is not None:
        targets = [(on_disk(sheet_path(ctx, t.schematic)), t.group) for t in args.targets]
    else:
        project = resolve_project(args.project, ctx.settings).project_file
        root = project.with_suffix(".kicad_sch")
        targets = await anyio.to_thread.run_sync(lambda: _linked_groups(root, block.id, ctx))
    if not targets:
        raise OkmError(
            ErrorKind.NOT_FOUND,
            f"No group in the project is linked to {block.id}.",
            what="linked_group",
            name=block.id,
        )
    inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})

    def plan(design: DesignEdit) -> tuple[list[TargetPlan], str]:
        plans: list[TargetPlan] = []
        revisions = {str(block.schematic): file_revision(data)}
        for path, uuid in targets:
            sheet = design.sheet(path)
            sheet.allow_net_merge = args.allow_net_merge
            require_ten(sheet.info.major, "fmt_groups_sch", "Linked design blocks")
            revisions[str(path)] = sheet.revision
            group = next(
                (g for g in sheet.root.find_all("group") if g.value_of("uuid") == uuid), None
            )
            if group is None:
                raise OkmError(
                    ErrorKind.NOT_FOUND,
                    f"{path.name} has no group {uuid}.",
                    what="group",
                    name=uuid,
                )
            if group.value_of("lib_id") != block.id:
                raise OkmError(
                    ErrorKind.INVALID_ARGUMENT,
                    f"The group {uuid} is not linked to {block.id}.",
                    field="targets",
                    reason="not_linked",
                )
            block_root = parse(data, path=block.schematic).root
            plans.append(
                _update_group(design, sheet, group, block, block_root, args.keep_annotation)
            )
        revision = plan_revision(
            "update_design_block", inputs, revisions, [p.model_dump() for p in plans]
        )
        if not args.dry_run and args.expected_plan_revision is not None:
            expect_plan(args.expected_plan_revision, revision)
        return plans, revision

    result = await edit_design(ctx, plan, dry_run=args.dry_run)
    plans, revision = result.value
    return UpdateBlockOutput(
        changed=bool(result.changed) and not args.dry_run,
        dry_run=args.dry_run,
        plan=plans,
        plan_revision=revision,
        revisions={str(p): f.revision for p, f in result.changed.items()},
    )


# Saving back to the library --------------------------------------------------------------------


async def _save_back(
    args: UpdateBlockInput, ctx: ToolContext, block: Block, library_dir: Path
) -> UpdateBlockOutput:
    if args.source is None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"{args.action} needs a source.",
            field="source",
            reason="missing_argument",
        )
    source = args.source
    if args.action == "save_from_sheet":
        source = source.model_copy(update={"mode": "sheet"})
    path = on_disk(sheet_path(ctx, source.schematic))

    def build(design: DesignEdit) -> Built:
        sheet = design.sheet(path)
        require_ten(sheet.info.major, "fmt_groups_sch", "Linked design blocks")
        if source.group is not None:
            group = next(
                (g for g in sheet.root.find_all("group") if g.value_of("uuid") == source.group),
                None,
            )
            if group is not None and group.value_of("lib_id") not in (None, block.id):
                ctx.warn(
                    "group_link_differs",
                    f"The group is linked to {group.value_of('lib_id')}, not {block.id}.",
                )
        built, _ = build_schematic(sheet, source, block.name)
        return built

    built = (await edit_design(ctx, build, dry_run=True)).value
    await add_board(ctx, built, args.board)
    revisions = {
        str(p): file_revision(read_bytes(p))
        for p in (block.schematic, block.board, block.meta_file)
        if p.is_file()
    }
    summary = {"symbols": built.symbols, "footprints": built.footprints}
    inputs = args.model_dump(exclude={"dry_run", "expected_plan_revision"})
    inputs["revision_of_source"] = file_revision(read_bytes(path))
    revision = plan_revision("update_design_block", inputs, revisions, summary)
    plan = [
        TargetPlan(
            schematic=str(path),
            group=source.group or "",
            added=[],
            removed=[],
            kept=[],
            wires_changed=0,
        )
    ]
    if args.dry_run:
        return UpdateBlockOutput(
            changed=False, dry_run=True, plan=plan, plan_revision=revision, revisions={}
        )
    if args.expected_plan_revision is not None:
        expect_plan(args.expected_plan_revision, revision)
    meta, _ = blocks.read_meta(block.meta_file)
    folder = project_folder(ctx, args.project)
    written = await anyio.to_thread.run_sync(
        lambda: write_block(ctx, folder, library_dir, block, built, meta, overwrite=True)
    )
    return UpdateBlockOutput(
        changed=True,
        dry_run=False,
        plan=plan,
        plan_revision=revision,
        files_written=written,
        revisions={p: file_revision(read_bytes(Path(p))) for p in written},
    )


async def update_design_block(args: UpdateBlockInput, ctx: ToolContext) -> UpdateBlockOutput:
    libs = await open_libraries(ctx, project_folder(ctx, args.project))
    block, library_dir = await anyio.to_thread.run_sync(lambda: find_block(libs, args.block))
    if args.action == "update_instances":
        return await _update_instances(args, ctx, block)
    return await _save_back(args, ctx, block, library_dir)
